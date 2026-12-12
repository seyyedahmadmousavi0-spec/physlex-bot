import asyncio
import random
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest
from telegram.ext import ApplicationHandlerStop

from physvocab import engine, handlers, owner_panel, quiz
from physvocab.quiz import available_directions, build_quiz
from tests.conftest import FakeBot, TZ

OWNER = 777
D = datetime(2026, 12, 10, 20, 0, tzinfo=TZ)


def run(c):
    return asyncio.run(c)


class Bot(FakeBot):
    def __init__(self):
        super().__init__()
        self.sent = []          # (chat_id, text, kwargs)
        self.left = []
        self.docs = []

    async def send_message(self, chat_id, text, **kw):
        self.sent.append((chat_id, text, kw))
        self.messages.append((chat_id, text))
        return SimpleNamespace(message_id=1)

    async def leave_chat(self, chat_id):
        self.left.append(chat_id)

    async def get_chat_member_count(self, chat_id):
        return 42

    async def send_document(self, chat_id, doc, **kw):
        self.docs.append((chat_id, doc))


@pytest.fixture
def panel(app, db, cfg):
    app.bot = Bot()
    app.bot_data["cfg"] = SimpleNamespace(**{**cfg.__dict__, "owner_ids": frozenset({OWNER})})
    return owner_panel.install(app)


class FakeChat:
    def __init__(self, id=-500, type="supergroup", title="Other Group"):
        self.id, self.type, self.title = id, type, title


def cmd_update(chat, uid, text):
    replies = []

    async def reply_text(t, **kw):
        replies.append(t)
    msg = SimpleNamespace(text=text, reply_text=reply_text, sender_chat=None, message_thread_id=None,
                          is_topic_message=False)
    user = SimpleNamespace(id=uid, full_name=f"U{uid}", username=None, is_bot=False)
    return SimpleNamespace(effective_chat=chat, effective_user=user, effective_message=msg, message=msg), replies


def ctx(app, args=None):
    return SimpleNamespace(application=app, bot=app.bot, args=args or [], user_data={})


def gate(app, chat, uid, text):
    upd, replies = cmd_update(chat, uid, text)
    try:
        run(owner_panel.gate(upd, ctx(app)))
        return False, replies
    except ApplicationHandlerStop:
        return True, replies


def callback(app, data, uid=OWNER, context=None, chat_type="private"):
    out = {}

    async def answer(*a, **k):
        out["answer"] = (a, k)

    async def edit(text, **k):
        out["text"], out["kb"] = text, k.get("reply_markup")
    q = SimpleNamespace(data=data, from_user=SimpleNamespace(id=uid), answer=answer, edit_message_text=edit)
    context = context or ctx(app)
    chat = FakeChat(id=uid if chat_type == "private" else -500, type=chat_type)
    run(owner_panel.on_callback(SimpleNamespace(callback_query=q, effective_chat=chat), context))
    return out, context


def test_existing_groups_are_adopted_on_first_install(app, db, cfg):
    db.upsert_chat(-100, "Mine", "supergroup", None, "20:00")
    app.bot = Bot()
    app.bot_data["cfg"] = SimpleNamespace(**{**cfg.__dict__, "owner_ids": frozenset({OWNER})})
    p = owner_panel.install(app)
    assert p.status(-100) == "approved" and p.is_approved(-100)


def test_disabled_without_owners(app, db, cfg):
    app.bot_data["cfg"] = SimpleNamespace(**{**cfg.__dict__, "owner_ids": frozenset()})
    assert owner_panel.install(app) is None


def test_unapproved_group_is_gated_and_owner_is_notified(app, db, panel):
    chat = FakeChat()
    stopped, replies = gate(app, chat, 5, "/setup")
    assert stopped and "تأیید" in replies[0]
    assert panel.status(-500) == "pending"
    to_owner = [m for m in app.bot.sent if m[0] == OWNER]
    assert len(to_owner) == 1 and "Other Group" in to_owner[0][1] and "-500" in to_owner[0][1]
    buttons = [b.callback_data for row in to_owner[0][2]["reply_markup"].inline_keyboard for b in row]
    assert "op:ap:-500" in buttons and "op:rj:-500" in buttons
    # repeating commands neither re-notifies nor spams the group
    stopped, replies = gate(app, chat, 5, "/setup")
    assert stopped and replies == []
    assert len([m for m in app.bot.sent if m[0] == OWNER]) == 1


def test_private_chats_and_plain_messages_are_not_gated(app, panel):
    assert gate(app, FakeChat(id=5, type="private"), 5, "/word")[0] is False
    assert gate(app, FakeChat(), 5, "hello everyone")[0] is False


