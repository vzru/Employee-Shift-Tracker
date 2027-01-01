"""
Recorded shifts as the Shifts page and the iPad and Mac app show them, a week
at a time, and correcting them by hand.

A shift stays in the week file it was recorded in, whatever its times are
changed to; payroll finds it there (repo.shifts_of_weeks). Its unpaid break can
be set by hand (app/repo.py's break overrides), which counts as part of it: one
version covers both.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Any, Optional

from . import audit, breaks, payroll, repo, versions
from .checks import Invalid
from .models import Employee, Settings, Shift
from .timeutil import elapsed, hours_between, parse_iso


def record(shift: Optional[Shift], override: Optional[int]) -> dict:
    """What an edit changes: the shift and its break set by hand."""
    return {"shift": shift, "break": override}


def find(week: date, shift_id: str) -> tuple[Optional[Shift], Optional[int]]:
    """(the shift in that week's file, its break set by hand)"""
    shift = next((s for s in repo.load_week_shifts(week) if s.id == shift_id), None)
    return shift, repo.load_adjustments(week).get(shift_id, {}).get("minutes")


# --- A week -------------------------------------------------------------------------

@dataclass
class Row:
    """A recorded shift and what's worked out about it."""
    shift: Shift
    name: str
    version: str
    clock_in: datetime
    clock_out: Optional[datetime]
    # Raw hours, None while it's open.
    hours: Optional[float]
    # Less the unpaid break, None when there's none to take off.
    paid_hours: Optional[float]
    # The unpaid break payroll takes off (0 while it's open: not known yet).
    break_minutes: int
    # The break set by hand, or None.
    break_override: Optional[int]
    # Breaks taken at the kiosk: whole minutes, and when.
    break_taken: int
    breaks: list[breaks.Span]
    # Open for less than LONG_OPEN_HOURS: they're on shift right now, not a
    # forgotten clock-out (same cut-off as the admin home page).
    working: bool
    # Closed and under three hours: Ontario's three-hour rule may owe a
    # top-up (also flagged in payroll).
    short: bool

    @property
    def open(self) -> bool:
        return self.clock_out is None


@dataclass
class Week:
    rows: list[Row]
    summary: list[dict[str, Any]]

    @property
    def open_count(self) -> int:
        """Open shifts that need fixing: voided ones are as good as removed,
        and people on shift right now are counted separately."""
        return sum(1 for r in self.rows if r.open and not r.shift.voided and not r.working)

    @property
    def working_count(self) -> int:
        return sum(1 for r in self.rows if r.working)


def week(ws: date, settings: Settings, employees: list[Employee], now: datetime) -> Week:
    """Every shift in the week's file, voided ones included."""
    names = repo.display_names(employees)
    overrides = repo.load_adjustments(ws)
    shifts = repo.load_week_shifts(ws)
    # The weeks around it too: a shift split for a break can cross into them.
    short = payroll.short_shift_ids(repo.load_week_shifts(ws - timedelta(days=7)) + shifts
                                    + repo.load_week_shifts(ws + timedelta(days=7)))
    rows = []
    for s in shifts:
        began = parse_iso(s.clock_in)
        hours = round(hours_between(s.clock_in, s.clock_out), 2) if s.clock_out else None
        taken = breaks.taken_minutes(s)
        # What payroll takes off (nothing is known yet for an open shift).
        deducted = (payroll._break_minutes_for_shift(hours, s.id, overrides, settings, taken)
                    if s.clock_out else 0)
        override = overrides.get(s.id, {}).get("minutes")
        rows.append(Row(
            shift=s, name=names.get(s.employee_id, f"(unknown {s.employee_id})"),
            version=versions.of(record(s, override)), clock_in=began,
            clock_out=parse_iso(s.clock_out) if s.clock_out else None, hours=hours,
            paid_hours=round(max(0.0, hours - deducted / 60), 2) if deducted else None,
            break_minutes=deducted, break_override=override, break_taken=taken,
            breaks=breaks.taken(s),
            working=(s.clock_out is None and not s.voided
                     and timedelta(0) <= elapsed(began, now) < timedelta(hours=repo.LONG_OPEN_HOURS)),
            short=s.id in short))
    return Week(rows, _summary(rows))


def _summary(rows: list[Row]) -> list[dict[str, Any]]:
    """Per-employee totals for the week: raw hours (unadjusted for breaks,
    matching the per-shift "Hours" column), those hours less unpaid breaks
    (None when there are none), shift count, and the counts behind
    the Flags column (open, auto clock-out, edited). Voided shifts don't count
    toward any total but are tallied separately so the employee still shows
    up (and their details popup stays reachable to un-void from)."""
    by_employee: dict[str, dict] = {}
    for r in rows:
        s = r.shift
        agg = by_employee.setdefault(s.employee_id, {
            "employee_id": s.employee_id, "name": r.name, "total_hours": 0.0, "paid_hours": 0.0,
            "shift_count": 0, "open_count": 0, "working_count": 0, "auto_count": 0,
            "edited_count": 0, "voided_count": 0})
        if s.voided:
            agg["voided_count"] += 1
            continue
        agg["shift_count"] += 1
        agg["auto_count"] += bool(s.auto_clocked_out and not r.open)
        agg["edited_count"] += bool(s.edited)
        if r.working:
            agg["working_count"] += 1
        elif r.open:
            agg["open_count"] += 1
        else:
            agg["total_hours"] += r.hours
            agg["paid_hours"] += r.hours if r.paid_hours is None else r.paid_hours

    summary = sorted(by_employee.values(), key=lambda a: a["name"].lower())
    for agg in summary:
        agg["total_hours"] = round(agg["total_hours"], 2)
        paid = round(agg["paid_hours"], 2)
        agg["paid_hours"] = paid if paid != agg["total_hours"] else None
    return summary


# --- Changing one --------------------------------------------------------------------

def check_break(minutes: Optional[int]) -> None:
    if minutes is not None and minutes < 0:
        raise Invalid({"break_override_minutes": "Break override cannot be negative"})


def edit(ws: date, shift_id: str, clock_in: str, clock_out: Optional[str],
         break_override: Optional[int]) -> bool:
    """Save a shift's times (no clock-out: still open) and its break set by
    hand (None: the automatic one). The caller holds storage.locked() from
    its version check on, so a clock-out at the kiosk or an automatic one
    can't land in between. Whether anything changed."""
    check_break(break_override)
    before, old_override = find(ws, shift_id)
    changes: dict[str, list] = {}
    if before is not None:
        if before.clock_in != clock_in:
            changes["clock_in"] = [before.clock_in, clock_in]
        if before.clock_out != clock_out:
            changes["clock_out"] = [before.clock_out, clock_out]
        if old_override != break_override:
            changes["break_override"] = [old_override, break_override]
    # Anything changed marks the shift edited (flagged on the Shifts page).
    repo.update_shift(ws, shift_id, clock_in, clock_out, edited=bool(changes))
    repo.set_break_override(ws, shift_id, break_override)
    if changes:
        audit.log("shift_edited", "admin", shift_id=shift_id, employee_id=before.employee_id,
                  changes=changes)
    return bool(changes)


def add(employee_id: str, role_id: str, clock_in: str, clock_out: str,
        settings: Settings) -> Shift:
    """Record a finished shift someone forgot to clock. It's filed in the
    week of its clock-in."""
    shift = repo.add_shift(employee_id, clock_in, clock_out, role_id,
                           wsw=settings.overtime.week_start_weekday)
    audit.log("shift_added", "admin", shift_id=shift.id, employee_id=employee_id, role_id=role_id,
              role_title=shift.role_title, department=shift.department, clock_in=clock_in,
              clock_out=clock_out)
    return shift


def set_voided(ws: date, shift_id: str, voided: bool) -> str:
    """Soft delete or restore a shift: a voided one stays on disk but is left
    out of payroll, the summary and clocking. Its break set by hand is kept,
    so restoring brings it back exactly. Returns what to say."""
    before, _override = find(ws, shift_id)
    repo.set_shift_voided(ws, shift_id, voided)
    if before is not None and before.voided != voided:
        audit.log("shift_voided" if voided else "shift_unvoided", "admin", shift_id=shift_id,
                  employee_id=before.employee_id, clock_in=before.clock_in,
                  clock_out=before.clock_out)
    return f"Shift {'voided' if voided else 'restored'}"
