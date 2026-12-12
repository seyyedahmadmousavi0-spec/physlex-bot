import asyncio
from datetime import datetime
from types import SimpleNamespace

import pytest

from physvocab import engine, handlers
from tests.conftest import FakeBot, TZ


def run(c):
    return asyncio.run(c)


class FakeChat:
    def __init__(self, id=-100, type="supergroup", admins=()):
        self.id, self.type, self.title, self.admins = id, type, "Physics", set(admins)

    async def get_member(self, uid):
        return SimpleNamespace(status="administrator" if uid in self.admins else "member")


class Ctx:
    def __init__(self, app, args=None):
        self.application, self.bot, self.args = app, app.bot, args or []


class Replies(list):
    pass


def make_update(chat, uid, text, name="User", thread=None):
    replies = Replies()

    async def reply_text(t, **kw):
        replies.append(t)

    async def reply_audio(*a, **kw):
        replies.append("<audio>")

    msg = SimpleNamespace(text=text, reply_text=reply_text, reply_audio=reply_audio, sender_chat=None,
                          message_thread_id=thread, is_topic_message=bool(thread))
    user = SimpleNamespace(id=uid, full_name=name, username=None, is_bot=False)
    return SimpleNamespace(effective_chat=chat, effective_user=user, effective_message=msg), replies


def call(fn, app, chat, uid, text, **kw):
    upd, replies = make_update(chat, uid, text, **{k: v for k, v in kw.items() if k in ("name", "thread")})
    parts = text.split()
    run(fn(upd, Ctx(app, parts[1:])))
    return replies


@pytest.fixture
def chat():
    return FakeChat(admins={1})


@pytest.fixture(autouse=True)
def bot_extras(app):
    async def get_chat(cid):
        return SimpleNamespace(permissions=SimpleNamespace(can_send_polls=True))
    app.bot.get_chat = get_chat
    app.bot.id = 999


def test_setup_requires_admin(app, db, chat):
    r = call(handlers.cmd_setup, app, chat, 2, "/setup")
    assert "مدیران" in r[0] and db.get_chat(-100) is None
    r = call(handlers.cmd_setup, app, chat, 1, "/setup", thread=77)
    assert "فعال شد" in r[0] and "۲۰:۰۰" in r[0]
    assert db.get_chat(-100).thread_id == 77


def test_admin_commands_need_setup_first(app, db, chat):
    r = call(handlers.cmd_settime, app, chat, 1, "/settime 21:00")
    assert "/setup" in r[0]


def test_settime_accepts_persian_digits_and_rejects_garbage(app, db, chat):
    call(handlers.cmd_setup, app, chat, 1, "/setup")
    r = call(handlers.cmd_settime, app, chat, 1, "/settime ۲۱:۳۰")
    assert db.get_chat(-100).quiz_time == "21:30"
    r = call(handlers.cmd_settime, app, chat, 1, "/settime 25:99")
    assert "قالب" in r[0] and db.get_chat(-100).quiz_time == "21:30"


def test_enable_disable_categories_and_level(app, db, chat):
    call(handlers.cmd_setup, app, chat, 1, "/setup")
    call(handlers.cmd_disable, app, chat, 1, "/disable quantum")
    assert "quantum" not in db.get_chat(-100).category_set
    assert len(db.get_chat(-100).category_set) == 9
    call(handlers.cmd_disable, app, chat, 1, "/disable مکانیک کلاسیک")
    assert len(db.get_chat(-100).category_set) == 8
    call(handlers.cmd_enable, app, chat, 1, "/enable all")
    assert db.get_chat(-100).categories == ""
    r = call(handlers.cmd_disable, app, chat, 1, "/disable bogus")
    assert "نامعتبر" in r[0]
    call(handlers.cmd_level, app, chat, 1, "/level advanced intermediate")
    assert db.get_chat(-100).levels == "intermediate;advanced"
    call(handlers.cmd_level, app, chat, 1, "/level all")
    assert db.get_chat(-100).levels == ""
    # filtered chat only gets matching words
    call(handlers.cmd_disable, app, chat, 1, "/disable all")


