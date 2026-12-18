"""Scheduling engine: daily quiz, answer reveal, spaced review, weekly/monthly summaries."""
from __future__ import annotations

import asyncio
import inspect
import logging
import os
import random
from datetime import date, datetime, timedelta, timezone

from telegram import Bot, LinkPreviewOptions, Poll
from telegram.error import BadRequest, Forbidden, NetworkError, RetryAfter, TelegramError

from . import jalali, texts
from .config import Config, parse_hhmm
from .db import DB, Chat
from .db import Poll as PollRow
from .quiz import (REVIEW_INTERVALS_DAYS, REVIEW_MIN_VOTES, REVIEW_PASS_RATE, build_quiz, ensure_plan)

log = logging.getLogger(__name__)
_rng = random.Random()

MAX_ATTEMPTS_PER_DAY = 5
_attempts: dict = {}

# PTB >= 22.8 / Bot API 9.6 replaced correct_option_id with correct_option_ids.
_USES_IDS = "correct_option_ids" in inspect.signature(Bot.send_poll).parameters
NO_PREVIEW = LinkPreviewOptions(is_disabled=True)

# Pin every daily quiz (needs the bot to be an admin with the "Pin messages" right). PIN_QUIZ=0 in .env turns it off.
PIN_QUIZ = os.getenv("PIN_QUIZ", "1").strip().lower() not in {"0", "false", "no"}


async def pin_quiz(bot, chat_id: int, message_id: int) -> None:
    if not PIN_QUIZ:
        return
    try:
        await bot.pin_chat_message(chat_id, message_id, disable_notification=True)
    except TelegramError as e:
        log.warning("cannot pin the quiz in %s (bot must be an admin with 'Pin messages'): %s", chat_id, e)


async def unpin_quiz(bot, chat_id: int, message_id: int) -> None:
    if not PIN_QUIZ:
        return
    try:
        await bot.unpin_chat_message(chat_id, message_id)
    except TelegramError as e:
        log.info("quiz %s in %s was not unpinned: %s", message_id, chat_id, e)


_SEND_POLL_PARAMS = inspect.signature(Bot.send_poll).parameters


def correct_kwargs(idx: int) -> dict:
    return {"correct_option_ids": [idx]} if _USES_IDS else {"correct_option_id": idx}


def extra_poll_kwargs() -> dict:
    """Newer Bot API versions can allow changing votes; scoring counts the first answer only."""
    return {"allows_revoting": False} if "allows_revoting" in _SEND_POLL_PARAMS else {}


async def send_quiz_poll(bot, chat_id: int, thread_id: int | None, quiz):
    return await bot.send_poll(
        chat_id=chat_id, question=quiz.question, options=quiz.options, type=Poll.QUIZ,
        is_anonymous=False, explanation=quiz.explanation, message_thread_id=thread_id,
        **correct_kwargs(quiz.correct_idx), **extra_poll_kwargs(),
    )


# Optional hook used by the reveal_time add-on: callable(chat_id) -> "HH:MM" | None
REVEAL_CLOCK_FOR = None
MIN_REVEAL_GAP_MIN = 10


def _reveal_clock(chat_id: int) -> str | None:
    if REVEAL_CLOCK_FOR is None:
        return None
    try:
        return REVEAL_CLOCK_FOR(chat_id) or None
    except Exception:
        log.exception("REVEAL_CLOCK_FOR failed")
        return None


def reveal_due_at(cfg: Config, chat_id: int, sent_local: datetime) -> datetime:
    """When the answer of a quiz sent at *sent_local* is published."""
    clock = _reveal_clock(chat_id)
    if clock:
        h, m = parse_hhmm(clock)
        cand = sent_local.replace(hour=h, minute=m, second=0, microsecond=0)
        if cand <= sent_local:
            cand += timedelta(days=1)
        return max(cand, sent_local + timedelta(minutes=MIN_REVEAL_GAP_MIN))
    return sent_local + timedelta(minutes=cfg.reveal_after_min)


def reveal_minutes(cfg: Config, chat_id: int, quiz_time: str) -> int:
    """Answer window in minutes for display (/settings, panel)."""
    clock = _reveal_clock(chat_id)
    if clock:
        (rh, rm), (qh, qm) = parse_hhmm(clock), parse_hhmm(quiz_time)
        return (rh * 60 + rm - (qh * 60 + qm)) % 1440 or 1440
    return cfg.reveal_after_min


def now_local(cfg: Config) -> datetime:
    return datetime.now(cfg.tz)


def _ctx(app):
    return app.bot_data["db"], app.bot_data["cfg"]


