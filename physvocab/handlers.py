"""Telegram command handlers."""
from __future__ import annotations

import asyncio
import io
import logging
import random
import time
from datetime import timedelta
from functools import wraps

from telegram import Update
from telegram.error import Forbidden, TelegramError
from telegram.ext import ContextTypes

from . import engine, jalali, texts
from .config import normalize_hhmm
from .db import DB, Chat
from .db import utc_now_iso
from .quiz import build_quiz, ensure_plan, eligible_words, pick_direction
from .textutil import esc, fa_num
from .words import CATEGORIES, LEVELS, Word, resolve_category, resolve_level

log = logging.getLogger(__name__)
_rng = random.Random()
GROUP_TYPES = {"group", "supergroup"}
ANON_ADMIN_ID = 1087968824          # "GroupAnonymousBot"
USER_COOLDOWN_S = 60
CHAT_COOLDOWN_S = 15
MAX_PENDING_SUGGESTIONS = 5


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------
def _db(context) -> DB:
    return context.application.bot_data["db"]


def _cfg(context):
    return context.application.bot_data["cfg"]


async def reply(update: Update, text: str) -> None:
    await update.effective_message.reply_text(text, parse_mode="HTML", link_preview_options=engine.NO_PREVIEW)


def raw_args(update: Update) -> str:
    parts = (update.effective_message.text or "").split(maxsplit=1)
    return parts[1].strip() if len(parts) > 1 else ""


def thread_of(update: Update) -> int | None:
    m = update.effective_message
    return m.message_thread_id if m and m.is_topic_message else None


async def is_admin(update: Update, context) -> bool:
    user, chat, msg = update.effective_user, update.effective_chat, update.effective_message
    if user is None or chat is None:
        return False
    if user.id in _cfg(context).owner_ids:
        return True
    if chat.type not in GROUP_TYPES:
        return False
    if msg is not None and msg.sender_chat is not None and msg.sender_chat.id == chat.id:
        return True                              # anonymous admin posting as the group
    if user.id == ANON_ADMIN_ID:
        return True
    try:
        member = await chat.get_member(user.id)
    except TelegramError:
        return False
    return member.status in ("creator", "administrator")


def admin_group_only(fn):
    @wraps(fn)
    async def wrapper(update: Update, context: ContextTypes.DEFAULT_TYPE):
        chat = update.effective_chat
        if chat is None or chat.type not in GROUP_TYPES:
            await reply(update, "این دستور فقط داخل گروه کار می‌کند.")
            return
        if not await is_admin(update, context):
            await reply(update, "⛔️ این دستور فقط برای مدیران گروه است.")
            return
        return await fn(update, context)
    return wrapper


def registered_chat(fn):
    """Admin commands that need /setup to have been run first."""
    @wraps(fn)
    async def wrapper(update: Update, context: ContextTypes.DEFAULT_TYPE):
        if _db(context).get_chat(update.effective_chat.id) is None:
            await reply(update, "ابتدا دستور /setup را بزنید.")
            return
        return await fn(update, context)
    return wrapper


def _fmt_cats(slugs) -> str:
    return "، ".join(CATEGORIES[s][0] for s in CATEGORIES if s in slugs)


def _store_cats(slugs: set) -> str:
    if set(CATEGORIES) <= set(slugs):
        return ""
    return ";".join(s for s in CATEGORIES if s in slugs)


def _display_name(user) -> str:
    return user.full_name or (user.username or str(user.id))


# ---------------------------------------------------------------------------
# general commands
# ---------------------------------------------------------------------------
async def cmd_start(update: Update, context) -> None:
    text = texts.HELP_USER
    if update.effective_chat.type == "private":
        text = "سلام! 👋\n\n" + text + "\n\nمرا به گروه فیزیک اضافه کنید و یکی از مدیران /setup را بزند."
    await reply(update, text)


async def cmd_help(update: Update, context) -> None:
    text = texts.HELP_USER
    if await is_admin(update, context):
        text += texts.HELP_ADMIN
    await reply(update, text)


