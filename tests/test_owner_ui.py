import asyncio
from types import SimpleNamespace

import pytest
from telegram.ext import ApplicationHandlerStop

from physvocab import admin_gate, engine, owner_panel, owner_ui, reveal_time
from tests.conftest import FakeBot, TZ

OWNER = 777
OTHER = 12345


def run(c):
    return asyncio.run(c)


class Bot(FakeBot):
    def __init__(self):
        super().__init__()
        self.sent = []
        self.docs = []
        self.left = []

    async def send_message(self, chat_id, text, **kw):
        self.sent.append((chat_id, text, kw))
        self.messages.append((chat_id, text))
        return SimpleNamespace(message_id=len(self.sent))

    async def send_document(self, chat_id, doc, **kw):
        self.docs.append((chat_id, doc, kw))

    async def leave_chat(self, chat_id):
        self.left.append(chat_id)


@pytest.fixture
def full_app(app, db, cfg):
    app.bot = Bot()
    app.bot_data["cfg"] = SimpleNamespace(**{**cfg.__dict__, "owner_ids": frozenset({OWNER})})
    p = owner_panel.install(app)
    ag = admin_gate.install(app)
    rt = reveal_time.install(app)
    owner_ui.sync_runtime_prefs(p)
    return app, p, ag, rt


def make_msg_update(chat, uid, text, forward_user_id=None):
    replies = []

    async def reply_text(t, **kw):
        replies.append((t, kw))

    origin = SimpleNamespace(sender_user=SimpleNamespace(id=forward_user_id)) if forward_user_id else None
    msg = SimpleNamespace(text=text, reply_text=reply_text, forward_origin=origin, forward_from=None,
                          sender_chat=None, message_thread_id=None, is_topic_message=False)
    user = SimpleNamespace(id=uid, full_name=f"U{uid}", username=f"u{uid}", is_bot=False)
    return SimpleNamespace(effective_chat=chat, effective_user=user, effective_message=msg, message=msg), replies


def ctx(app, user_data=None):
    return SimpleNamespace(application=app, bot=app.bot, args=[], user_data=user_data if user_data is not None else {})


def cb(app, data, uid=OWNER, context=None):
    out = {}

    async def answer(text="", **k):
        out["answer"] = (text, k)

    async def edit(text, **k):
        out["text"], out["kb"] = text, k.get("reply_markup")

    q = SimpleNamespace(data=data, from_user=SimpleNamespace(id=uid, full_name=f"U{uid}", username=f"u{uid}"),
                        answer=answer, edit_message_text=edit)
    context = context or ctx(app)
    run(owner_ui.on_callback(SimpleNamespace(callback_query=q), context))
    return out, context


def test_owner_start_and_reply_keyboard(full_app):
    app, p, _ag, _rt = full_app
    # Owner in PV gets reply keyboard + inline home panel and stops generic /start
    upd, replies = make_msg_update(SimpleNamespace(id=OWNER, type="private"), OWNER, "/start")
    with pytest.raises(ApplicationHandlerStop):
        run(owner_ui.cmd_start_owner(upd, ctx(app)))
    assert len(replies) == 2
    assert replies[0][1]["reply_markup"] is owner_ui.MAIN_REPLY_KB
    assert "پنل مالک ربات" in replies[1][0]

    # Non-owner in PV is untouched
    upd2, replies2 = make_msg_update(SimpleNamespace(id=OTHER, type="private"), OTHER, "/start")
    run(owner_ui.cmd_start_owner(upd2, ctx(app)))
    assert replies2 == []

    # Reply keyboard menu opens Master Owner settings and clears pending prompt
    c = ctx(app, user_data={"op_await": {"kind": "bc"}})
    upd3, replies3 = make_msg_update(SimpleNamespace(id=OWNER, type="private"), OWNER, owner_ui.MENU_OWNER)
    run(owner_panel.on_text(upd3, c))
    assert "op_await" not in c.user_data
    assert "پنل تنظیمات مدیر اصلی" in replies3[0][0]