def test_addword_delword_roundtrip(app, db, chat):
    r = call(handlers.cmd_addword, app, chat, 1,
             "/addword Bremsstrahlung | تابش ترمزی | nuclear | advanced | Radiation emitted when a charged particle decelerates. | تابش حاصل از کند شدن ذره‌ی باردار | X-ray tubes rely on it.")
    assert "اضافه شد" in r[0]
    w = db.find_word("bremsstrahlung")
    assert w.source == "custom" and w.category == "nuclear" and w.level == "advanced"
    r = call(handlers.cmd_addword, app, chat, 1, "/addword Bremsstrahlung | تابش ترمزی | nuclear")
    assert "از قبل" in r[0]
    r = call(handlers.cmd_addword, app, chat, 1, "/addword Foo | فو | notacategory")
    assert "نامعتبر" in r[0]
    call(handlers.cmd_delword, app, chat, 1, "/delword تابش ترمزی")
    assert db.find_word("bremsstrahlung") is None
    # a custom word participates in quizzes
    from physvocab.quiz import build_quiz
    import random
    db.add_custom_word(w.__class__(**{**w.__dict__, "id": "c-x2", "term": "Foo2", "fa": "فو۲"}))
    q = build_quiz(db.get_word("c-x2"), "en2fa", "daily", db.all_words(), random.Random(1))
    assert len(q.options) == 4


def test_addword_requires_admin(app, db, chat):
    r = call(handlers.cmd_addword, app, chat, 2, "/addword A | ب | nuclear")
    assert "مدیران" in r[0]


def test_suggest_approve_reject(app, db, chat):
    call(handlers.cmd_setup, app, chat, 1, "/setup")
    r = call(handlers.cmd_suggest, app, chat, 5, "/suggest Bremsstrahlung | تابش ترمزی | هسته‌ای | Radiation from deceleration.")
    assert "ثبت شد" in r[0]
    r = call(handlers.cmd_suggest, app, chat, 5, "/suggest eigenvalue | مقدار ویژه")
    assert "از قبل" in r[0]
    r = call(handlers.cmd_suggestions, app, chat, 1, "/suggestions")
    assert "Bremsstrahlung" in r[0]
    r = call(handlers.cmd_approve, app, chat, 2, "/approve 1")
    assert "مدیران" in r[0]
    r = call(handlers.cmd_approve, app, chat, 1, "/approve 1")
    assert "اضافه شد" in r[0] and db.find_word("Bremsstrahlung").category == "nuclear"
    call(handlers.cmd_suggest, app, chat, 5, "/suggest Foo | فو")
    r = call(handlers.cmd_approve, app, chat, 1, "/approve 2")
    assert "شاخه" in r[0]                       # missing category must be supplied
    r = call(handlers.cmd_reject, app, chat, 1, "/reject 2")
    assert "رد شد" in r[0]
    assert db.pending_suggestions(-100) == []


def test_suggest_limit_per_user(app, db, chat):
    call(handlers.cmd_setup, app, chat, 1, "/setup")
    for i in range(6):
        r = call(handlers.cmd_suggest, app, chat, 5, f"/suggest Term{i} | معادل{i}")
    assert "صبر" in r[0]


def test_word_practice_and_cooldown(app, db, chat):
    r = call(handlers.cmd_word, app, chat, 3, "/word")
    assert r == [] and len(app.bot.polls) == 1
    poll_id = "poll101"
    assert db.get_poll(poll_id).kind == "practice"
    r = call(handlers.cmd_word, app, chat, 3, "/word")
    assert "ثانیه" in r[0] and len(app.bot.polls) == 1
    r = call(handlers.cmd_word, app, chat, 4, "/word")
    assert "صبر" in r[0]                         # chat level cooldown