async def cmd_categories(update: Update, context) -> None:
    db = _db(context)
    chat = db.get_chat(update.effective_chat.id)
    counts: dict = {}
    for w in db.all_words():
        counts[w.category] = counts.get(w.category, 0) + 1
    active = chat.category_set if chat and chat.category_set else set(CATEGORIES)
    lines = ["🗂 <b>شاخه‌ها</b>", ""]
    for slug, (fa, en, emoji) in CATEGORIES.items():
        mark = "✅" if (chat is None or slug in active) else "⏸"
        lines.append(f"{mark} {emoji} {esc(fa)} — {esc(en)} (<code>{slug}</code>): {fa_num(counts.get(slug, 0))} واژه")
    lines.append(f"\nجمع: {fa_num(sum(counts.values()))} واژه")
    await reply(update, "\n".join(lines))


async def cmd_pronounce(update: Update, context) -> None:
    db, cfg = _db(context), _cfg(context)
    term = raw_args(update)
    if not term:
        await reply(update, "مثال: <code>/pronounce eigenvalue</code>")
        return
    w = db.find_word(term)
    shown = w.term if w else term
    lines = [f"🔊 <b>{esc(shown)}</b>"]
    if w:
        lines.append(f"معادل فارسی: {esc(w.fa_display)}")
        if w.etymology:
            lines.append(f"🌱 {esc(w.etymology)}")
    lines.append(f"تلفظ و IPA: {texts.links(shown)}")
    await reply(update, "\n".join(lines))
    if cfg.enable_tts:
        try:
            from gtts import gTTS                                   # optional dependency

            def synth() -> io.BytesIO:
                buf = io.BytesIO()
                gTTS(shown, lang="en").write_to_fp(buf)
                buf.seek(0)
                buf.name = "pronunciation.mp3"
                return buf

            audio = await asyncio.to_thread(synth)
            await update.effective_message.reply_audio(audio, title=shown, performer="Physics Vocab")
        except ImportError:
            log.info("ENABLE_TTS is on but gTTS is not installed")
        except Exception as e:                                       # network issues etc.
            log.warning("TTS failed: %s", e)


# ---------------------------------------------------------------------------
# practice + personal review
# ---------------------------------------------------------------------------
def _cooldown_ok(context, chat_id: int, user_id: int) -> str | None:
    store = context.application.bot_data.setdefault("cooldowns", {})
    now = time.monotonic()
    last_user = store.get(("u", chat_id, user_id))
    last_chat = store.get(("c", chat_id))
    if last_user is not None and now - last_user < USER_COOLDOWN_S:
        return f"⏳ لطفاً {fa_num(int(USER_COOLDOWN_S - (now - last_user)) + 1)} ثانیه‌ی دیگر دوباره امتحان کنید."
    if last_chat is not None and now - last_chat < CHAT_COOLDOWN_S:
        return "⏳ چند ثانیه صبر کنید؛ کوییز قبلی تازه ارسال شده است."
    store[("u", chat_id, user_id)] = now
    store[("c", chat_id)] = now
    return None


async def _send_practice(update: Update, context, word: Word, header_kind: str) -> None:
    db, cfg = _db(context), _cfg(context)
    chat = update.effective_chat
    direction = pick_direction(word, _rng)
    quiz = build_quiz(word, direction, header_kind, db.all_words(), _rng)
    msg = await engine.send_quiz_poll(context.bot, chat.id, thread_of(update), quiz)
    db.add_poll(msg.poll.id, chat.id, msg.message_id, word.id, direction, "practice", quiz.correct_idx,
                engine.now_local(cfg).date().isoformat(), utc_now_iso(), thread_of(update))


async def cmd_word(update: Update, context) -> None:
    db = _db(context)
    chat, user = update.effective_chat, update.effective_user
    wait = _cooldown_ok(context, chat.id, user.id)
    if wait:
        await reply(update, wait)
        return
    row = db.get_chat(chat.id)
    pool = eligible_words(db, row) if row else db.all_words()
    if not pool:
        await reply(update, "هیچ واژه‌ای برای این تنظیمات پیدا نشد.")
        return
    await _send_practice(update, context, _rng.choice(pool), "practice")


