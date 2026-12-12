import random
from pathlib import Path

from physvocab.quiz import (DIRECTIONS, available_directions, build_explanation, build_options,
                            build_question, build_quiz, ensure_plan, make_plan)
from physvocab.words import load_words_csv, validate_words

ROOT = Path(__file__).resolve().parent.parent
WORDS = load_words_csv(ROOT / "data" / "words.csv")


def test_dataset_is_valid():
    errors, warnings = validate_words(WORDS)
    assert errors == []
    assert warnings == []
    assert len(WORDS) >= 120


def test_every_word_every_direction_builds_valid_quiz():
    rng = random.Random(7)
    for w in WORDS:
        for d in available_directions(w):
            for _ in range(5):
                q = build_quiz(w, d, "daily", WORDS, rng)
                assert len(q.options) == 4
                assert len(set(q.options)) == 4
                assert all(1 <= len(o) <= 100 for o in q.options)
                assert 1 <= len(q.question) <= 300
                assert len(q.explanation) <= 200 and q.explanation.count("\n") <= 2
                right = w.fa if d == "en2fa" else w.term
                assert q.options[q.correct_idx] == right


def test_distractors_are_never_synonyms_of_the_answer():
    rng = random.Random(3)
    for w in WORDS:
        alts = {w.fa, *w.fa_alts}
        for _ in range(10):
            opts, idx = build_options(w, "en2fa", WORDS, rng)
            wrong = [o for i, o in enumerate(opts) if i != idx]
            assert not (set(wrong) & alts)


def test_confusables_are_preferred():
    rng = random.Random(5)
    w = next(x for x in WORDS if x.term == "permittivity")
    hits = sum("تراوایی مغناطیسی" in build_options(w, "en2fa", WORDS, rng)[0] for _ in range(30))
    assert hits == 30


import re

PERSIAN = re.compile(r"[\u0600-\u06FF]")
LATIN = re.compile(r"[A-Za-z]")
MARKS = "\u200e\u200f"


def test_poll_question_is_single_language_and_every_line_has_a_direction_mark():
    rng = random.Random(11)
    for w in WORDS:
        for d in available_directions(w):
            for kind in ("daily", "review", "practice"):
                q = build_question(w, d, kind)
                for line in q.split("\n"):
                    assert line[0] in MARKS, (w.term, d, line)       # explicit direction on every line
                    assert "\U0001F1EE" not in line and "\U0001F1EC" not in line   # no strong-LTR flag emoji
                    assert "“" not in line and "”" not in line
                if d == "fa2en":
                    assert not LATIN.search(q), (w.term, q)           # Persian question: no English letters
                    assert all(l[0] == "\u200f" for l in q.split("\n"))
                else:
                    assert not PERSIAN.search(q), (w.term, q)         # English question: no Persian letters
                    assert all(l[0] == "\u200e" for l in q.split("\n"))
                assert "\n\n" not in q                                # no blank lines (clients collapse them)


def test_question_headers_follow_the_question_language():
    w = WORDS[0]
    assert "Word of the Day" in build_question(w, "en2fa", "daily")
    assert "کلمه‌ی امروز" in build_question(w, "fa2en", "daily")
    assert "Review Time" in build_question(w, "def2term", "review")
    assert "مرور" in build_question(w, "fa2en", "review")
    assert "Practice" in build_question(w, "def2term", "practice")


def test_explanation_lines_are_separated_by_language():
    for w in WORDS:
        lines = build_explanation(w).split("\n")
        assert 2 <= len(lines) <= 3
        assert lines[0].lstrip(MARKS).startswith("✅ ") and not PERSIAN.search(lines[0])    # English-only line
        assert lines[0][0] == "\u200e"
        assert all(l[0] == "\u200f" for l in lines[1:])
        assert w.fa in lines[1]                                                          # Persian equivalent


def test_pronunciation_hook_goes_on_the_persian_line():
    from physvocab import quiz as quiz_mod
    quiz_mod.PRON_LOOKUP = lambda word: "هَف‌لایف"
    w = next(x for x in WORDS if x.term == "half-life")
    lines = build_explanation(w).split("\n")
    assert "🗣 هَف‌لایف" in lines[1] and "نیمه‌عمر" in lines[1] and not PERSIAN.search(lines[0])


def test_explanation_contains_answer():
    w = next(x for x in WORDS if x.term == "eigenvalue")
    assert "مقدار ویژه" in build_explanation(w)


def test_no_repeat_until_all_words_used(db, rng):
    from datetime import date
    chat = db.upsert_chat(-1, "g", "supergroup", None, "20:00")
    seen = []
    n = len(db.all_words())
    for _ in range(n):
        plan = ensure_plan(db, chat, date(2026, 12, 10), rng, replan=True)
        db.mark_used(chat.chat_id, plan.word_id)
        seen.append(plan.word_id)
    assert len(set(seen)) == n          # every word exactly once
    again = ensure_plan(db, chat, date(2026, 12, 10), rng, replan=True)
    assert again is not None            # a new cycle begins


def test_category_filter_and_level_filter(db, rng):
    from datetime import date
    chat = db.upsert_chat(-2, "g", "supergroup", None, "20:00")
    db.update_chat(-2, categories="quantum", levels="advanced")
    chat = db.get_chat(-2)
    for _ in range(20):
        plan = make_plan(db, chat, date(2026, 12, 10), rng)
        w = db.get_word(plan.word_id)
        assert w.category == "quantum" and w.level == "advanced"


def test_reveal_post_keeps_each_language_on_its_own_lines():
    from physvocab import texts
    from physvocab import quiz as quiz_mod
    quiz_mod.PRON_LOOKUP = lambda word: "تست"
    for w in WORDS:
        out = texts.reveal_text(w, 5, 3, "Ali", [("Sara", 4)], False)
        for line in out.split("\n"):
            if not line:
                continue
            assert line[0] in MARKS, (w.term, line)
            body = re.sub(r"<[^>]+>", "", line)                  # strip HTML tags / link urls
            body = re.sub(r"https?://\S+", "", body)
            if line[0] == "\u200e":                               # English lines: no Persian letters
                assert not PERSIAN.search(body), (w.term, line)
        assert "🗣 تلفظ: تست" in out and out.count("🗣") == 1