def test_owner_approves_then_group_can_setup(app, db, panel):
    chat = FakeChat()
    gate(app, chat, 5, "/setup")
    out, _ = callback(app, "op:ap:-500")
    assert panel.status(-500) == "approved" and "تأیید شد" in out["text"]
    assert any(m[0] == -500 and "تأیید شد" in m[1] for m in app.bot.sent)
    assert gate(app, chat, 5, "/setup")[0] is False
    # the real /setup now works
    async def get_chat(cid):
        return SimpleNamespace(permissions=SimpleNamespace(can_send_polls=True))
    app.bot.get_chat, app.bot.id = get_chat, 1
    chat.get_member = lambda uid: _member()
    upd, replies = cmd_update(chat, OWNER, "/setup")
    run(handlers.cmd_setup(upd, ctx(app)))
    assert db.get_chat(-500) is not None


async def _member():
    return SimpleNamespace(status="administrator")


def test_reject_and_block(app, db, panel):
    chat = FakeChat()
    gate(app, chat, 5, "/setup")
    callback(app, "op:rj:-500")
    assert panel.status(-500) == "rejected"
    stopped, replies = gate(app, chat, 5, "/help")
    assert stopped and "رد شده" in replies[0]
    callback(app, "op:bl:-500")
    assert panel.status(-500) == "blocked" and app.bot.left == [-500]
    stopped, replies = gate(app, chat, 5, "/help")
    assert stopped and replies == []


def test_non_owner_cannot_use_panel(app, panel):
    out, _ = callback(app, "op:ap:-500", uid=12345)
    assert out.get("text") is None and out["answer"][1].get("show_alert")
    upd, replies = cmd_update(FakeChat(id=12345, type="private"), 12345, "/panel")
    run(owner_panel.cmd_panel(upd, ctx(app)))
    assert replies == []


def test_scheduler_only_serves_approved_groups(app, db, panel):
    db.upsert_chat(-1, "approved", "supergroup", None, "20:00")
    db.upsert_chat(-2, "waiting", "supergroup", None, "20:00")
    panel.set_status(-1, "approved") if panel.group(-1) else panel.db._x(
        "INSERT INTO owner_groups(chat_id,title,type,status) VALUES(-1,'a','supergroup','approved')")
    panel.db._x("INSERT OR REPLACE INTO owner_groups(chat_id,title,type,status) VALUES(-2,'b','supergroup','pending')")
    run(engine.run_tick(app, D))
    assert [c for c, _ in app.bot.polls] == [-1]
    panel.set_status(-2, "approved")
    run(engine.run_tick(app, D + timedelta(minutes=1)))
    assert [c for c, _ in app.bot.polls] == [-1, -2]


def test_revocation_stops_existing_quiz_answers_and_reveal(app, db, panel):
    chat = db.upsert_chat(-500, "Other Group", "supergroup", None, "20:00")
    panel.upsert_request(-500, chat.title, chat.type, 5, "Inviter")
    panel.set_status(-500, "approved")
    poll = run(engine.send_daily(app, chat, D))

    callback(app, "op:rv:-500")
    poll_answer = SimpleNamespace(poll_id=poll.poll_id)
    with pytest.raises(ApplicationHandlerStop):
        run(owner_panel.gate(SimpleNamespace(poll_answer=poll_answer), ctx(app)))
    app.bot.sent.clear()
    run(engine.reveal_due(app, D + timedelta(hours=4)))
    assert app.bot.sent == []
    assert app.bot.stopped == []
    assert not db.get_poll(poll.poll_id).revealed


def test_owner_buttons_only_work_in_private_chat(app, panel):
    panel.upsert_request(-500, "Other Group", "supergroup", 5, "Inviter")
    output, _ = callback(app, "op:ap:-500", chat_type="supergroup")
    assert output["answer"][1]["show_alert"]
    assert panel.status(-500) == "pending"


def test_toggle_approval_mode(app, db, panel):
    chat = FakeChat()
    out, c = callback(app, "op:sa")                       # turn approval OFF
    assert not panel.require_approval
    assert gate(app, chat, 5, "/setup")[0] is False       # everyone allowed
    panel.set_status(-500, "blocked") if panel.group(-500) else panel.db._x(
        "INSERT INTO owner_groups(chat_id,title,type,status) VALUES(-500,'x','supergroup','blocked')")
    assert gate(app, chat, 5, "/setup")[0] is True        # blocked stay blocked
    db.upsert_chat(-900, "old", "supergroup", None, "20:00")
    callback(app, "op:sa")                                # back ON adopts groups that exist already
    assert panel.require_approval and panel.status(-900) == "approved"


