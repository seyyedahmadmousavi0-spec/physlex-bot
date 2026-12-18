import asyncio
from datetime import date, datetime, timedelta

from physvocab import engine
from tests.conftest import TZ

D = datetime(2026, 12, 10, 20, 0, tzinfo=TZ)     # Thursday 20:00 Tehran


def run(coro):
    return asyncio.run(coro)


def setup_chat(db, **kw):
    db.upsert_chat(-100, "Physics", "supergroup", None, "20:00")
    if kw:
        db.update_chat(-100, **kw)


def answer(db, poll, uid, idx, name="u"):
    db.upsert_user(uid, f"{name}{uid}", None)
    db.record_answer(poll.poll_id, uid, poll.chat_id, idx, idx == poll.correct_idx)


def test_daily_quiz_sent_once_at_time(app, db):
    setup_chat(db)
    run(engine.run_tick(app, D - timedelta(minutes=1)))
    assert app.bot.polls == []
    run(engine.run_tick(app, D))
    assert len(app.bot.polls) == 1
    run(engine.run_tick(app, D + timedelta(minutes=5)))
    assert len(app.bot.polls) == 1
    chat_id, kw = app.bot.polls[0]
    assert chat_id == -100 and kw["is_anonymous"] is False and kw["type"] == "quiz"
    assert len(kw["options"]) == 4
    assert 0 <= (kw.get("correct_option_ids") or [kw.get("correct_option_id")])[0] < 4


def test_catch_up_window(app, db):
    setup_chat(db)
    run(engine.run_tick(app, D + timedelta(hours=4)))    # too late
    assert app.bot.polls == []
    run(engine.run_tick(app, D + timedelta(minutes=90)))  # within window
    assert len(app.bot.polls) == 1


def test_paused_chat_gets_nothing(app, db):
    setup_chat(db, enabled=0)
    run(engine.run_tick(app, D))
    assert app.bot.polls == []


def test_reveal_after_delay_with_stats_and_scoring(app, db):
    setup_chat(db)
    run(engine.run_tick(app, D))
    poll = db.daily_poll_for_day(-100, "2026-12-10")
    c = poll.correct_idx
    answer(db, poll, 1, c); answer(db, poll, 2, c); answer(db, poll, 3, (c + 1) % 4)
    votes = [0, 0, 0, 0]; votes[c] = 2; votes[(c + 1) % 4] = 1
    app.bot.votes[poll.message_id] = votes
    run(engine.run_tick(app, D + timedelta(minutes=179)))
    assert app.bot.messages == []
    run(engine.run_tick(app, D + timedelta(minutes=181)))
    assert len(app.bot.messages) == 1
    text = app.bot.messages[0][1]
    word = db.get_word(poll.word_id)
    assert word.term in text and "۶۷٪" in text and "۳ نفر" in text
    assert db.get_poll(poll.poll_id).revealed == 1
    assert app.bot.stopped == [poll.message_id]
    # revealed polls are not revealed twice
    run(engine.run_tick(app, D + timedelta(minutes=200)))
    assert len(app.bot.messages) == 1
    rows = db.leaderboard(-100, "2026-12-01", "2026-12-31")
    assert [r["user_id"] for r in rows] == [1, 2]


def test_reveal_falls_back_to_db_when_poll_already_closed(app, db):
    setup_chat(db)
    run(engine.run_tick(app, D))
    poll = db.daily_poll_for_day(-100, "2026-12-10")
    answer(db, poll, 1, poll.correct_idx)
    app.bot.fail_stop = True
    run(engine.run_tick(app, D + timedelta(hours=3, minutes=1)))
    assert "۱۰۰٪" in app.bot.messages[0][1]


def test_hard_word_is_scheduled_for_review_then_graduates(app, db):
    setup_chat(db)
    run(engine.run_tick(app, D))
    poll = db.daily_poll_for_day(-100, "2026-12-10")
    c = poll.correct_idx
    wrong = (c + 1) % 4
    votes = [0, 0, 0, 0]; votes[wrong] = 3; votes[c] = 1
    app.bot.votes[poll.message_id] = votes
    run(engine.run_tick(app, D + timedelta(hours=3, minutes=1)))
    rev = db.get_review(-100, poll.word_id)
    assert rev["stage"] == 1 and rev["due_day"] == "2026-12-13"
    # day 3: the review quiz is chosen (same word)
    d3 = D + timedelta(days=3)
    run(engine.run_tick(app, d3))
    p3 = db.daily_poll_for_day(-100, "2026-12-13")
    assert p3.kind == "review" and p3.word_id == poll.word_id
    # the group now does well -> graduates
    votes = [0, 0, 0, 0]; votes[p3.correct_idx] = 4
    app.bot.votes[p3.message_id] = votes
    run(engine.run_tick(app, d3 + timedelta(hours=3, minutes=1)))
    assert db.get_review(-100, poll.word_id) is None


