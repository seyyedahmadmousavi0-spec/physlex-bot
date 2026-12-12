import random
import sys
from pathlib import Path
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from physvocab.config import Config          # noqa: E402
from physvocab.db import DB                  # noqa: E402
from physvocab.words import load_words_csv   # noqa: E402

TZ = ZoneInfo("Asia/Tehran")


class FakeBot:
    def __init__(self):
        self.polls = []        # (chat_id, kwargs)
        self.messages = []     # (chat_id, text)
        self.stopped = []
        self._n = 100
        self.votes = {}        # message_id -> list of voter counts per option
        self.fail_stop = False

    async def send_poll(self, chat_id, **kw):
        self._n += 1
        self.polls.append((chat_id, kw))
        return SimpleNamespace(message_id=self._n, poll=SimpleNamespace(id=f"poll{self._n}"))

    async def stop_poll(self, chat_id, message_id):
        self.stopped.append(message_id)
        if self.fail_stop:
            from telegram.error import BadRequest
            raise BadRequest("Poll has already been closed")
        counts = self.votes.get(message_id, [0, 0, 0, 0])
        return SimpleNamespace(total_voter_count=sum(counts),
                               options=[SimpleNamespace(voter_count=c) for c in counts])

    async def send_message(self, chat_id, text, **kw):
        self.messages.append((chat_id, text))
        return SimpleNamespace(message_id=1)


@pytest.fixture
def cfg(tmp_path):
    return Config(token="x", tz=TZ, db_path=tmp_path / "t.db")


@pytest.fixture
def db():
    d = DB(":memory:")
    d.sync_builtin_words(load_words_csv(ROOT / "data" / "words.csv"))
    return d


@pytest.fixture
def app(db, cfg):
    return SimpleNamespace(bot=FakeBot(), bot_data={"db": db, "cfg": cfg},
                           add_handler=lambda *a, **k: None)


@pytest.fixture
def rng():
    return random.Random(1234)


@pytest.fixture(autouse=True)
def _reset_pron_hook():
    from physvocab import quiz
    quiz.PRON_LOOKUP = None
    yield
    quiz.PRON_LOOKUP = None