def test_poll_answer_handler_and_scoring_ignores_practice(app, db, chat):
    call(handlers.cmd_word, app, chat, 3, "/word")
    p = db.get_poll("poll101")

    def pa(uid, idx, bot=False):
        return SimpleNamespace(poll_answer=SimpleNamespace(
            poll_id="poll101", option_ids=[idx],
            user=SimpleNamespace(id=uid, full_name=f"U{uid}", username=None, is_bot=bot)))
    run(handlers.on_poll_answer(pa(10, p.correct_idx), Ctx(app)))
    run(handlers.on_poll_answer(pa(10, 0), Ctx(app)))                 # duplicate answer ignored
    run(handlers.on_poll_answer(pa(11, p.correct_idx, bot=True), Ctx(app)))
    run(handlers.on_poll_answer(SimpleNamespace(poll_answer=SimpleNamespace(
        poll_id="nope", option_ids=[0], user=SimpleNamespace(id=1, full_name="x", username=None, is_bot=False))),
        Ctx(app)))
    assert len(db.answers_for_poll("poll101")) == 1
    assert db.leaderboard(-100, "0000-01-01", "9999-12-31") == []     # practice is not scored


def test_review_command_uses_personal_mistakes(app, db, chat):
    r = call(handlers.cmd_review, app, chat, 3, "/review")
    assert "غلط ثبت‌شده‌ای" in r[0]
    # a wrong answer on a daily quiz
    db.upsert_chat(-100, "g", "supergroup", None, "20:00")
    run(engine.send_daily(app, db.get_chat(-100), datetime(2026, 12, 10, 20, 0, tzinfo=TZ)))
    poll = db.daily_poll_for_day(-100, "2026-12-10")
    db.upsert_user(3, "U3", None)
    db.record_answer(poll.poll_id, 3, -100, (poll.correct_idx + 1) % 4, False)
    assert db.wrong_word_ids(-100, 3) == [poll.word_id]
    n = len(app.bot.polls)
    r = call(handlers.cmd_review, app, chat, 3, "/review")
    assert r == [] and len(app.bot.polls) == n + 1
    sent_q = app.bot.polls[-1][1]["question"]
    assert "Review" in sent_q or "مرور" in sent_q
    # once answered correctly later, it disappears from the list
    db.record_answer("poll-x", 3, -100, 0, True, "2999-01-01T00:00:00+00:00")
    # (different poll id needs a poll row for the join) -> create one on the same word
    db.add_poll("poll-x", -100, 1, poll.word_id, "en2fa", "practice", 0, "2026-12-11", "2026-12-11T00:00:00+00:00")
    assert db.wrong_word_ids(-100, 3) == []


def test_top_and_mystats(app, db, chat):
    db.upsert_chat(-100, "g", "supergroup", None, "20:00")
    base = datetime(2026, 12, 9, 20, 0, tzinfo=TZ)           # Wednesday, week of 5 Dec
    from datetime import timedelta
    for i in range(3):
        now = base + timedelta(days=i - 1) if i else base
    for i, d in enumerate([datetime(2026, 12, 8, 20, 0, tzinfo=TZ), datetime(2026, 12, 9, 20, 0, tzinfo=TZ)]):
        run(engine.send_daily(app, db.get_chat(-100), d))
        p = db.daily_poll_for_day(-100, d.date().isoformat())
        db.upsert_user(1, "Ali", None); db.upsert_user(2, "Sara", None)
        db.record_answer(p.poll_id, 1, -100, p.correct_idx, True)
        db.record_answer(p.poll_id, 2, -100, p.correct_idx if i == 0 else (p.correct_idx + 1) % 4, i == 0)
    r = call(handlers.cmd_top, app, chat, 1, "/top all")
    assert r[0].index("Ali") < r[0].index("Sara") and "🥇" in r[0]
    r = call(handlers.cmd_top, app, chat, 1, "/top month")
    assert "آذر ۱۴۰۵" in r[0]
    r = call(handlers.cmd_mystats, app, chat, 1, "/mystats", name="Ali")
    assert "Ali" in r[0] and "۲ از ۲" in r[0] and "رتبه" in r[0]
    r = call(handlers.cmd_mystats, app, chat, 99, "/mystats")
    assert "هنوز" in r[0]


