"""
Time and work-week helpers.

All timestamps in this app are stored as ISO 8601 strings *without* timezone
(local system time), e.g. ``2026-07-04T09:30:00``. The business runs on one PC in
one location, so local naive time is the least surprising for the operator and
keeps the JSON human-readable.

Daylight saving follows the PC's own clock and time zone setting; the app has
no zone of its own. Times stay as the wall clock showed them, and lengths of
time (shift hours, rest between shifts) are the real time that passed
(``elapsed``): a 9 PM to 3 AM shift is 7 hours on the night the clocks go
back and 5 on the night they go forward. In the hour that happens twice when
the clocks go back, the second time round is stored with its UTC offset
("2026-11-01T01:30:00-05:00") so the two can be told apart.

"Week" everywhere in this app (shift storage bucketing, the admin Shifts page,
and overtime) means the work week defined by ``Settings.overtime.week_start_weekday``
(default Sunday) — see ``week_start_for`` below. This is deliberately NOT the
ISO 8601 week (which is always Monday-start and numbered); weeks are instead
keyed by their start date, so there's no ambiguous week-numbering scheme.
"""

from __future__ import annotations

import ctypes
from datetime import date, datetime, time, timedelta

# Format used for stored timestamps and for <input type="datetime-local"> values.
# Seconds included; no timezone suffix (local time).
TS_FORMAT = "%Y-%m-%dT%H:%M:%S"
# HTML datetime-local inputs submit minute precision "YYYY-MM-DDTHH:MM".
TS_FORMAT_MINUTE = "%Y-%m-%dT%H:%M"


def now_local() -> datetime:
    """Current local system time, seconds precision (drop microseconds)."""
    return datetime.now().replace(microsecond=0)


def utc_offset(dt: datetime) -> timedelta:
    """The PC's UTC offset at local wall time ``dt``, daylight saving
    included; ``dt.fold`` picks which of a repeated hour."""
    return dt.astimezone().utcoffset()


def in_repeated_hour(dt: datetime) -> bool:
    """True when ``dt`` is in the hour that happens twice (clocks going back)."""
    try:
        return utc_offset(dt.replace(fold=0)) != utc_offset(dt.replace(fold=1))
    except (OverflowError, OSError, ValueError):
        return False


def elapsed(start: datetime, end: datetime) -> timedelta:
    """Real time from ``start`` to ``end`` (local wall times) on the PC's
    clock: an hour more across the autumn change, an hour less across spring."""
    try:
        return (end - utc_offset(end)) - (start - utc_offset(start))
    except (OverflowError, OSError, ValueError):
        return end - start      # datetime.min/max sentinels, far-off dates


def instant(dt: datetime) -> datetime:
    """A local wall time as the moment it was (naive, in UTC), to sort and
    compare by: Python ignores ``fold`` when it compares naive datetimes, so
    the two 1:30s of a repeated hour would be equal."""
    try:
        return dt - utc_offset(dt)
    except (OverflowError, OSError, ValueError):
        return dt               # as in elapsed


def elapsed_hours(start: datetime, end: datetime) -> float:
    return elapsed(start, end).total_seconds() / 3600.0


def closest_to(dt: datetime, ref: datetime) -> datetime:
    """A typed wall time in the repeated hour, as whichever of the two is
    nearer ``ref`` (e.g. the kiosk's "now"). Other times are returned as is."""
    if not in_repeated_hour(dt):
        return dt
    return min((dt.replace(fold=0), dt.replace(fold=1)), key=lambda c: abs(elapsed(ref, c)))


def to_iso(dt: datetime) -> str:
    """Serialize a datetime to the stored string form. The second time round
    a repeated hour gets its UTC offset (see the module docstring)."""
    text = dt.strftime(TS_FORMAT)
    if dt.fold and in_repeated_hour(dt):
        off = int(utc_offset(dt).total_seconds() // 60)
        text += f"{'-' if off < 0 else '+'}{abs(off) // 60:02d}:{abs(off) % 60:02d}"
    return text


def parse_iso(value: str) -> datetime:
    """
    Parse a stored/submitted timestamp. Accepts both second precision
    (from storage) and minute precision (from datetime-local inputs), and
    the UTC offset ``to_iso`` adds in a repeated hour (returned as a local
    time with ``fold`` set).
    """
    value = value.strip()
    for fmt in (TS_FORMAT, TS_FORMAT_MINUTE):
        try:
            return datetime.strptime(value, fmt)
        except ValueError:
            continue
    # Last resort: let fromisoformat try (handles seconds/fractions/offsets).
    dt = datetime.fromisoformat(value)
    if dt.tzinfo is None:
        return dt
    local = dt.replace(tzinfo=None)
    second = in_repeated_hour(local) and utc_offset(local.replace(fold=1)) == dt.utcoffset()
    return local.replace(fold=1 if second else 0)


def to_offset_iso(dt: datetime) -> str:
    """A local wall time with its UTC offset at that instant, in whole
    seconds, e.g. "2026-12-25T15:00:00-05:00" (how the API sends times)."""
    off = int(utc_offset(dt).total_seconds() // 60)
    return (f"{dt.strftime(TS_FORMAT)}{'-' if off < 0 else '+'}"
            f"{abs(off) // 60:02d}:{abs(off) % 60:02d}")


def from_offset(value: datetime) -> datetime:
    """An instant with any UTC offset -> this PC's wall time then, with
    ``fold`` set in the second of a repeated hour, in whole seconds. (Not
    astimezone(), so utc_offset stays the one place that knows the PC's
    zone.) ValueError for a time too far off for the PC's clock."""
    try:
        utc = value.replace(tzinfo=None, microsecond=0) - value.utcoffset()
        # The offset then is one in use within a day either side of it.
        offsets = {utc_offset(utc + timedelta(days=d)) for d in (-1, 0, 1)}
        for local in sorted(utc + off for off in offsets):
            for fold in (0, 1):
                found = local.replace(fold=fold)
                if found - utc_offset(found) == utc:
                    return found
    except (OverflowError, OSError):
        pass
    raise ValueError("that time is out of range")


def time_zone_name() -> str | None:
    """The PC's time zone by its IANA name ("America/Toronto"), from the ICU
    library that's part of Windows; None when that isn't there."""
    try:
        name, error = ctypes.create_unicode_buffer(128), ctypes.c_int(0)
        size = ctypes.CDLL("icu.dll").ucal_getDefaultTimeZone(name, len(name), ctypes.byref(error))
    except (OSError, AttributeError):
        return None
    return name.value if error.value <= 0 and size > 0 and "/" in name.value else None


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
    """Raw duration in hours between two stored timestamps (not
    break-adjusted), as real time across a daylight saving change."""
    return elapsed_hours(parse_iso(clock_in_iso), parse_iso(clock_out_iso))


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
