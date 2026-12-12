"""Owner-only control panel, group approval gate and Persian pronunciation (drop-in add-on).

Install by calling ``owner_panel.install(app)`` once the Application is built (see OWNER_PANEL.md).
Everything here is private to the people listed in OWNER_IDS.
"""
from __future__ import annotations

import csv
import io
import logging
import os
import time
from datetime import datetime, timezone
from pathlib import Path

from telegram import InlineKeyboardButton as Btn
from telegram import InlineKeyboardMarkup as Markup
from telegram import Update
from telegram.error import BadRequest, Forbidden, TelegramError
from telegram.ext import (ApplicationHandlerStop, CallbackQueryHandler, ChatMemberHandler, CommandHandler,
                          MessageHandler, TypeHandler, filters)

from . import engine, quiz, texts
from .config import normalize_hhmm
from .textutil import clip, esc, fa_num
from .words import CATEGORIES, LEVELS

log = logging.getLogger(__name__)

GROUP_TYPES = {"group", "supergroup"}
PAGE_SIZE = 6
NOTICE_COOLDOWN_S = 600
STATUS_LABEL = {"pending": "⏳ در انتظار", "approved": "✅ تأیید شده", "rejected": "❌ رد شده",
                "blocked": "🚫 مسدود"}
STATUS_ICON = {"pending": "⏳", "approved": "✅", "rejected": "❌", "blocked": "🚫"}
FILTERS = {"all": None, "ap": "approved", "pe": "pending", "rj": "rejected", "bl": "blocked"}

_ORIGINALS: dict = {}

SCHEMA = """
CREATE TABLE IF NOT EXISTS owner_groups(
  chat_id INTEGER PRIMARY KEY, title TEXT NOT NULL DEFAULT '', type TEXT NOT NULL DEFAULT 'supergroup',
  status TEXT NOT NULL DEFAULT 'pending', requested_by INTEGER, requested_by_name TEXT NOT NULL DEFAULT '',
  requested_at TEXT NOT NULL DEFAULT '', decided_at TEXT NOT NULL DEFAULT '', note TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS owner_settings(key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS owner_pron(term TEXT PRIMARY KEY, pron TEXT NOT NULL);
"""


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def load_pronunciations(path: Path) -> dict:
    out: dict = {}
    if not path.exists():
        log.warning("pronunciation file not found: %s", path)
        return out
    with open(path, encoding="utf-8-sig", newline="") as f:
        for row in csv.DictReader(f):
            term, pron = (row.get("term") or "").strip(), (row.get("pron_fa") or "").strip()
            if term and pron:
                out[term.lower()] = pron
    return out