def test_postnow_revealnow_skip_setnext_preview(app, db, chat):
    call(handlers.cmd_setup, app, chat, 1, "/setup")
    r = call(handlers.cmd_postnow, app, chat, 1, "/postnow")
    assert len(app.bot.polls) == 1
    r = call(handlers.cmd_postnow, app, chat, 1, "/postnow")
    assert "قبلاً" in r[0] and len(app.bot.polls) == 1
    call(handlers.cmd_revealnow, app, chat, 1, "/revealnow")
    assert len(app.bot.messages) == 1 and "پاسخ" in app.bot.messages[0][1]
    r = call(handlers.cmd_setnext, app, chat, 1, "/setnext eigenvalue")
    assert "eigenvalue" in r[0] and db.get_chat(-100).next_word_id == "eigenvalue"
    r = call(handlers.cmd_skip, app, chat, 1, "/skip")
    assert db.get_chat(-100).next_word_id not in (None, "eigenvalue")
    r = call(handlers.cmd_preview, app, chat, 1, "/preview")
    assert "پیوی" in r[0]
    assert app.bot.polls[-1][0] == 1                    # delivered to the admin privately
    r = call(handlers.cmd_setnext, app, chat, 1, "/setnext zzz")
    assert "پیدا نشد" in r[0]


def test_preview_when_admin_never_started_bot(app, db, chat):
    from telegram.error import Forbidden
    call(handlers.cmd_setup, app, chat, 1, "/setup")

    async def deny(*a, **k):
        raise Forbidden("bot can't initiate conversation with a user")
    app.bot.send_message = deny
    r = call(handlers.cmd_preview, app, chat, 1, "/preview")
    assert "/start" in r[0]


def test_pause_resume_settings_categories_help(app, db, chat):
    call(handlers.cmd_setup, app, chat, 1, "/setup")
    call(handlers.cmd_pause, app, chat, 1, "/pause")
    assert db.get_chat(-100).enabled == 0
    call(handlers.cmd_resume, app, chat, 1, "/resume")
    assert db.get_chat(-100).enabled == 1
    r = call(handlers.cmd_settings, app, chat, 1, "/settings")
    assert "۱۳۶" in r[0]
    r = call(handlers.cmd_categories, app, chat, 3, "/categories")
    assert "quantum" in r[0] and "۱۳۶" in r[0]
    assert "/setup" in call(handlers.cmd_help, app, chat, 1, "/help")[0]
    assert "/setup" not in call(handlers.cmd_help, app, chat, 3, "/help")[0]


def test_pronounce(app, db, chat):
    r = call(handlers.cmd_pronounce, app, chat, 3, "/pronounce eigenvalue")
    assert "مقدار ویژه" in r[0] and "wiktionary.org/wiki/eigenvalue" in r[0]
    r = call(handlers.cmd_pronounce, app, chat, 3, "/pronounce Bose Einstein")
    assert "Bose%20Einstein" in r[0] or "Bose_Einstein" in r[0]


def test_html_in_names_is_escaped(app, db, chat):
    db.upsert_chat(-100, "g", "supergroup", None, "20:00")
    run(engine.send_daily(app, db.get_chat(-100), datetime(2026, 12, 9, 20, 0, tzinfo=TZ)))
    p = db.daily_poll_for_day(-100, "2026-12-09")
    db.upsert_user(1, "<b>Evil</b> & co", None)
    db.record_answer(p.poll_id, 1, -100, p.correct_idx, True)
    r = call(handlers.cmd_top, app, chat, 1, "/top all")
    assert "<b>Evil" not in r[0] and "&lt;b&gt;Evil" in r[0]