# ---------------------------------------------------------------------------
# daily quiz
# ---------------------------------------------------------------------------
async def send_daily(app, chat: Chat, now: datetime, rng: random.Random | None = None):
    """Send today's quiz to *chat*. Returns the poll row or None when no word is available."""
    db, _cfg = _ctx(app)
    rng = rng or _rng
    plan = ensure_plan(db, chat, now.date(), rng)
    if plan is None:
        log.warning("chat %s: no eligible words", chat.chat_id)
        return None
    word = db.get_word(plan.word_id)
    quiz = build_quiz(word, plan.direction, plan.kind, db.all_words(), rng)
    msg = await send_quiz_poll(app.bot, chat.chat_id, chat.thread_id, quiz)
    db.add_poll(msg.poll.id, chat.chat_id, msg.message_id, word.id, plan.direction, plan.kind,
                quiz.correct_idx, now.date().isoformat(),
                now.astimezone(timezone.utc).isoformat(timespec="seconds"), chat.thread_id)
    await pin_quiz(app.bot, chat.chat_id, msg.message_id)
    if plan.kind == "daily":
        db.mark_used(chat.chat_id, word.id)
    db.set_plan(chat.chat_id, None, None, None)
    return db.get_poll(msg.poll.id)


def _note_failure(chat_id: int, day: str) -> None:
    _attempts[(chat_id, day)] = _attempts.get((chat_id, day), 0) + 1


async def send_due_daily(app, now: datetime) -> None:
    db, cfg = _ctx(app)
    day = now.date().isoformat()
    for chat in db.list_chats():
        try:
            h, m = parse_hhmm(chat.quiz_time)
        except ValueError:
            continue
        start = now.replace(hour=h, minute=m, second=0, microsecond=0)
        if not (start <= now < start + timedelta(minutes=cfg.catchup_min)):
            continue
        if db.daily_poll_for_day(chat.chat_id, day):
            continue
        if _attempts.get((chat.chat_id, day), 0) >= MAX_ATTEMPTS_PER_DAY:
            continue
        try:
            await send_daily(app, chat, now)
            _attempts.pop((chat.chat_id, day), None)
        except Forbidden as e:
            log.warning("chat %s: bot was blocked/removed (%s) – disabling", chat.chat_id, e)
            db.update_chat(chat.chat_id, enabled=0)
        except RetryAfter as e:
            log.warning("chat %s: flood control, retry later (%s)", chat.chat_id, e)
        except NetworkError as e:
            _note_failure(chat.chat_id, day)
            log.warning("chat %s: network error while posting quiz: %s", chat.chat_id, e)
        except TelegramError as e:
            _note_failure(chat.chat_id, day)
            log.error("chat %s: Telegram refused the quiz: %s", chat.chat_id, e)
        except Exception:
            _note_failure(chat.chat_id, day)
            log.exception("chat %s: unexpected error while posting quiz", chat.chat_id)


# ---------------------------------------------------------------------------
# reveal + spaced review
# ---------------------------------------------------------------------------
def schedule_review(db: DB, poll: PollRow, total: int, correct: int, today: date) -> None:
    if total < REVIEW_MIN_VOTES:
        return
    rate = correct / total
    if poll.kind == "review":
        row = db.get_review(poll.chat_id, poll.word_id)
        if row is None:
            return
        if rate >= REVIEW_PASS_RATE:
            db.delete_review(poll.chat_id, poll.word_id)
        else:
            stage = row["stage"] + 1
            if stage > len(REVIEW_INTERVALS_DAYS):
                db.delete_review(poll.chat_id, poll.word_id)
            else:
                due = today + timedelta(days=REVIEW_INTERVALS_DAYS[stage - 1])
                db.add_review(poll.chat_id, poll.word_id, stage, due.isoformat())
    elif rate < REVIEW_PASS_RATE:
        due = today + timedelta(days=REVIEW_INTERVALS_DAYS[0])
        db.add_review(poll.chat_id, poll.word_id, 1, due.isoformat())


async def reveal_poll(app, poll: PollRow, today: date | None = None) -> None:
    db, cfg = _ctx(app)
    today = today or now_local(cfg).date()
    word = db.get_word(poll.word_id)
    total = correct = None
    try:
        stopped = await app.bot.stop_poll(poll.chat_id, poll.message_id)
        total = int(stopped.total_voter_count)
        correct = int(stopped.options[poll.correct_idx].voter_count)
    except (BadRequest, Forbidden) as e:     # already closed / message deleted
        log.info("stop_poll %s: %s – using stored answers", poll.poll_id, e)
    await unpin_quiz(app.bot, poll.chat_id, poll.message_id)
    rows = db.answers_for_poll(poll.poll_id)
    if total is None:
        total, correct = len(rows), sum(r["is_correct"] for r in rows)
    first = next((r["name"] or "؟" for r in rows if r["is_correct"]), None)
    streaks = []
    for r in rows:
        if r["is_correct"]:
            s = db.streak(poll.chat_id, r["user_id"])
            if s >= 3:
                streaks.append((r["name"] or "؟", s))
    streaks = sorted(streaks, key=lambda x: -x[1])[:3]
    if word is not None:
        text = texts.reveal_text(word, total, correct, first, streaks, poll.kind == "review")
        await app.bot.send_message(poll.chat_id, text, parse_mode="HTML", message_thread_id=poll.thread_id,
                                   link_preview_options=NO_PREVIEW)
    schedule_review(db, poll, total, correct, today)
    db.finish_poll(poll.poll_id, total, correct)


