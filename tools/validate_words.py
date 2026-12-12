#!/usr/bin/env python3
"""Validate data/words.csv (run after every edit):  python tools/validate_words.py [path]"""
import sys
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from physvocab.words import CATEGORIES, load_words_csv, validate_words  # noqa: E402

path = Path(sys.argv[1]) if len(sys.argv) > 1 else ROOT / "data" / "words.csv"
words = load_words_csv(path)
errors, warnings = validate_words(words)
print(f"{len(words)} words in {path.name}")
for slug, n in sorted(Counter(w.category for w in words).items()):
    print(f"  {CATEGORIES[slug][0] if slug in CATEGORIES else slug}: {n}")
for w in warnings:
    print("WARNING:", w)
for e in errors:
    print("ERROR:  ", e)
print("OK ✅" if not errors else f"{len(errors)} error(s) ❌")
sys.exit(1 if errors else 0)