def test_group_full_settings_in_pv(full_app, db):
    app, p, ag, rt = full_app
    p.upsert_request(-100, "Physics Club", "supergroup", 5, "Ali")
    p.set_status(-100, "approved")

    # Remote /setup from PV
    out, _ = cb(app, "ou:gsetup:-100")
    assert db.get_chat(-100) is not None and "فعال‌سازی شد" in out["text"]

    # Preset quiz time
    out, _ = cb(app, "ou:gts:-100:2130")
    assert db.get_chat(-100).quiz_time == "21:30"

    # Reveal time delta (+120 min -> 23:30) and reset
    out, _ = cb(app, "ou:grd:-100:120")
    assert rt.get(-100) == "23:30"
    out, _ = cb(app, "ou:gr0:-100")
    assert rt.get(-100) is None

    # Categories toggle + last category protection
    cb(app, "ou:gct:-100:quantum")
    assert "quantum" not in db.get_chat(-100).category_set
    cb(app, "ou:gca:-100")
    assert db.get_chat(-100).categories == ""

    # Levels toggle
    cb(app, "ou:glt:-100:basic")
    assert "basic" not in db.get_chat(-100).level_set
    cb(app, "ou:gla:-100")
    assert db.get_chat(-100).levels == ""

    # Admin-only toggle
    before = ag.admin_only(-100)
    cb(app, "ou:gao:-100")
    assert ag.admin_only(-100) is (not before)


def test_group_quiz_controls_and_suggestions_in_pv(full_app, db):
    app, p, _ag, _rt = full_app
    db.upsert_chat(-100, "Physics", "supergroup", None, "20:00")
    p.adopt_existing_groups()

    # Preview in PV
    cb(app, "ou:qpv:-100")
    assert len(app.bot.polls) == 1 and app.bot.polls[0][0] == OWNER

    # Skip changes next word
    first_id = db.get_chat(-100).next_word_id
    cb(app, "ou:qsk:-100")
    assert db.get_chat(-100).next_word_id != first_id

    # Setnext via text search
    _, c = cb(app, "ou:qsn:-100")
    upd, replies = make_msg_update(SimpleNamespace(id=OWNER, type="private"), OWNER, "eigenvalue")
    run(owner_panel.on_text(upd, c))
    assert db.get_chat(-100).next_word_id == db.find_word("eigenvalue").id

    # Postnow & Revealnow from PV
    cb(app, "ou:qpn:-100")
    assert len(app.bot.polls) == 2 and app.bot.polls[1][0] == -100
    cb(app, "ou:qrv:-100")
    assert any(m[0] == -100 and "پاسخ" in m[1] for m in app.bot.sent)

    # Manual weekly summary from PV (claims event and skips duplicate)
    out_w, _ = cb(app, "ou:qwk:-100")
    assert "ارسال شد" in out_w["text"]
    assert any(m[0] == -100 and "مرور هفتگی" in m[1] for m in app.bot.sent)
    out_w2, _ = cb(app, "ou:qwk:-100")
    assert "قبلاً ارسال شده" in out_w2["text"]

    # Suggestions moderation from PV
    sid = db.add_suggestion(-100, 99, "Bremsstrahlung", "تابش ترمزی", "", "Deceleration radiation")
    cb(app, f"ou:sga:-100:{sid}:nuclear")
    assert db.find_word("Bremsstrahlung") is not None
    assert db.pending_suggestions(-100) == []


def test_words_and_master_owner_settings(full_app, db):
    app, p, ag, _rt = full_app
    old_pin = engine.PIN_QUIZ
    old_ao = ag.default
    try:
        # Add word via wizard
        _, c = cb(app, "ou:wa")
        upd, _ = make_msg_update(SimpleNamespace(id=OWNER, type="private"), OWNER, "Teston")
        run(owner_panel.on_text(upd, c))
        upd2, _ = make_msg_update(SimpleNamespace(id=OWNER, type="private"), OWNER, "تستون")
        run(owner_panel.on_text(upd2, c))
        cb(app, "ou:wac:quantum", context=c)
        cb(app, "ou:wal:advanced", context=c)
        cb(app, "ou:was", context=c)
        w = db.find_word("Teston")
        assert w is not None and w.category == "quantum" and w.level == "advanced"

        # Master owner toggles pin_quiz and admin_only_default
        cb(app, "ou:omp")
        assert engine.PIN_QUIZ is (not old_pin)
        cb(app, "ou:omg")
        assert ag.default is (not old_ao)

        # Add & remove co-owner via forwarded message
        _, c2 = cb(app, "ou:omoa")
        upd_fwd, _ = make_msg_update(SimpleNamespace(id=OWNER, type="private"), OWNER, "hi", forward_user_id=888)
        run(owner_panel.on_text(upd_fwd, c2))
        assert 888 in p.owners and 888 in ag.owners
        cb(app, "ou:omod:888")
        assert 888 not in p.owners
        # Cannot remove env owner
        out, _ = cb(app, f"ou:omod:{OWNER}")
        assert OWNER in p.owners and out["answer"][1].get("show_alert")

        # Non-owner blocked from ou:*
        out_block, _ = cb(app, "ou:om", uid=OTHER)
        assert out_block["answer"][1].get("show_alert")
    finally:
        engine.PIN_QUIZ = old_pin
        ag.default = old_ao
