"""
Time and work-week helpers.

All timestamps in this app are stored as ISO 8601 strings *without* timezone
(local system time), e.g. ``2026-07-04T09:30:00``. The business runs on one PC in
one location, so local naive time is the least surprising for the operator and
keeps the JSON human-readable.

"Week" everywhere in this app (shift storage bucketing, the admin Shifts page,
and overtime) means the work week defined by ``Settings.overtime.week_start_weekday``
(default Sunday) — see ``week_start_for`` below. This is deliberately NOT the
ISO 8601 week (which is always Monday-start and numbered); weeks are instead
keyed by their start date, so there's no ambiguous week-numbering scheme.
"""

from __future__ import annotations

from datetime import date, datetime, time, timedelta

# Format used for stored timestamps and for <input type="datetime-local"> values.
# Seconds included; no timezone suffix (local time).
TS_FORMAT = "%Y-%m-%dT%H:%M:%S"
# HTML datetime-local inputs submit minute precision "YYYY-MM-DDTHH:MM".
TS_FORMAT_MINUTE = "%Y-%m-%dT%H:%M"


def now_local() -> datetime:
    """Current local system time, seconds precision (drop microseconds)."""
    return datetime.now().replace(microsecond=0)


def to_iso(dt: datetime) -> str:
    """Serialize a datetime to the stored string form."""
    return dt.strftime(TS_FORMAT)


def parse_iso(value: str) -> datetime:
    """
    Parse a stored/submitted timestamp. Accepts both second precision
    (from storage) and minute precision (from datetime-local inputs).
    """
    value = value.strip()
    for fmt in (TS_FORMAT, TS_FORMAT_MINUTE):
        try:
            return datetime.strptime(value, fmt)
        except ValueError:
            continue
    # Last resort: let fromisoformat try (handles seconds/fractions).
    return datetime.fromisoformat(value)


def week_start_for(dt: datetime | date, week_start_weekday: int = 6) -> date:
    """
    The date of the start of the work week containing ``dt`` (accepts either a
    ``date`` or a ``datetime``).

    ``week_start_weekday`` uses Python's Monday=0 .. Sunday=6 convention
    (default Sunday=6). This is the single function that defines "week" for
    shift storage bucketing, the admin Shifts page, and overtime.
    """
    d = dt.date() if isinstance(dt, datetime) else dt
    delta = (d.weekday() - week_start_weekday) % 7
    return date.fromordinal(d.toordinal() - delta)


def week_end_for(week_start: date) -> date:
    """The last day (inclusive) of a work week that starts on ``week_start``."""
    return week_start + timedelta(days=6)


def hours_between(clock_in_iso: str, clock_out_iso: str) -> float:
    """Raw duration in hours between two stored timestamps (not break-adjusted)."""
    delta = parse_iso(clock_out_iso) - parse_iso(clock_in_iso)
    return delta.total_seconds() / 3600.0


# --- Pay week and clock-out schedule (time-of-day boundaries) ------------------

def parse_hhmm(value: str) -> time:
    """"HH:MM" (24h) -> time."""
    hh, mm = value.split(":")
    return time(int(hh), int(mm))


def format_ampm(dt: datetime | time) -> str:
    """e.g. "6:00 AM" (portable: no %-I, which Windows strftime lacks)."""
    h = dt.hour % 12 or 12
    return f"{h}:{dt.minute:02d} {'AM' if dt.hour < 12 else 'PM'}"


def pay_week_start_for(dt: datetime, weekday: int, start_time: time) -> datetime:
    """
    Start of the pay week containing ``dt``: the latest moment at or before
    ``dt`` that falls on ``weekday`` (Monday=0 .. Sunday=6) at ``start_time``.
    With Saturday 06:00, a shift clocking in Saturday 05:30 belongs to the
    week that started the previous Saturday 06:00.
    """
    delta = (dt.weekday() - weekday) % 7
    start = datetime.combine(dt.date() - timedelta(days=delta), start_time)
    if start > dt:
        start -= timedelta(days=7)
    return start


def scheduled_clockout_after(clock_in: datetime, schedule: list[str]) -> datetime | None:
    """
    The first scheduled clock-out moment strictly after ``clock_in``, or None
    if the schedule is empty. ``schedule`` holds "HH:MM" or "" per weekday
    (Monday=0 .. Sunday=6); a time before noon means that night, so it lands
    on the next calendar morning (Friday "01:00" -> Saturday 1:00 AM).
    """
    best = None
    # Start a day early: Friday's 1 AM close falls on Saturday morning, which
    # is the next close for a shift clocked in early Saturday.
    for offset in range(-1, 8):
        day = clock_in.date() + timedelta(days=offset)
        t = schedule[day.weekday()] if len(schedule) > day.weekday() else ""
        if not t:
            continue
        at = parse_hhmm(t)
        moment = datetime.combine(day, at)
        if at < time(12, 0):
            moment += timedelta(days=1)
        if moment > clock_in and (best is None or moment < best):
            best = moment
    return best
