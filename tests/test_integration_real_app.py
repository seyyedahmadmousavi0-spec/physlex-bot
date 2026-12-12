"""Feed raw Telegram updates into a REAL python-telegram-bot Application (network calls are captured)."""
import asyncio
from types import SimpleNamespace

from telegram import Bot, Update, User

from physvocab.main import build_application
from tests.conftest import TZ

OWNER, GROUP, MEMBER = 777, -1001234567890, 55


def make_app(db, cfg):
    real = SimpleNamespace(**{**cfg.__dict__, "token": "123456:ABCdefGHIjklMNOpqrsTUVwxyz0123456789",
                              "owner_ids": frozenset({OWNER}), "proxy_url": None, "base_url": None})
    app = build_application(real, db)
    app.bot._bot_user = User(id=999, first_name="PhysBot", is_bot=True, username="physbot")
    return app


def msg_update(bot, text, uid, chat_type="supergroup", chat_id=GROUP, update_id=1):
    ent = [{"type": "bot_command", "offset": 0, "length": len(text.split()[0])}] if text.startswith("/") else []
    return Update.de_json({
        "update_id": update_id,
        "message": {"message_id": update_id, "date": 1765000000, "text": text, "entities": ent,
                    "chat": {"id": chat_id, "type": chat_type, "title": "Other Physics Group"},
                    "from": {"id": uid, "is_bot": False, "first_name": f"U{uid}"}}}, bot)


def test_gate_and_approval_flow_through_real_dispatcher(monkeypatch, db, cfg):
    sent = []

    async def fake_post(self, endpoint, data=None, **kw):
        data = dict(data or {})
        if endpoint == "sendMessage":
            sent.append((data["chat_id"], data["text"]))
            return {"message_id": 1, "date": 0, "chat": {"id": data["chat_id"], "type": "private"}, "text": data["text"]}
        if endpoint == "getChatMember":
            return {"status": "administrator", "user": {"id": data["user_id"], "is_bot": False, "first_name": "A"},
                    "can_be_edited": False, "is_anonymous": False, "can_manage_chat": True, "can_delete_messages": True,
                    "can_manage_video_chats": True, "can_restrict_members": True, "can_promote_members": True,
                    "can_change_info": True, "can_invite_users": True, "can_post_stories": True,
                    "can_edit_stories": True, "can_delete_stories": True}
        if endpoint == "getChat":
            return {"id": data["chat_id"], "type": "supergroup", "title": "Other Physics Group",
                    "permissions": {"can_send_polls": True}, "accent_color_id": 1, "max_reaction_count": 11}
        if endpoint == "getChatMemberCount":
            return 42
        if endpoint == "getMe":
            return {"id": 999, "is_bot": True, "first_name": "PhysBot", "username": "physbot"}
        if endpoint == "setMyCommands":
            return True
        raise AssertionError(f"unexpected API call {endpoint}")

    monkeypatch.setattr(Bot, "_post", fake_post)
    app = make_app(db, cfg)

    async def go():
        await app.initialize()
        # 1) a member of an unapproved group tries /setup -> blocked, owner notified
        await app.process_update(msg_update(app.bot, "/setup", MEMBER, update_id=1))
        assert db.get_chat(GROUP) is None
        assert any(c == OWNER and "Other Physics Group" in t for c, t in sent)
        assert any(c == GROUP and "تأیید" in t for c, t in sent)
        # 2) another command while pending: still blocked, nothing else happens
        before = len(sent)
        await app.process_update(msg_update(app.bot, "/help", MEMBER, update_id=2))
        assert len(sent) == before
        # 3) owner approves through the panel buttons (callback query update)
        q = Update.de_json({"update_id": 3, "callback_query": {
            "id": "1", "chat_instance": "x", "data": f"op:ap:{GROUP}",
            "from": {"id": OWNER, "is_bot": False, "first_name": "Owner"},
            "message": {"message_id": 9, "date": 0, "chat": {"id": OWNER, "type": "private"}, "text": "x"}}}, app.bot)

        async def answer(*a, **k): return True
        async def edit(*a, **k): return True
        monkeypatch.setattr(type(q.callback_query), "answer", lambda self, *a, **k: answer(), raising=False)
        monkeypatch.setattr(type(q.callback_query), "edit_message_text", lambda self, *a, **k: edit(), raising=False)
        await app.process_update(q)
        assert any(c == GROUP and "تأیید شد" in t for c, t in sent)
        # 4) now an admin of that group can /setup and the quiz scheduler serves the group
        await app.process_update(msg_update(app.bot, "/setup", MEMBER, update_id=4))
        assert db.get_chat(GROUP) is not None and db.get_chat(GROUP).enabled == 1
        assert any("فعال شد" in t for _c, t in sent)
        # 5) /pronounce adds the Persian line before the normal answer
        sent.clear()
        await app.process_update(msg_update(app.bot, "/pronounce eigenvalue", MEMBER, update_id=5))
        texts = [t for _c, t in sent]
        assert any("تلفظ فارسی" in t and "آیْگِنْوَلْیو" in t for t in texts)
        assert any("مقدار ویژه" in t and "wiktionary" in t for t in texts)

    async def main():
        try:
            await go()
        finally:
            await app.shutdown()

    asyncio.run(main())