async def cmd_review(update: Update, context) -> None:
    db = _db(context)
    chat, user = update.effective_chat, update.effective_user
    ids = db.wrong_word_ids(chat.id, user.id)
    words = [w for w in (db.get_word(i) for i in ids) if w and w.enabled]
    if not words:
        await reply(update, "👏 غلط ثبت‌شده‌ای نداری! با کوییزهای روزانه‌ی گروه جلو برو.")
        return
    wait = _cooldown_ok(context, chat.id, user.id)
    if wait:
        await reply(update, wait)
        return
    await _send_practice(update, context, _rng.choice(words), "review")


# ---------------------------------------------------------------------------
# leaderboard & stats
# ---------------------------------------------------------------------------
async def cmd_top(update: Update, context) -> None:
    db, cfg = _db(context), _cfg(context)
    chat = update.effective_chat
    if chat.type not in GROUP_TYPES:
        await reply(update, "جدول امتیاز فقط در گروه معنا دارد.")
        return
    arg = raw_args(update).lower()
    today = engine.now_local(cfg).date()
    if arg in {"month", "ماه", "m"}:
        s, e, label = jalali.month_containing(today)
        title, start, end = f"جدول امتیاز {label}", s, e
    elif arg in {"all", "کل", "total", "a"}:
        title, start, end = "جدول امتیاز کل", None, None
    else:
        s = jalali.week_start(today)
        title, start, end = f"جدول امتیاز این هفته (از {jalali.fmt(s)})", s, s + timedelta(days=6)
    rows = db.leaderboard(chat.id, start.isoformat() if start else "0000-01-01",
                          end.isoformat() if end else "9999-12-31", limit=10)
    await reply(update, texts.top_text(title, rows))


async def cmd_mystats(update: Update, context) -> None:
    db = _db(context)
    chat, user = update.effective_chat, update.effective_user
    correct, answered = db.user_totals(chat.id, user.id)
    if answered == 0:
        await reply(update, "هنوز در هیچ کوییزی شرکت نکرده‌اید. اولین کوییز را جواب بدهید! 💪")
        return
    await reply(update, texts.stats_text(_display_name(user), correct, answered,
                                         db.streak(chat.id, user.id), db.user_rank(chat.id, user.id)))


# ---------------------------------------------------------------------------
# suggestions (everyone) + moderation (admins)
# ---------------------------------------------------------------------------
async def cmd_suggest(update: Update, context) -> None:
    db = _db(context)
    chat, user = update.effective_chat, update.effective_user
    parts = [p.strip() for p in raw_args(update).split("|")]
    if len(parts) < 2 or not parts[0] or not parts[1]:
        await reply(update, "قالب: <code>/suggest term | معادل فارسی | شاخه | تعریف انگلیسی</code>\n"
                            "فقط دو بخش اول لازم است. شاخه‌ها: /categories")
        return
    term, fa = parts[0], parts[1]
    cat = resolve_category(parts[2]) if len(parts) > 2 and parts[2] else None
    def_en = parts[3] if len(parts) > 3 else ""
    if db.find_word(term, enabled_only=False) or db.find_word(fa, enabled_only=False):
        await reply(update, "این اصطلاح از قبل در فهرست هست 👍")
        return
    pending = [r for r in db.pending_suggestions(chat.id) if r["user_id"] == user.id]
    if len(pending) >= MAX_PENDING_SUGGESTIONS:
        await reply(update, "چند پیشنهاد بررسی‌نشده‌ی دیگر دارید؛ کمی صبر کنید تا مدیران بررسی کنند.")
        return
    db.upsert_user(user.id, _display_name(user), user.username)
    sid = db.add_suggestion(chat.id, user.id, term, fa, cat or "", def_en)
    await reply(update, f"🙏 ممنون! پیشنهاد شماره‌ی {fa_num(sid)} ثبت شد و مدیران آن را بررسی می‌کنند.")


