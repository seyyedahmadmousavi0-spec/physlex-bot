"""Configuration loaded from environment variables (.env supported)."""
from __future__ import annotations

import os
import re
from dataclasses import dataclass
from pathlib import Path
from zoneinfo import ZoneInfo

from .textutil import to_ascii_digits

BASE_DIR = Path(__file__).resolve().parent.parent

try:  # optional dependency
    from dotenv import load_dotenv

    load_dotenv(BASE_DIR / ".env")
except ImportError:  # pragma: no cover
    pass


def parse_hhmm(value: str) -> tuple[int, int]:
    """Parse 'HH:MM' (Persian digits allowed). Raises ValueError when invalid."""
    m = re.fullmatch(r"\s*(\d{1,2})[:٫.](\d{2})\s*", to_ascii_digits(value or ""))
    if not m:
        raise ValueError(f"invalid time: {value!r}")
    h, mi = int(m.group(1)), int(m.group(2))
    if not (0 <= h <= 23 and 0 <= mi <= 59):
        raise ValueError(f"invalid time: {value!r}")
    return h, mi


def normalize_hhmm(value: str) -> str:
    h, m = parse_hhmm(value)
    return f"{h:02d}:{m:02d}"


@dataclass(frozen=True)
class Config:
    token: str
    tz: ZoneInfo
    default_quiz_time: str = "20:00"
    reveal_after_min: int = 180
    catchup_min: int = 180
    weekly_weekday: int = 4          # Python weekday: Monday=0 ... Friday=4
    weekly_time: str = "23:30"
    monthly_time: str = "21:30"
    db_path: Path = BASE_DIR / "data" / "bot.sqlite3"
    words_csv: Path = BASE_DIR / "data" / "words.csv"
    owner_ids: frozenset = frozenset()
    proxy_url: str | None = None
    base_url: str | None = None
    enable_tts: bool = False
    log_level: str = "INFO"


def _int(name: str, default: int) -> int:
    raw = os.getenv(name, "").strip()
    return int(raw) if raw else default


def load_config() -> Config:
    token = os.getenv("BOT_TOKEN", "").strip()
    if not token:
        raise SystemExit("BOT_TOKEN is not set. Copy .env.example to .env and fill it in.")
    owners = frozenset(
        int(x) for x in re.split(r"[,\s]+", os.getenv("OWNER_IDS", "").strip()) if x.strip().lstrip("-").isdigit()
    )
    db_path = Path(os.getenv("DB_PATH", "") or (BASE_DIR / "data" / "bot.sqlite3"))
    words_csv = Path(os.getenv("WORDS_CSV", "") or (BASE_DIR / "data" / "words.csv"))
    return Config(
        token=token,
        tz=ZoneInfo(os.getenv("TIMEZONE", "Asia/Tehran")),
        default_quiz_time=normalize_hhmm(os.getenv("QUIZ_TIME", "20:00")),
        reveal_after_min=_int("REVEAL_AFTER_MINUTES", 180),
        catchup_min=_int("CATCHUP_MINUTES", 180),
        weekly_weekday=_int("WEEKLY_WEEKDAY", 4),
        weekly_time=normalize_hhmm(os.getenv("WEEKLY_TIME", "23:30")),
        monthly_time=normalize_hhmm(os.getenv("MONTHLY_TIME", "21:30")),
        db_path=db_path,
        words_csv=words_csv,
        owner_ids=owners,
        proxy_url=os.getenv("PROXY_URL", "").strip() or None,
        base_url=os.getenv("TELEGRAM_BASE_URL", "").strip() or None,
        enable_tts=os.getenv("ENABLE_TTS", "0").strip() in {"1", "true", "yes"},
        log_level=os.getenv("LOG_LEVEL", "INFO").strip().upper(),
    )
