"""Vocabulary model, CSV loader and validator."""
from __future__ import annotations

import csv
import re
from dataclasses import dataclass
from pathlib import Path

from .textutil import norm_fa

# slug -> (Persian name, English name, emoji)
CATEGORIES: dict[str, tuple[str, str, str]] = {
    "mechanics": ("مکانیک کلاسیک", "Classical Mechanics", "⚙️"),
    "electromagnetism": ("الکترومغناطیس", "Electromagnetism", "🧲"),
    "quantum": ("مکانیک کوانتومی", "Quantum Mechanics", "⚛️"),
    "thermo": ("ترمودینامیک و مکانیک آماری", "Thermodynamics & Statistical Mechanics", "🔥"),
    "optics": ("اپتیک", "Optics", "🔦"),
    "relativity": ("نسبیت و کیهان‌شناسی", "Relativity & Cosmology", "🌌"),
    "condensed": ("ماده‌ی چگال", "Condensed Matter", "💎"),
    "nuclear": ("هسته‌ای و ذرات", "Nuclear & Particle Physics", "☢️"),
    "mathphys": ("ریاضی فیزیک", "Mathematical Physics", "📐"),
    "lab": ("فیزیک تجربی و آزمایشگاه", "Experimental Physics & Lab", "🔬"),
}

# slug -> Persian label (ordered from easy to hard)
LEVELS: dict[str, str] = {
    "basic": "مقدماتی",
    "intermediate": "کارشناسی",
    "advanced": "ارشد / پیشرفته",
}

CSV_FIELDS = [
    "term", "fa", "fa_alt", "category", "level",
    "def_en", "def_fa", "example", "etymology", "confusables",
]

MAX_OPTION_LEN = 100
MAX_DEF_EN_FOR_QUIZ = 150


@dataclass(frozen=True)
class Word:
    id: str
    term: str
    fa: str
    fa_alt: str
    category: str
    level: str
    def_en: str = ""
    def_fa: str = ""
    example: str = ""
    etymology: str = ""
    confusables: tuple = ()
    source: str = "builtin"
    enabled: bool = True

    @property
    def fa_alts(self) -> tuple:
        return tuple(x.strip() for x in re.split(r"[;؛|]", self.fa_alt or "") if x.strip())

    @property
    def fa_display(self) -> str:
        """Primary Persian name followed by alternatives in parentheses."""
        alts = self.fa_alts
        return f"{self.fa} ({'، '.join(alts)})" if alts else self.fa


def slugify(term: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", term.lower()).strip("-")


def split_list(value: str) -> tuple:
    return tuple(x.strip() for x in re.split(r"[;؛|]", value or "") if x.strip())


def resolve_category(text: str) -> str | None:
    """Map a slug / English name / Persian name typed by an admin to a category slug.

    Exact matches win; otherwise a *unique* partial match is accepted ("هسته‌ای" -> nuclear).
    """
    key = norm_fa(text)
    if not key:
        return None
    names = {slug: {slug, norm_fa(fa), en.lower()} for slug, (fa, en, _e) in CATEGORIES.items()}
    for slug, forms in names.items():
        if key in forms:
            return slug
    if len(key) >= 3:
        hits = [slug for slug, forms in names.items() if any(key in f for f in forms)]
        if len(hits) == 1:
            return hits[0]
    return None


def resolve_level(text: str) -> str | None:
    key = norm_fa(text)
    for slug, fa in LEVELS.items():
        if key in {slug, norm_fa(fa), norm_fa(fa.split(" / ")[0])}:
            return slug
    aliases = {"easy": "basic", "mid": "intermediate", "hard": "advanced", "ارشد": "advanced",
               "پیشرفته": "advanced", "متوسط": "intermediate", "مقدماتی": "basic"}
    return aliases.get(key)


def load_words_csv(path: Path) -> list[Word]:
    words: list[Word] = []
    with open(path, encoding="utf-8-sig", newline="") as f:
        reader = csv.DictReader(f)
        for row in reader:
            row = {k: (v or "").strip() for k, v in row.items() if k}
            if not row.get("term") or row["term"].startswith("#"):
                continue
            words.append(
                Word(
                    id=slugify(row["term"]),
                    term=row["term"],
                    fa=row.get("fa", ""),
                    fa_alt=row.get("fa_alt", ""),
                    category=row.get("category", ""),
                    level=row.get("level", "") or "intermediate",
                    def_en=row.get("def_en", ""),
                    def_fa=row.get("def_fa", ""),
                    example=row.get("example", ""),
                    etymology=row.get("etymology", ""),
                    confusables=split_list(row.get("confusables", "")),
                )
            )
    return words


def validate_words(words: list[Word]) -> tuple[list[str], list[str]]:
    """Return (errors, warnings) for a word list."""
    errors: list[str] = []
    warnings: list[str] = []
    seen_terms: dict[str, str] = {}
    seen_fa: dict[str, str] = {}
    seen_ids: dict[str, str] = {}
    by_term = {w.term.lower(): w for w in words}

    for w in words:
        tag = f"[{w.term}]"
        if not w.id:
            errors.append(f"{tag} cannot build an id from the term")
        if w.id in seen_ids:
            errors.append(f"{tag} duplicate id with [{seen_ids[w.id]}]")
        seen_ids[w.id] = w.term
        if not w.fa:
            errors.append(f"{tag} missing Persian equivalent (fa)")
        if w.category not in CATEGORIES:
            errors.append(f"{tag} unknown category {w.category!r}")
        if w.level not in LEVELS:
            errors.append(f"{tag} unknown level {w.level!r}")
        if w.term.lower() in seen_terms:
            errors.append(f"{tag} duplicate term")
        seen_terms[w.term.lower()] = w.term
        k = norm_fa(w.fa)
        if k in seen_fa:
            errors.append(f"{tag} Persian equivalent duplicates [{seen_fa[k]}]")
        seen_fa[k] = w.term
        if len(w.term) > MAX_OPTION_LEN or len(w.fa) > MAX_OPTION_LEN:
            errors.append(f"{tag} term/fa longer than {MAX_OPTION_LEN} characters")
        if w.def_en and len(w.def_en) > MAX_DEF_EN_FOR_QUIZ:
            errors.append(f"{tag} def_en longer than {MAX_DEF_EN_FOR_QUIZ} characters ({len(w.def_en)})")
        if not w.def_en:
            warnings.append(f"{tag} has no def_en (definition quizzes disabled for it)")
        if not w.def_fa:
            warnings.append(f"{tag} has no def_fa")
        for c in w.confusables:
            if c.lower() not in by_term:
                errors.append(f"{tag} confusable {c!r} is not a term in the list")
            elif c.lower() == w.term.lower():
                errors.append(f"{tag} lists itself as confusable")

    # alternatives must not collide with another word's primary/alt names
    names: dict[str, str] = {}
    for w in words:
        for n in (w.fa, *w.fa_alts):
            k = norm_fa(n)
            if k in names and names[k] != w.term:
                errors.append(f"[{w.term}] name {n!r} is also used by [{names[k]}]")
            names.setdefault(k, w.term)

    counts: dict[str, int] = {}
    for w in words:
        counts[w.category] = counts.get(w.category, 0) + 1
    for slug in CATEGORIES:
        if counts.get(slug, 0) < 4:
            warnings.append(f"category {slug!r} has fewer than 4 words ({counts.get(slug, 0)})")
    return errors, warnings