async def reveal_due(app, now: datetime) -> None:
    db, cfg = _ctx(app)
    for poll in db.unrevealed_polls():
        try:
            sent = datetime.fromisoformat(poll.sent_at)
        except ValueError:
            continue
        if now < reveal_due_at(cfg, poll.chat_id, sent.astimezone(cfg.tz)):
            continue
        try:
            await reveal_poll(app, poll, now.date())
        except Forbidden as e:
            log.warning("poll %s: cannot post reveal (%s) – closing it silently", poll.poll_id, e)
            db.finish_poll(poll.poll_id, poll.total_votes or 0, poll.correct_votes or 0)
        except (NetworkError, RetryAfter) as e:
            log.warning("poll %s: reveal postponed: %s", poll.poll_id, e)
        except Exception:
            log.exception("poll %s: reveal failed", poll.poll_id)


# ---------------------------------------------------------------------------
# weekly / monthly posts
# ---------------------------------------------------------------------------
async def send_weekly(app, chat: Chat, start: date, end: date) -> bool:
    db, _cfg = _ctx(app)
    polls = db.polls_between(chat.chat_id, start.isoformat(), end.isoformat())
    if not polls:
        return False
    rows = db.leaderboard(chat.chat_id, start.isoformat(), end.isoformat(), limit=5)
    graded = [p for p in polls if p["total_votes"] and p["total_votes"] >= REVIEW_MIN_VOTES]
    hardest = min(graded, key=lambda p: p["correct_votes"] / p["total_votes"], default=None)
    text = texts.weekly_text(start, end, polls, rows, hardest)
    await app.bot.send_message(chat.chat_id, text, parse_mode="HTML", message_thread_id=chat.thread_id,
                               link_preview_options=NO_PREVIEW)
    return True


async def weekly_due(app, now: datetime) -> None:
    db, cfg = _ctx(app)
    days_back = (now.weekday() - cfg.weekly_weekday) % 7
    target_day = now.date() - timedelta(days=days_back)
    h, m = parse_hhmm(cfg.weekly_time)
    start_t = now.replace(year=target_day.year, month=target_day.month, day=target_day.day,
                          hour=h, minute=m, second=0, microsecond=0)
    if not (start_t <= now < start_t + timedelta(minutes=cfg.catchup_min)):
        return
    wstart = jalali.week_start(target_day)
    key = wstart.isoformat()
    for chat in db.list_chats():
        if db.has_unrevealed(chat.chat_id, wstart.isoformat()):
            continue                       # wait until the last quiz of the week was revealed
        if not db.claim_event(chat.chat_id, "weekly", key):
            continue
        try:
            await send_weekly(app, chat, wstart, target_day)
        except Exception as e:
            db.release_event(chat.chat_id, "weekly", key)
            log.warning("weekly post for %s failed: %s", chat.chat_id, e)


async def monthly_due(app, now: datetime) -> None:
    db, cfg = _ctx(app)
    if jalali.to_jalali(now.date()).day != 1:
        return
    h, m = parse_hhmm(cfg.monthly_time)
    start_t = now.replace(hour=h, minute=m, second=0, microsecond=0)
    if not (start_t <= now < start_t + timedelta(minutes=cfg.catchup_min)):
        return
    s, e, label, key = jalali.previous_month(now.date())
    for chat in db.list_chats():
        if not db.claim_event(chat.chat_id, "monthly", key):
            continue
        try:
            polls = db.polls_between(chat.chat_id, s.isoformat(), e.isoformat())
            rows = db.leaderboard(chat.chat_id, s.isoformat(), e.isoformat(), limit=5)
            if not polls or not rows:
                continue
            await app.bot.send_message(chat.chat_id, texts.monthly_text(label, rows, len(polls)),
                                       parse_mode="HTML", message_thread_id=chat.thread_id)
        except Exception as ex:
            db.release_event(chat.chat_id, "monthly", key)
            log.warning("monthly post for %s failed: %s", chat.chat_id, ex)


# ---------------------------------------------------------------------------
# the heartbeat
# ---------------------------------------------------------------------------
async def run_tick(app, now: datetime | None = None) -> None:
    _db, cfg = _ctx(app)
    lock = app.bot_data.setdefault("tick_lock", asyncio.Lock())
    if lock.locked():
        return
    async with lock:
        now = now or now_local(cfg)
        await send_due_daily(app, now)
        await reveal_due(app, now)
        await weekly_due(app, now)
        await monthly_due(app, now)


async def tick(context) -> None:          # JobQueue callback
    await run_tick(context.application)
