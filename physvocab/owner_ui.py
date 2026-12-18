"""Rich private-chat button UI for the bot owner (add-on module used by owner_panel).

Everything in this module runs strictly in private chat for owners in ``p.owners``.
Existing group commands, defaults, and core bot settings remain untouched.
"""
from __future__ import annotations

import logging
import random
from datetime import timedelta
from pathlib import Path

from telegram import InlineKeyboardButton as Btn
from telegram import InlineKeyboardMarkup as Markup
from telegram import KeyboardButton, ReplyKeyboardMarkup, Update
from telegram.error import BadRequest, TelegramError
from telegram.ext import ApplicationHandlerStop, CallbackQueryHandler, CommandHandler

from . import engine, jalali, quiz, texts
from .config import normalize_hhmm, parse_hhmm
from .quiz import build_quiz, ensure_plan, pick_direction
from .textutil import clip, esc, fa_num
from .words import CATEGORIES, LEVELS, Word

log = logging.getLogger(__name__)
_rng = random.Random()

MENU_PANEL = "🛠 پنل مدیریت"
MENU_GROUPS = "👥 مدیریت گروه‌ها"
MENU_OWNER = "👑 تنظیمات مدیر اصلی"
MENU_WORDS = "📚 واژه‌ها و تلفظ"
MENU_STATS = "📊 آمار کلی"
MENU_BROADCAST = "📣 پیام همگانی"

MAIN_REPLY_KB = ReplyKeyboardMarkup(
    [
        [KeyboardButton(MENU_PANEL), KeyboardButton(MENU_GROUPS)],
        [KeyboardButton(MENU_OWNER), KeyboardButton(MENU_WORDS)],
        [KeyboardButton(MENU_STATS), KeyboardButton(MENU_BROADCAST)],
    ],
    resize_keyboard=True,
    is_persistent=True,
)

PRESET_QUIZ_TIMES = ["18:00", "19:00", "20:00", "21:00", "22:00", "23:00"]
PRESET_REVEAL_CLOCKS = ["21:00", "22:00", "23:00", "23:30", "00:00"]
WORD_PAGE_SIZE = 8
SUG_PAGE_SIZE = 6


# ---------------------------------------------------------------------------
# persistence & state helpers
# ---------------------------------------------------------------------------
def load_extra_owners(p) -> set[int]:
    raw = p.get_setting("extra_owners", "")
    out: set[int] = set()
    for part in raw.split(","):
        s = part.strip()
        if s.lstrip("-").isdigit():
            out.add(int(s))
    return out


def save_extra_owners(p, ids: set[int]) -> None:
    clean = sorted(i for i in ids if i not in p.env_owners)
    p.set_setting("extra_owners", ",".join(str(i) for i in clean))
    p.owners = set(p.env_owners) | set(clean)
    ag = p.app.bot_data.get("admin_gate")
    if ag is not None:
        ag.owners = set(p.owners)


def _sync_admin_gate(p) -> None:
    ag = p.app.bot_data.get("admin_gate")
    if ag is None:
        return
    ag.owners = set(p.owners)
    ao_val = p.get_setting("admin_only_default", "")
    if ao_val in {"0", "1"} and not getattr(p, "_ag_synced", False):
        ag.default = ao_val == "1"
    p._ag_synced = True


def _admin_gate(p):
    _sync_admin_gate(p)
    return p.app.bot_data.get("admin_gate")


def sync_runtime_prefs(p) -> None:
    """Apply previously saved owner preferences (if any) without altering defaults."""
    p.env_owners = frozenset(p.cfg.owner_ids)
    p.owners = set(p.env_owners) | load_extra_owners(p)
    pin_val = p.get_setting("pin_quiz", "")
    if pin_val in {"0", "1"}:
        engine.PIN_QUIZ = pin_val == "1"
    _sync_admin_gate(p)


def _panel(context):
    return context.application.bot_data.get("owner_panel")


def _word_rowid(db, word_id: str) -> int | None:
    rows = db._q("SELECT rowid FROM words WHERE id=?", (word_id,))
    return int(rows[0]["rowid"]) if rows else None


def _word_by_rowid(db, rowid: int) -> Word | None:
    rows = db._q("SELECT id FROM words WHERE rowid=?", (rowid,))
    return db.get_word(rows[0]["id"]) if rows else None


def _store_cats(slugs: set[str]) -> str:
    if set(CATEGORIES) <= set(slugs):
        return ""
    return ";".join(s for s in CATEGORIES if s in slugs)


def _store_levels(slugs: set[str]) -> str:
    if set(LEVELS) <= set(slugs):
        return ""
    return ";".join(s for s in LEVELS if s in slugs)


async def _show(q, text: str, kb: Markup | None = None) -> None:
    try:
        await q.edit_message_text(text, parse_mode="HTML", reply_markup=kb, link_preview_options=engine.NO_PREVIEW)
    except BadRequest as e:
        if "not modified" not in str(e).lower():
            raise


def _cancel_btn(back_cb: str = "op:home") -> Markup:
    return Markup([[Btn("❌ لغو و بازگشت", callback_data=f"ou:can:{back_cb}")]])


# ---------------------------------------------------------------------------
# /start in PV for owner
# ---------------------------------------------------------------------------
async def cmd_start_owner(update: Update, context) -> None:
    p = _panel(context)
    user, chat, msg = update.effective_user, update.effective_chat, update.effective_message
    if p is None or user is None or chat is None or chat.type != "private" or user.id not in p.owners:
        return
    from . import owner_panel

    context.user_data.pop("op_await", None)
    context.user_data.pop("op_bc", None)
    context.user_data.pop("ou_await", None)
    await msg.reply_text(
        "👋 سلام مدیر اصلی!\n"
        "تمام تنظیمات گروه‌ها، واژه‌ها و مدیریت ربات از طریق دکمه‌های زیر و پنل شیشه‌ای در اختیار شماست (بدون نیاز به دستور در گروه):",
        reply_markup=MAIN_REPLY_KB,
    )
    await msg.reply_text(owner_panel.home_text(p), parse_mode="HTML", reply_markup=owner_panel.home_kb(p))
    raise ApplicationHandlerStop


# ---------------------------------------------------------------------------
# per-group settings UI
# ---------------------------------------------------------------------------
def _admin_only_state(p, chat_id: int) -> bool | None:
    ag = _admin_gate(p)
    return ag.admin_only(chat_id) if ag is not None else None


def group_settings_view(p, chat_id: int) -> tuple[str, Markup]:
    chat = p.db.get_chat(chat_id)
    if chat is None:
        return "این گروه هنوز /setup نشده است.", Markup([[Btn("⬅️ بازگشت", callback_data=f"op:gv:{chat_id}")]])
    n_words = len(quiz.eligible_words(p.db, chat))
    rev_min = engine.reveal_minutes(p.cfg, chat_id, chat.quiz_time)
    header = f"🏘 <b>{esc(p.title_of(chat_id))}</b>\n\n"
    body = texts.settings_text(chat, n_words, rev_min)
    ao = _admin_only_state(p, chat_id)
    ao_line = "\nحالت «فقط مدیران»: " + ("روشن 🔒" if ao else "خاموش 🔓") if ao is not None else ""
    topic_line = f"\nتاپیک هدف: <code>{chat.thread_id}</code>" if chat.thread_id else "\nتاپیک هدف: چت اصلی گروه"

    rows = [
        [Btn(f"⏰ ساعت کوییز ({fa_num(chat.quiz_time)})", callback_data=f"ou:gt:{chat_id}"),
         Btn("⏳ زمان انتشار پاسخ", callback_data=f"ou:gr:{chat_id}")],
        [Btn("🗂 شاخه‌های فعال", callback_data=f"ou:gc:{chat_id}"),
         Btn("🎓 سطح‌های فعال", callback_data=f"ou:glv:{chat_id}")],
    ]
    if ao is not None:
        rows.append([Btn("🔒 فقط مدیران: روشن" if ao else "🔓 فقط مدیران: خاموش", callback_data=f"ou:gao:{chat_id}")])
    if chat.thread_id is not None:
        rows.append([Btn("📍 ارسال در چت اصلی (حذف تاپیک)", callback_data=f"ou:gth:{chat_id}")])
    rows.append([Btn("⬅️ بازگشت به گروه", callback_data=f"op:gv:{chat_id}"), Btn("🏠 خانه", callback_data="op:home")])
    return header + body + ao_line + topic_line, Markup(rows)


def quiz_time_view(p, chat_id: int) -> tuple[str, Markup]:
    chat = p.db.get_chat(chat_id)
    cur = chat.quiz_time if chat else p.cfg.default_quiz_time
    text = (f"⏰ <b>تنظیم ساعت کوییز روزانه</b>\n\n"
            f"گروه: <b>{esc(p.title_of(chat_id))}</b>\n"
            f"ساعت فعلی: <b>{fa_num(cur)}</b> (به وقت تهران)\n\nیک ساعت آماده انتخاب کنید یا ساعت دلخواه بفرستید:")
    rows = []
    for i in range(0, len(PRESET_QUIZ_TIMES), 3):
        rows.append([
            Btn(("✅ " if t == cur else "") + fa_num(t), callback_data=f"ou:gts:{chat_id}:{t.replace(':', '')}")
            for t in PRESET_QUIZ_TIMES[i:i + 3]
        ])
    rows.append([Btn("✏️ وارد کردن ساعت دلخواه", callback_data=f"op:tm:{chat_id}")])
    rows.append([Btn("⬅️ تنظیمات گروه", callback_data=f"ou:gs:{chat_id}")])
    return text, Markup(rows)


