"""Admin-only mode (drop-in add-on).

In groups the bot answers commands ONLY when they come from a group admin (or an owner from OWNER_IDS).
A command from anybody else is dropped silently: no reply, no notification, nothing is executed.

Not affected: voting in the quizzes (that is not a command), private chats with the bot, and every
non-command message.  Install with ``admin_gate.install(app)`` (see ADMIN_GATE.md).
"""
from __future__ import annotations

import logging
import os
import time

from telegram import Update
from telegram.error import TelegramError
from telegram.ext import ApplicationHandlerStop, CommandHandler, TypeHandler

log = logging.getLogger(__name__)

GROUP_TYPES = {"group", "supergroup"}
ANON_ADMIN_ID = 1087968824          # "GroupAnonymousBot": what an anonymous admin looks like to bots
CACHE_TTL_S = 60                    # admin list is re-read at most once a minute per group

SCHEMA = """
CREATE TABLE IF NOT EXISTS admin_gate_chats(chat_id INTEGER PRIMARY KEY, admin_only INTEGER NOT NULL);
"""


def is_command(message) -> bool:
    text = getattr(message, "text", None) or ""
    if not text.startswith("/"):
        return False
    ents = getattr(message, "entities", None) or ()
    return any(e.type == "bot_command" and e.offset == 0 for e in ents) or not ents


class AdminGate:
    def __init__(self, app):
        self.db = app.bot_data["db"]
        self.owners = set(app.bot_data["cfg"].owner_ids)
        self.default = os.getenv("ADMIN_ONLY_DEFAULT", "1").strip() not in {"0", "false", "no"}
        self.db.conn.executescript(SCHEMA)
        self.db.conn.commit()
        self.cache: dict = {}                         # chat_id -> (expires_at, {user ids})

    # -- per-group switch --------------------------------------------------
    def admin_only(self, chat_id: int) -> bool:
        r = self.db._q("SELECT admin_only FROM admin_gate_chats WHERE chat_id=?", (chat_id,))
        return bool(r[0]["admin_only"]) if r else self.default

    def set_admin_only(self, chat_id: int, value: bool) -> None:
        self.db._x("INSERT INTO admin_gate_chats(chat_id,admin_only) VALUES(?,?) "
                   "ON CONFLICT(chat_id) DO UPDATE SET admin_only=excluded.admin_only", (chat_id, int(value)))

    # -- who is an admin ---------------------------------------------------
    async def admin_ids(self, bot, chat_id: int) -> set | None:
        """Ids of the group's admins (creator included); None when they cannot be determined."""
        now = time.monotonic()
        hit = self.cache.get(chat_id)
        if hit and hit[0] > now:
            return hit[1]
        try:
            members = await bot.get_chat_administrators(chat_id)
        except TelegramError as e:
            log.warning("cannot read the admin list of %s: %s", chat_id, e)
            return hit[1] if hit else None            # a slightly stale list beats no list
        ids = {m.user.id for m in members}
        self.cache[chat_id] = (now + CACHE_TTL_S, ids)
        return ids

    async def sender_is_admin(self, update: Update, context) -> bool:
        user, chat, msg = update.effective_user, update.effective_chat, update.effective_message
        if user is None or chat is None:
            return False
        if user.id in self.owners:
            return True
        if msg is not None and msg.sender_chat is not None and msg.sender_chat.id == chat.id:
            return True                                # an anonymous admin writing "as the group"
        if user.id == ANON_ADMIN_ID:
            return True
        ids = await self.admin_ids(context.bot, chat.id)
        return ids is not None and user.id in ids      # unknown -> treated as "not an admin"


def _gate_of(context) -> AdminGate | None:
    return context.application.bot_data.get("admin_gate")


async def gate(update: Update, context) -> None:
    """Runs before every other handler; swallows group commands sent by non-admins."""
    g = _gate_of(context)
    chat, msg = update.effective_chat, update.message
    if g is None or chat is None or msg is None or chat.type not in GROUP_TYPES:
        return
    if not is_command(msg) or not g.admin_only(chat.id):
        return
    if await g.sender_is_admin(update, context):
        return
    log.debug("ignored command %r from non-admin %s in %s", (msg.text or "")[:30],
              update.effective_user.id if update.effective_user else None, chat.id)
    raise ApplicationHandlerStop


async def cmd_adminonly(update: Update, context) -> None:
    g = _gate_of(context)
    chat, msg = update.effective_chat, update.effective_message
    if chat.type not in GROUP_TYPES:
        await msg.reply_text("این دستور فقط داخل گروه کار می‌کند.")
        return
    if not await g.sender_is_admin(update, context):        # matters when the mode is OFF (nobody was filtered)
        await msg.reply_text("⛔️ این دستور فقط برای مدیران گروه است.")
        return
    arg = ((context.args or [""])[0]).lower()
    if arg in {"on", "1", "روشن", "فعال"}:
        g.set_admin_only(chat.id, True)
    elif arg in {"off", "0", "خاموش", "غیرفعال"}:
        g.set_admin_only(chat.id, False)
    elif arg:
        await msg.reply_text("قالب: /adminonly on  یا  /adminonly off")
        return
    state = g.admin_only(chat.id)
    await msg.reply_text(
        "🔒 حالت «فقط مدیران» روشن است: ربات فقط به دستورهای مدیران جواب می‌دهد و به بقیه هیچ پاسخی نمی‌دهد."
        if state else
        "🔓 حالت «فقط مدیران» خاموش است: همه می‌توانند دستورهای عمومی را بزنند (دستورهای مدیریتی همچنان فقط برای مدیران).")


def install(app) -> AdminGate:
    g = AdminGate(app)
    app.bot_data["admin_gate"] = g
    app.add_handler(TypeHandler(Update, gate), group=-3)             # before the approval gate (-2)
    app.add_handler(CommandHandler("adminonly", cmd_adminonly), group=-1)
    log.info("admin_gate installed (default: %s)", "admin-only" if g.default else "open")
    return g
