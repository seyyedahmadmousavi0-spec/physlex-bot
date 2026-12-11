"""SQLite storage layer."""
from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from datetime import date, datetime, timezone
from pathlib import Path

from .textutil import norm_fa
from .words import Word, slugify, split_list

SCHEMA = """
CREATE TABLE IF NOT EXISTS words(
  id TEXT PRIMARY KEY, term TEXT NOT NULL, fa TEXT NOT NULL, fa_alt TEXT NOT NULL DEFAULT '',
  category TEXT NOT NULL, level TEXT NOT NULL DEFAULT 'intermediate',
  def_en TEXT NOT NULL DEFAULT '', def_fa TEXT NOT NULL DEFAULT '', example TEXT NOT NULL DEFAULT '',
  etymology TEXT NOT NULL DEFAULT '', confusables TEXT NOT NULL DEFAULT '',
  source TEXT NOT NULL DEFAULT 'builtin', enabled INTEGER NOT NULL DEFAULT 1,
  admin_deleted INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS chats(
  chat_id INTEGER PRIMARY KEY, title TEXT NOT NULL DEFAULT '', type TEXT NOT NULL DEFAULT 'group',
  thread_id INTEGER, quiz_time TEXT NOT NULL, enabled INTEGER NOT NULL DEFAULT 1,
  categories TEXT NOT NULL DEFAULT '', levels TEXT NOT NULL DEFAULT '',
  next_word_id TEXT, next_direction TEXT, next_kind TEXT, created_at TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS polls(
  poll_id TEXT PRIMARY KEY, chat_id INTEGER NOT NULL, message_id INTEGER NOT NULL, word_id TEXT NOT NULL,
  direction TEXT NOT NULL, kind TEXT NOT NULL, correct_idx INTEGER NOT NULL, day TEXT NOT NULL,
  sent_at TEXT NOT NULL, thread_id INTEGER, revealed INTEGER NOT NULL DEFAULT 0,
  total_votes INTEGER, correct_votes INTEGER
);
CREATE INDEX IF NOT EXISTS idx_polls_chat_day ON polls(chat_id, day);
CREATE UNIQUE INDEX IF NOT EXISTS ux_polls_daily ON polls(chat_id, day) WHERE kind IN ('daily','review');
CREATE TABLE IF NOT EXISTS answers(
  poll_id TEXT NOT NULL, user_id INTEGER NOT NULL, chat_id INTEGER NOT NULL, option_idx INTEGER NOT NULL,
  is_correct INTEGER NOT NULL, answered_at TEXT NOT NULL, PRIMARY KEY(poll_id, user_id)
);
CREATE INDEX IF NOT EXISTS idx_answers_user ON answers(chat_id, user_id);
CREATE TABLE IF NOT EXISTS users(user_id INTEGER PRIMARY KEY, name TEXT NOT NULL DEFAULT '', username TEXT);
CREATE TABLE IF NOT EXISTS used_words(
  chat_id INTEGER NOT NULL, word_id TEXT NOT NULL, used_at TEXT NOT NULL, PRIMARY KEY(chat_id, word_id)
);
CREATE TABLE IF NOT EXISTS reviews(
  chat_id INTEGER NOT NULL, word_id TEXT NOT NULL, stage INTEGER NOT NULL, due_day TEXT NOT NULL,
  PRIMARY KEY(chat_id, word_id)
);
CREATE TABLE IF NOT EXISTS suggestions(
  id INTEGER PRIMARY KEY AUTOINCREMENT, chat_id INTEGER NOT NULL, user_id INTEGER NOT NULL,
  term TEXT NOT NULL, fa TEXT NOT NULL, category TEXT NOT NULL DEFAULT '', def_en TEXT NOT NULL DEFAULT '',
  status TEXT NOT NULL DEFAULT 'pending', created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS events(
  chat_id INTEGER NOT NULL, kind TEXT NOT NULL, key TEXT NOT NULL, PRIMARY KEY(chat_id, kind, key)
);
"""

SCORED = "('daily','review')"


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


@dataclass
class Chat:
    chat_id: int
    title: str
    type: str
    thread_id: int | None
    quiz_time: str
    enabled: int
    categories: str
    levels: str
    next_word_id: str | None
    next_direction: str | None
    next_kind: str | None
    created_at: str

    @property
    def category_set(self) -> set:
        return {c for c in self.categories.split(";") if c}

    @property
    def level_set(self) -> set:
        return {c for c in self.levels.split(";") if c}


