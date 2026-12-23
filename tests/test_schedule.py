from datetime import datetime
from zoneinfo import ZoneInfo

import pytest

from soteria import schedule

NY = ZoneInfo("America/New_York")


@pytest.fixture(autouse=True)
def new_york(monkeypatch):
    monkeypatch.setenv("TZ", "America/New_York")


def runs(cron, start, count):
    ts = datetime.fromisoformat(start).replace(tzinfo=NY).timestamp()
    return [datetime.fromtimestamp(t, NY) for t in schedule.upcoming(cron, ts, count)]


def test_daily_time_stays_at_the_same_wall_clock_across_dst():
    for start in ("2027-03-12 12:00", "2027-11-05 12:00"):
        times = runs("0 3 * * *", start, 4)
        assert [(t.hour, t.minute) for t in times] == [(3, 0)] * 4
        assert [t.day - times[0].day for t in times] == [0, 1, 2, 3]


def test_time_skipped_by_spring_forward_still_runs_that_day_once():
    times = runs("30 2 * * *", "2027-03-13 12:00", 2)
    assert [(t.month, t.day) for t in times] == [(3, 14), (3, 15)]
    assert (times[1].hour, times[1].minute) == (2, 30)


def test_time_repeated_by_fall_back_runs_once():
    times = runs("30 1 * * *", "2027-11-06 12:00", 2)
    assert [t.day for t in times] == [7, 8]


def test_hourly_job_keeps_real_hourly_spacing_across_both_transitions():
    for start in ("2027-03-13 23:30", "2027-11-06 23:30"):
        times = [t.timestamp() for t in runs("0 * * * *", start, 6)]
        assert [b - a for a, b in zip(times, times[1:])] == [3600] * 5


@pytest.mark.parametrize(("expr", "ok"), [("0 3 * * *", True), ("*/5 1-4 * * 0", True), ("0 3 * *", False), ("0 3 * * * *", False), ("61 3 * * *", False)])
def test_valid(expr, ok):
    assert schedule.valid(expr) is ok


def test_unknown_time_zone_falls_back_to_utc(monkeypatch):
    monkeypatch.setenv("TZ", "Mars/Olympus")
    assert str(schedule.timezone()) == "UTC"
