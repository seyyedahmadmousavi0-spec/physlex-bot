"""Check the exact request the real python-telegram-bot would send for a quiz poll (no network)."""
import asyncio
import random
from types import SimpleNamespace

import telegram
from telegram import Bot

from physvocab import engine
from physvocab.quiz import build_quiz
from physvocab.words import load_words_csv
from tests.conftest import ROOT


def test_send_poll_payload_matches_bot_api(monkeypatch):
    captured = {}

    async def fake_post(self, endpoint, data=None, **kw):
        captured["endpoint"], captured["data"] = endpoint, dict(data or {})
        return {"message_id": 5, "date": 0, "chat": {"id": -100, "type": "supergroup"},
                "poll": {"id": "p1", "question": "q", "options": [{"text": "a", "voter_count": 0, "persistent_id": str(i)} for i in range(4)],
                         "total_voter_count": 0, "is_closed": False, "is_anonymous": False, "type": "quiz",
                         "allows_multiple_answers": False, "allows_revoting": False, "members_only": False}}

    monkeypatch.setattr(Bot, "_post", fake_post)
    words = load_words_csv(ROOT / "data" / "words.csv")
    quiz = build_quiz(words[0], "en2fa", "daily", words, random.Random(1))

    async def go():
        bot = Bot("123456:ABCdefGHIjklMNOpqrsTUVwxyz0123456789")
        return await engine.send_quiz_poll(bot, -100, 77, quiz)

    msg = asyncio.run(go())
    d = captured["data"]
    assert captured["endpoint"] == "sendPoll"
    assert d["type"] == "quiz" and d["is_anonymous"] is False and d["message_thread_id"] == 77
    assert d["explanation"] == quiz.explanation and d["question"] == quiz.question
    opts = d["options"]
    assert [getattr(o, "text", o) for o in opts] == quiz.options
    ids = d.get("correct_option_ids")
    single = d.get("correct_option_id")
    assert (ids == [quiz.correct_idx]) or (single == quiz.correct_idx)
    assert msg.poll.id == "p1"
    print("ptb", telegram.__version__, "payload keys:", sorted(d))
