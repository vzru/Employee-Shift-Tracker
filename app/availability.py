"""
Employees' usual availability (per weekday, plus the most hours they want in a
week) and their time off. Entered by an admin on Schedule > Availability; the
kiosk has no logins, so staff ask a manager.

The schedule uses them: a shift during APPROVED time off is a conflict that
blocks publishing; pending time off and shifts outside someone's availability
are warnings, and the "who can take this" list ranks people by them.
"""

from __future__ import annotations

from datetime import date, datetime, time, timedelta
from typing import Optional

from . import paths, storage
from .models import Availability, TimeOff
from .timeutil import parse_hhmm

WEEKDAY_PLURAL = ["Mondays", "Tuesdays", "Wednesdays", "Thursdays", "Fridays", "Saturdays", "Sundays"]


def load_availability() -> dict[str, Availability]:
    raw = storage.read_json(paths.availability_file(), default={})
    return {emp_id: Availability(**a) for emp_id, a in raw.items()}


def save_availability(emp_id: str, a: Availability) -> None:
    def mutator(current: dict) -> dict:
        current[emp_id] = a.model_dump()
        return current
    storage.update_json(paths.availability_file(), default={}, mutator=mutator)


def load_time_off() -> list[TimeOff]:
    raw = storage.read_json(paths.time_off_file(), default=[])
    return sorted((TimeOff(**t) for t in raw), key=lambda t: (t.start, t.start_time))


def save_time_off(items: list[TimeOff]) -> None:
    storage.write_json(paths.time_off_file(), [t.model_dump() for t in items])


def _short(t: time) -> str:
    h = t.hour % 12 or 12
    return f"{h}{f':{t.minute:02d}' if t.minute else ''}{'a' if t.hour < 12 else 'p'}"


def day_label(a: Availability, weekday: int) -> str:
    """"Any time", "Not available" or "4p–11p"."""
    d = a.days[weekday]
    if d.mode == "off":
        return "Not available"
    if d.mode == "between":
        return f"{_short(parse_hhmm(d.start))}–{_short(parse_hhmm(d.end))}"
    return "Any time"


def outside_availability(a: Optional[Availability], start: datetime, end: datetime) -> Optional[str]:
    """Why a shift falls outside the employee's availability on its start
    day, or None if it fits (or nothing is set)."""
    if a is None:
        return None
    wd = start.weekday()
    d = a.days[wd]
    if d.mode == "off":
        return f"Not available on {WEEKDAY_PLURAL[wd]}"
    if d.mode == "between":
        w0 = datetime.combine(start.date(), parse_hhmm(d.start))
        w1 = datetime.combine(start.date(), parse_hhmm(d.end))
        if w1 <= w0:
            w1 += timedelta(days=1)
        if start < w0 or end > w1:
            return f"Available only {day_label(a, wd)} on {WEEKDAY_PLURAL[wd]}"
    return None


def time_off_span(t: TimeOff) -> tuple[datetime, datetime]:
    start = datetime.combine(date.fromisoformat(t.start), parse_hhmm(t.start_time) if t.start_time else time(0))
    end_day = date.fromisoformat(t.end)
    if t.end_time:
        return start, datetime.combine(end_day, parse_hhmm(t.end_time))
    if end_day == date.max:             # no longer accepted, but it may be saved
        return start, datetime.max
    return start, datetime.combine(end_day + timedelta(days=1), time(0))


def time_off_label(t: TimeOff) -> str:
    s, e = date.fromisoformat(t.start), date.fromisoformat(t.end)
    text = f"{s:%a %b} {s.day}"
    if t.start_time:
        text += f" from {_short(parse_hhmm(t.start_time))}"
    if e != s or t.end_time:
        text += f" to {e:%a %b} {e.day}" if e != s else " to"
        if t.end_time:
            text += f" {_short(parse_hhmm(t.end_time))}"
    return text


def time_off_overlapping(emp_id: str, start: datetime, end: datetime,
                         items: list[TimeOff]) -> list[TimeOff]:
    """The employee's approved or pending time off overlapping [start, end)."""
    out = []
    for t in items:
        if t.employee_id != emp_id or t.status == "denied":
            continue
        s, e = time_off_span(t)
        if s < end and start < e:
            out.append(t)
    return out
