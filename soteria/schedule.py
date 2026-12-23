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
    start = datetime.fromtimestamp(ts, timezone())
    return croniter(expr, start).get_next(datetime).timestamp()


def upcoming(expr: str, ts: float, count: int = 3) -> list[float]:
    out = []
    for _ in range(count):
        ts = next_after(expr, ts)
        out.append(ts)
    return out