@admin_group_only
async def cmd_suggestions(update: Update, context) -> None:
    rows = _db(context).pending_suggestions(update.effective_chat.id)
    if not rows:
        await reply(update, "پیشنهاد بررسی‌نشده‌ای وجود ندارد.")
        return
    lines = ["📥 <b>پیشنهادهای در انتظار</b>", ""]
    for r in rows[:20]:
        cat = CATEGORIES[r["category"]][0] if r["category"] in CATEGORIES else "—"
        lines.append(f"<b>{fa_num(r['id'])}.</b> {esc(r['term'])} = {esc(r['fa'])} · {esc(cat)} · از {esc(r['user_name'])}")
    lines.append("\n/approve شماره [شاخه] — تأیید   |   /reject شماره — رد")
    await reply(update, "\n".join(lines))


def _build_custom_word(db: DB, term: str, fa: str, category: str, level: str, def_en: str,
                       def_fa: str, example: str) -> Word:
    return Word(id=db.new_custom_id(term), term=term, fa=fa, fa_alt="", category=category, level=level,
                def_en=def_en, def_fa=def_fa, example=example, source="custom")


@admin_group_only
async def cmd_approve(update: Update, context) -> None:
    db = _db(context)
    chat = update.effective_chat
    args = (context.args or [])
    if not args or not args[0].isdigit():
        await reply(update, "قالب: <code>/approve شماره [شاخه]</code>")
        return
    row = db.get_suggestion(chat.id, int(args[0]))
    if row is None or row["status"] != "pending":
        await reply(update, "چنین پیشنهاد بررسی‌نشده‌ای پیدا نشد.")
        return
    cat = resolve_category(" ".join(args[1:])) if len(args) > 1 else (row["category"] or None)
    if cat is None:
        await reply(update, "شاخه مشخص نیست. مثال: <code>/approve %s quantum</code>" % args[0])
        return
    if db.find_word(row["term"], enabled_only=False) or db.find_word(row["fa"], enabled_only=False):
        db.set_suggestion_status(row["id"], "rejected")
        await reply(update, "این اصطلاح در این فاصله به فهرست اضافه شده بود؛ پیشنهاد بسته شد.")
        return
    db.add_custom_word(_build_custom_word(db, row["term"], row["fa"], cat, "intermediate", row["def_en"], "", ""))
    db.set_suggestion_status(row["id"], "approved")
    await reply(update, f"✅ «{esc(row['term'])}» به فهرست اضافه شد.")


@admin_group_only
async def cmd_reject(update: Update, context) -> None:
    db = _db(context)
    args = context.args or []
    if not args or not args[0].isdigit():
        await reply(update, "قالب: <code>/reject شماره</code>")
        return
    row = db.get_suggestion(update.effective_chat.id, int(args[0]))
    if row is None or row["status"] != "pending":
        await reply(update, "چنین پیشنهاد بررسی‌نشده‌ای پیدا نشد.")
        return
    db.set_suggestion_status(row["id"], "rejected")
    await reply(update, "پیشنهاد رد شد.")


# ---------------------------------------------------------------------------
# admin: setup & settings
# ---------------------------------------------------------------------------
@admin_group_only
async def cmd_setup(update: Update, context) -> None:
    db, cfg = _db(context), _cfg(context)
    chat = update.effective_chat
    row = db.upsert_chat(chat.id, chat.title or "", chat.type, thread_of(update), cfg.default_quiz_time)
    warn = ""
    try:
        info = await context.bot.get_chat(chat.id)
        member = await chat.get_member(context.bot.id)
        is_admin_bot = member.status in ("administrator", "creator")
        if not is_admin_bot and info.permissions is not None and info.permissions.can_send_polls is False:
            warn = "\n\n⚠️ ارسال نظرسنجی در این گروه برای اعضا بسته است؛ ربات را مدیر کنید وگرنه کوییز ارسال نمی‌شود."
    except TelegramError:
        pass
    where = " در همین تاپیک" if row.thread_id else ""
    await reply(update, f"✅ فعال شد! هر شب ساعت {fa_num(row.quiz_time)} (به وقت تهران) یک کوییز{where} ارسال می‌شود.\n"
                        "برای تست: /postnow — برای دیدن تنظیمات: /settings — راهنمای مدیران: /help" + warn)