@dataclass
class Poll:
    poll_id: str
    chat_id: int
    message_id: int
    word_id: str
    direction: str
    kind: str
    correct_idx: int
    day: str
    sent_at: str
    thread_id: int | None
    revealed: int
    total_votes: int | None
    correct_votes: int | None


def _word(row: sqlite3.Row) -> Word:
    return Word(
        id=row["id"], term=row["term"], fa=row["fa"], fa_alt=row["fa_alt"], category=row["category"],
        level=row["level"], def_en=row["def_en"], def_fa=row["def_fa"], example=row["example"],
        etymology=row["etymology"], confusables=split_list(row["confusables"]), source=row["source"],
        enabled=bool(row["enabled"]),
    )


class DB:
    def __init__(self, path):
        self.path = str(path)
        if self.path != ":memory:":
            Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(self.path, check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        if self.path != ":memory:":
            self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.executescript(SCHEMA)
        self.conn.commit()

    # -- helpers ---------------------------------------------------------
    def _x(self, sql: str, params=()) -> sqlite3.Cursor:
        cur = self.conn.execute(sql, params)
        self.conn.commit()
        return cur

    def _q(self, sql: str, params=()) -> list:
        return self.conn.execute(sql, params).fetchall()

    def close(self) -> None:
        self.conn.close()

    # -- words -----------------------------------------------------------
    def sync_builtin_words(self, words: list[Word]) -> None:
        for w in words:
            self.conn.execute(
                """INSERT INTO words(id,term,fa,fa_alt,category,level,def_en,def_fa,example,etymology,
                                     confusables,source,enabled,admin_deleted)
                   VALUES(?,?,?,?,?,?,?,?,?,?,?,'builtin',1,0)
                   ON CONFLICT(id) DO UPDATE SET term=excluded.term, fa=excluded.fa, fa_alt=excluded.fa_alt,
                     category=excluded.category, level=excluded.level, def_en=excluded.def_en,
                     def_fa=excluded.def_fa, example=excluded.example, etymology=excluded.etymology,
                     confusables=excluded.confusables, source='builtin',
                     enabled=CASE WHEN words.admin_deleted=1 THEN 0 ELSE 1 END""",
                (w.id, w.term, w.fa, w.fa_alt, w.category, w.level, w.def_en, w.def_fa, w.example,
                 w.etymology, ";".join(w.confusables)),
            )
        ids = [w.id for w in words]
        if ids:
            marks = ",".join("?" * len(ids))
            self.conn.execute(f"UPDATE words SET enabled=0 WHERE source='builtin' AND id NOT IN ({marks})", ids)
        self.conn.commit()

    def add_custom_word(self, w: Word) -> bool:
        """Insert an admin-added word. Returns False when the id already exists."""
        if self.get_word(w.id) is not None:
            return False
        self._x(
            """INSERT INTO words(id,term,fa,fa_alt,category,level,def_en,def_fa,example,etymology,
                                 confusables,source,enabled,admin_deleted)
               VALUES(?,?,?,?,?,?,?,?,?,?,?,'custom',1,0)""",
            (w.id, w.term, w.fa, w.fa_alt, w.category, w.level, w.def_en, w.def_fa, w.example,
             w.etymology, ";".join(w.confusables)),
        )
        return True

    def get_word(self, word_id: str) -> Word | None:
        rows = self._q("SELECT * FROM words WHERE id=?", (word_id,))
        return _word(rows[0]) if rows else None

    def all_words(self, enabled_only: bool = True) -> list[Word]:
        sql = "SELECT * FROM words" + (" WHERE enabled=1" if enabled_only else "") + " ORDER BY term"
        return [_word(r) for r in self._q(sql)]

    def find_word(self, text: str, enabled_only: bool = True) -> Word | None:
        key = norm_fa(text)
        for w in self.all_words(enabled_only):
            if norm_fa(w.term) == key or norm_fa(w.fa) == key or key in {norm_fa(a) for a in w.fa_alts}:
                return w
        return None

    def disable_word(self, word_id: str) -> None:
        self._x("UPDATE words SET enabled=0, admin_deleted=1 WHERE id=?", (word_id,))

    def new_custom_id(self, term: str) -> str:
        base = "c-" + (slugify(term) or "word")
        wid, n = base, 2
        while self.get_word(wid) is not None:
            wid, n = f"{base}-{n}", n + 1
        return wid

    # -- chats -----------------------------------------------------------
    def get_chat(self, chat_id: int) -> Chat | None:
        rows = self._q("SELECT * FROM chats WHERE chat_id=?", (chat_id,))
        return Chat(**dict(rows[0])) if rows else None

    def list_chats(self, enabled_only: bool = True) -> list[Chat]:
        sql = "SELECT * FROM chats" + (" WHERE enabled=1" if enabled_only else "")
        return [Chat(**dict(r)) for r in self._q(sql)]

    def upsert_chat(self, chat_id: int, title: str, type_: str, thread_id: int | None, quiz_time: str) -> Chat:
        self._x(
            """INSERT INTO chats(chat_id,title,type,thread_id,quiz_time,enabled,created_at)
               VALUES(?,?,?,?,?,1,?)
               ON CONFLICT(chat_id) DO UPDATE SET title=excluded.title, type=excluded.type,
                 thread_id=excluded.thread_id, enabled=1""",
            (chat_id, title or "", type_, thread_id, quiz_time, utc_now_iso()),
        )
        return self.get_chat(chat_id)  # type: ignore[return-value]

    _CHAT_FIELDS = {"title", "thread_id", "quiz_time", "enabled", "categories", "levels",
                    "next_word_id", "next_direction", "next_kind"}

    def update_chat(self, chat_id: int, **fields) -> None:
        bad = set(fields) - self._CHAT_FIELDS
        if bad:
            raise ValueError(f"unknown chat fields: {bad}")
        if not fields:
            return
        sets = ", ".join(f"{k}=?" for k in fields)
        self._x(f"UPDATE chats SET {sets} WHERE chat_id=?", (*fields.values(), chat_id))

    def set_plan(self, chat_id: int, word_id: str | None, direction: str | None, kind: str | None) -> None:
        self.update_chat(chat_id, next_word_id=word_id, next_direction=direction, next_kind=kind)

    # -- polls -----------------------------------------------------------
    def add_poll(self, poll_id, chat_id, message_id, word_id, direction, kind, correct_idx, day, sent_at,
                 thread_id=None) -> None:
        self._x(
            """INSERT INTO polls(poll_id,chat_id,message_id,word_id,direction,kind,correct_idx,day,sent_at,thread_id)
               VALUES(?,?,?,?,?,?,?,?,?,?)""",
            (poll_id, chat_id, message_id, word_id, direction, kind, correct_idx, day, sent_at, thread_id),
        )

    def get_poll(self, poll_id: str) -> Poll | None:
        rows = self._q("SELECT * FROM polls WHERE poll_id=?", (poll_id,))
        return Poll(**dict(rows[0])) if rows else None

    def daily_poll_for_day(self, chat_id: int, day: str) -> Poll | None:
        rows = self._q(f"SELECT * FROM polls WHERE chat_id=? AND day=? AND kind IN {SCORED}", (chat_id, day))
        return Poll(**dict(rows[0])) if rows else None

    def unrevealed_polls(self) -> list[Poll]:
        rows = self._q(f"SELECT * FROM polls WHERE revealed=0 AND kind IN {SCORED} ORDER BY sent_at")
        return [Poll(**dict(r)) for r in rows]

    def has_unrevealed(self, chat_id: int, since_day: str) -> bool:
        rows = self._q(
            f"SELECT 1 FROM polls WHERE chat_id=? AND revealed=0 AND day>=? AND kind IN {SCORED} LIMIT 1",
            (chat_id, since_day),
        )
        return bool(rows)

    def finish_poll(self, poll_id: str, total: int, correct: int) -> None:
        self._x("UPDATE polls SET revealed=1, total_votes=?, correct_votes=? WHERE poll_id=?",
                (total, correct, poll_id))

    def last_daily_kind(self, chat_id: int) -> str | None:
        rows = self._q(
            f"SELECT kind FROM polls WHERE chat_id=? AND kind IN {SCORED} ORDER BY day DESC, sent_at DESC LIMIT 1",
            (chat_id,),
        )
        return rows[0]["kind"] if rows else None

    def recent_categories(self, chat_id: int, n: int = 2) -> list[str]:
        rows = self._q(
            f"""SELECT w.category FROM polls p JOIN words w ON w.id=p.word_id
                WHERE p.chat_id=? AND p.kind IN {SCORED} ORDER BY p.day DESC, p.sent_at DESC LIMIT ?""",
            (chat_id, n),
        )
        return [r["category"] for r in rows]

    def polls_between(self, chat_id: int, start_day: str, end_day: str) -> list[sqlite3.Row]:
        return self._q(
            f"""SELECT p.*, w.term, w.fa, w.category FROM polls p JOIN words w ON w.id=p.word_id
                WHERE p.chat_id=? AND p.kind IN {SCORED} AND p.day BETWEEN ? AND ? ORDER BY p.day, p.sent_at""",
            (chat_id, start_day, end_day),
        )

    # -- users & answers -------------------------------------------------
    def upsert_user(self, user_id: int, name: str, username: str | None) -> None:
        self._x(
            """INSERT INTO users(user_id,name,username) VALUES(?,?,?)
               ON CONFLICT(user_id) DO UPDATE SET name=excluded.name, username=excluded.username""",
            (user_id, name or "", username),
        )

    def record_answer(self, poll_id: str, user_id: int, chat_id: int, option_idx: int, is_correct: bool,
                      answered_at: str | None = None) -> bool:
        cur = self._x(
            "INSERT OR IGNORE INTO answers(poll_id,user_id,chat_id,option_idx,is_correct,answered_at) VALUES(?,?,?,?,?,?)",
            (poll_id, user_id, chat_id, option_idx, int(is_correct), answered_at or utc_now_iso()),
        )
        return cur.rowcount > 0

    def answers_for_poll(self, poll_id: str) -> list[sqlite3.Row]:
        return self._q(
            """SELECT a.*, COALESCE(u.name,'') AS name FROM answers a LEFT JOIN users u ON u.user_id=a.user_id
               WHERE a.poll_id=? ORDER BY a.answered_at, a.rowid""",
            (poll_id,),
        )

    def leaderboard(self, chat_id: int, start_day: str, end_day: str, limit: int = 10) -> list[sqlite3.Row]:
        return self._q(
            f"""SELECT a.user_id, COALESCE(u.name,'?') AS name, SUM(a.is_correct) AS correct, COUNT(*) AS answered
                FROM answers a JOIN polls p ON p.poll_id=a.poll_id LEFT JOIN users u ON u.user_id=a.user_id
                WHERE a.chat_id=? AND p.kind IN {SCORED} AND p.day BETWEEN ? AND ?
                GROUP BY a.user_id HAVING SUM(a.is_correct)>0
                ORDER BY correct DESC, answered ASC, a.user_id ASC LIMIT ?""",
            (chat_id, start_day, end_day, limit),
        )

    def user_totals(self, chat_id: int, user_id: int) -> tuple[int, int]:
        r = self._q(
            f"""SELECT COALESCE(SUM(a.is_correct),0) AS c, COUNT(*) AS n FROM answers a
                JOIN polls p ON p.poll_id=a.poll_id
                WHERE a.chat_id=? AND a.user_id=? AND p.kind IN {SCORED}""",
            (chat_id, user_id),
        )[0]
        return int(r["c"]), int(r["n"])

    def user_rank(self, chat_id: int, user_id: int) -> tuple[int, int] | None:
        """Return (rank, players) in the all-time table, or None if the user has no points."""
        rows = self.leaderboard(chat_id, "0000-01-01", "9999-12-31", limit=100000)
        for i, r in enumerate(rows, start=1):
            if r["user_id"] == user_id:
                return i, len(rows)
        return None

    def streak(self, chat_id: int, user_id: int) -> int:
        rows = self._q(
            f"""SELECT p.revealed, a.is_correct FROM polls p
                LEFT JOIN answers a ON a.poll_id=p.poll_id AND a.user_id=?
                WHERE p.chat_id=? AND p.kind IN {SCORED} ORDER BY p.day DESC, p.sent_at DESC LIMIT 400""",
            (user_id, chat_id),
        )
        s = 0
        for i, r in enumerate(rows):
            if r["is_correct"] == 1:
                s += 1
            elif i == 0 and not r["revealed"] and r["is_correct"] is None:
                continue  # today's quiz is still open and not answered yet
            else:
                break
        return s

    def wrong_word_ids(self, chat_id: int, user_id: int) -> list[str]:
        rows = self._q(
            """SELECT DISTINCT p.word_id FROM answers a JOIN polls p ON p.poll_id=a.poll_id
               WHERE a.user_id=? AND a.chat_id=? AND a.is_correct=0
                 AND NOT EXISTS (SELECT 1 FROM answers a2 JOIN polls p2 ON p2.poll_id=a2.poll_id
                                 WHERE a2.user_id=a.user_id AND p2.word_id=p.word_id
                                   AND a2.is_correct=1 AND a2.answered_at>a.answered_at)""",
            (user_id, chat_id),
        )
        return [r["word_id"] for r in rows]

    # -- used words / reviews --------------------------------------------
    def mark_used(self, chat_id: int, word_id: str) -> None:
        self._x("INSERT OR IGNORE INTO used_words(chat_id,word_id,used_at) VALUES(?,?,?)",
                (chat_id, word_id, utc_now_iso()))

    def used_ids(self, chat_id: int) -> set:
        return {r["word_id"] for r in self._q("SELECT word_id FROM used_words WHERE chat_id=?", (chat_id,))}

    def reset_used(self, chat_id: int) -> None:
        self._x("DELETE FROM used_words WHERE chat_id=?", (chat_id,))

    def add_review(self, chat_id: int, word_id: str, stage: int, due_day: str) -> None:
        self._x("INSERT OR REPLACE INTO reviews(chat_id,word_id,stage,due_day) VALUES(?,?,?,?)",
                (chat_id, word_id, stage, due_day))

    def get_review(self, chat_id: int, word_id: str) -> sqlite3.Row | None:
        rows = self._q("SELECT * FROM reviews WHERE chat_id=? AND word_id=?", (chat_id, word_id))
        return rows[0] if rows else None

    def due_reviews(self, chat_id: int, day: str) -> list[sqlite3.Row]:
        return self._q("SELECT * FROM reviews WHERE chat_id=? AND due_day<=? ORDER BY due_day, stage DESC",
                       (chat_id, day))

    def delete_review(self, chat_id: int, word_id: str) -> None:
        self._x("DELETE FROM reviews WHERE chat_id=? AND word_id=?", (chat_id, word_id))

    # -- suggestions -----------------------------------------------------
    def add_suggestion(self, chat_id: int, user_id: int, term: str, fa: str, category: str, def_en: str) -> int:
        cur = self._x(
            "INSERT INTO suggestions(chat_id,user_id,term,fa,category,def_en,created_at) VALUES(?,?,?,?,?,?,?)",
            (chat_id, user_id, term, fa, category, def_en, utc_now_iso()),
        )
        return int(cur.lastrowid)

    def pending_suggestions(self, chat_id: int) -> list[sqlite3.Row]:
        return self._q(
            """SELECT s.*, COALESCE(u.name,'') AS user_name FROM suggestions s
               LEFT JOIN users u ON u.user_id=s.user_id WHERE s.chat_id=? AND s.status='pending' ORDER BY s.id""",
            (chat_id,),
        )

    def get_suggestion(self, chat_id: int, sid: int) -> sqlite3.Row | None:
        rows = self._q("SELECT * FROM suggestions WHERE id=? AND chat_id=?", (sid, chat_id))
        return rows[0] if rows else None

    def set_suggestion_status(self, sid: int, status: str) -> None:
        self._x("UPDATE suggestions SET status=? WHERE id=?", (status, sid))

    # -- one-shot events (weekly / monthly posts) -------------------------
    def claim_event(self, chat_id: int, kind: str, key: str) -> bool:
        cur = self._x("INSERT OR IGNORE INTO events(chat_id,kind,key) VALUES(?,?,?)", (chat_id, kind, key))
        return cur.rowcount > 0

    def release_event(self, chat_id: int, kind: str, key: str) -> None:
        self._x("DELETE FROM events WHERE chat_id=? AND kind=? AND key=?", (chat_id, kind, key))