class Panel:
    """State + database access of the add-on."""

    def __init__(self, app):
        self.app = app
        self.db = app.bot_data["db"]
        self.cfg = app.bot_data["cfg"]
        self.owners = set(self.cfg.owner_ids)
        self.raw_list_chats = self.db.list_chats
        self.db.conn.executescript(SCHEMA)
        self.db.conn.commit()
        path = Path(os.getenv("PRONUNCIATION_CSV") or (Path(self.cfg.words_csv).parent / "pronunciations_fa.csv"))
        self.pron = load_pronunciations(path)
        self.last_notice: dict = {}
        self.adopt_existing_groups()

    # -- settings --------------------------------------------------------
    def get_setting(self, key: str, default: str = "") -> str:
        r = self.db._q("SELECT value FROM owner_settings WHERE key=?", (key,))
        return r[0]["value"] if r else default

    def set_setting(self, key: str, value: str) -> None:
        self.db._x("INSERT INTO owner_settings(key,value) VALUES(?,?) "
                   "ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, value))

    @property
    def require_approval(self) -> bool:
        return self.get_setting("require_approval", "1") == "1"

    # -- pronunciation ---------------------------------------------------
    def pron_for(self, word) -> str:
        r = self.db._q("SELECT pron FROM owner_pron WHERE term=?", (word.term.lower(),))
        return r[0]["pron"] if r else self.pron.get(word.term.lower(), "")

    def set_pron(self, term: str, pron: str) -> None:
        self.db._x("INSERT INTO owner_pron(term,pron) VALUES(?,?) ON CONFLICT(term) DO UPDATE SET pron=excluded.pron",
                   (term.lower(), pron))

    # -- groups ----------------------------------------------------------
    def adopt_existing_groups(self) -> int:
        """Groups that already use the bot become approved automatically (no surprise shutdown)."""
        n = 0
        for c in self.raw_list_chats(False):
            if self.group(c.chat_id) is None:
                self.db._x("INSERT INTO owner_groups(chat_id,title,type,status,requested_at,decided_at,note) "
                           "VALUES(?,?,?,?,?,?,?)", (c.chat_id, c.title, c.type, "approved", _now(), _now(),
                                                      "auto-approved: existing group"))
                n += 1
        return n

    def group(self, chat_id: int):
        r = self.db._q("SELECT * FROM owner_groups WHERE chat_id=?", (chat_id,))
        return r[0] if r else None

    def status(self, chat_id: int) -> str | None:
        g = self.group(chat_id)
        return g["status"] if g else None

    def is_approved(self, chat_id: int) -> bool:
        st = self.status(chat_id)
        if st == "blocked":
            return False
        if not self.require_approval:
            return True
        return st == "approved"

    def set_status(self, chat_id: int, status: str, note: str = "") -> None:
        self.db._x("UPDATE owner_groups SET status=?, decided_at=?, note=? WHERE chat_id=?",
                   (status, _now(), note, chat_id))
        self.last_notice.pop(chat_id, None)        # a changed status deserves a fresh reply

    def upsert_request(self, chat_id: int, title: str, type_: str, user_id: int | None, user_name: str):
        g = self.group(chat_id)
        if g is not None:
            if title and title != g["title"]:
                self.db._x("UPDATE owner_groups SET title=? WHERE chat_id=?", (title, chat_id))
            return self.group(chat_id), False
        self.db._x("INSERT INTO owner_groups(chat_id,title,type,status,requested_by,requested_by_name,requested_at) "
                   "VALUES(?,?,?,?,?,?,?)", (chat_id, title or "", type_, "pending", user_id, user_name, _now()))
        return self.group(chat_id), True

    def groups(self, status: str | None):
        if status:
            return self.db._q("SELECT * FROM owner_groups WHERE status=? ORDER BY requested_at DESC", (status,))
        return self.db._q("SELECT * FROM owner_groups ORDER BY requested_at DESC")

    def counts(self) -> dict:
        out = {k: 0 for k in STATUS_LABEL}
        for r in self.db._q("SELECT status, COUNT(*) n FROM owner_groups GROUP BY status"):
            out[r["status"]] = r["n"]
        return out

    def group_stats(self, chat_id: int) -> dict:
        q = self.db._q
        polls = q("SELECT COUNT(*) n, MAX(day) last FROM polls WHERE chat_id=? AND kind IN ('daily','review')",
                  (chat_id,))[0]
        ans = q("SELECT COUNT(*) n, COUNT(DISTINCT user_id) u FROM answers WHERE chat_id=?", (chat_id,))[0]
        return {"polls": polls["n"], "last": polls["last"] or "—", "answers": ans["n"], "users": ans["u"]}

    def global_stats(self) -> dict:
        q = self.db._q
        return {
            "polls": q("SELECT COUNT(*) n FROM polls WHERE kind IN ('daily','review')")[0]["n"],
            "answers": q("SELECT COUNT(*) n FROM answers")[0]["n"],
            "users": q("SELECT COUNT(DISTINCT user_id) n FROM answers")[0]["n"],
            "words": len(self.db.all_words()),
            "top": q("""SELECT g.title, g.chat_id, COUNT(a.user_id) n FROM owner_groups g
                        LEFT JOIN answers a ON a.chat_id=g.chat_id GROUP BY g.chat_id ORDER BY n DESC LIMIT 5"""),
        }

    def title_of(self, chat_id: int) -> str:
        g = self.group(chat_id)
        c = self.db.get_chat(chat_id)
        return (g["title"] if g and g["title"] else (c.title if c else "")) or str(chat_id)

    # -- notifications ---------------------------------------------------
    async def notify_owners(self, bot, chat_id: int, title: str, type_: str, user_id, user_name: str) -> None:
        try:
            members = fa_num(await bot.get_chat_member_count(chat_id))
        except TelegramError:
            members = "؟"
        text = ("🆕 <b>درخواست فعال‌سازی ربات</b>\n\n"
                f"🏘 گروه: <b>{esc(title or '—')}</b>\n🆔 <code>{chat_id}</code> · {esc(type_)}\n"
                f"👥 اعضا: {members}\n"
                f"👤 درخواست‌دهنده: {esc(user_name or '—')} (<code>{user_id or '—'}</code>)")
        kb = Markup([[Btn("✅ تأیید", callback_data=f"op:ap:{chat_id}"), Btn("❌ رد", callback_data=f"op:rj:{chat_id}")],
                     [Btn("🚫 مسدود و خروج", callback_data=f"op:bl:{chat_id}")]])
        for owner in self.owners:
            try:
                await bot.send_message(owner, text, parse_mode="HTML", reply_markup=kb)
            except TelegramError as e:
                log.warning("cannot notify owner %s (did they press /start?): %s", owner, e)

    def throttled(self, chat_id: int) -> bool:
        now = time.monotonic()
        last = self.last_notice.get(chat_id)
        if last is not None and now - last < NOTICE_COOLDOWN_S:
            return True
        self.last_notice[chat_id] = now
        return False


# ---------------------------------------------------------------------------
# message builders
# ---------------------------------------------------------------------------
def home_text(p: Panel) -> str:
    c = p.counts()
    mode = "روشن 🔒 (هر گروه باید تأیید شود)" if p.require_approval else "خاموش 🔓 (همه آزادند، به‌جز مسدودها)"
    return ("🛠 <b>پنل مالک ربات</b>\n\n"
            f"✅ تأیید شده: {fa_num(c['approved'])}   ⏳ در انتظار: {fa_num(c['pending'])}\n"
            f"❌ رد شده: {fa_num(c['rejected'])}   🚫 مسدود: {fa_num(c['blocked'])}\n\n"
            f"حالت تأیید گروه: {mode}")


def home_kb(p: Panel) -> Markup:
    pend = p.counts()["pending"]
    return Markup([
        [Btn("📊 آمار", callback_data="op:st"), Btn("👥 گروه‌ها", callback_data="op:gl:all:0")],
        [Btn(f"⏳ در انتظار ({fa_num(pend)})", callback_data="op:gl:pe:0"), Btn("📣 پیام همگانی", callback_data="op:bc")],
        [Btn("⚙️ تنظیمات", callback_data="op:set"), Btn("📤 خروجی CSV", callback_data="op:ex")],
    ])


def stats_text(p: Panel) -> str:
    s = p.global_stats()
    lines = ["📊 <b>آمار کلی</b>", "",
             f"🧠 کوییزهای ارسال‌شده: {fa_num(s['polls'])}",
             f"✍️ پاسخ‌های ثبت‌شده: {fa_num(s['answers'])}",
             f"👤 شرکت‌کننده‌ی یکتا: {fa_num(s['users'])}",
             f"📚 واژه‌های فعال: {fa_num(s['words'])}", "", "🏆 <b>فعال‌ترین گروه‌ها</b> (بر اساس تعداد پاسخ)"]
    for i, r in enumerate(s["top"], 1):
        lines.append(f"{fa_num(i)}. {esc(r['title'] or r['chat_id'])} — {fa_num(r['n'])}")
    return "\n".join(lines)


def group_text(p: Panel, chat_id: int) -> str:
    g = p.group(chat_id)
    if g is None:
        return "گروه پیدا نشد."
    chat = p.db.get_chat(chat_id)
    st = p.group_stats(chat_id)
    lines = [f"🏘 <b>{esc(p.title_of(chat_id))}</b>", f"🆔 <code>{chat_id}</code> · {esc(g['type'])}",
             f"مجوز: {STATUS_LABEL[g['status']]}"]
    if chat is None:
        lines.append("ربات: هنوز /setup نشده")
    else:
        cats = chat.category_set
        lines += [f"ربات: {'فعال ▶️' if chat.enabled else 'متوقف ⏸'} · ساعت {fa_num(chat.quiz_time)}",
                  "شاخه‌ها: " + ("همه" if not cats else esc("، ".join(CATEGORIES[c][0] for c in CATEGORIES if c in cats))),
                  "سطح‌ها: " + ("همه" if not chat.level_set else esc("، ".join(LEVELS[c] for c in LEVELS if c in chat.level_set)))]
    lines += ["", f"📊 کوییز: {fa_num(st['polls'])} · پاسخ: {fa_num(st['answers'])} · "
                  f"شرکت‌کننده: {fa_num(st['users'])} · آخرین: {esc(st['last'])}"]
    if g["requested_by_name"]:
        lines.append(f"👤 درخواست‌دهنده: {esc(g['requested_by_name'])}")
    if g["note"]:
        lines.append(f"📝 {esc(g['note'])}")
    return "\n".join(lines)


def group_kb(p: Panel, chat_id: int) -> Markup:
    g = p.group(chat_id)
    rows = []
    st = g["status"] if g else "pending"
    if st != "approved":
        rows.append([Btn("✅ تأیید", callback_data=f"op:ap:{chat_id}")])
    if st == "approved":
        rows.append([Btn("⛔️ لغو مجوز", callback_data=f"op:rv:{chat_id}")])
    if st in ("pending", "approved"):
        rows[-1].append(Btn("❌ رد", callback_data=f"op:rj:{chat_id}"))
    if p.db.get_chat(chat_id) is not None and st == "approved":
        chat = p.db.get_chat(chat_id)
        rows.append([Btn("⏸ توقف" if chat.enabled else "▶️ ادامه", callback_data=f"op:tg:{chat_id}"),
                     Btn("📤 ارسال کوییز امروز", callback_data=f"op:pn:{chat_id}")])
        rows.append([Btn("⏰ تغییر ساعت", callback_data=f"op:tm:{chat_id}"),
                     Btn("💬 پیام به گروه", callback_data=f"op:ms:{chat_id}")])
    rows.append([Btn("🚫 مسدود و خروج", callback_data=f"op:bl:{chat_id}"),
                 Btn("🚪 فقط خروج", callback_data=f"op:lv:{chat_id}")])
    rows.append([Btn("⬅️ فهرست", callback_data="op:gl:all:0"), Btn("🏠 خانه", callback_data="op:home")])
    return Markup(rows)


def list_view(p: Panel, flt: str, page: int):
    rows = p.groups(FILTERS[flt])
    pages = max(1, (len(rows) + PAGE_SIZE - 1) // PAGE_SIZE)
    page = min(max(page, 0), pages - 1)
    chunk = rows[page * PAGE_SIZE:(page + 1) * PAGE_SIZE]
    kb = [[Btn(("✅ " if flt != "all" else "") + "همه", callback_data="op:gl:all:0"),
           Btn("✅", callback_data="op:gl:ap:0"), Btn("⏳", callback_data="op:gl:pe:0"),
           Btn("❌", callback_data="op:gl:rj:0"), Btn("🚫", callback_data="op:gl:bl:0")]]
    for r in chunk:
        label = f"{STATUS_ICON[r['status']]} {clip(p.title_of(r['chat_id']), 28)}"
        kb.append([Btn(label, callback_data=f"op:gv:{r['chat_id']}")])
    nav = []
    if page > 0:
        nav.append(Btn("‹ قبلی", callback_data=f"op:gl:{flt}:{page - 1}"))
    if page < pages - 1:
        nav.append(Btn("بعدی ›", callback_data=f"op:gl:{flt}:{page + 1}"))
    if nav:
        kb.append(nav)
    kb.append([Btn("🏠 خانه", callback_data="op:home")])
    title = {"all": "همه‌ی گروه‌ها", "ap": "تأیید شده", "pe": "در انتظار", "rj": "رد شده", "bl": "مسدود"}[flt]
    text = f"👥 <b>{title}</b> — {fa_num(len(rows))} گروه (صفحه‌ی {fa_num(page + 1)} از {fa_num(pages)})"
    if not rows:
        text += "\n\nموردی نیست."
    return text, Markup(kb)


# ---------------------------------------------------------------------------
# approval actions
# ---------------------------------------------------------------------------
async def do_approve(p: Panel, bot, chat_id: int) -> None:
    p.set_status(chat_id, "approved", "approved by owner")
    try:
        await bot.send_message(chat_id, "✅ ربات برای این گروه تأیید شد!\n"
                                        "یکی از مدیران گروه دستور /setup را بزند تا کوییز روزانه شروع شود. راهنما: /help")
    except TelegramError as e:
        log.warning("cannot notify group %s: %s", chat_id, e)


async def do_reject(p: Panel, bot, chat_id: int, note: str = "rejected by owner") -> None:
    p.set_status(chat_id, "rejected", note)
    try:
        await bot.send_message(chat_id, "❌ درخواست فعال‌سازی ربات برای این گروه تأیید نشد.")
    except TelegramError:
        pass


async def do_block(p: Panel, bot, chat_id: int) -> None:
    p.set_status(chat_id, "blocked", "blocked by owner")
    try:
        await bot.leave_chat(chat_id)
    except TelegramError as e:
        log.warning("cannot leave %s: %s", chat_id, e)


# ---------------------------------------------------------------------------
# telegram handlers
# ---------------------------------------------------------------------------
def _panel(context) -> Panel | None:
    return context.application.bot_data.get("owner_panel")


def _name(user) -> str:
    return (user.full_name or user.username or str(user.id)) if user else ""


async def gate(update: Update, context) -> None:
    """Block every command in a group that the owner has not approved."""
    p = _panel(context)
    if p is None:
        return
    answer = getattr(update, "poll_answer", None)
    if answer is not None:
        poll = p.db.get_poll(answer.poll_id)
        if poll and poll.chat_id < 0 and not p.is_approved(poll.chat_id):
            raise ApplicationHandlerStop
        return
    chat, msg = update.effective_chat, update.effective_message
    if chat is None or chat.type not in GROUP_TYPES or msg is None:
        return
    if not (msg.text or "").startswith("/") or p.is_approved(chat.id):
        return
    st = p.status(chat.id)
    if st == "blocked":
        raise ApplicationHandlerStop
    user = update.effective_user
    if st is None:
        _g, created = p.upsert_request(chat.id, chat.title or "", chat.type, user.id if user else None, _name(user))
        await p.notify_owners(context.bot, chat.id, chat.title or "", chat.type, user.id if user else None, _name(user))
        st = "pending"
    if not p.throttled(chat.id):
        text = ("⏳ این گروه هنوز توسط مالک ربات تأیید نشده است. درخواست شما برای او ارسال شد؛ پس از تأیید، "
                "پیام فعال‌سازی می‌آید." if st == "pending"
                else "❌ درخواست فعال‌سازی این گروه رد شده است. برای پیگیری با مالک ربات تماس بگیرید.")
        try:
            await msg.reply_text(text)
        except TelegramError:
            pass
    raise ApplicationHandlerStop


async def on_join(update: Update, context) -> None:
    p = _panel(context)
    ev = update.my_chat_member
    if p is None or ev is None or ev.chat.type not in GROUP_TYPES:
        return
    if ev.new_chat_member.status not in ("member", "administrator") or ev.old_chat_member.status not in ("left", "kicked"):
        return
    if p.is_approved(ev.chat.id):
        return
    if p.status(ev.chat.id) == "blocked":
        try:
            await context.bot.leave_chat(ev.chat.id)
        except TelegramError:
            pass
        raise ApplicationHandlerStop
    user = ev.from_user
    _g, created = p.upsert_request(ev.chat.id, ev.chat.title or "", ev.chat.type, user.id if user else None, _name(user))
    if created:
        await p.notify_owners(context.bot, ev.chat.id, ev.chat.title or "", ev.chat.type,
                              user.id if user else None, _name(user))
    try:
        await context.bot.send_message(ev.chat.id, "سلام! 👋 فعال شدن ربات در این گروه نیاز به تأیید مالک ربات دارد. "
                                                   "درخواست برای او ارسال شد؛ پس از تأیید، پیام فعال‌سازی می‌آید.")
    except TelegramError:
        pass
    raise ApplicationHandlerStop        # suppress the normal welcome ("/setup ...")


async def _owner_only(update: Update, context) -> Panel | None:
    p = _panel(context)
    user = update.effective_user
    if p is None or user is None or user.id not in p.owners or update.effective_chat.type != "private":
        return None
    return p


async def cmd_panel(update: Update, context) -> None:
    p = await _owner_only(update, context)
    if p:
        context.user_data.pop("op_await", None)
        await update.effective_message.reply_text(home_text(p), parse_mode="HTML", reply_markup=home_kb(p))


async def cmd_groups(update: Update, context) -> None:
    p = await _owner_only(update, context)
    if p:
        text, kb = list_view(p, "all", 0)
        await update.effective_message.reply_text(text, parse_mode="HTML", reply_markup=kb)


async def cmd_pending(update: Update, context) -> None:
    p = await _owner_only(update, context)
    if p:
        text, kb = list_view(p, "pe", 0)
        await update.effective_message.reply_text(text, parse_mode="HTML", reply_markup=kb)


async def _by_id(update: Update, context, action) -> None:
    p = await _owner_only(update, context)
    if not p:
        return
    arg = (context.args or [""])[0].lstrip("+")
    if not arg.lstrip("-").isdigit() or p.group(int(arg)) is None:
        await update.effective_message.reply_text("قالب: <code>/gapprove -100123456789</code> (شناسه را در /groups ببینید)",
                                                  parse_mode="HTML")
        return
    await action(p, context.bot, int(arg))
    await update.effective_message.reply_text("انجام شد ✅")


async def cmd_gapprove(update, context):
    await _by_id(update, context, do_approve)


async def cmd_grevoke(update, context):
    await _by_id(update, context, do_reject)


async def cmd_gblock(update, context):
    await _by_id(update, context, do_block)


async def cmd_setpron(update: Update, context) -> None:
    p = await _owner_only(update, context)
    if not p:
        return
    raw = (update.effective_message.text or "").split(maxsplit=1)
    parts = [x.strip() for x in (raw[1] if len(raw) > 1 else "").split("|")]
    word = p.db.find_word(parts[0]) if parts and parts[0] else None
    if word is None or len(parts) < 2 or not parts[1]:
        await update.effective_message.reply_text("قالب: <code>/setpron eigenvalue | آیْگِنْوَلْیو</code>", parse_mode="HTML")
        return
    p.set_pron(word.term, parts[1])
    await update.effective_message.reply_text(f"🗣 تلفظ «{esc(word.term)}» ذخیره شد: {esc(parts[1])}", parse_mode="HTML")


async def cmd_cancel(update: Update, context) -> None:
    p = await _owner_only(update, context)
    if p:
        context.user_data.pop("op_await", None)
        context.user_data.pop("op_bc", None)
        await update.effective_message.reply_text("لغو شد.")


async def cmd_pronounce_fa(update: Update, context) -> None:
    """Runs before the normal /pronounce and adds the Persian pronunciation."""
    p = _panel(context)
    if p is None:
        return
    parts = (update.effective_message.text or "").split(maxsplit=1)
    word = p.db.find_word(parts[1]) if len(parts) > 1 else None
    pron = p.pron_for(word) if word else ""
    if pron:
        await update.effective_message.reply_text(f"🗣 تلفظ فارسی: {pron}")


async def on_text(update: Update, context) -> None:
    p = await _owner_only(update, context)
    if not p:
        return
    state = context.user_data.get("op_await")
    if not state:
        return
    msg, text = update.effective_message, (update.effective_message.text or "").strip()
    kind = state["kind"]
    if kind == "time":
        try:
            value = normalize_hhmm(text)
        except ValueError:
            await msg.reply_text("ساعت نامعتبر است. مثال: 20:30 (یا /cancel)")
            return
        p.db.update_chat(state["chat_id"], quiz_time=value)
        context.user_data.pop("op_await")
        await msg.reply_text(f"⏰ ساعت روی {fa_num(value)} تنظیم شد.", reply_markup=group_kb(p, state["chat_id"]))
    elif kind == "msg":
        context.user_data.pop("op_await")
        try:
            await context.bot.send_message(state["chat_id"], "📣 پیام از مدیر ربات:\n\n" + text)
            await msg.reply_text("ارسال شد ✅", reply_markup=group_kb(p, state["chat_id"]))
        except TelegramError as e:
            await msg.reply_text(f"ارسال نشد: {e}")
    elif kind == "bc":
        context.user_data.pop("op_await")
        context.user_data["op_bc"] = text
        n = len([c for c in p.raw_list_chats(True) if p.is_approved(c.chat_id)])
        kb = Markup([[Btn(f"✅ ارسال به {fa_num(n)} گروه", callback_data="op:bcc"), Btn("لغو", callback_data="op:home")]])
        await msg.reply_text("پیش‌نمایش:\n\n📣 پیام از مدیر ربات:\n\n" + text, reply_markup=kb)


async def _show(q, text: str, kb: Markup | None = None) -> None:
    try:
        await q.edit_message_text(text, parse_mode="HTML", reply_markup=kb, link_preview_options=engine.NO_PREVIEW)
    except BadRequest as e:
        if "not modified" not in str(e).lower():
            raise


async def on_callback(update: Update, context) -> None:
    q = update.callback_query
    p = _panel(context)
    chat = update.effective_chat
    if p is None or q.from_user.id not in p.owners or chat is None or chat.type != "private":
        await q.answer("⛔️ فقط مالک ربات", show_alert=True)
        return
    parts = q.data.split(":")
    act = parts[1]
    cid = int(parts[2]) if len(parts) > 2 and parts[2].lstrip("-").isdigit() else None
    bot = context.bot
    await q.answer()
    if act == "home":
        await _show(q, home_text(p), home_kb(p))
    elif act == "st":
        await _show(q, stats_text(p), Markup([[Btn("🏠 خانه", callback_data="op:home")]]))
    elif act == "gl":
        text, kb = list_view(p, parts[2], int(parts[3]))
        await _show(q, text, kb)
    elif act == "gv" and cid is not None:
        await _show(q, group_text(p, cid), group_kb(p, cid))
    elif act == "ap" and cid is not None:
        await do_approve(p, bot, cid)
        await _show(q, "✅ تأیید شد.\n\n" + group_text(p, cid), group_kb(p, cid))
    elif act == "rj" and cid is not None:
        await do_reject(p, bot, cid)
        await _show(q, "❌ رد شد.\n\n" + group_text(p, cid), group_kb(p, cid))
    elif act == "rv" and cid is not None:
        await do_reject(p, bot, cid, "revoked by owner")
        await _show(q, "⛔️ مجوز لغو شد.\n\n" + group_text(p, cid), group_kb(p, cid))
    elif act == "bl" and cid is not None:
        await do_block(p, bot, cid)
        await _show(q, "🚫 مسدود شد و ربات از گروه خارج شد.\n\n" + group_text(p, cid), group_kb(p, cid))
    elif act == "lv" and cid is not None:
        try:
            await bot.leave_chat(cid)
            note = "🚪 ربات از گروه خارج شد (مجوز تغییری نکرد)."
        except TelegramError as e:
            note = f"خروج ممکن نشد: {e}"
        await _show(q, note + "\n\n" + group_text(p, cid), group_kb(p, cid))
    elif act == "tg" and cid is not None:
        chat = p.db.get_chat(cid)
        if chat:
            p.db.update_chat(cid, enabled=0 if chat.enabled else 1)
        await _show(q, group_text(p, cid), group_kb(p, cid))
    elif act == "pn" and cid is not None:
        chat = p.db.get_chat(cid)
        now = engine.now_local(p.cfg)
        if not p.is_approved(cid):
            note = "این گروه مجوز فعال ندارد."
        elif chat is None:
            note = "این گروه هنوز /setup نشده."
        elif p.db.daily_poll_for_day(cid, now.date().isoformat()):
            note = "کوییز امروز قبلاً ارسال شده است."
        else:
            try:
                sent = await engine.send_daily(context.application, chat, now)
                note = "📤 کوییز ارسال شد." if sent else "واژه‌ای برای ارسال نبود."
            except TelegramError as e:
                note = f"ارسال نشد: {e}"
        await _show(q, note + "\n\n" + group_text(p, cid), group_kb(p, cid))
    elif act == "tm" and cid is not None:
        context.user_data["op_await"] = {"kind": "time", "chat_id": cid}
        await _show(q, "⏰ ساعت جدید را بفرستید (مثلاً 21:30) — لغو: /cancel")
    elif act == "ms" and cid is not None:
        context.user_data["op_await"] = {"kind": "msg", "chat_id": cid}
        await _show(q, "💬 متن پیام برای این گروه را بفرستید — لغو: /cancel")
    elif act == "bc":
        context.user_data["op_await"] = {"kind": "bc"}
        await _show(q, "📣 متن پیام همگانی (برای همه‌ی گروه‌های تأییدشده) را بفرستید — لغو: /cancel")
    elif act == "bcc":
        text = context.user_data.pop("op_bc", None)
        if not text:
            await _show(q, "متنی برای ارسال نیست.", Markup([[Btn("🏠 خانه", callback_data="op:home")]]))
            return
        ok = bad = 0
        for c in p.raw_list_chats(True):
            if not p.is_approved(c.chat_id):
                continue
            try:
                await bot.send_message(c.chat_id, "📣 پیام از مدیر ربات:\n\n" + text, message_thread_id=c.thread_id)
                ok += 1
            except TelegramError:
                bad += 1
        await _show(q, f"📣 ارسال شد: {fa_num(ok)} گروه موفق، {fa_num(bad)} ناموفق.",
                    Markup([[Btn("🏠 خانه", callback_data="op:home")]]))
    elif act == "set":
        on = p.require_approval
        kb = Markup([[Btn("🔓 خاموش کردن تأیید" if on else "🔒 روشن کردن تأیید", callback_data="op:sa")],
                     [Btn("🏠 خانه", callback_data="op:home")]])
        await _show(q, "⚙️ <b>تنظیمات</b>\n\nحالت تأیید گروه: " + ("روشن 🔒" if on else "خاموش 🔓") +
                    "\nروشن: هر گروه جدید باید تأیید شما را بگیرد.\nخاموش: همه‌ی گروه‌ها (به‌جز مسدودها) آزادند.", kb)
    elif act == "sa":
        p.set_setting("require_approval", "0" if p.require_approval else "1")
        if p.require_approval:
            p.adopt_existing_groups()
        await _show(q, home_text(p), home_kb(p))
    elif act == "ex":
        buf = io.StringIO()
        w = csv.writer(buf)
        w.writerow(["chat_id", "title", "status", "enabled", "quiz_time", "polls", "answers", "users", "requested_by"])
        for g in p.groups(None):
            c, s = p.db.get_chat(g["chat_id"]), p.group_stats(g["chat_id"])
            w.writerow([g["chat_id"], p.title_of(g["chat_id"]), g["status"], c.enabled if c else "",
                        c.quiz_time if c else "", s["polls"], s["answers"], s["users"], g["requested_by_name"]])
        data = io.BytesIO(("\ufeff" + buf.getvalue()).encode("utf-8"))
        data.name = "groups.csv"
        await bot.send_document(q.from_user.id, data, caption="📤 فهرست گروه‌ها")


# ---------------------------------------------------------------------------
# installation
# ---------------------------------------------------------------------------
def install(app) -> Panel | None:
    installed = app.bot_data.get("owner_panel")
    if installed is not None:
        return installed
    cfg = app.bot_data["cfg"]
    if not cfg.owner_ids:
        log.warning("owner_panel: OWNER_IDS is empty – the panel and the approval gate are DISABLED")
        return None
    p = Panel(app)
    app.bot_data["owner_panel"] = p

    # 1) scheduled jobs (daily quiz, weekly/monthly posts) only run for approved groups
    def approved_only(enabled_only: bool = True):
        return [c for c in p.raw_list_chats(enabled_only) if p.is_approved(c.chat_id)]
    p.db.list_chats = approved_only

    original_reveal_poll = _ORIGINALS.setdefault("reveal_poll", engine.reveal_poll)

    async def reveal_approved(application, poll, today=None):
        panel = application.bot_data.get("owner_panel")
        if panel is None or panel.is_approved(poll.chat_id):
            await original_reveal_poll(application, poll, today)

    engine.reveal_poll = reveal_approved

    # 2) Persian pronunciation inside poll explanations and answer posts
    #    (always wrap the *original* functions, so calling install() twice never stacks patches)
    original_explanation = _ORIGINALS.setdefault("explanation", quiz.build_explanation)

    def explanation_with_pron(word):
        pron = p.pron_for(word)
        if not pron:
            return original_explanation(word)
        text = f"✅ {word.term} = {word.fa}\n🗣 {pron}"
        if word.def_fa:
            text += f"\n{word.def_fa}"
        return clip(text, quiz.EXPL_LIMIT, max_newlines=2)
    quiz.build_explanation = explanation_with_pron

    original_reveal = _ORIGINALS.setdefault("reveal", texts.reveal_text)

    def reveal_with_pron(word, *args, **kwargs):
        text = original_reveal(word, *args, **kwargs)
        pron = p.pron_for(word)
        if not pron:
            return text
        lines = text.split("\n")
        marker = f"<b>{esc(word.term)}</b>"
        for i, line in enumerate(lines):
            if line.startswith(marker):
                lines.insert(i + 1, f"🗣 تلفظ: <b>{esc(pron)}</b>")
                break
        return "\n".join(lines)
    texts.reveal_text = reveal_with_pron

    # 3) handlers: gate first (-2), then the owner features (-1), before the bot's own handlers (0)
    app.add_handler(TypeHandler(Update, gate), group=-2)
    app.add_handler(ChatMemberHandler(on_join, ChatMemberHandler.MY_CHAT_MEMBER), group=-1)
    for name, fn in {"panel": cmd_panel, "groups": cmd_groups, "pending": cmd_pending, "gapprove": cmd_gapprove,
                     "grevoke": cmd_grevoke, "gblock": cmd_gblock, "setpron": cmd_setpron, "cancel": cmd_cancel,
                     "pronounce": cmd_pronounce_fa}.items():
        app.add_handler(CommandHandler(name, fn), group=-1)
    app.add_handler(CallbackQueryHandler(on_callback, pattern=r"^op:"), group=-1)
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND & filters.ChatType.PRIVATE, on_text), group=-1)
    log.info("owner_panel installed (%d owner(s), approval %s)", len(p.owners), "ON" if p.require_approval else "OFF")
    return p