@admin_group_only
@registered_chat
async def cmd_settings(update: Update, context) -> None:
    db = _db(context)
    chat = db.get_chat(update.effective_chat.id)
    await reply(update, texts.settings_text(chat, len(eligible_words(db, chat)),
                                         engine.reveal_minutes(_cfg(context), chat.chat_id, chat.quiz_time)))


@admin_group_only
@registered_chat
async def cmd_settime(update: Update, context) -> None:
    arg = raw_args(update)
    try:
        value = normalize_hhmm(arg)
    except ValueError:
        await reply(update, "قالب درست: <code>/settime 20:00</code> (ساعت ۲۴ ساعته به وقت تهران)")
        return
    _db(context).update_chat(update.effective_chat.id, quiz_time=value)
    await reply(update, f"⏰ ساعت کوییز روزانه روی {fa_num(value)} تنظیم شد.")


@admin_group_only
@registered_chat
async def cmd_pause(update: Update, context) -> None:
    _db(context).update_chat(update.effective_chat.id, enabled=0)
    await reply(update, "⏸ کوییز روزانه متوقف شد. با /resume ادامه می‌دهد.")


@admin_group_only
@registered_chat
async def cmd_resume(update: Update, context) -> None:
    _db(context).update_chat(update.effective_chat.id, enabled=1)
    await reply(update, "▶️ کوییز روزانه دوباره فعال شد.")


async def _toggle_category(update: Update, context, enable: bool) -> None:
    db = _db(context)
    chat = db.get_chat(update.effective_chat.id)
    arg = raw_args(update)
    if not arg:
        await reply(update, "مثال: <code>/%s quantum</code> یا <code>/%s all</code>. فهرست: /categories"
                    % (("enable", "enable") if enable else ("disable", "disable")))
        return
    current = chat.category_set or set(CATEGORIES)
    if arg.lower() in {"all", "همه"}:
        if not enable:
            await reply(update, "نمی‌شود همه‌ی شاخه‌ها را خاموش کرد.")
            return
        current = set(CATEGORIES)
    else:
        slug = resolve_category(arg)
        if slug is None:
            await reply(update, "شاخه‌ی نامعتبر. فهرست شاخه‌ها: /categories")
            return
        if enable:
            current.add(slug)
        else:
            current.discard(slug)
            if not current:
                await reply(update, "حداقل یک شاخه باید فعال بماند.")
                return
    db.update_chat(chat.chat_id, categories=_store_cats(current))
    await reply(update, f"✅ شاخه‌های فعال: {esc(_fmt_cats(current))}")


@admin_group_only
@registered_chat
async def cmd_enable(update: Update, context) -> None:
    await _toggle_category(update, context, True)


@admin_group_only
@registered_chat
async def cmd_disable(update: Update, context) -> None:
    await _toggle_category(update, context, False)


@admin_group_only
@registered_chat
async def cmd_level(update: Update, context) -> None:
    args = context.args or []
    if not args:
        await reply(update, "مثال: <code>/level intermediate advanced</code> یا <code>/level all</code>\n"
                            "سطح‌ها: basic (مقدماتی) · intermediate (کارشناسی) · advanced (ارشد)")
        return
    if args[0].lower() in {"all", "همه"}:
        slugs: list = []
    else:
        slugs = [resolve_level(a) for a in args]
        if any(s is None for s in slugs):
            await reply(update, "سطح نامعتبر. گزینه‌ها: basic · intermediate · advanced · all")
            return
    ordered = [s for s in LEVELS if s in set(slugs)]
    _db(context).update_chat(update.effective_chat.id, levels=";".join(ordered))
    label = "همه" if not ordered else "، ".join(LEVELS[s] for s in ordered)
    await reply(update, f"✅ سطح‌های فعال: {esc(label)}")


