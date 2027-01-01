"""
Assigning people to shifts: who can work a given shift, ranked best first
(the shift dialog's "who can work it" list), and auto-fill, which gives each
open shift of a week to the top of that list as a draft that can be undone.
It never publishes.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
from typing import Optional

from . import availability, employment, payroll, repo
from .models import Employee, ScheduleWeek, Settings
from .schedule import (
    _update_week, analyze_week, fill_needs, holds_role, load_week, replace_shift, short_time,
)
from .timeutil import elapsed_hours, parse_hhmm, parse_iso, pay_week_start_for, week_start_for


# --- Who can take a shift ----------------------------------------------------

@dataclass
class Candidate:
    """An employee who holds a shift's role, with what's in the way."""
    employee: Employee
    rate: float
    week_hours: float               # paid hours already scheduled this week
    blockers: list[str] = field(default_factory=list)   # can't take it
    warnings: list[str] = field(default_factory=list)   # could, but check
    target: Optional[float] = None  # hours a week they'd like at least

    @property
    def under_target(self) -> bool:
        return self.target is not None and self.week_hours < self.target

    def to_json(self) -> dict:
        return {"id": self.employee.id, "name": self.employee.name,
                "hours": round(self.week_hours, 2), "rate": self.rate,
                "ok": not self.blockers, "blockers": self.blockers, "warnings": self.warnings,
                "target": self.target, "under_target": self.under_target}


# A candidate's warning that gives away their pay: only the admin sees it
# (schedule_pages.candidates and autofill leave it out for a manager).
BELOW_MIN_WAGE = "Rate below minimum wage"


def _new_flags(before: dict[str, list[str]], after: dict[str, list[str]]) -> list[str]:
    """Rest-rule texts in ``after`` that weren't already in ``before``."""
    old = [t for texts in before.values() for t in texts]
    new = []
    for t in (t for texts in after.values() for t in texts):
        if t in old:
            old.remove(t)
        else:
            new.append(t)
    return new


def candidates(department: str, role_title: str, start: datetime, end: datetime,
               break_minutes: int = 0, exclude_id: str = "",
               settings: Optional[Settings] = None,
               employees: Optional[list[Employee]] = None) -> list[Candidate]:
    """Everyone active who holds the role, best first: those who can take the
    shift, by fewest warnings, then those under their target hours, then
    fewest hours this week, then lowest rate; then those who can't.
    ``exclude_id`` is the shift being edited."""
    settings = settings or repo.load_settings()
    employees = employees if employees is not None else repo.load_employees()
    wsw = settings.overtime.week_start_weekday
    ws = week_start_for(start, wsw)
    ws_dt = datetime.combine(ws, time(0))
    context = [s for k in range(-2, 3) for s in load_week(ws + timedelta(weeks=k)).shifts
               if s.id != exclude_id and s.employee_id]
    avail = availability.load_availability()
    time_off = availability.load_time_off()
    pw_start = pay_week_start_for(start, settings.pay_week.weekday,
                                  parse_hhmm(settings.pay_week.start_time))
    paid = max(0.0, elapsed_hours(start, end) - break_minutes / 60.0)
    ot = settings.overtime

    out = []
    for e in employees:
        role = holds_role(e, department, role_title) if e.active else None
        if role is None:
            continue
        spans = [(parse_iso(s.start), parse_iso(s.end), s) for s in context if s.employee_id == e.id]
        c = Candidate(employee=e, rate=role.hourly_rate, week_hours=0.0)
        pay_week_hours = 0.0
        for a, b, s in spans:
            hrs = max(0.0, elapsed_hours(a, b) - s.break_minutes / 60.0)
            if ws_dt <= a < ws_dt + timedelta(days=7):
                c.week_hours += hrs
            if pw_start <= a < pw_start + timedelta(days=7):
                pay_week_hours += hrs
            if a < end and start < b:
                c.blockers.append(f"Already working {a:%a} {short_time(a)}–{short_time(b)}")
        for t in availability.time_off_overlapping(e.id, start, end, time_off):
            label = availability.time_off_label(t)
            if t.status == "approved":
                c.blockers.append(f"On time off: {label}")
            else:
                c.warnings.append(f"Time off requested: {label}")
        why = availability.outside_availability(avail.get(e.id), start, end)
        if why:
            c.warnings.append(why)
        if ot.enabled and pay_week_hours + paid > ot.weekly_threshold:
            c.warnings.append(f"{pay_week_hours + paid - ot.weekly_threshold:.1f}h overtime")
        if e.student and pay_week_hours + paid > payroll.STUDENT_WEEKLY_HOURS:
            c.warnings.append(f"Student: {pay_week_hours + paid:.1f}h this week (over 28h)")
        if not e.excess_hours_agreement and pay_week_hours + paid > payroll.ESA_WEEKLY_HOURS:
            c.warnings.append(f"{pay_week_hours + paid:.1f}h this week: over 48h needs "
                              "their written agreement")
        why = employment.not_employed_on(e, start.date())
        if why:
            c.blockers.append(why)
        a = avail.get(e.id)
        c.target = a.min_hours if a else None
        if a and a.max_hours is not None and c.week_hours + paid > a.max_hours:
            c.warnings.append(f"Over their max of {a.max_hours:g}h a week")
        if 0 < role.hourly_rate < settings.min_wage.rate_on(start.date(), student=e.student):
            c.warnings.append(BELOW_MIN_WAGE)
        intervals = [(a_, b_, s.id) for a_, b_, s in spans]
        w0, w1 = ws_dt - timedelta(days=7), ws_dt + timedelta(days=14)
        before = payroll.rest_period_flags({e.id: intervals}, w0, w1, settings, datetime.max)
        after = payroll.rest_period_flags({e.id: intervals + [(start, end, "_new")]},
                                          w0, w1, settings, datetime.max)
        c.warnings.extend(_new_flags(before, after))
        out.append(c)
    out.sort(key=lambda c: (bool(c.blockers), len(c.warnings), not c.under_target,
                            c.week_hours, c.rate, c.employee.name.lower()))
    return out


