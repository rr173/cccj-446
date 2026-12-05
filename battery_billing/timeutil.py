"""Small ISO-8601 time helpers used by the HTTP and timeline layers."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Optional


def parse_dt(value: str | datetime) -> datetime:
    if isinstance(value, datetime):
        dt = value
    else:
        text = value.strip()
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        dt = datetime.fromisoformat(text)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat()


def now_iso() -> str:
    return iso(datetime.now(timezone.utc))


def overlaps(start_a: str, end_a: str, start_b: str, end_b: str) -> bool:
    return parse_dt(start_a) <= parse_dt(end_b) and parse_dt(start_b) <= parse_dt(end_a)


def contains(interval_start: str, interval_end: str, moment: str) -> bool:
    t = parse_dt(moment)
    return parse_dt(interval_start) <= t <= parse_dt(interval_end)
