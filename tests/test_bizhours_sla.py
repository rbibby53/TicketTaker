from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from app.bizhours import Schedule, add_seconds, schedule_from, seconds_between
from app.models import priority_for

NY = ZoneInfo("America/New_York")
SCHED = schedule_from({"days": [0, 1, 2, 3, 4], "start": "09:00", "end": "17:00", "holidays": ["2026-12-25"]}, NY)


def utc(y, m, d, h, mi=0):
    """Local New York wall time → naive UTC."""
    return datetime(y, m, d, h, mi, tzinfo=NY).astimezone(ZoneInfo("UTC")).replace(tzinfo=None)


def test_priority_matrix():
    assert priority_for(1, 1) == 1
    assert priority_for(1, 2) == priority_for(2, 1) == 2
    assert priority_for(2, 2) == priority_for(1, 3) == 3
    assert priority_for(3, 3) == priority_for(2, 3) == 4


def test_seconds_between_skips_nights_and_weekends():
    # Fri 16:00 → Mon 10:00 = 1h Friday + 1h Monday
    assert seconds_between(utc(2026, 11, 27, 16), utc(2026, 11, 30, 10), SCHED) == 2 * 3600
    assert seconds_between(utc(2026, 11, 28, 10), utc(2026, 11, 28, 15), SCHED) == 0  # Saturday
    assert seconds_between(utc(2026, 11, 30, 10), utc(2026, 11, 30, 9), SCHED) == 0


def test_add_seconds_rolls_over_days_and_holidays():
    # 8 business hours from Thu Dec 24 16:00 → Dec 25 holiday → Fri Dec 26? (Dec 26 2026 is a Saturday) → Mon 28 16:00
    assert add_seconds(utc(2026, 12, 24, 16), 8 * 3600, SCHED) == utc(2026, 12, 28, 16)
    # starting before opening counts from 09:00
    assert add_seconds(utc(2026, 11, 30, 7), 3600, SCHED) == utc(2026, 11, 30, 10)
    # 24x7
    start = datetime(2026, 1, 1, 0, 0)
    assert add_seconds(start, 90, None) == start + timedelta(seconds=90)


def test_dst_change_uses_local_hours():
    # Mar 9 2026 is the Monday after US DST starts; 09:00 local is 13:00 UTC
    assert add_seconds(utc(2026, 3, 6, 16, 30), 3600, SCHED) == utc(2026, 3, 9, 9, 30)


def test_round_trip():
    a = utc(2026, 11, 30, 11)
    b = add_seconds(a, 20 * 3600, SCHED)
    assert seconds_between(a, b, SCHED) == 20 * 3600


def test_schedule_without_days_is_24x7():
    s = Schedule(tz=NY, days=frozenset())
    assert seconds_between(datetime(2026, 1, 1), datetime(2026, 1, 2), s) == 86400