# ---------------------------------------------------------------------------
# admin: scheduling control
# ---------------------------------------------------------------------------
@admin_group_only
@registered_chat
async def cmd_preview(update: Update, context) -> None:
    db, cfg = _db(context), _cfg(context)
    chat_id, user = update.effective_chat.id, update.effective_user
    chat = db.get_chat(chat_id)
    plan = ensure_plan(db, chat, engine.now_local(cfg).date(), _rng)
    if plan is None:
        await reply(update, "هیچ واژه‌ای برای این تنظیمات پیدا نشد.")
        return
    word = db.get_word(plan.word_id)
    quiz = build_quiz(word, plan.direction, plan.kind, db.all_words(), _rng)
    try:
        await context.bot.send_message(user.id, "👀 پیش‌نمایش کوییز بعدی (اگر نخواهید: /skip در گروه):")
        await engine.send_quiz_poll(context.bot, user.id, None, quiz)
    except Forbidden:
        await reply(update, "برای ارسال پیش‌نمایش باید یک بار در پیوی ربات /start بزنید.")
        return
    await reply(update, "پیش‌نمایش را در پیوی شما فرستادم 📩")


@admin_group_only
@registered_chat
async def cmd_skip(update: Update, context) -> None:
    db, cfg = _db(context), _cfg(context)
    chat = db.get_chat(update.effective_chat.id)
    exclude = {chat.next_word_id} if chat.next_word_id else set()
    plan = ensure_plan(db, chat, engine.now_local(cfg).date(), _rng, replan=True, exclude=exclude)
    if plan is None:
        await reply(update, "هیچ واژه‌ای برای این تنظیمات پیدا نشد.")
        return
    await reply(update, "🔄 کلمه‌ی بعدی عوض شد. برای دیدنش: /preview")


@admin_group_only
@registered_chat
async def cmd_setnext(update: Update, context) -> None:
    db = _db(context)
    arg = raw_args(update)
    word = db.find_word(arg) if arg else None
    if word is None:
        await reply(update, "واژه پیدا نشد. مثال: <code>/setnext eigenvalue</code>")
        return
    db.set_plan(update.effective_chat.id, word.id, pick_direction(word, _rng), "daily")
    await reply(update, f"📌 کوییز بعدی درباره‌ی «{esc(word.term)}» خواهد بود.")


@admin_group_only
@registered_chat
async def cmd_postnow(update: Update, context) -> None:
    db, cfg = _db(context), _cfg(context)
    chat = db.get_chat(update.effective_chat.id)
    now = engine.now_local(cfg)
    if db.daily_poll_for_day(chat.chat_id, now.date().isoformat()):
        await reply(update, "کوییز امروز قبلاً ارسال شده است.")
        return
    try:
        sent = await engine.send_daily(context.application, chat, now)
    except TelegramError as e:
        await reply(update, f"ارسال نشد: {esc(e)}")
        return
    if sent is None:
        await reply(update, "هیچ واژه‌ای برای این تنظیمات پیدا نشد.")


@admin_group_only
@registered_chat
async def cmd_revealnow(update: Update, context) -> None:
    db, cfg = _db(context), _cfg(context)
    poll = db.daily_poll_for_day(update.effective_chat.id, engine.now_local(cfg).date().isoformat())
    if poll is None or poll.revealed:
        await reply(update, "کوییز بازِ امروزی وجود ندارد.")
        return
    await engine.reveal_poll(context.application, poll)