def test_review_escalates_and_gives_up(app, db):
    setup_chat(db)
    db.add_review(-100, "entropy", 1, "2026-12-10")
    for expected_stage, gap in [(2, 7), (3, 14)]:
        row = db.get_review(-100, "entropy")
        day = date.fromisoformat(row["due_day"])
        prev = datetime(day.year, day.month, day.day, 20, 0, tzinfo=TZ) - timedelta(days=1)
        run(engine.run_tick(app, prev))          # a normal day in between
        now = datetime(day.year, day.month, day.day, 20, 0, tzinfo=TZ)
        run(engine.run_tick(app, now))
        p = db.daily_poll_for_day(-100, day.isoformat())
        assert p.kind == "review"
        votes = [0, 0, 0, 0]; votes[(p.correct_idx + 1) % 4] = 3
        app.bot.votes[p.message_id] = votes
        run(engine.run_tick(app, now + timedelta(hours=3, minutes=1)))
        row = db.get_review(-100, "entropy")
        assert row["stage"] == expected_stage
        assert date.fromisoformat(row["due_day"]) == day + timedelta(days=gap)
        # one normal day in between so that two review days are never back to back
    day = date.fromisoformat(db.get_review(-100, "entropy")["due_day"])
    now = datetime(day.year, day.month, day.day, 20, 0, tzinfo=TZ)
    run(engine.run_tick(app, now - timedelta(days=1)))
    run(engine.run_tick(app, now))
    p = db.daily_poll_for_day(-100, day.isoformat())
    votes = [0, 0, 0, 0]; votes[(p.correct_idx + 1) % 4] = 3
    app.bot.votes[p.message_id] = votes
    run(engine.run_tick(app, now + timedelta(hours=3, minutes=1)))
    assert db.get_review(-100, "entropy") is None


def test_no_two_review_days_in_a_row(app, db):
    setup_chat(db)
    db.add_review(-100, "entropy", 1, "2026-12-01")
    db.add_review(-100, "torque", 1, "2026-12-01")
    kinds = []
    for i in range(3):
        now = D + timedelta(days=i)
        run(engine.run_tick(app, now))
        kinds.append(db.daily_poll_for_day(-100, now.date().isoformat()).kind)
    assert kinds == ["review", "daily", "review"]


def test_streak_and_stats(app, db):
    setup_chat(db)
    for i in range(4):
        now = D + timedelta(days=i)
        run(engine.run_tick(app, now))
        p = db.daily_poll_for_day(-100, now.date().isoformat())
        answer(db, p, 7, p.correct_idx if i != 1 else (p.correct_idx + 1) % 4)
        run(engine.run_tick(app, now + timedelta(hours=3, minutes=1)))
    assert db.streak(-100, 7) == 2            # day 1 was wrong -> streak restarted
    assert db.user_totals(-100, 7) == (3, 4)


def test_open_quiz_does_not_break_streak(app, db):
    setup_chat(db)
    for i in range(2):
        now = D + timedelta(days=i)
        run(engine.run_tick(app, now))
        p = db.daily_poll_for_day(-100, now.date().isoformat())
        if i == 0:
            answer(db, p, 9, p.correct_idx)
            run(engine.run_tick(app, now + timedelta(hours=3, minutes=1)))
    assert db.streak(-100, 9) == 1


def test_weekly_summary_posted_once_after_reveal(app, db):
    setup_chat(db)
    friday = datetime(2026, 12, 11, 20, 0, tzinfo=TZ)
    for i in range(7):                                   # Sat 5 Dec .. Fri 11 Dec
        now = friday - timedelta(days=6 - i)
        run(engine.run_tick(app, now))
        p = db.daily_poll_for_day(-100, now.date().isoformat())
        answer(db, p, 1, p.correct_idx)
        run(engine.run_tick(app, now + timedelta(hours=3, minutes=1)))
    n_before = len(app.bot.messages)
    run(engine.run_tick(app, friday.replace(hour=23, minute=31)))
    assert len(app.bot.messages) == n_before + 1
    text = app.bot.messages[-1][1]
    assert "مرور هفتگی" in text and "واژه‌شناس هفته" in text
    run(engine.run_tick(app, friday.replace(hour=23, minute=40)))
    assert len(app.bot.messages) == n_before + 1


def test_weekly_summary_catches_up_past_midnight(app, db):
    setup_chat(db)
    friday = datetime(2026, 12, 11, 20, 0, tzinfo=TZ)
    run(engine.run_tick(app, friday))
    p = db.daily_poll_for_day(-100, friday.date().isoformat())
    answer(db, p, 1, p.correct_idx)
    run(engine.run_tick(app, friday + timedelta(hours=3, minutes=1)))
    sat_early = datetime(2026, 12, 12, 1, 15, tzinfo=TZ)
    n_before = len(app.bot.messages)
    run(engine.run_tick(app, sat_early))
    assert len(app.bot.messages) == n_before + 1
    assert "واژه‌شناس هفته" in app.bot.messages[-1][1]


def test_monthly_summary_on_first_of_jalali_month(app, db):
    setup_chat(db)
    # 1 Dey 1405 == 2026-12-22 ; previous month is Azar (22 Nov - 21 Dec)
    now = datetime(2026, 12, 20, 20, 0, tzinfo=TZ)
    run(engine.run_tick(app, now))
    p = db.daily_poll_for_day(-100, "2026-12-20")
    answer(db, p, 5, p.correct_idx)
    run(engine.run_tick(app, now + timedelta(hours=3, minutes=1)))
    n = len(app.bot.messages)
    run(engine.run_tick(app, datetime(2026, 12, 22, 21, 31, tzinfo=TZ)))
    assert len(app.bot.messages) == n + 1
    assert "آذر ۱۴۰۵" in app.bot.messages[-1][1]


def test_blocked_bot_disables_chat(app, db):
    from telegram.error import Forbidden
    setup_chat(db)

    async def boom(*a, **k):
        raise Forbidden("bot was kicked")
    app.bot.send_poll = boom
    run(engine.run_tick(app, D))
    assert db.get_chat(-100).enabled == 0


def test_two_chats_independent_times(app, db):
    db.upsert_chat(-1, "a", "supergroup", None, "20:00")
    db.upsert_chat(-2, "b", "supergroup", 55, "21:00")
    run(engine.run_tick(app, D))
    assert [c for c, _ in app.bot.polls] == [-1]
    run(engine.run_tick(app, D + timedelta(hours=1)))
    assert [c for c, _ in app.bot.polls] == [-1, -2]
    assert app.bot.polls[1][1]["message_thread_id"] == 55
