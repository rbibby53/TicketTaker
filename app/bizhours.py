"""Business-time arithmetic. Inputs and outputs are naive UTC datetimes; the schedule is local time."""

from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

MAX_DAYS = 3660


@dataclass(frozen=True)
class Schedule:
    tz: ZoneInfo
    days: frozenset[int] = frozenset({0, 1, 2, 3, 4})
    start: time = time(9, 0)
    end: time = time(17, 0)
    holidays: frozenset[date] = field(default_factory=frozenset)

    @property
    def usable(self) -> bool:
        return bool(self.days) and self.end > self.start

    def window(self, d: date) -> tuple[datetime, datetime] | None:
        """The business window of local date `d`, as naive UTC, or None if closed that day."""
        if d.weekday() not in self.days or d in self.holidays:
            return None
        a = datetime.combine(d, self.start, self.tz).astimezone(timezone.utc).replace(tzinfo=None)
        b = datetime.combine(d, self.end, self.tz).astimezone(timezone.utc).replace(tzinfo=None)
        return a, b


def _parse_time(s: str, default: time) -> time:
    try:
        h, m = (int(x) for x in str(s).split(":", 1))
        return time(h, m)
    except (ValueError, TypeError):
        return default


def schedule_from(cfg: dict, tz: ZoneInfo) -> Schedule:
    hol = set()
    for h in cfg.get("holidays") or []:
        try:
            hol.add(date.fromisoformat(str(h).strip()))
        except ValueError:
            pass
    return Schedule(
        tz=tz,
        days=frozenset(int(d) for d in cfg.get("days", [0, 1, 2, 3, 4]) if 0 <= int(d) <= 6),
        start=_parse_time(cfg.get("start", "09:00"), time(9)),
        end=_parse_time(cfg.get("end", "17:00"), time(17)),
        holidays=frozenset(hol),
    )


def _local_date(dt: datetime, tz: ZoneInfo) -> date:
    return dt.replace(tzinfo=timezone.utc).astimezone(tz).date()


def seconds_between(a: datetime, b: datetime, sched: Schedule | None) -> int:
    """Counted seconds from a to b (0 if b <= a). sched None = 24x7."""
    if b <= a:
        return 0
    if sched is None or not sched.usable:
        return int((b - a).total_seconds())
    total = 0
    d = _local_date(a, sched.tz) - timedelta(days=1)
    last = _local_date(b, sched.tz) + timedelta(days=1)
    n = 0
    while d <= last and n < MAX_DAYS:
        w = sched.window(d)
        if w:
            lo, hi = max(a, w[0]), min(b, w[1])
            if hi > lo:
                total += int((hi - lo).total_seconds())
        d += timedelta(days=1)
        n += 1
    return total


def add_seconds(start: datetime, seconds: int, sched: Schedule | None) -> datetime:
    """The moment `seconds` of counted time after `start`."""
    seconds = max(0, int(seconds))
    if sched is None or not sched.usable:
        return start + timedelta(seconds=seconds)
    remaining = seconds
    d = _local_date(start, sched.tz) - timedelta(days=1)
    for _ in range(MAX_DAYS):
        w = sched.window(d)
        if w and w[1] > start:
            lo = max(start, w[0])
            avail = int((w[1] - lo).total_seconds())
            if remaining <= avail:
                if remaining == 0 and lo > start and seconds > 0:
                    return lo
                return lo + timedelta(seconds=remaining)
            remaining -= avail
        d += timedelta(days=1)
    return start + timedelta(seconds=seconds)  # schedule never opens; fall back to wall clock


def is_open(at: datetime, sched: Schedule | None) -> bool:
    if sched is None or not sched.usable:
        return True
    w = sched.window(_local_date(at, sched.tz))
    return bool(w and w[0] <= at < w[1])