# ---------------------------------------------------------------------------
# admin: vocabulary editing
# ---------------------------------------------------------------------------
@admin_group_only
async def cmd_addword(update: Update, context) -> None:
    db = _db(context)
    parts = [p.strip() for p in raw_args(update).split("|")]
    parts += [""] * (7 - len(parts))
    term, fa, cat_s, lvl_s, def_en, def_fa, example = parts[:7]
    if not term or not fa or not cat_s:
        await reply(update, "قالب:\n<code>/addword term | فارسی | شاخه | سطح | تعریف انگلیسی | تعریف فارسی | مثال</code>\n"
                            "فقط سه بخش اول لازم است. شاخه‌ها: /categories — سطح‌ها: basic, intermediate, advanced")
        return
    cat = resolve_category(cat_s)
    lvl = resolve_level(lvl_s) if lvl_s else "intermediate"
    if cat is None or lvl is None:
        await reply(update, "شاخه یا سطح نامعتبر است. فهرست شاخه‌ها: /categories")
        return
    if len(def_en) > 150 or len(term) > 100 or len(fa) > 100:
        await reply(update, "تعریف انگلیسی حداکثر ۱۵۰ و اصطلاح/معادل حداکثر ۱۰۰ نویسه می‌تواند باشد.")
        return
    if db.find_word(term, enabled_only=False) or db.find_word(fa, enabled_only=False):
        await reply(update, "این اصطلاح (یا معادل فارسی‌اش) از قبل وجود دارد.")
        return
    db.add_custom_word(_build_custom_word(db, term, fa, cat, lvl, def_en, def_fa, example))
    await reply(update, f"✅ «{esc(term)}» اضافه شد ({esc(CATEGORIES[cat][0])} · {esc(LEVELS[lvl])}).")


@admin_group_only
async def cmd_delword(update: Update, context) -> None:
    db = _db(context)
    arg = raw_args(update)
    word = db.find_word(arg) if arg else None
    if word is None:
        await reply(update, "واژه پیدا نشد. مثال: <code>/delword eigenvalue</code>")
        return
    db.disable_word(word.id)
    await reply(update, f"🗑 «{esc(word.term)}» از فهرست کوییزها کنار گذاشته شد.")


# ---------------------------------------------------------------------------
# updates that are not commands
# ---------------------------------------------------------------------------
async def on_poll_answer(update: Update, context) -> None:
    pa = update.poll_answer
    user = getattr(pa, "user", None)
    if pa is None or user is None or user.is_bot or not pa.option_ids:
        return
    db = _db(context)
    poll = db.get_poll(pa.poll_id)
    if poll is None:
        return
    idx = pa.option_ids[0]
    db.upsert_user(user.id, _display_name(user), user.username)
    db.record_answer(poll.poll_id, user.id, poll.chat_id, idx, idx == poll.correct_idx)


async def on_my_chat_member(update: Update, context) -> None:
    ev = update.my_chat_member
    if ev is None or ev.chat.type not in GROUP_TYPES:
        return
    db = _db(context)
    status = ev.new_chat_member.status
    if status in ("member", "administrator"):
        if ev.old_chat_member.status in ("left", "kicked"):
            try:
                await context.bot.send_message(ev.chat.id, texts.WELCOME_GROUP)
            except TelegramError:
                pass
    elif status in ("left", "kicked"):
        if db.get_chat(ev.chat.id):
            db.update_chat(ev.chat.id, enabled=0)


async def on_error(update, context) -> None:
    log.error("Unhandled exception", exc_info=context.error)


COMMANDS_USER = [
    ("word", "کوییز تمرینی فوری"), ("review", "مرور غلط‌های من"), ("top", "جدول امتیاز"),
    ("mystats", "آمار من"), ("pronounce", "تلفظ یک اصطلاح"), ("suggest", "پیشنهاد اصطلاح جدید"),
    ("categories", "شاخه‌ها"), ("help", "راهنما"),
]
COMMANDS_ADMIN = COMMANDS_USER + [
    ("setup", "فعال‌سازی ربات در گروه"), ("settings", "تنظیمات"), ("settime", "ساعت کوییز روزانه"),
    ("pause", "توقف کوییز روزانه"), ("resume", "ادامه‌ی کوییز روزانه"), ("enable", "فعال کردن شاخه"),
    ("disable", "غیرفعال کردن شاخه"), ("level", "تعیین سطح‌ها"), ("preview", "پیش‌نمایش کوییز بعدی"),
    ("skip", "عوض کردن کلمه‌ی بعدی"), ("setnext", "تعیین کلمه‌ی بعدی"), ("postnow", "ارسال فوری کوییز امروز"),
    ("revealnow", "انتشار فوری پاسخ"), ("addword", "افزودن واژه"), ("delword", "حذف واژه"),
    ("suggestions", "پیشنهادهای در انتظار"), ("approve", "تأیید پیشنهاد"), ("reject", "رد پیشنهاد"),
]