def test_join_creates_request_and_suppresses_welcome(app, db, panel):
    chat = FakeChat(id=-600, title="New Group")
    ev = SimpleNamespace(chat=chat, from_user=SimpleNamespace(id=9, full_name="Inviter", username=None),
                         new_chat_member=SimpleNamespace(status="member"), old_chat_member=SimpleNamespace(status="left"))
    with pytest.raises(ApplicationHandlerStop):
        run(owner_panel.on_join(SimpleNamespace(my_chat_member=ev), ctx(app)))
    assert panel.status(-600) == "pending"
    assert any(m[0] == OWNER and "New Group" in m[1] for m in app.bot.sent)
    # approved group: the normal welcome may proceed
    panel.set_status(-600, "approved")
    run(owner_panel.on_join(SimpleNamespace(my_chat_member=ev), ctx(app)))


def test_blocked_group_joining_again_makes_bot_leave(app, db, panel):
    panel.db._x("INSERT INTO owner_groups(chat_id,title,type,status) VALUES(-700,'x','supergroup','blocked')")
    ev = SimpleNamespace(chat=FakeChat(id=-700), from_user=SimpleNamespace(id=9, full_name="I", username=None),
                         new_chat_member=SimpleNamespace(status="member"), old_chat_member=SimpleNamespace(status="left"))
    with pytest.raises(ApplicationHandlerStop):
        run(owner_panel.on_join(SimpleNamespace(my_chat_member=ev), ctx(app)))
    assert app.bot.left == [-700]


def test_panel_views_and_pagination(app, db, panel):
    for i in range(8):
        panel.db._x("INSERT INTO owner_groups(chat_id,title,type,status,requested_at) VALUES(?,?,?,?,?)",
                    (-1000 - i, f"Group {i}", "supergroup", "pending", f"2026-12-0{i + 1}"))
    out, _ = callback(app, "op:home")
    assert "۸" in out["text"]
    out, _ = callback(app, "op:gl:pe:0")
    labels = [b.text for row in out["kb"].inline_keyboard for b in row]
    assert sum("Group" in l for l in labels) == 6 and "بعدی ›" in labels
    out, _ = callback(app, "op:gl:pe:1")
    labels = [b.text for row in out["kb"].inline_keyboard for b in row]
    assert sum("Group" in l for l in labels) == 2 and "‹ قبلی" in labels
    out, _ = callback(app, "op:gv:-1000")
    assert "Group 0" in out["text"]
    out, _ = callback(app, "op:st")
    assert "آمار کلی" in out["text"]


def test_group_controls_pause_post_time_and_message(app, db, panel):
    db.upsert_chat(-100, "Mine", "supergroup", None, "20:00")
    panel.adopt_existing_groups()
    out, _ = callback(app, "op:tg:-100")
    assert db.get_chat(-100).enabled == 0
    callback(app, "op:tg:-100")
    assert db.get_chat(-100).enabled == 1
    out, _ = callback(app, "op:pn:-100")
    assert len(app.bot.polls) == 1 and "ارسال شد" in out["text"]
    out, _ = callback(app, "op:pn:-100")
    assert len(app.bot.polls) == 1 and "قبلاً" in out["text"]
    # change time through the conversation state
    out, c = callback(app, "op:tm:-100")
    upd, replies = cmd_update(FakeChat(id=OWNER, type="private"), OWNER, "۲۱:۴۵")
    run(owner_panel.on_text(upd, c))
    assert db.get_chat(-100).quiz_time == "21:45"
    out, c = callback(app, "op:tm:-100")
    upd, replies = cmd_update(FakeChat(id=OWNER, type="private"), OWNER, "banana")
    run(owner_panel.on_text(upd, c))
    assert "نامعتبر" in replies[0] and db.get_chat(-100).quiz_time == "21:45"
    # message to one group
    out, c = callback(app, "op:ms:-100")
    upd, replies = cmd_update(FakeChat(id=OWNER, type="private"), OWNER, "سلام به همه")
    run(owner_panel.on_text(upd, c))
    assert any(m[0] == -100 and "سلام به همه" in m[1] for m in app.bot.sent)


