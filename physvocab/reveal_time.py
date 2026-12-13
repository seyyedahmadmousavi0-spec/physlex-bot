"""/setreveal: let a group admin choose, per group, the clock time at which the answer is published.

Drop-in add-on: install(app) is called from main.py.  Groups without a setting keep using
REVEAL_AFTER_MINUTES from .env.
"""
from __future__ import annotations

import logging

from telegram import Update
from telegram.ext import CommandHandler

from . import engine, handlers, texts
from .config import normalize_hhmm, parse_hhmm
from .textutil import fa_num

log = logging.getLogger(__name__)
GROUP_TYPES = {"group", "supergroup"}
SCHEMA = "CREATE TABLE IF NOT EXISTS chat_reveal(chat_id INTEGER PRIMARY KEY, clock TEXT NOT NULL);"


class RevealTime:
    def __init__(self, db):
        self.db = db
        db.conn.executescript(SCHEMA)
        db.conn.commit()

    def get(self, chat_id: int) -> str | None:
        r = self.db._q("SELECT clock FROM chat_reveal WHERE chat_id=?", (chat_id,))
        return r[0]["clock"] if r else None

    def set(self, chat_id: int, clock: str) -> None:
        self.db._x("INSERT INTO chat_reveal(chat_id,clock) VALUES(?,?) "
                   "ON CONFLICT(chat_id) DO UPDATE SET clock=excluded.clock", (chat_id, clock))

    def clear(self, chat_id: int) -> None:
        self.db._x("DELETE FROM chat_reveal WHERE chat_id=?", (chat_id,))


async def cmd_setreveal(update: Update, context) -> None:
    app = context.application
    rt: RevealTime = app.bot_data["reveal_time"]
    db, cfg = app.bot_data["db"], app.bot_data["cfg"]
    chat, msg = update.effective_chat, update.effective_message
    if chat.type not in GROUP_TYPES:
        await msg.reply_text("این دستور فقط داخل گروه کار می‌کند.")
        return
    if not await handlers.is_admin(update, context):
        await msg.reply_text("⛔️ این دستور فقط برای مدیران گروه است.")
        return
    row = db.get_chat(chat.id)
    if row is None:
        await msg.reply_text("ابتدا دستور /setup را بزنید.")
        return
    arg = " ".join(context.args or []).strip()

    def status() -> str:
        return texts.reveal_line(row.quiz_time, engine.reveal_minutes(cfg, chat.id, row.quiz_time))

    if not arg:
        await msg.reply_text(f"{status()}\n\nتغییر: /setreveal 23:00\nبرگشت به پیش‌فرض: /setreveal default")
        return
    if arg.lower() in {"default", "reset", "پیش‌فرض", "پیشفرض"}:
        rt.clear(chat.id)
        await msg.reply_text(f"↩️ به مقدار پیش‌فرض برگشت.\n{status()}")
        return
    try:
        clock = normalize_hhmm(arg)
    except ValueError:
        await msg.reply_text("ساعت نامعتبر است. مثال: /setreveal 23:00 (ساعت ۲۴ساعته به وقت تهران)")
        return
    (rh, rm), (qh, qm) = parse_hhmm(clock), parse_hhmm(row.quiz_time)
    if (rh, rm) == (qh, qm):
        await msg.reply_text("ساعت انتشار پاسخ باید با ساعت ارسال کوییز فرق داشته باشد.")
        return
    rt.set(chat.id, clock)
    text = f"✅ ساعت انتشار پاسخ روی {fa_num(clock)} تنظیم شد.\n{status()}"
    if (rh, rm) < (qh, qm):
        text += ("\n\n⚠️ این ساعت از ساعت کوییز زودتر است، پس پاسخ فردا منتشر می‌شود. "
                 "اگر پاسخ جمعه‌شب بعد از نیمه‌شب بیاید، مرور هفتگی همان هفته ارسال نمی‌شود.")
    await msg.reply_text(text)


def install(app) -> RevealTime:
    rt = RevealTime(app.bot_data["db"])
    app.bot_data["reveal_time"] = rt
    engine.REVEAL_CLOCK_FOR = rt.get
    app.add_handler(CommandHandler("setreveal", cmd_setreveal), group=-1)
    log.info("reveal_time installed")
    return rt