# --- Auto-fill ---------------------------------------------------------------

@dataclass
class AutofillReport:
    assigned: list[tuple[str, str]] = field(default_factory=list)    # (shift label, name)
    left_open: list[tuple[str, str]] = field(default_factory=list)   # (shift label, why)
    needs_added: int = 0

    def message(self) -> str:
        total = len(self.assigned) + len(self.left_open)
        if not total:
            return "There were no open shifts to fill."
        text = f"Assigned {len(self.assigned)} of {total} open shift{'s' if total > 1 else ''}"
        if self.needs_added:
            text += f" ({self.needs_added} created from unfilled staffing needs)"
        if self.left_open:
            text += "; still open: " + "; ".join(f"{label} ({why})" for label, why in self.left_open[:5])
            if len(self.left_open) > 5:
                text += f"; and {len(self.left_open) - 5} more"
        return text + ". Nothing is published until you publish the week."


def autofill(week_start: date, settings: Optional[Settings] = None,
             allow_warnings: bool = False, include_needs: bool = True,
             show_pay: bool = True) -> AutofillReport:
    """Assign the week's open shifts, earliest first, each to the best
    candidate who is free (and, unless ``allow_warnings``, has no warnings).
    Each assignment is saved before the next is chosen, so hours and overlaps
    add up as it goes. A draft; ``undo_autofill`` reverts it. ``show_pay``
    False: the report says nothing of anyone's rate."""
    settings = settings or repo.load_settings()
    employees = repo.load_employees()
    wsw = settings.overtime.week_start_weekday
    report = AutofillReport()
    if include_needs:
        report.needs_added = fill_needs(analyze_week(week_start, settings, employees), settings)
    batch = []
    for s in sorted((s for s in load_week(week_start).shifts if s.employee_id is None),
                    key=lambda s: s.start):
        st, en = parse_iso(s.start), parse_iso(s.end)
        label = f"{s.role_title} {st:%a} {short_time(st)}–{short_time(en)}"
        found = candidates(s.department, s.role_title, st, en, s.break_minutes, s.id,
                           settings, employees)
        pick = next((c for c in found if not c.blockers and (allow_warnings or not c.warnings)), None)
        if pick is None:
            if not found:
                why = "no one holds the role"
            elif all(c.blockers for c in found):
                why = "everyone is busy or off"
            else:
                best = next(c for c in found if not c.blockers)
                said = [w for w in best.warnings if show_pay or w != BELOW_MIN_WAGE]
                reason = said[0] if said else "Ask the admin"
                why = f"best fit {best.employee.name}: {reason[0].lower()}{reason[1:]}"
            report.left_open.append((label, why))
            continue
        replace_shift(week_start, s.model_copy(update={"employee_id": pick.employee.id}), wsw)
        batch.append({"shift_id": s.id, "employee_id": pick.employee.id})
        report.assigned.append((label, pick.employee.name))

    def remember(w: ScheduleWeek) -> None:
        w.last_autofill = batch
    _update_week(week_start, remember)
    return report


def _still_autofilled(w: ScheduleWeek) -> set[str]:
    """Ids of the draft shifts still assigned as the last auto-fill left them."""
    mine = {b.get("shift_id"): b.get("employee_id") for b in w.last_autofill}
    return {s.id for s in w.shifts if s.id in mine and s.employee_id == mine[s.id]}


def autofill_left(w: ScheduleWeek) -> int:
    """How many shifts "Undo auto-fill" would make open again: none once
    they were all changed since, or Undo already took the auto-fill back."""
    return len(_still_autofilled(w)) if w.last_autofill else 0


def undo_autofill(week_start: date) -> int:
    """Make the last auto-fill's shifts open again where they're still
    assigned as it left them. Returns how many were reverted."""
    reverted = []

    def change(w: ScheduleWeek) -> None:
        mine = _still_autofilled(w)
        for s in w.shifts:
            if s.id in mine:
                s.employee_id = None
                reverted.append(s.id)
        w.last_autofill = []
    _update_week(week_start, change)
    return len(reverted)