def reveal_time_view(p, chat_id: int) -> tuple[str, Markup]:
    chat = p.db.get_chat(chat_id)
    if chat is None:
        return "گروه پیدا نشد.", Markup([[Btn("🏠 خانه", callback_data="op:home")]])
    rt = p.app.bot_data.get("reveal_time")
    rev_min = engine.reveal_minutes(p.cfg, chat_id, chat.quiz_time)
    cur_clock = rt.get(chat_id) if rt else None
    mode = f"ساعت ثابت {fa_num(cur_clock)}" if cur_clock else f"پیش‌فرض ({fa_num(p.cfg.reveal_after_min)} دقیقه بعد)"
    text = (f"⏳ <b>تنظیم زمان انتشار پاسخ</b>\n\n"
            f"گروه: <b>{esc(p.title_of(chat_id))}</b>\n"
            f"حالت فعلی: <b>{mode}</b>\n"
            f"{texts.reveal_line(chat.quiz_time, rev_min)}")
    if rt is None:
        return text + "\n\n⚠️ افزونه‌ی زمان پاسخ فعال نیست.", Markup([[Btn("⬅️ تنظیمات گروه", callback_data=f"ou:gs:{chat_id}")]])
    rows = [
        [Btn("۱ ساعت بعد", callback_data=f"ou:grd:{chat_id}:60"),
         Btn("۲ ساعت بعد", callback_data=f"ou:grd:{chat_id}:120"),
         Btn("۳ ساعت بعد", callback_data=f"ou:grd:{chat_id}:180")],
        [Btn(("✅ " if cur_clock == t else "") + fa_num(t), callback_data=f"ou:grc:{chat_id}:{t.replace(':', '')}")
         for t in PRESET_REVEAL_CLOCKS[:3]],
        [Btn(("✅ " if cur_clock == t else "") + fa_num(t), callback_data=f"ou:grc:{chat_id}:{t.replace(':', '')}")
         for t in PRESET_REVEAL_CLOCKS[3:]],
        [Btn("✏️ ساعت دلخواه", callback_data=f"ou:grm:{chat_id}"),
         Btn("↩️ پیش‌فرض ربات", callback_data=f"ou:gr0:{chat_id}")],
        [Btn("⬅️ تنظیمات گروه", callback_data=f"ou:gs:{chat_id}")],
    ]
    return text, Markup(rows)


def categories_view(p, chat_id: int) -> tuple[str, Markup]:
    chat = p.db.get_chat(chat_id)
    if chat is None:
        return "گروه پیدا نشد.", Markup([[Btn("🏠 خانه", callback_data="op:home")]])
    active = chat.category_set or set(CATEGORIES)
    n_words = len(quiz.eligible_words(p.db, chat))
    text = (f"🗂 <b>شاخه‌های فعال گروه</b>\n\n"
            f"گروه: <b>{esc(p.title_of(chat_id))}</b>\n"
            f"تعداد شاخه‌های فعال: {fa_num(len(active))} از {fa_num(len(CATEGORIES))} · واژه‌های واجد شرایط: {fa_num(n_words)}\n\n"
            "برای روشن یا خاموش کردن هر شاخه رویش بزنید:")
    slugs = list(CATEGORIES.keys())
    rows = []
    for i in range(0, len(slugs), 2):
        row = []
        for s in slugs[i:i + 2]:
            fa, _en, emoji = CATEGORIES[s]
            mark = "✅" if s in active else "⏸"
            row.append(Btn(f"{mark} {emoji} {fa}", callback_data=f"ou:gct:{chat_id}:{s}"))
        rows.append(row)
    rows.append([Btn("✅ فعال کردن همه شاخه‌ها", callback_data=f"ou:gca:{chat_id}")])
    rows.append([Btn("⬅️ تنظیمات گروه", callback_data=f"ou:gs:{chat_id}")])
    return text, Markup(rows)


def levels_view(p, chat_id: int) -> tuple[str, Markup]:
    chat = p.db.get_chat(chat_id)
    if chat is None:
        return "گروه پیدا نشد.", Markup([[Btn("🏠 خانه", callback_data="op:home")]])
    active = chat.level_set or set(LEVELS)
    n_words = len(quiz.eligible_words(p.db, chat))
    text = (f"🎓 <b>سطح‌های فعال گروه</b>\n\n"
            f"گروه: <b>{esc(p.title_of(chat_id))}</b>\n"
            f"واژه‌های واجد شرایط: {fa_num(n_words)}\n\n"
            "برای تغییر هر سطح رویش بزنید:")
    rows = [[Btn(("✅ " if slug in active else "⏸ ") + label, callback_data=f"ou:glt:{chat_id}:{slug}")]
            for slug, label in LEVELS.items()]
    rows.append([Btn("✅ همه سطح‌ها", callback_data=f"ou:gla:{chat_id}")])
    rows.append([Btn("⬅️ تنظیمات گروه", callback_data=f"ou:gs:{chat_id}")])
    return text, Markup(rows)


# ---------------------------------------------------------------------------
# per-group quiz control (preview, skip, setnext, postnow, revealnow)
# ---------------------------------------------------------------------------
def _weekly_range_for(db, chat_id: int, today):
    wstart = jalali.week_start(today)
    if db.polls_between(chat_id, wstart.isoformat(), today.isoformat()):
        return wstart, today
    prev_start = wstart - timedelta(days=7)
    prev_end = wstart - timedelta(days=1)
    if db.polls_between(chat_id, prev_start.isoformat(), prev_end.isoformat()):
        return prev_start, prev_end
    return wstart, today


async def _send_weekly_for_chat(app, p, chat, today) -> str:
    start, end = _weekly_range_for(p.db, chat.chat_id, today)
    if not p.db.polls_between(chat.chat_id, start.isoformat(), end.isoformat()):
        return "empty"
    if p.db.has_unrevealed(chat.chat_id, start.isoformat()):
        return "unrevealed"
    key = start.isoformat()
    if not p.db.claim_event(chat.chat_id, "weekly", key):
        return "already"
    try:
        ok = await engine.send_weekly(app, chat, start, end)
    except Exception:
        p.db.release_event(chat.chat_id, "weekly", key)
        raise
    return "sent" if ok else "empty"


def group_quiz_view(p, chat_id: int, note: str = "") -> tuple[str, Markup]:
    chat = p.db.get_chat(chat_id)
    if chat is None:
        return "گروه پیدا نشد.", Markup([[Btn("🏠 خانه", callback_data="op:home")]])
    now = engine.now_local(p.cfg)
    today_poll = p.db.daily_poll_for_day(chat_id, now.date().isoformat())
    plan = ensure_plan(p.db, chat, now.date(), _rng)
    next_word = p.db.get_word(plan.word_id) if plan else None

    lines = [f"🧠 <b>کنترل کوییز و کلمه بعدی</b>", f"گروه: <b>{esc(p.title_of(chat_id))}</b>", ""]
    if today_poll is None:
        lines.append("📅 کوییز امروز: هنوز ارسال نشده")
    elif today_poll.revealed:
        lines.append("📅 کوییز امروز: ارسال شده و پاسخش منتشر شده ✅")
    else:
        lines.append("📅 کوییز امروز: در حال برگزاری (منتظر انتشار پاسخ ⏳)")

    if next_word is not None and plan is not None:
        kind_lbl = "مرور فاصله‌ای" if plan.kind == "review" else "روزانه"
        lines.append(f"📌 کلمه‌ی بعدی ({kind_lbl}): <b>{esc(next_word.term)}</b> — {esc(next_word.fa)}")
    else:
        lines.append("📌 کلمه‌ی بعدی: واژه‌ای یافت نشد")
    if note:
        lines += ["", f"ℹ️ {esc(note)}"]

    rows = [
        [Btn("👀 پیش‌نمایش در پیوی من", callback_data=f"ou:qpv:{chat_id}"),
         Btn("🔄 عوض کردن کلمه (Skip)", callback_data=f"ou:qsk:{chat_id}")],
        [Btn("📌 انتخاب دستی کلمه بعدی", callback_data=f"ou:qsn:{chat_id}")],
        [Btn("📤 ارسال فوری کوییز امروز", callback_data=f"ou:qpn:{chat_id}"),
         Btn("🔔 انتشار فوری پاسخ", callback_data=f"ou:qrv:{chat_id}")],
        [Btn("📅 ارسال مرور هفتگی", callback_data=f"ou:qwk:{chat_id}")],
        [Btn("⬅️ بازگشت به گروه", callback_data=f"op:gv:{chat_id}"), Btn("🏠 خانه", callback_data="op:home")],
    ]
    return "\n".join(lines), Markup(rows)


