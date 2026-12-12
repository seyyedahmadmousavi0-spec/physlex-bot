"""Small text helpers (Persian digits, HTML escaping, clipping...)."""
from __future__ import annotations

import html
import re

LRM = "\u200e"  # Left-to-right mark
RLM = "\u200f"  # Right-to-left mark

_TO_FA = str.maketrans("0123456789", "۰۱۲۳۴۵۶۷۸۹")
_TO_ASCII = str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩", "01234567890123456789")


def fa_num(x) -> str:
    """Convert any digits in ``str(x)`` to Persian digits."""
    return str(x).translate(_TO_FA)


def to_ascii_digits(s: str) -> str:
    """Convert Persian/Arabic-Indic digits to ASCII digits."""
    return (s or "").translate(_TO_ASCII)


def pct(ratio: float) -> str:
    """0.756 -> '۷۶٪'."""
    return fa_num(round(ratio * 100)) + "٪"


def esc(s) -> str:
    """Escape text for Telegram HTML parse mode."""
    return html.escape(str(s), quote=False)


def norm_fa(s: str) -> str:
    """Normalise Persian text for comparisons (Arabic yeh/kaf, ZWNJ, case, spaces)."""
    s = (s or "")
    s = s.replace("ي", "ی").replace("ك", "ک").replace("ۀ", "ه").replace("ة", "ه")
    s = s.replace("\u200c", " ").replace(RLM, "").replace(LRM, "")
    return re.sub(r"\s+", " ", s).strip().lower()


def clip(s: str, limit: int, max_newlines: int | None = None) -> str:
    """Clip *s* to *limit* characters (adds an ellipsis) and optionally cap line feeds."""
    s = (s or "").strip()
    if max_newlines is not None:
        parts = s.split("\n")
        if len(parts) - 1 > max_newlines:
            head = parts[:max_newlines]
            tail = " ".join(parts[max_newlines:])
            s = "\n".join(head + [tail])
    if len(s) <= limit:
        return s
    return s[: limit - 1].rstrip() + "…"