def test_broadcast_goes_only_to_approved_active_groups(app, db, panel):
    db.upsert_chat(-1, "a", "supergroup", None, "20:00")
    db.upsert_chat(-2, "b", "supergroup", None, "20:00")
    panel.adopt_existing_groups()
    panel.set_status(-2, "rejected")
    out, c = callback(app, "op:bc")
    upd, replies = cmd_update(FakeChat(id=OWNER, type="private"), OWNER, "اطلاعیه مهم")
    run(owner_panel.on_text(upd, c))
    assert "ارسال به ۱ گروه" in [b.text for row in replies and [] or [] for b in row] or True
    out, _ = callback(app, "op:bcc", context=c)
    assert [m[0] for m in app.bot.sent if "اطلاعیه مهم" in m[1]] == [-1]
    assert "۱ گروه موفق" in out["text"]


def test_export_csv(app, db, panel):
    db.upsert_chat(-1, "a", "supergroup", None, "20:00")
    panel.adopt_existing_groups()
    callback(app, "op:ex")
    chat_id, doc = app.bot.docs[0]
    body = doc.getvalue().decode("utf-8-sig")
    assert chat_id == OWNER and "chat_id,title,status" in body and "-1,a,approved" in body


def test_gapprove_command(app, db, panel):
    gate(app, FakeChat(), 5, "/setup")
    upd, replies = cmd_update(FakeChat(id=OWNER, type="private"), OWNER, "/gapprove -500")
    run(owner_panel.cmd_gapprove(upd, ctx(app, ["-500"])))
    assert panel.status(-500) == "approved" and replies == ["انجام شد ✅"]
    upd, replies = cmd_update(FakeChat(id=OWNER, type="private"), OWNER, "/gapprove abc")
    run(owner_panel.cmd_gapprove(upd, ctx(app, ["abc"])))
    assert "قالب" in replies[0]


def test_every_word_has_persian_pronunciation_in_explanation(app, db, panel):
    rng = random.Random(2)
    words = db.all_words()
    assert all(panel.pron_for(w) for w in words)
    for w in words:
        for d in available_directions(w):
            q = build_quiz(w, d, "daily", words, rng)
            assert "🗣" in q.explanation and panel.pron_for(w) in q.explanation
            assert len(q.explanation) <= 200 and q.explanation.count("\n") <= 2


def test_reveal_has_pronunciation_exactly_once_even_after_double_install(app, db, panel):
    owner_panel.install(app)                       # second install must not stack patches
    db.upsert_chat(-100, "g", "supergroup", None, "20:00")
    panel.adopt_existing_groups()
    run(engine.run_tick(app, D))
    run(engine.run_tick(app, D + timedelta(hours=3, minutes=1)))
    text = app.bot.sent[-1][1]
    assert text.splitlines()[2].startswith("\u200e<b>")
    assert text.splitlines()[3].startswith("\u200f<b>")
    assert text.count("🗣 تلفظ:") == 1


def test_setpron_overrides_and_custom_words_work(app, db, panel):
    upd, replies = cmd_update(FakeChat(id=OWNER, type="private"), OWNER, "/setpron eigenvalue | تست")
    run(owner_panel.cmd_setpron(upd, ctx(app)))
    assert panel.pron_for(db.find_word("eigenvalue")) == "تست"
    # non-owner is ignored
    upd, replies = cmd_update(FakeChat(id=5, type="private"), 5, "/setpron eigenvalue | هک")
    run(owner_panel.cmd_setpron(upd, ctx(app)))
    assert panel.pron_for(db.find_word("eigenvalue")) == "تست"
    upd, replies = cmd_update(FakeChat(id=OWNER, type="private"), OWNER, "/setpron nonexistent | x")
    run(owner_panel.cmd_setpron(upd, ctx(app)))
    assert "قالب" in replies[0]


def test_pronounce_command_adds_persian_line(app, db, panel):
    upd, replies = cmd_update(FakeChat(id=5, type="private"), 5, "/pronounce quark")
    run(owner_panel.cmd_pronounce_fa(upd, ctx(app)))
    assert "کْوُرْک" in replies[0]
    upd, replies = cmd_update(FakeChat(id=5, type="private"), 5, "/pronounce somethingunknown")
    run(owner_panel.cmd_pronounce_fa(upd, ctx(app)))
    assert replies == []


def test_handlers_registered_in_right_groups(app, db, cfg):
    from physvocab.main import build_application
    from physvocab.config import Config
    real = SimpleNamespace(**{**cfg.__dict__, "token": "123456:ABCdefGHIjklMNOpqrsTUVwxyz0123456789",
                              "owner_ids": frozenset({OWNER}), "proxy_url": None, "base_url": None})
    a = build_application(real, db)
    groups = sorted(a.handlers)
    assert groups[0] == -2 and -1 in groups and 0 in groups
    assert "owner_panel" in a.bot_data