# ---------------------------------------------------------------------------
# per-group suggestions UI
# ---------------------------------------------------------------------------
def suggestions_list_view(p, chat_id: int, page: int = 0) -> tuple[str, Markup]:
    rows = p.db.pending_suggestions(chat_id)
    pages = max(1, (len(rows) + SUG_PAGE_SIZE - 1) // SUG_PAGE_SIZE)
    page = min(max(page, 0), pages - 1)
    chunk = rows[page * SUG_PAGE_SIZE:(page + 1) * SUG_PAGE_SIZE]
    lines = [f"📥 <b>پیشنهادهای در انتظار — {esc(p.title_of(chat_id))}</b>",
             f"تعداد: {fa_num(len(rows))} (صفحه {fa_num(page + 1)} از {fa_num(pages)})", ""]
    kb = []
    if not rows:
        lines.append("پیشنهاد بررسی‌نشده‌ای وجود ندارد.")
    for r in chunk:
        cat = CATEGORIES[r["category"]][0] if r["category"] in CATEGORIES else "بدون شاخه"
        kb.append([Btn(f"#{fa_num(r['id'])} {clip(r['term'], 18)} = {clip(r['fa'], 16)} ({cat})",
                       callback_data=f"ou:sgv:{chat_id}:{r['id']}")])
    nav = []
    if page > 0:
        nav.append(Btn("‹ قبلی", callback_data=f"ou:sg:{chat_id}:{page - 1}"))
    if page < pages - 1:
        nav.append(Btn("بعدی ›", callback_data=f"ou:sg:{chat_id}:{page + 1}"))
    if nav:
        kb.append(nav)
    kb.append([Btn("⬅️ بازگشت به گروه", callback_data=f"op:gv:{chat_id}"), Btn("🏠 خانه", callback_data="op:home")])
    return "\n".join(lines), Markup(kb)


def suggestion_detail_view(p, chat_id: int, sid: int) -> tuple[str, Markup]:
    r = p.db.get_suggestion(chat_id, sid)
    if r is None or r["status"] != "pending":
        return "این پیشنهاد دیگر در انتظار بررسی نیست.", Markup([[Btn("⬅️ فهرست پیشنهادها", callback_data=f"ou:sg:{chat_id}:0")]])
    cat = CATEGORIES[r["category"]][0] if r["category"] in CATEGORIES else "تعیین نشده"
    text = (f"📥 <b>پیشنهاد #{fa_num(sid)}</b>\n\n"
            f"اصطلاح: <b>{esc(r['term'])}</b>\n"
            f"معادل فارسی: <b>{esc(r['fa'])}</b>\n"
            f"شاخه: {esc(cat)}\n"
            f"تعریف: {esc(r['def_en'] or '—')}\n"
            f"ارسال‌کننده: {fa_num(r['user_id'])}")
    rows = []
    if r["category"] in CATEGORIES:
        rows.append([Btn("✅ تأیید و افزودن", callback_data=f"ou:sga:{chat_id}:{sid}:{r['category']}"),
                     Btn("🗂 تأیید با شاخه دیگر", callback_data=f"ou:sgc:{chat_id}:{sid}")])
    else:
        rows.append([Btn("✅ تأیید (انتخاب شاخه)", callback_data=f"ou:sgc:{chat_id}:{sid}")])
    rows.append([Btn("❌ رد پیشنهاد", callback_data=f"ou:sgr:{chat_id}:{sid}")])
    rows.append([Btn("⬅️ فهرست پیشنهادها", callback_data=f"ou:sg:{chat_id}:0")])
    return text, Markup(rows)


def suggestion_cat_picker(chat_id: int, sid: int) -> tuple[str, Markup]:
    slugs = list(CATEGORIES.keys())
    rows = []
    for i in range(0, len(slugs), 2):
        rows.append([Btn(f"{CATEGORIES[s][2]} {CATEGORIES[s][0]}", callback_data=f"ou:sga:{chat_id}:{sid}:{s}")
                     for s in slugs[i:i + 2]])
    rows.append([Btn("⬅️ بازگشت", callback_data=f"ou:sgv:{chat_id}:{sid}")])
    return "🗂 شاخه‌ی این اصطلاح را برای تأیید انتخاب کنید:", Markup(rows)


# ---------------------------------------------------------------------------
# global vocabulary & pronunciation UI
# ---------------------------------------------------------------------------
def words_home_view(p) -> tuple[str, Markup]:
    all_w = p.db.all_words(enabled_only=False)
    active = sum(1 for w in all_w if w.enabled)
    custom = sum(1 for w in all_w if w.source == "custom" and w.enabled)
    disabled = sum(1 for w in all_w if not w.enabled)
    text = ("📚 <b>مدیریت واژه‌ها و تلفظ فارسی</b>\n\n"
            f"✅ واژه‌های فعال: {fa_num(active)}\n"
            f"🧩 واژه‌های اضافه‌شده (سفارشی): {fa_num(custom)}\n"
            f"🗑 واژه‌های غیرفعال: {fa_num(disabled)}\n\n"
            "از اینجا می‌توانید بدون نیاز به پیام در گروه، واژه اضافه کنید، جستجو کنید، غیرفعال/بازیابی کنید یا تلفظ فارسی بزنید:")
    kb = Markup([
        [Btn("🔍 جستجو / ویرایش واژه", callback_data="ou:ws"), Btn("➕ افزودن واژه جدید", callback_data="ou:wa")],
        [Btn(f"🧩 واژه‌های سفارشی ({fa_num(custom)})", callback_data="ou:wl:custom:0"),
         Btn(f"🗑 غیرفعال‌ها ({fa_num(disabled)})", callback_data="ou:wl:disabled:0")],
        [Btn("🏠 خانه", callback_data="op:home")],
    ])
    return text, kb


def words_list_view(p, kind: str, page: int = 0) -> tuple[str, Markup]:
    all_w = p.db.all_words(enabled_only=False)
    if kind == "custom":
        items = [w for w in all_w if w.source == "custom" and w.enabled]
        title = "🧩 واژه‌های سفارشی"
    else:
        items = [w for w in all_w if not w.enabled]
        title = "🗑 واژه‌های غیرفعال"
    pages = max(1, (len(items) + WORD_PAGE_SIZE - 1) // WORD_PAGE_SIZE)
    page = min(max(page, 0), pages - 1)
    chunk = items[page * WORD_PAGE_SIZE:(page + 1) * WORD_PAGE_SIZE]
    kb = []
    for w in chunk:
        rid = _word_rowid(p.db, w.id)
        if rid is not None:
            kb.append([Btn(f"{clip(w.term, 20)} — {clip(w.fa, 18)}", callback_data=f"ou:wv:{rid}")])
    nav = []
    if page > 0:
        nav.append(Btn("‹ قبلی", callback_data=f"ou:wl:{kind}:{page - 1}"))
    if page < pages - 1:
        nav.append(Btn("بعدی ›", callback_data=f"ou:wl:{kind}:{page + 1}"))
    if nav:
        kb.append(nav)
    kb.append([Btn("⬅️ واژه‌ها", callback_data="ou:wm"), Btn("🏠 خانه", callback_data="op:home")])
    text = f"<b>{title}</b> — {fa_num(len(items))} مورد (صفحه {fa_num(page + 1)} از {fa_num(pages)})"
    if not items:
        text += "\n\nموردی وجود ندارد."
    return text, Markup(kb)


def word_card_view(p, rowid: int, note: str = "") -> tuple[str, Markup]:
    w = _word_by_rowid(p.db, rowid)
    if w is None:
        return "واژه پیدا نشد.", Markup([[Btn("⬅️ واژه‌ها", callback_data="ou:wm")]])
    cat_fa = CATEGORIES.get(w.category, (w.category, "", "🔹"))[0]
    lvl_fa = LEVELS.get(w.level, w.level)
    pron = p.pron_for(w) or "ثبت نشده"
    lines = [
        f"📖 <b>{esc(w.term)}</b>",
        f"معادل فارسی: <b>{esc(w.fa_display)}</b>",
        f"🗣 تلفظ فارسی: {esc(pron)}",
        f"🗂 شاخه: {esc(cat_fa)} · 🎓 سطح: {esc(lvl_fa)}",
        f"وضعیت: {'فعال ✅' if w.enabled else 'غیرفعال 🗑'} · منبع: {'سفارشی' if w.source == 'custom' else 'پایه'}",
    ]
    if w.def_en:
        lines.append(f"🇬🇧 {esc(w.def_en)}")
    if w.def_fa:
        lines.append(f"🇮🇷 {esc(w.def_fa)}")
    if w.example:
        lines.append(f"✏️ <i>{esc(w.example)}</i>")
    if note:
        lines += ["", f"ℹ️ {esc(note)}"]
    kb = Markup([
        [Btn("🗣 ویرایش تلفظ فارسی", callback_data=f"ou:wpr:{rowid}"),
         Btn("🗑 غیرفعال کردن" if w.enabled else "♻️ فعال‌سازی مجدد", callback_data=f"ou:wtg:{rowid}")],
        [Btn("📌 تنظیم برای کوییز بعدی یک گروه", callback_data=f"ou:wnx:{rowid}")],
        [Btn("⬅️ واژه‌ها", callback_data="ou:wm"), Btn("🏠 خانه", callback_data="op:home")],
    ])
    return "\n".join(lines), kb


def word_group_picker(p, rowid: int) -> tuple[str, Markup]:
    w = _word_by_rowid(p.db, rowid)
    if w is None:
        return "واژه پیدا نشد.", Markup([[Btn("🏠 خانه", callback_data="op:home")]])
    chats = [c for c in p.raw_list_chats(False) if p.is_approved(c.chat_id)]
    if not chats:
        return "گروه تأییدشده و فعالی وجود ندارد.", Markup([[Btn("⬅️ بازگشت", callback_data=f"ou:wv:{rowid}")]])
    rows = [[Btn(clip(p.title_of(c.chat_id), 28), callback_data=f"ou:wnxs:{rowid}:{c.chat_id}")] for c in chats[:12]]
    rows.append([Btn("⬅️ بازگشت", callback_data=f"ou:wv:{rowid}")])
    return f"📌 کدام گروه واژه‌ی <b>{esc(w.term)}</b> را به عنوان کوییز بعدی دریافت کند؟", Markup(rows)


def _search_words(db, query: str, limit: int = 8, enabled_only: bool = False) -> list[Word]:
    exact = db.find_word(query, enabled_only=enabled_only)
    if exact:
        return [exact]
    q = query.strip().lower()
    out = []
    for w in db.all_words(enabled_only=enabled_only):
        if q in w.term.lower() or q in w.fa.lower() or q in w.fa_alt.lower():
            out.append(w)
            if len(out) >= limit:
                break
    return out


# ---------------------------------------------------------------------------
# 👑 master owner settings section
# ---------------------------------------------------------------------------
def owner_master_view(p, user_id: int, note: str = "") -> tuple[str, Markup]:
    ag = _admin_gate(p)
    ao_def = ag.default if ag is not None else None
    approved_chats = [c for c in p.raw_list_chats(False) if p.is_approved(c.chat_id)]
    active_chats = [c for c in approved_chats if c.enabled]
    role = "مالک اصلی (.env) 👑" if user_id in p.env_owners else "همیار-مالک (افزوده‌شده در پنل) 🛡"

    lines = [
        "👑 <b>پنل تنظیمات مدیر اصلی ربات</b>",
        "",
        f"👤 شما: <code>{user_id}</code> ({role})",
        f"👥 کل مدیران اصلی: {fa_num(len(p.owners))} نفر ({fa_num(len(p.env_owners))} از تنظیمات پایه)",
        f"🏘 گروه‌های تأییدشده: {fa_num(len(approved_chats))} ({fa_num(len(active_chats))} فعال)",
        f"🕒 تایم‌زون: <code>{esc(str(p.cfg.tz))}</code> · ساعت پایه: {fa_num(p.cfg.default_quiz_time)} · پاسخ: {fa_num(p.cfg.reveal_after_min)} دقیقه",
        f"🔒 تأیید گروه جدید: {'روشن ✅' if p.require_approval else 'خاموش 🔓'}",
        f"📌 پین خودکار کوییز: {'روشن ✅' if engine.PIN_QUIZ else 'خاموش ⏸'}",
    ]
    if ao_def is not None:
        lines.append(f"🔐 پیش‌فرض «فقط مدیران»: {'روشن ✅' if ao_def else 'خاموش 🔓'}")
    if note:
        lines += ["", f"ℹ️ {esc(note)}"]

    rows = [
        [Btn("🔒 تأیید گروه: " + ("روشن" if p.require_approval else "خاموش"), callback_data="ou:oma"),
         Btn("📌 پین کوییز: " + ("روشن" if engine.PIN_QUIZ else "خاموش"), callback_data="ou:omp")],
    ]
    if ao_def is not None:
        rows.append([Btn("🔐 پیش‌فرض فقط‌مدیران: " + ("روشن" if ao_def else "خاموش"), callback_data="ou:omg")])
    rows += [
        [Btn("👥 مدیریت همیار-مالکان", callback_data="ou:omo"),
         Btn("⚡ عملیات همگانی گروه‌ها", callback_data="ou:omb")],
        [Btn("💾 دریافت بکاپ دیتابیس", callback_data="ou:omdb"),
         Btn("🆔 اطلاعات دسترسی من", callback_data="ou:omid")],
        [Btn("🏠 خانه", callback_data="op:home")],
    ]
    return "\n".join(lines), Markup(rows)


def co_owners_view(p, note: str = "") -> tuple[str, Markup]:
    extra = sorted(load_extra_owners(p))
    lines = ["👥 <b>مدیریت مدیران اصلی (مالکان ربات)</b>", ""]
    for oid in sorted(p.env_owners):
        lines.append(f"👑 <code>{oid}</code> — مالک پایه (.env، غیرقابل‌حذف)")
    for oid in extra:
        lines.append(f"🛡 <code>{oid}</code> — همیار-مالک (اضافه‌شده از پنل)")
    if not extra:
        lines += ["", "هنوز همیار-مالکی از داخل پنل اضافه نشده است."]
    if note:
        lines += ["", f"ℹ️ {esc(note)}"]
    rows = [[Btn("➕ افزودن مدیر اصلی جدید", callback_data="ou:omoa")]]
    for oid in extra:
        rows.append([Btn(f"🗑 حذف {oid}", callback_data=f"ou:omod:{oid}")])
    rows.append([Btn("⬅️ تنظیمات مدیر اصلی", callback_data="ou:om"), Btn("🏠 خانه", callback_data="op:home")])
    return "\n".join(lines), Markup(rows)


def bulk_ops_view(p, note: str = "") -> tuple[str, Markup]:
    text = ("⚡ <b>عملیات همگانی روی گروه‌های تأییدشده</b>\n\n"
            "از اینجا می‌توانید روی تمام گروه‌های تأییدشده یکجا اقدام کنید:")
    if note:
        text += f"\n\nℹ️ {esc(note)}"
    kb = Markup([
        [Btn("📤 ارسال کوییز امروز به گروه‌های منتظر", callback_data="ou:ombp")],
        [Btn("🔔 انتشار پاسخ تمام کوییزهای باز", callback_data="ou:ombr")],
        [Btn("📅 ارسال مرور هفتگی به همه گروه‌ها", callback_data="ou:ombw")],
        [Btn("⏸ توقف موقت همه گروه‌ها", callback_data="ou:ombpa"),
         Btn("▶️ فعال‌سازی همه گروه‌ها", callback_data="ou:ombra")],
        [Btn("⬅️ تنظیمات مدیر اصلی", callback_data="ou:om"), Btn("🏠 خانه", callback_data="op:home")],
    ])
    return text, kb


# ---------------------------------------------------------------------------
# text / menu / wizard input in PV
# ---------------------------------------------------------------------------
async def handle_pv_text(p, update: Update, context) -> bool:
    """Handle persistent ReplyKeyboard buttons and ou_await wizard steps in owner PV."""
    from . import owner_panel

    msg = update.effective_message
    text = (msg.text or "").strip() if msg else ""
    user = update.effective_user

    # 1) Persistent bottom ReplyKeyboard buttons always work and reset pending prompts
    if text in {MENU_PANEL, MENU_GROUPS, MENU_OWNER, MENU_WORDS, MENU_STATS, MENU_BROADCAST}:
        context.user_data.pop("op_await", None)
        context.user_data.pop("op_bc", None)
        context.user_data.pop("ou_await", None)
        if text == MENU_PANEL:
            await msg.reply_text(owner_panel.home_text(p), parse_mode="HTML", reply_markup=owner_panel.home_kb(p))
        elif text == MENU_GROUPS:
            t, kb = owner_panel.list_view(p, "all", 0)
            await msg.reply_text(t, parse_mode="HTML", reply_markup=kb)
        elif text == MENU_OWNER:
            t, kb = owner_master_view(p, user.id)
            await msg.reply_text(t, parse_mode="HTML", reply_markup=kb)
        elif text == MENU_WORDS:
            t, kb = words_home_view(p)
            await msg.reply_text(t, parse_mode="HTML", reply_markup=kb)
        elif text == MENU_STATS:
            await msg.reply_text(owner_panel.stats_text(p), parse_mode="HTML",
                                 reply_markup=Markup([[Btn("🏠 خانه", callback_data="op:home")]]))
        elif text == MENU_BROADCAST:
            context.user_data["op_await"] = {"kind": "bc"}
            await msg.reply_text("📣 متن پیام همگانی (برای همه‌ی گروه‌های تأییدشده) را بفرستید:",
                                 reply_markup=_cancel_btn("op:home"))
        return True

    state = context.user_data.get("ou_await")
    if not state:
        return False

    kind = state["kind"]
    if kind == "reveal_time":
        cid = state["chat_id"]
        rt = p.app.bot_data.get("reveal_time")
        chat = p.db.get_chat(cid)
        try:
            clock = normalize_hhmm(text)
        except ValueError:
            await msg.reply_text("ساعت نامعتبر است. مثال: 23:00", reply_markup=_cancel_btn(f"ou:gr:{cid}"))
            return True
        if chat and parse_hhmm(clock) == parse_hhmm(chat.quiz_time):
            await msg.reply_text("ساعت انتشار پاسخ باید با ساعت کوییز فرق داشته باشد.",
                                 reply_markup=_cancel_btn(f"ou:gr:{cid}"))
            return True
        if rt:
            rt.set(cid, clock)
        context.user_data.pop("ou_await", None)
        t, kb = reveal_time_view(p, cid)
        await msg.reply_text(f"✅ ساعت انتشار پاسخ روی {fa_num(clock)} تنظیم شد.\n\n" + t, parse_mode="HTML", reply_markup=kb)
        return True

    if kind == "setnext":
        cid = state["chat_id"]
        matches = _search_words(p.db, text, limit=8, enabled_only=True)
        if not matches:
            await msg.reply_text("واژه‌ای با این عبارت پیدا نشد. دوباره امتحان کنید:",
                                 reply_markup=_cancel_btn(f"ou:gq:{cid}"))
            return True
        if len(matches) == 1:
            w = matches[0]
            p.db.set_plan(cid, w.id, pick_direction(w, _rng), "daily")
            context.user_data.pop("ou_await", None)
            t, kb = group_quiz_view(p, cid, f"کلمه‌ی بعدی روی «{w.term}» تنظیم شد.")
            await msg.reply_text(t, parse_mode="HTML", reply_markup=kb)
            return True
        rows = []
        for w in matches:
            rid = _word_rowid(p.db, w.id)
            if rid is not None:
                rows.append([Btn(f"{w.term} — {clip(w.fa, 20)}", callback_data=f"ou:qsns:{cid}:{rid}")])
        rows.append([Btn("❌ لغو", callback_data=f"ou:can:ou:gq:{cid}")])
        await msg.reply_text("چند واژه پیدا شد؛ یکی را انتخاب کنید:", reply_markup=Markup(rows))
        return True

    if kind == "word_search":
        matches = _search_words(p.db, text, limit=10)
        if not matches:
            await msg.reply_text("واژه‌ای پیدا نشد. عبارت دیگری بنویسید:", reply_markup=_cancel_btn("ou:wm"))
            return True
        context.user_data.pop("ou_await", None)
        if len(matches) == 1:
            rid = _word_rowid(p.db, matches[0].id)
            t, kb = word_card_view(p, rid)
            await msg.reply_text(t, parse_mode="HTML", reply_markup=kb)
            return True
        rows = []
        for w in matches:
            rid = _word_rowid(p.db, w.id)
            if rid is not None:
                rows.append([Btn(f"{w.term} — {clip(w.fa, 20)}", callback_data=f"ou:wv:{rid}")])
        rows.append([Btn("⬅️ واژه‌ها", callback_data="ou:wm")])
        await msg.reply_text("نتایج جستجو:", reply_markup=Markup(rows))
        return True

    if kind == "word_pron":
        rid = state["rowid"]
        w = _word_by_rowid(p.db, rid)
        if w is None:
            context.user_data.pop("ou_await", None)
            await msg.reply_text("واژه پیدا نشد.")
            return True
        p.set_pron(w.term, text)
        context.user_data.pop("ou_await", None)
        t, kb = word_card_view(p, rid, f"تلفظ فارسی ذخیره شد: {text}")
        await msg.reply_text(t, parse_mode="HTML", reply_markup=kb)
        return True

    if kind == "addword_term":
        if "|" in text:
            return await _quick_addword(p, msg, context, text)
        if len(text) > 100 or not text:
            await msg.reply_text("اصطلاح انگلیسی باید بین ۱ تا ۱۰۰ نویسه باشد:", reply_markup=_cancel_btn("ou:wm"))
            return True
        if p.db.find_word(text, enabled_only=False):
            await msg.reply_text("این اصطلاح از قبل وجود دارد. اصطلاح دیگری بفرستید:", reply_markup=_cancel_btn("ou:wm"))
            return True
        context.user_data["ou_await"] = {"kind": "addword_fa", "term": text}
        await msg.reply_text(f"اصطلاح: <b>{esc(text)}</b>\n\nحالا <b>معادل فارسی</b> آن را بفرستید:",
                             parse_mode="HTML", reply_markup=_cancel_btn("ou:wm"))
        return True

    if kind == "addword_fa":
        if len(text) > 100 or not text:
            await msg.reply_text("معادل فارسی باید بین ۱ تا ۱۰۰ نویسه باشد:", reply_markup=_cancel_btn("ou:wm"))
            return True
        if p.db.find_word(text, enabled_only=False):
            await msg.reply_text("این معادل فارسی از قبل وجود دارد. معادل دیگری بفرستید:", reply_markup=_cancel_btn("ou:wm"))
            return True
        state["fa"] = text
        state["kind"] = "addword_cat_wait"
        slugs = list(CATEGORIES.keys())
        rows = [[Btn(f"{CATEGORIES[s][2]} {CATEGORIES[s][0]}", callback_data=f"ou:wac:{s}") for s in slugs[i:i + 2]]
                for i in range(0, len(slugs), 2)]
        rows.append([Btn("❌ لغو", callback_data="ou:can:ou:wm")])
        await msg.reply_text("🗂 <b>شاخه</b> را انتخاب کنید:", parse_mode="HTML", reply_markup=Markup(rows))
        return True

    if kind == "addword_extra":
        parts = [x.strip() for x in text.split("|")]
        parts += [""] * (3 - len(parts))
        def_en, def_fa, example = parts[:3]
        if len(def_en) > 150:
            await msg.reply_text("تعریف انگلیسی حداکثر ۱۵۰ نویسه می‌تواند باشد. دوباره بفرستید:",
                                 reply_markup=_cancel_btn("ou:wm"))
            return True
        return await _save_wizard_word(p, msg, context, state, def_en, def_fa, example)

    if kind == "add_owner":
        target_id = _extract_user_id(msg, text)
        if target_id is None:
            await msg.reply_text(
                "نتوانستم آیدی عددی کاربر را بخوانم.\n"
                "لطفاً آیدی عددی تلگرام او را بفرستید (مثلاً <code>123456789</code>) یا یک پیام از او فوروارد کنید.",
                parse_mode="HTML", reply_markup=_cancel_btn("ou:omo"))
            return True
        extra = load_extra_owners(p)
        extra.add(target_id)
        save_extra_owners(p, extra)
        context.user_data.pop("ou_await", None)
        t, kb = co_owners_view(p, f"کاربر {target_id} به مدیران اصلی اضافه شد ✅")
        await msg.reply_text(t, parse_mode="HTML", reply_markup=kb)
        return True

    return False


def _extract_user_id(msg, text: str) -> int | None:
    if text.lstrip("-").isdigit():
        return int(text)
    origin = getattr(msg, "forward_origin", None)
    sender = getattr(origin, "sender_user", None) if origin else None
    if sender is not None:
        return int(sender.id)
    ff = getattr(msg, "forward_from", None)
    if ff is not None:
        return int(ff.id)
    return None


async def _quick_addword(p, msg, context, text: str) -> bool:
    from .words import resolve_category, resolve_level

    parts = [x.strip() for x in text.split("|")]
    parts += [""] * (7 - len(parts))
    term, fa, cat_s, lvl_s, def_en, def_fa, example = parts[:7]
    cat = resolve_category(cat_s)
    lvl = resolve_level(lvl_s) if lvl_s else "intermediate"
    if not term or not fa or cat is None or lvl is None:
        await msg.reply_text("قالب نامعتبر. اصطلاح، فارسی و شاخه معتبر لازم است.", reply_markup=_cancel_btn("ou:wm"))
        return True
    if len(def_en) > 150 or len(term) > 100 or len(fa) > 100:
        await msg.reply_text("طول اصطلاح/معادل حداکثر ۱۰۰ و تعریف انگلیسی حداکثر ۱۵۰ نویسه است.",
                             reply_markup=_cancel_btn("ou:wm"))
        return True
    if p.db.find_word(term, enabled_only=False) or p.db.find_word(fa, enabled_only=False):
        await msg.reply_text("این اصطلاح یا معادل فارسی از قبل وجود دارد.", reply_markup=_cancel_btn("ou:wm"))
        return True
    state = {"term": term, "fa": fa, "cat": cat, "lvl": lvl}
    return await _save_wizard_word(p, msg, context, state, def_en, def_fa, example)


async def _save_wizard_word(p, target_msg, context, state: dict, def_en: str, def_fa: str, example: str) -> bool:
    wid = p.db.new_custom_id(state["term"])
    w = Word(
        id=wid, term=state["term"], fa=state["fa"], fa_alt="",
        category=state["cat"], level=state["lvl"],
        def_en=def_en, def_fa=def_fa, example=example, source="custom",
    )
    p.db.add_custom_word(w)
    context.user_data.pop("ou_await", None)
    rid = _word_rowid(p.db, wid)
    if rid is not None:
        t, kb = word_card_view(p, rid, "واژه جدید با موفقیت اضافه شد ✅")
    else:
        t, kb = words_home_view(p)
    await target_msg.reply_text(t, parse_mode="HTML", reply_markup=kb)
    return True


# ---------------------------------------------------------------------------
# callback handler (^ou:)
# ---------------------------------------------------------------------------
async def _dispatch_callback(update: Update, context, p, q, raw_data: str, answered: bool = False) -> None:
    from . import owner_panel

    async def ack(msg: str = "", show_alert: bool = False) -> None:
        nonlocal answered
        if not answered:
            answered = True
            await q.answer(msg, show_alert=show_alert)

    parts = raw_data.split(":")
    act = parts[1]
    bot = context.bot

    # Cancel button: ou:can:<target_cb>
    if act == "can":
        context.user_data.pop("op_await", None)
        context.user_data.pop("op_bc", None)
        context.user_data.pop("ou_await", None)
        await ack("لغو شد")
        target = ":".join(parts[2:]) or "op:home"
        if target.startswith("op:gv:"):
            cid_str = target.split(":")[2]
            if cid_str.lstrip("-").isdigit():
                cid = int(cid_str)
                await _show(q, owner_panel.group_text(p, cid), owner_panel.group_kb(p, cid))
                return
        if target == "op:home" or target.startswith("op:"):
            await _show(q, owner_panel.home_text(p), owner_panel.home_kb(p))
            return
        await _dispatch_callback(update, context, p, q, target, answered=True)
        return

    # Per-group remote /setup from PV
    if act == "gsetup":
        cid = int(parts[2])
        g = p.group(cid)
        if g is None:
            await ack("گروه پیدا نشد", show_alert=True)
            return
        p.db.upsert_chat(cid, g["title"], g["type"], None, p.cfg.default_quiz_time)
        await ack("گروه فعال شد ✅")
        await _show(q, "✅ گروه از پنل فعال‌سازی شد.\n\n" + owner_panel.group_text(p, cid), owner_panel.group_kb(p, cid))
        return

    # Per-group settings hub & sub-screens
    if act == "gs":
        cid = int(parts[2])
        await ack()
        t, kb = group_settings_view(p, cid)
        await _show(q, t, kb)
        return
    if act == "gt":
        cid = int(parts[2])
        await ack()
        t, kb = quiz_time_view(p, cid)
        await _show(q, t, kb)
        return
    if act == "gts":
        cid, hhmm = int(parts[2]), f"{parts[3][:2]}:{parts[3][2:]}"
        p.db.update_chat(cid, quiz_time=hhmm)
        await ack(f"ساعت روی {fa_num(hhmm)} تنظیم شد")
        t, kb = group_settings_view(p, cid)
        await _show(q, t, kb)
        return
    if act == "gr":
        cid = int(parts[2])
        await ack()
        t, kb = reveal_time_view(p, cid)
        await _show(q, t, kb)
        return
    if act in {"grd", "grc", "gr0"}:
        cid = int(parts[2])
        rt = p.app.bot_data.get("reveal_time")
        chat = p.db.get_chat(cid)
        if rt is None or chat is None:
            await ack("امکان‌پذیر نیست", show_alert=True)
            return
        if act == "gr0":
            rt.clear(cid)
            await ack("به پیش‌فرض برگشت")
        elif act == "grd":
            delta = int(parts[3])
            qh, qm = parse_hhmm(chat.quiz_time)
            tot = (qh * 60 + qm + delta) % 1440
            clock = f"{tot // 60:02d}:{tot % 60:02d}"
            rt.set(cid, clock)
            await ack(f"ساعت پاسخ: {fa_num(clock)}")
        else:
            clock = f"{parts[3][:2]}:{parts[3][2:]}"
            if parse_hhmm(clock) == parse_hhmm(chat.quiz_time):
                await ack("ساعت پاسخ نمی‌تواند با ساعت کوییز برابر باشد.", show_alert=True)
                return
            rt.set(cid, clock)
            await ack(f"ساعت پاسخ: {fa_num(clock)}")
        t, kb = reveal_time_view(p, cid)
        await _show(q, t, kb)
        return
    if act == "grm":
        cid = int(parts[2])
        context.user_data["ou_await"] = {"kind": "reveal_time", "chat_id": cid}
        await ack()
        await _show(q, "⏳ ساعت انتشار پاسخ را بفرستید (مثلاً 23:00 به وقت تهران):", _cancel_btn(f"ou:gr:{cid}"))
        return
    if act == "gc":
        cid = int(parts[2])
        await ack()
        t, kb = categories_view(p, cid)
        await _show(q, t, kb)
        return
    if act == "gct":
        cid, slug = int(parts[2]), parts[3]
        chat = p.db.get_chat(cid)
        if chat and slug in CATEGORIES:
            cur = chat.category_set or set(CATEGORIES)
            if slug in cur:
                if len(cur) <= 1:
                    await ack("⚠️ حداقل یک شاخه باید فعال بماند.", show_alert=True)
                    return
                cur.discard(slug)
            else:
                cur.add(slug)
            p.db.update_chat(cid, categories=_store_cats(cur))
        await ack()
        t, kb = categories_view(p, cid)
        await _show(q, t, kb)
        return
    if act == "gca":
        cid = int(parts[2])
        p.db.update_chat(cid, categories="")
        await ack("همه شاخه‌ها فعال شدند ✅")
        t, kb = categories_view(p, cid)
        await _show(q, t, kb)
        return
    if act == "glv":
        cid = int(parts[2])
        await ack()
        t, kb = levels_view(p, cid)
        await _show(q, t, kb)
        return
    if act == "glt":
        cid, slug = int(parts[2]), parts[3]
        chat = p.db.get_chat(cid)
        if chat and slug in LEVELS:
            cur = chat.level_set or set(LEVELS)
            if slug in cur:
                if len(cur) <= 1:
                    await ack("⚠️ حداقل یک سطح باید فعال بماند.", show_alert=True)
                    return
                cur.discard(slug)
            else:
                cur.add(slug)
            p.db.update_chat(cid, levels=_store_levels(cur))
        await ack()
        t, kb = levels_view(p, cid)
        await _show(q, t, kb)
        return
    if act == "gla":
        cid = int(parts[2])
        p.db.update_chat(cid, levels="")
        await ack("همه سطح‌ها فعال شدند ✅")
        t, kb = levels_view(p, cid)
        await _show(q, t, kb)
        return
    if act == "gao":
        cid = int(parts[2])
        ag = _admin_gate(p)
        if ag is None:
            await ack("افزونه فقط-مدیران فعال نیست", show_alert=True)
            return
        new_val = not ag.admin_only(cid)
        ag.set_admin_only(cid, new_val)
        await ack("فقط مدیران: " + ("روشن 🔒" if new_val else "خاموش 🔓"))
        t, kb = group_settings_view(p, cid)
        await _show(q, t, kb)
        return
    if act == "gth":
        cid = int(parts[2])
        p.db.update_chat(cid, thread_id=None)
        await ack("محدودیت تاپیک برداشته شد")
        t, kb = group_settings_view(p, cid)
        await _show(q, t, kb)
        return

    # Group quiz controls
    if act == "gq":
        cid = int(parts[2])
        await ack()
        t, kb = group_quiz_view(p, cid)
        await _show(q, t, kb)
        return
    if act == "qpv":
        cid = int(parts[2])
        chat = p.db.get_chat(cid)
        if chat is None:
            await ack("گروه پیدا نشد", show_alert=True)
            return
        plan = ensure_plan(p.db, chat, engine.now_local(p.cfg).date(), _rng)
        if plan is None:
            await ack("واژه‌ای برای این تنظیمات پیدا نشد", show_alert=True)
            return
        w = p.db.get_word(plan.word_id)
        qz = build_quiz(w, plan.direction, plan.kind, p.db.all_words(), _rng)
        await bot.send_message(q.from_user.id, f"👀 پیش‌نمایش کوییز بعدی برای «{p.title_of(cid)}»:")
        await engine.send_quiz_poll(bot, q.from_user.id, None, qz)
        await ack("پیش‌نمایش در پیوی ارسال شد 📩")
        return
    if act == "qsk":
        cid = int(parts[2])
        chat = p.db.get_chat(cid)
        if chat is None:
            await ack("گروه پیدا نشد", show_alert=True)
            return
        exclude = {chat.next_word_id} if chat.next_word_id else set()
        plan = ensure_plan(p.db, chat, engine.now_local(p.cfg).date(), _rng, replan=True, exclude=exclude)
        await ack("کلمه بعدی عوض شد" if plan else "واژه‌ای یافت نشد")
        t, kb = group_quiz_view(p, cid, "کلمه‌ی بعدی تغییر کرد 🔄" if plan else "واژه‌ی دیگری یافت نشد.")
        await _show(q, t, kb)
        return
    if act == "qsn":
        cid = int(parts[2])
        context.user_data["ou_await"] = {"kind": "setnext", "chat_id": cid}
        await ack()
        await _show(q, "📌 نام انگلیسی یا فارسی واژه‌ی بعدی را بفرستید (بخشی از کلمه هم کافیست):",
                    _cancel_btn(f"ou:gq:{cid}"))
        return
    if act == "qsns":
        cid, rid = int(parts[2]), int(parts[3])
        w = _word_by_rowid(p.db, rid)
        if w is None:
            await ack("واژه پیدا نشد", show_alert=True)
            return
        p.db.set_plan(cid, w.id, pick_direction(w, _rng), "daily")
        context.user_data.pop("ou_await", None)
        await ack(f"انتخاب شد: {w.term}")
        t, kb = group_quiz_view(p, cid, f"کلمه‌ی بعدی روی «{w.term}» تنظیم شد.")
        await _show(q, t, kb)
        return
    if act == "qpn":
        cid = int(parts[2])
        chat = p.db.get_chat(cid)
        now = engine.now_local(p.cfg)
        if chat is None:
            note = "گروه هنوز /setup نشده."
        elif p.db.daily_poll_for_day(cid, now.date().isoformat()):
            note = "کوییز امروز قبلاً ارسال شده است."
        else:
            try:
                sent = await engine.send_daily(context.application, chat, now)
                note = "کوییز امروز با موفقیت ارسال شد 📤" if sent else "واژه‌ای برای ارسال نبود."
            except TelegramError as e:
                note = f"ارسال نشد: {e}"
        await ack()
        t, kb = group_quiz_view(p, cid, note)
        await _show(q, t, kb)
        return
    if act == "qwk":
        cid = int(parts[2])
        chat = p.db.get_chat(cid)
        if chat is None:
            note = "گروه هنوز /setup نشده."
        else:
            today = engine.now_local(p.cfg).date()
            try:
                res = await _send_weekly_for_chat(context.application, p, chat, today)
                note = {
                    "sent": "مرور هفتگی ارسال شد 📅✅",
                    "already": "مرور این هفته قبلاً ارسال شده است.",
                    "unrevealed": "هنوز کوییز بازی از این هفته باقی مانده؛ ابتدا پاسخ را منتشر کنید.",
                    "empty": "در این هفته کوییزی برای گزارش وجود ندارد.",
                }[res]
            except TelegramError as e:
                note = f"خطا در ارسال مرور هفتگی: {e}"
        await ack()
        t, kb = group_quiz_view(p, cid, note)
        await _show(q, t, kb)
        return
    if act == "qrv":
        cid = int(parts[2])
        now = engine.now_local(p.cfg)
        poll = p.db.daily_poll_for_day(cid, now.date().isoformat())
        if poll is None or poll.revealed:
            note = "کوییز بازِ امروزی در این گروه وجود ندارد."
        else:
            try:
                await engine.reveal_poll(context.application, poll)
                note = "پاسخ کوییز امروز منتشر شد 🔔"
            except TelegramError as e:
                note = f"خطا در انتشار پاسخ: {e}"
        await ack()
        t, kb = group_quiz_view(p, cid, note)
        await _show(q, t, kb)
        return
    if act == "qwk":
        cid = int(parts[2])
        chat = p.db.get_chat(cid)
        if chat is None:
            note = "گروه هنوز /setup نشده."
        else:
            today = engine.now_local(p.cfg).date()
            try:
                res = await _send_weekly_for_chat(context.application, p, chat, today)
                note = {
                    "sent": "مرور هفتگی ارسال شد 📅✅",
                    "already": "مرور این هفته قبلاً ارسال شده است.",
                    "unrevealed": "هنوز کوییز بازی از این هفته باقی مانده؛ ابتدا پاسخ را منتشر کنید.",
                    "empty": "در این هفته کوییزی برای گزارش وجود ندارد.",
                }[res]
            except TelegramError as e:
                note = f"خطا در ارسال مرور هفتگی: {e}"
        await ack()
        t, kb = group_quiz_view(p, cid, note)
        await _show(q, t, kb)
        return

    # Group suggestions moderation
    if act == "sg":
        cid, page = int(parts[2]), int(parts[3])
        await ack()
        t, kb = suggestions_list_view(p, cid, page)
        await _show(q, t, kb)
        return
    if act == "sgv":
        cid, sid = int(parts[2]), int(parts[3])
        await ack()
        t, kb = suggestion_detail_view(p, cid, sid)
        await _show(q, t, kb)
        return
    if act == "sgc":
        cid, sid = int(parts[2]), int(parts[3])
        await ack()
        t, kb = suggestion_cat_picker(cid, sid)
        await _show(q, t, kb)
        return
    if act == "sga":
        cid, sid, cat = int(parts[2]), int(parts[3]), parts[4]
        row = p.db.get_suggestion(cid, sid)
        if row is None or row["status"] != "pending" or cat not in CATEGORIES:
            await ack("پیشنهاد یا شاخه نامعتبر", show_alert=True)
            return
        if p.db.find_word(row["term"], enabled_only=False) or p.db.find_word(row["fa"], enabled_only=False):
            p.db.set_suggestion_status(sid, "rejected")
            await ack("این اصطلاح قبلاً اضافه شده بود")
        else:
            w = Word(id=p.db.new_custom_id(row["term"]), term=row["term"], fa=row["fa"], fa_alt="",
                     category=cat, level="intermediate", def_en=row["def_en"], source="custom")
            p.db.add_custom_word(w)
            p.db.set_suggestion_status(sid, "approved")
            await ack("تأیید و اضافه شد ✅")
        t, kb = suggestions_list_view(p, cid, 0)
        await _show(q, t, kb)
        return
    if act == "sgr":
        cid, sid = int(parts[2]), int(parts[3])
        row = p.db.get_suggestion(cid, sid)
        if row and row["status"] == "pending":
            p.db.set_suggestion_status(sid, "rejected")
            await ack("رد شد ❌")
        else:
            await ack()
        t, kb = suggestions_list_view(p, cid, 0)
        await _show(q, t, kb)
        return

    # Global vocabulary & pronunciation
    if act == "wm":
        await ack()
        t, kb = words_home_view(p)
        await _show(q, t, kb)
        return
    if act == "wl":
        kind, page = parts[2], int(parts[3])
        await ack()
        t, kb = words_list_view(p, kind, page)
        await _show(q, t, kb)
        return
    if act == "ws":
        context.user_data["ou_await"] = {"kind": "word_search"}
        await ack()
        await _show(q, "🔍 نام انگلیسی یا فارسی واژه (یا بخشی از آن) را بفرستید:", _cancel_btn("ou:wm"))
        return
    if act == "wv":
        rid = int(parts[2])
        await ack()
        t, kb = word_card_view(p, rid)
        await _show(q, t, kb)
        return
    if act == "wpr":
        rid = int(parts[2])
        w = _word_by_rowid(p.db, rid)
        if w is None:
            await ack("واژه پیدا نشد", show_alert=True)
            return
        context.user_data["ou_await"] = {"kind": "word_pron", "rowid": rid}
        await ack()
        await _show(q, f"🗣 تلفظ فارسی جدید برای <b>{esc(w.term)}</b> را بفرستید (مثلاً: آیْگِنْوَلْیو):",
                    _cancel_btn(f"ou:wv:{rid}"))
        return
    if act == "wtg":
        rid = int(parts[2])
        w = _word_by_rowid(p.db, rid)
        if w is None:
            await ack("واژه پیدا نشد", show_alert=True)
            return
        if w.enabled:
            p.db.disable_word(w.id)
            note = "واژه غیرفعال شد 🗑"
        else:
            p.db._x("UPDATE words SET enabled=1, admin_deleted=0 WHERE id=?", (w.id,))
            note = "واژه دوباره فعال شد ♻️"
        await ack(note)
        t, kb = word_card_view(p, rid, note)
        await _show(q, t, kb)
        return
    if act == "wnx":
        rid = int(parts[2])
        await ack()
        t, kb = word_group_picker(p, rid)
        await _show(q, t, kb)
        return
    if act == "wnxs":
        rid, cid = int(parts[2]), int(parts[3])
        w = _word_by_rowid(p.db, rid)
        if w is None:
            await ack("واژه پیدا نشد", show_alert=True)
            return
        p.db.set_plan(cid, w.id, pick_direction(w, _rng), "daily")
        await ack("برای گروه تنظیم شد ✅")
        t, kb = word_card_view(p, rid, f"برای کوییز بعدی گروه «{p.title_of(cid)}» تنظیم شد.")
        await _show(q, t, kb)
        return
    if act == "wa":
        context.user_data["ou_await"] = {"kind": "addword_term"}
        await ack()
        await _show(q, "➕ <b>افزودن واژه‌ی جدید</b>\n\nاصطلاح <b>انگلیسی</b> را بفرستید\n"
                       "(یا یک‌جا در قالب <code>term | فارسی | شاخه</code> بفرستید):", _cancel_btn("ou:wm"))
        return
    if act == "wac":
        cat = parts[2]
        st = context.user_data.get("ou_await") or {}
        if st.get("kind") != "addword_cat_wait" or cat not in CATEGORIES:
            await ack("جلسه منقضی شده؛ دوباره از افزودن واژه شروع کنید.", show_alert=True)
            return
        st["cat"] = cat
        st["kind"] = "addword_lvl_wait"
        rows = [[Btn(label, callback_data=f"ou:wal:{slug}")] for slug, label in LEVELS.items()]
        rows.append([Btn("❌ لغو", callback_data="ou:can:ou:wm")])
        await ack()
        await _show(q, f"شاخه: <b>{esc(CATEGORIES[cat][0])}</b>\n\n🎓 حالا <b>سطح</b> را انتخاب کنید:", Markup(rows))
        return
    if act == "wal":
        lvl = parts[2]
        st = context.user_data.get("ou_await") or {}
        if st.get("kind") != "addword_lvl_wait" or lvl not in LEVELS:
            await ack("جلسه منقضی شده؛ دوباره شروع کنید.", show_alert=True)
            return
        st["lvl"] = lvl
        st["kind"] = "addword_extra"
        await ack()
        kb = Markup([[Btn("⏭ ذخیره بدون تعریف و مثال", callback_data="ou:was")],
                     [Btn("❌ لغو", callback_data="ou:can:ou:wm")]])
        await _show(q, "✏️ اختیاری: می‌توانید به صورت <code>تعریف انگلیسی | تعریف فارسی | مثال</code> بفرستید یا دکمه‌ی زیر را بزنید:", kb)
        return
    if act == "was":
        st = context.user_data.get("ou_await") or {}
        if st.get("kind") != "addword_extra":
            await ack("جلسه منقضی شده", show_alert=True)
            return
        wid = p.db.new_custom_id(st["term"])
        w = Word(id=wid, term=st["term"], fa=st["fa"], fa_alt="", category=st["cat"], level=st["lvl"], source="custom")
        p.db.add_custom_word(w)
        context.user_data.pop("ou_await", None)
        await ack("واژه ذخیره شد ✅")
        rid = _word_rowid(p.db, wid)
        t, kb = word_card_view(p, rid, "واژه جدید با موفقیت اضافه شد ✅") if rid else words_home_view(p)
        await _show(q, t, kb)
        return

    # 👑 Master Owner settings section
    if act == "om":
        await ack()
        t, kb = owner_master_view(p, q.from_user.id)
        await _show(q, t, kb)
        return
    if act == "oma":
        new_val = "0" if p.require_approval else "1"
        p.set_setting("require_approval", new_val)
        if p.require_approval:
            p.adopt_existing_groups()
        await ack("تأیید گروه: " + ("روشن 🔒" if p.require_approval else "خاموش 🔓"))
        t, kb = owner_master_view(p, q.from_user.id)
        await _show(q, t, kb)
        return
    if act == "omp":
        new_pin = not engine.PIN_QUIZ
        engine.PIN_QUIZ = new_pin
        p.set_setting("pin_quiz", "1" if new_pin else "0")
        await ack("پین خودکار: " + ("روشن 📌" if new_pin else "خاموش"))
        t, kb = owner_master_view(p, q.from_user.id)
        await _show(q, t, kb)
        return
    if act == "omg":
        ag = _admin_gate(p)
        if ag is None:
            await ack("افزونه فقط-مدیران فعال نیست", show_alert=True)
            return
        ag.default = not ag.default
        p.set_setting("admin_only_default", "1" if ag.default else "0")
        await ack("پیش‌فرض فقط-مدیران: " + ("روشن 🔒" if ag.default else "خاموش 🔓"))
        t, kb = owner_master_view(p, q.from_user.id)
        await _show(q, t, kb)
        return
    if act == "omo":
        await ack()
        t, kb = co_owners_view(p)
        await _show(q, t, kb)
        return
    if act == "omoa":
        context.user_data["ou_await"] = {"kind": "add_owner"}
        await ack()
        await _show(q, "➕ آیدی عددی مدیر جدید را بفرستید یا یک پیام از او به اینجا فوروارد کنید:",
                    _cancel_btn("ou:omo"))
        return
    if act == "omod":
        target = int(parts[2])
        if target in p.env_owners:
            await ack("مالک پایه (.env) قابل حذف نیست.", show_alert=True)
            return
        extra = load_extra_owners(p)
        extra.discard(target)
        save_extra_owners(p, extra)
        await ack("حذف شد")
        t, kb = co_owners_view(p, f"کاربر {target} حذف شد.")
        await _show(q, t, kb)
        return
    if act == "omb":
        await ack()
        t, kb = bulk_ops_view(p)
        await _show(q, t, kb)
        return
    if act == "ombp":
        now = engine.now_local(p.cfg)
        day = now.date().isoformat()
        sent_n = skip_n = err_n = 0
        for c in p.raw_list_chats(True):
            if not p.is_approved(c.chat_id):
                continue
            if p.db.daily_poll_for_day(c.chat_id, day):
                skip_n += 1
                continue
            try:
                res = await engine.send_daily(context.application, c, now)
                if res:
                    sent_n += 1
                else:
                    skip_n += 1
            except TelegramError:
                err_n += 1
        await ack()
        t, kb = bulk_ops_view(p, f"ارسال کوییز امروز: {fa_num(sent_n)} ارسال، {fa_num(skip_n)} ردشده/تکراری، {fa_num(err_n)} خطا.")
        await _show(q, t, kb)
        return
    if act == "ombr":
        polls = p.db.unrevealed_polls()
        ok = bad = 0
        for poll in polls:
            if not p.is_approved(poll.chat_id):
                continue
            try:
                await engine.reveal_poll(context.application, poll)
                ok += 1
            except TelegramError:
                bad += 1
        await ack()
        t, kb = bulk_ops_view(p, f"انتشار پاسخ‌های باز: {fa_num(ok)} موفق، {fa_num(bad)} خطا.")
        await _show(q, t, kb)
        return
    if act == "ombw":
        today = engine.now_local(p.cfg).date()
        sent_n = skip_n = err_n = 0
        for c in p.raw_list_chats(True):
            if not p.is_approved(c.chat_id):
                continue
            try:
                res = await _send_weekly_for_chat(context.application, p, c, today)
                if res == "sent":
                    sent_n += 1
                else:
                    skip_n += 1
            except TelegramError:
                err_n += 1
        await ack()
        t, kb = bulk_ops_view(p, f"ارسال مرور هفتگی: {fa_num(sent_n)} ارسال، {fa_num(skip_n)} تکراری/خالی، {fa_num(err_n)} خطا.")
        await _show(q, t, kb)
        return
    if act in {"ombpa", "ombra"}:
        val = 0 if act == "ombpa" else 1
        cnt = 0
        for c in p.raw_list_chats(False):
            if p.is_approved(c.chat_id):
                p.db.update_chat(c.chat_id, enabled=val)
                cnt += 1
        await ack("انجام شد")
        label = "متوقف" if val == 0 else "فعال"
        t, kb = bulk_ops_view(p, f"{fa_num(cnt)} گروه تأییدشده {label} شدند.")
        await _show(q, t, kb)
        return
    if act == "omdb":
        db_path = Path(p.cfg.db_path) if str(p.cfg.db_path) != ":memory:" else None
        if db_path is None or not db_path.exists():
            await ack("فایل دیتابیس دیسکی پیدا نشد.", show_alert=True)
            return
        await ack("در حال ارسال بکاپ...")
        with open(db_path, "rb") as f:
            await bot.send_document(q.from_user.id, f, filename="bot.sqlite3",
                                    caption="💾 بکاپ کامل دیتابیس ربات")
        return
    if act == "omid":
        await ack()
        u = q.from_user
        role = "مالک پایه (.env)" if u.id in p.env_owners else "همیار-مالک (پنل)"
        info = (f"🆔 <b>اطلاعات دسترسی شما</b>\n\n"
                f"نام: {esc(u.full_name or '—')}\n"
                f"آیدی عددی: <code>{u.id}</code>\n"
                f"نام کاربری: @{esc(u.username) if u.username else '—'}\n"
                f"نقش: {role}\n"
                f"تعداد کل مالکان فعال: {fa_num(len(p.owners))}")
        await _show(q, info, Markup([[Btn("⬅️ تنظیمات مدیر اصلی", callback_data="ou:om")]]))


async def on_callback(update: Update, context) -> None:
    q = update.callback_query
    p = _panel(context)
    if p is None or q.from_user.id not in p.owners:
        await q.answer("⛔️ فقط مالک ربات", show_alert=True)
        return
    await _dispatch_callback(update, context, p, q, q.data)


async def _startup_sync(context) -> None:
    p = context.application.bot_data.get("owner_panel")
    if p is not None:
        sync_runtime_prefs(p)


def install_handlers(app, p) -> None:
    sync_runtime_prefs(p)
    jq = getattr(app, "job_queue", None)
    if jq is not None:
        jq.run_once(_startup_sync, when=0)
    app.add_handler(CommandHandler("start", cmd_start_owner), group=-1)
    app.add_handler(CallbackQueryHandler(on_callback, pattern=r"^ou:"), group=-1)
