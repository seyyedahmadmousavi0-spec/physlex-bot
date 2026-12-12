"""Quiz construction (question text, options, explanation) and word planning."""
from __future__ import annotations

import random
from dataclasses import dataclass
from datetime import date

from .db import DB, Chat
from .textutil import clip, norm_fa
from .words import CATEGORIES, MAX_DEF_EN_FOR_QUIZ, Word

DIRECTIONS = ("en2fa", "fa2en", "def2term")
DIRECTION_WEIGHTS = {"en2fa": 0.4, "fa2en": 0.3, "def2term": 0.3}

# One language per line. Headers follow the language of the question itself.
HEADERS_EN = {"daily": "Word of the Day", "review": "Review Time", "practice": "Practice"}
HEADERS_FA = {"daily": "کلمه‌ی امروز", "review": "مرور", "practice": "تمرین"}

RLM, LRM = "\u200f", "\u200e"
RLI, LRI, PDI = "\u2067", "\u2066", "\u2069"     # directional isolates


def rtl(line: str) -> str:
    """Persian line. The leading RLM sets the paragraph direction (messages, explanations); the isolate keeps
    the line's own direction inside a block that Telegram lays out as one piece (poll questions)."""
    return RLM + RLI + line + PDI


def ltr(line: str) -> str:
    """English line, same idea as rtl(). Without the isolate, a poll question (laid out right-to-left as a whole)
    moves trailing punctuation such as '?' to the wrong end of an English line."""
    return LRM + LRI + line + PDI


# Optional hook: the owner-panel add-on sets this to a function word -> Persian pronunciation ("" if none).
PRON_LOOKUP = None


def pronunciation(word) -> str:
    try:
        return (PRON_LOOKUP(word) if PRON_LOOKUP else "") or ""
    except Exception:
        return ""


REVIEW_INTERVALS_DAYS = [3, 7, 14]      # stage 1, 2, 3
REVIEW_PASS_RATE = 0.6
REVIEW_MIN_VOTES = 2

# Telegram limits (question 300, option 100, explanation 200 chars / 2 line feeds) with a safety margin
Q_LIMIT, EXPL_LIMIT = 290, 190


@dataclass
class Quiz:
    question: str
    options: list
    correct_idx: int
    explanation: str


@dataclass
class Plan:
    word_id: str
    direction: str
    kind: str   # 'daily' or 'review'


def available_directions(word: Word) -> list[str]:
    dirs = ["en2fa", "fa2en"]
    if word.def_en and len(word.def_en) <= MAX_DEF_EN_FOR_QUIZ:
        dirs.append("def2term")
    return dirs


def pick_direction(word: Word, rng: random.Random) -> str:
    dirs = available_directions(word)
    return rng.choices(dirs, weights=[DIRECTION_WEIGHTS[d] for d in dirs], k=1)[0]


def build_question(word: Word, direction: str, kind: str) -> str:
    """Bilingual question for Persian-speaking students, but each language lives on its OWN line:

        header            (Persian)
        the term / text   (English, or Persian for fa2en)
        instruction       (Persian)
        instruction       (English)

    Every line starts with an explicit direction mark (RLM / LRM). No flag emoji (they count as strong
    left-to-right characters) and no curly quotes (they stick to the wrong side in mixed text)."""
    cat_fa, _cat_en, emoji = CATEGORIES.get(word.category, ("", "", "🔹"))
    header = rtl(f"{emoji} {HEADERS_FA.get(kind, HEADERS_FA['practice'])} · {cat_fa}")
    # English lines carry no trailing punctuation: in a right-to-left block it would jump to the line's other end.
    if direction == "en2fa":
        body = ltr(f"🔤 {word.term}")
        ask_fa, ask_en = "معادل فارسی این اصطلاح کدام است؟", "Choose the Persian equivalent"
    elif direction == "fa2en":
        body = rtl(f"🔤 {word.fa}")
        ask_fa, ask_en = "معادل انگلیسی این اصطلاح کدام است؟", "Choose the English equivalent"
    elif direction == "def2term":
        body = ltr(f"🧠 {word.def_en.rstrip('.;:,! ')}")
        ask_fa, ask_en = "کدام اصطلاح با این تعریف می‌خواند؟", "Choose the term that matches this definition"
    else:
        raise ValueError(f"unknown direction {direction!r}")
    lines = [header, body, rtl(ask_fa), ltr(ask_en)]
    text = "\n".join(lines)
    if len(text) > Q_LIMIT:                      # very long definition: drop the English instruction, keep the rest
        text = "\n".join(lines[:3])
    return clip(text, Q_LIMIT)


def build_explanation(word: Word) -> str:
    """Shown by Telegram after a vote (max 200 chars / 3 lines): English line, then Persian lines."""
    persian = word.fa
    pron = pronunciation(word)
    if pron:
        persian += f" · 🗣 {pron}"
    lines = [ltr(f"✅ {word.term}"), rtl(persian)]
    if word.def_fa:
        lines.append(rtl(word.def_fa))
    return clip("\n".join(lines), EXPL_LIMIT, max_newlines=2)


