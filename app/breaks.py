"""
Breaks taken during a shift: the kiosk's "Take a break", used instead of
clocking out and in again, which split one shift into several.

A break is a start and a length in 15-minute steps, kept on the shift
(Shift.breaks). Nobody taps to come back: the break is over when its time is
up. It can be changed or removed from the kiosk until the shift is clocked out
(a mis-tap, back early, back late); after that a manager fixes it with the
break override on the Shifts page.

Breaks are unpaid. Payroll takes off the ones recorded in place of the
automatic deduction in Settings (payroll._break_minutes_for_shift), and only
the part inside the shift, so clocking out during a break, or correcting the
shift's times later, needs nothing done to the break itself.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from typing import Optional

from . import audit, repo
from .checks import Gone, Invalid
from .models import Employee, Settings, Shift, ShiftBreak
from .timeutil import (
    elapsed, format_ampm, from_offset, instant, now_local, parse_iso, to_iso,
)

STEP_MINUTES = 15
OPTIONS = tuple(range(STEP_MINUTES, 91, STEP_MINUTES))
MAX_MINUTES = OPTIONS[-1]
# A start this far ahead of the main PC's clock is a slip, not a plan.
MAX_AHEAD = timedelta(minutes=5)


@dataclass(frozen=True)
class Span:
    """A break with its times."""
    id: str
    minutes: int
    start: datetime
    end: datetime

    @property
    def label(self) -> str:
        """"2:30 PM – 3:00 PM"."""
        return f"{format_ampm(self.start)} – {format_ampm(self.end)}"


def _end(start: datetime, minutes: int) -> datetime:
    """``minutes`` of real time after ``start``, as the clock then reads (it
    can go back or forward in between)."""
    return from_offset((instant(start) + timedelta(minutes=minutes)).replace(tzinfo=timezone.utc))


def spans(shift: Shift) -> list[Span]:
    """The shift's breaks, earliest first."""
    found = [Span(b.id, b.minutes, start := parse_iso(b.start), _end(start, b.minutes))
             for b in shift.breaks]
    return sorted(found, key=lambda s: instant(s.start))


def taken(shift: Shift) -> list[Span]:
    """The breaks that fall inside the shift, at least in part."""
    return [s for s in spans(shift) if _minutes_inside(s, shift) > 0]


def _minutes_inside(span: Span, shift: Shift) -> float:
    begins = max(instant(span.start), instant(parse_iso(shift.clock_in)))
    ends = instant(span.end)
    if shift.clock_out:
        ends = min(ends, instant(parse_iso(shift.clock_out)))
    return max(0.0, (ends - begins).total_seconds() / 60)


def taken_minutes(shift: Shift) -> int:
    """Whole minutes of break inside the shift (all of each, while it's open)."""
    return round(sum(_minutes_inside(s, shift) for s in spans(shift)))


def default_minutes(settings: Settings) -> int:
    """The length offered first: the one in Settings when it's an option."""
    usual = settings.break_rules.duration_minutes
    return usual if usual in OPTIONS else 30


@dataclass(frozen=True)
class Saved:
    week_start: date            # the week whose file holds the shift
    shift: Shift
    span: Span
    before: Optional[Span]      # what it was, for one changed; None for a new one


def open_shift(employee_id: str, settings: Settings) -> tuple[date, Shift]:
    """Their open shift and its week, or repo.NotClockedIn."""
    # Closes a shift whose closing time has passed first, so a break is never
    # added to one that should have ended.
    _closed, open_map = repo.sweep(settings)
    found = open_map.get(employee_id)
    if found is None:
        raise repo.NotClockedIn()
    return found


def find(shift: Shift, break_id: str) -> Span:
    """One of a shift's breaks, or Gone."""
    found = next((s for s in spans(shift) if s.id == break_id), None)
    if found is None:
        raise Gone("That break was changed or removed since. Try again")
    return found


def save(employee_id: str, start: datetime, minutes: int, settings: Settings,
         break_id: str = "", now: Optional[datetime] = None, new_id: str = "") -> Saved:
    """Add a break to the employee's open shift (as ``new_id``, if given), or
    with ``break_id`` change one. A ValueError says why it can't be: Invalid,
    Gone or repo.NotClockedIn."""
    now = now or now_local()
    if minutes not in OPTIONS:
        raise Invalid({"minutes": f"Choose a break of {OPTIONS[0]} to {MAX_MINUTES} minutes"})
    if instant(start) > instant(now + MAX_AHEAD):
        raise Invalid({"start": "That break hasn't started yet. Check the time"})
    week_start, shift = open_shift(employee_id, settings)
    began = parse_iso(shift.clock_in)
    if start.replace(second=0) == began.replace(second=0):
        start = began           # the screen's times have no seconds
    if instant(start) < instant(began):
        raise Invalid({"start": "A break can't start before the clock-in"})
    new = Span(break_id or new_id or repo.new_id(), minutes, start, _end(start, minutes))
    before: list[Optional[Span]] = [None]

    def change(current: Shift) -> list[ShiftBreak]:
        before[0] = find(current, break_id) if break_id else None
        for other in spans(current):
            if other.id != new.id and (instant(other.start) < instant(new.end)
                                       and instant(new.start) < instant(other.end)):
                raise Invalid({"start": f"That overlaps the break {other.label}"})
        kept = [b for b in current.breaks if b.id != new.id]
        return kept + [ShiftBreak(id=new.id, start=to_iso(new.start), minutes=minutes)]

    return Saved(week_start, repo.change_breaks(week_start, shift.id, change), new, before[0])


def remove(employee_id: str, break_id: str, settings: Settings) -> Saved:
    """Take a break off the employee's open shift."""
    week_start, shift = open_shift(employee_id, settings)
    gone: list[Span] = []

    def change(current: Shift) -> list[ShiftBreak]:
        gone[:] = [find(current, break_id)]
        return [b for b in current.breaks if b.id != break_id]

    return Saved(week_start, repo.change_breaks(week_start, shift.id, change), gone[0], gone[0])


# --- From the kiosk: saved, put in the audit log, and what to say ----------------

def _log(action: str, employee: Employee, saved: Saved, **extra) -> None:
    audit.log(action, "kiosk", employee_id=employee.id, name=employee.name,
              shift_id=saved.shift.id, break_start=to_iso(saved.span.start),
              minutes=saved.span.minutes, **extra)


def take(employee: Employee, start: datetime, minutes: int, settings: Settings,
         break_id: str = "", now: Optional[datetime] = None, new_id: str = "") -> tuple[Saved, str]:
    """``save``, from the kiosk."""
    now = now or now_local()
    saved = save(employee.id, start, minutes, settings, break_id, now, new_id)
    if saved.before:
        _log("break_changed", employee, saved, old_break_start=to_iso(saved.before.start),
             old_minutes=saved.before.minutes)
    else:
        _log("break_added", employee, saved)
    return saved, said(employee, saved.span, now)


def said(employee: Employee, span: Span, now: datetime) -> str:
    if elapsed(now, span.end) > timedelta(0):
        return f"{employee.short_name} on break until {format_ampm(span.end)}"
    return f"{employee.short_name} break saved: {span.label}"


def take_back(employee: Employee, break_id: str, settings: Settings) -> tuple[Saved, str]:
    """``remove``, from the kiosk."""
    saved = remove(employee.id, break_id, settings)
    _log("break_removed", employee, saved)
    return saved, f"{employee.short_name} break removed"
