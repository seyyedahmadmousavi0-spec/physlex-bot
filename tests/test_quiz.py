import random
from dataclasses import replace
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


def test_question_mentions_bilingual_prompt():
    w = WORDS[0]
    en2fa = build_question(w, "en2fa", "daily").splitlines()
    assert len(en2fa) == 3
    assert en2fa[0].startswith("\u200f\u2067📘")
    assert en2fa[0].endswith("معادل فارسی کدام است؟\u2069")
    assert en2fa[1] == f"\u200e\u2066🇬🇧 {w.term}\u2069"
    assert en2fa[2] == "\u200e\u2066Word of the Day · What is the Persian equivalent?\u2069"

    fa2en = build_question(w, "fa2en", "review").splitlines()
    assert len(fa2en) == 3
    assert fa2en[1] == f"\u200f\u2067🇮🇷 {w.fa}\u2069"
    assert fa2en[2] == "\u200e\u2066Review Time · Which English term is this?\u2069"

    long_word = replace(w, def_en="A" * 150)
    def2term = build_question(long_word, "def2term", "practice")
    assert len(def2term) <= 290
    assert def2term.count("\n") == 2
    assert def2term.count("\u2069") == 3
    assert def2term.endswith("\u200e\u2066Practice · Which term matches this definition?\u2069")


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
