"""Jalali (Persian) calendar helpers."""
from __future__ import annotations

from datetime import date, timedelta

import jdatetime

from .textutil import fa_num

MONTHS = ["فروردین", "اردیبهشت", "خرداد", "تیر", "مرداد", "شهریور",
          "مهر", "آبان", "آذر", "دی", "بهمن", "اسفند"]


def to_jalali(d: date) -> jdatetime.date:
    return jdatetime.date.fromgregorian(date=d)


def fmt(d: date) -> str:
    j = to_jalali(d)
    return f"{fa_num(j.day)} {MONTHS[j.month - 1]} {fa_num(j.year)}"


def month_label(j_year: int, j_month: int) -> str:
    return f"{MONTHS[j_month - 1]} {fa_num(j_year)}"


def month_range(j_year: int, j_month: int) -> tuple[date, date]:
    """First and last Gregorian dates (inclusive) of a Jalali month."""
    first = jdatetime.date(j_year, j_month, 1)
    ny, nm = (j_year + 1, 1) if j_month == 12 else (j_year, j_month + 1)
    nxt = jdatetime.date(ny, nm, 1)
    return first.togregorian(), nxt.togregorian() - timedelta(days=1)


def month_containing(d: date) -> tuple[date, date, str]:
    j = to_jalali(d)
    s, e = month_range(j.year, j.month)
    return s, e, month_label(j.year, j.month)


def previous_month(d: date) -> tuple[date, date, str, str]:
    """Range/label/key of the Jalali month before the one containing *d*."""
    j = to_jalali(d)
    y, m = (j.year - 1, 12) if j.month == 1 else (j.year, j.month - 1)
    s, e = month_range(y, m)
    return s, e, month_label(y, m), f"{y}-{m:02d}"


def week_start(d: date) -> date:
    """Iranian week starts on Saturday."""
    return d - timedelta(days=(d.weekday() + 2) % 7)
