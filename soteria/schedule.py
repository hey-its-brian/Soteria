"""Cron expressions, always read in the container's time zone (TZ)."""

import os
from datetime import datetime
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from croniter import croniter


def timezone() -> ZoneInfo:
    try:
        return ZoneInfo(os.environ.get("TZ") or "UTC")
    except (ZoneInfoNotFoundError, ValueError):
        return ZoneInfo("UTC")


def valid(expr: str) -> bool:
    return len(expr.split()) == 5 and croniter.is_valid(expr)


def next_after(expr: str, ts: float) -> float:
    tz = timezone()
    it = croniter(expr, datetime.fromtimestamp(ts, tz))
    found = it.get_next(datetime).timestamp()
    # When clocks go back, 01:30 happens twice. A job at a fixed hour runs only the first time.
    if expr.split()[1].isdigit() and datetime.fromtimestamp(found, tz).fold:
        found = it.get_next(datetime).timestamp()
    return found


def upcoming(expr: str, ts: float, count: int = 3) -> list[float]:
    out = []
    for _ in range(count):
        ts = next_after(expr, ts)
        out.append(ts)
    return out