def option_text(word: Word, direction: str) -> str:
    return word.fa if direction == "en2fa" else word.term


def _key(s: str) -> str:
    return norm_fa(s)


def build_options(word: Word, direction: str, pool: list[Word], rng: random.Random, n: int = 4):
    """Return (options, correct_idx) or None when there are not enough distractors."""
    correct = option_text(word, direction)
    word_names = {_key(word.fa), *(_key(a) for a in word.fa_alts)}
    word_conf = {c.lower() for c in word.confusables}

    def ok(w: Word) -> bool:
        if w.id == word.id or not w.enabled:
            return False
        if _key(option_text(w, direction)) == _key(correct):
            return False
        # never offer a synonym / alternative name of the right answer as a distractor
        other_names = {_key(w.fa), *(_key(a) for a in w.fa_alts)}
        if word_names & other_names:
            return False
        return True

    cands = [w for w in pool if ok(w)]
    chosen: list[Word] = []
    seen = {_key(correct)}

    def take(items: list[Word], limit: int) -> None:
        for w in items:
            if len(chosen) >= limit:
                return
            k = _key(option_text(w, direction))
            if k in seen:
                continue
            chosen.append(w)
            seen.add(k)

    # 1) deliberately confusable terms (either direction of the relation)
    conf = [w for w in cands if w.term.lower() in word_conf or word.term.lower() in {c.lower() for c in w.confusables}]
    rng.shuffle(conf)
    take(conf, min(2, n - 1))
    # 2) same category, preferring the same level
    same = [w for w in cands if w.category == word.category and w not in chosen]
    rng.shuffle(same)
    same.sort(key=lambda w: w.level != word.level)
    take(same, n - 1)
    # 3) anything else
    rest = [w for w in cands if w not in chosen]
    rng.shuffle(rest)
    take(rest, n - 1)

    if len(chosen) < 1:
        return None
    options = [option_text(w, direction) for w in chosen] + [correct]
    rng.shuffle(options)
    return options, options.index(correct)


def build_quiz(word: Word, direction: str, kind: str, pool: list[Word], rng: random.Random) -> Quiz:
    built = build_options(word, direction, pool, rng)
    if built is None:
        raise ValueError("not enough words to build distractors")
    options, idx = built
    return Quiz(build_question(word, direction, kind), options, idx, build_explanation(word))


# ---------------------------------------------------------------------------
# planning which word goes next
# ---------------------------------------------------------------------------
def eligible_words(db: DB, chat: Chat) -> list[Word]:
    cats, lvls = chat.category_set, chat.level_set
    return [w for w in db.all_words()
            if (not cats or w.category in cats) and (not lvls or w.level in lvls)]


def choose_new_word(db: DB, chat: Chat, rng: random.Random, exclude=()) -> Word | None:
    allowed = [w for w in eligible_words(db, chat) if w.id not in exclude]
    if not allowed:
        allowed = eligible_words(db, chat)
    if not allowed:
        return None
    used = db.used_ids(chat.chat_id)
    fresh = [w for w in allowed if w.id not in used]
    if not fresh:                       # every word has been used: start a new cycle
        db.reset_used(chat.chat_id)
        fresh = allowed
    recent = set(db.recent_categories(chat.chat_id, 2))
    varied = [w for w in fresh if w.category not in recent]
    return rng.choice(varied or fresh)


def make_plan(db: DB, chat: Chat, day: date, rng: random.Random, exclude=()) -> Plan | None:
    # a due review goes first, but never two review days in a row
    if db.last_daily_kind(chat.chat_id) != "review":
        for r in db.due_reviews(chat.chat_id, day.isoformat()):
            w = db.get_word(r["word_id"])
            if w and w.enabled and w.id not in exclude:
                return Plan(w.id, pick_direction(w, rng), "review")
    w = choose_new_word(db, chat, rng, exclude)
    if w is None:
        return None
    return Plan(w.id, pick_direction(w, rng), "daily")


def ensure_plan(db: DB, chat: Chat, day: date, rng: random.Random, *, replan: bool = False,
                exclude=()) -> Plan | None:
    """Return the stored plan for the next quiz, creating (and storing) one when needed."""
    fresh = db.get_chat(chat.chat_id) or chat
    if not replan and fresh.next_word_id:
        w = db.get_word(fresh.next_word_id)
        if w and w.enabled:
            direction = fresh.next_direction if fresh.next_direction in available_directions(w) \
                else pick_direction(w, rng)
            return Plan(w.id, direction, fresh.next_kind or "daily")
    plan = make_plan(db, fresh, day, rng, exclude)
    if plan:
        db.set_plan(fresh.chat_id, plan.word_id, plan.direction, plan.kind)
    else:
        db.set_plan(fresh.chat_id, None, None, None)
    return plan
