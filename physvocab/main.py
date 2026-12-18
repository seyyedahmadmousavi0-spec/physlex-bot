"""Entry point: ``python -m physvocab``."""
from __future__ import annotations

import logging

from telegram import BotCommand, BotCommandScopeAllChatAdministrators, BotCommandScopeDefault, Update
from telegram.ext import (Application, ApplicationBuilder, ChatMemberHandler, CommandHandler, PollAnswerHandler)

from . import engine, handlers
from .config import Config, load_config
from .db import DB
from .words import load_words_csv, validate_words

log = logging.getLogger("physvocab")

COMMAND_TABLE = {
    "start": handlers.cmd_start, "help": handlers.cmd_help, "categories": handlers.cmd_categories,
    "pronounce": handlers.cmd_pronounce, "word": handlers.cmd_word, "review": handlers.cmd_review,
    "top": handlers.cmd_top, "mystats": handlers.cmd_mystats, "suggest": handlers.cmd_suggest,
    "suggestions": handlers.cmd_suggestions, "approve": handlers.cmd_approve, "reject": handlers.cmd_reject,
    "setup": handlers.cmd_setup, "settings": handlers.cmd_settings, "settime": handlers.cmd_settime,
    "pause": handlers.cmd_pause, "resume": handlers.cmd_resume, "enable": handlers.cmd_enable,
    "disable": handlers.cmd_disable, "level": handlers.cmd_level, "preview": handlers.cmd_preview,
    "skip": handlers.cmd_skip, "setnext": handlers.cmd_setnext, "postnow": handlers.cmd_postnow,
    "revealnow": handlers.cmd_revealnow, "addword": handlers.cmd_addword, "delword": handlers.cmd_delword,
}


def load_vocabulary(db: DB, cfg: Config) -> int:
    words = load_words_csv(cfg.words_csv)
    errors, warnings = validate_words(words)
    for w in warnings:
        log.warning("words.csv: %s", w)
    if errors:
        for e in errors:
            log.error("words.csv: %s", e)
        raise SystemExit(f"{cfg.words_csv} has {len(errors)} error(s); run tools/validate_words.py")
    db.sync_builtin_words(words)
    return len(words)


async def post_init(app: Application) -> None:
    await app.bot.set_my_commands([BotCommand(c, d) for c, d in handlers.COMMANDS_USER],
                                  scope=BotCommandScopeDefault())
    await app.bot.set_my_commands([BotCommand(c, d) for c, d in handlers.COMMANDS_ADMIN],
                                  scope=BotCommandScopeAllChatAdministrators())
    me = await app.bot.get_me()
    log.info("Bot @%s is up", me.username)


def build_application(cfg: Config, db: DB) -> Application:
    builder = (ApplicationBuilder().token(cfg.token).post_init(post_init)
               .connect_timeout(20).read_timeout(30).write_timeout(30).pool_timeout(20)
               .get_updates_connect_timeout(20).get_updates_read_timeout(40))
    if cfg.proxy_url:
        builder = builder.proxy(cfg.proxy_url).get_updates_proxy(cfg.proxy_url)
    if cfg.base_url:
        builder = builder.base_url(cfg.base_url)
    app = builder.build()
    app.bot_data["db"] = db
    app.bot_data["cfg"] = cfg
    for name, fn in COMMAND_TABLE.items():
        app.add_handler(CommandHandler(name, fn))
    app.add_handler(PollAnswerHandler(handlers.on_poll_answer))
    app.add_handler(ChatMemberHandler(handlers.on_my_chat_member, ChatMemberHandler.MY_CHAT_MEMBER))
    app.add_error_handler(handlers.on_error)
    if app.job_queue is None:
        raise SystemExit("JobQueue is missing: install python-telegram-bot[job-queue]")
    app.job_queue.run_repeating(engine.tick, interval=30, first=5, name="tick")
    try:                                    # optional add-on: owner panel + group approval + Persian pronunciation
        from . import owner_panel
    except ImportError:
        owner_panel = None
    if owner_panel is not None:
        owner_panel.install(app)
    try:                                    # optional add-on: respond to admins only in groups
        from . import admin_gate
    except ImportError:
        admin_gate = None
    if admin_gate is not None:
        admin_gate.install(app)
    try:                                    # optional add-on: /setreveal (answer time per group)
        from . import reveal_time
    except ImportError:
        reveal_time = None
    if reveal_time is not None:
        reveal_time.install(app)
    return app


def main() -> None:
    cfg = load_config()
    logging.basicConfig(level=getattr(logging, cfg.log_level, logging.INFO),
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    try:                                    # optional add-on: restore/sync SQLite on ephemeral hosts
        from . import db_sync
    except ImportError:
        db_sync = None
    if db_sync is not None:
        db_sync.restore_if_missing(cfg.db_path)
    db = DB(cfg.db_path)
    n = load_vocabulary(db, cfg)
    log.info("Loaded %d words from %s", n, cfg.words_csv)
    app = build_application(cfg, db)
    sync_runner = db_sync.start(cfg.db_path) if db_sync is not None else None
    try:                                    # optional add-on: HTTP health check for cloud hosts
        from . import keepalive
    except ImportError:
        keepalive = None
    if keepalive is not None:
        keepalive.start()
    try:
        app.run_polling(allowed_updates=Update.ALL_TYPES)
    finally:
        if sync_runner is not None:
            sync_runner.stop_and_flush()


if __name__ == "__main__":
    main()
