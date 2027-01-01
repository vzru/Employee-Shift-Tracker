"""
The shapes of a week of the schedule, and what builds them from the same
analysis the web pages show (schedule.analyze_week, by way of
app/schedule_pages.py, which leaves pay out for a manager).
"""

from __future__ import annotations

from datetime import date
from typing import Any, Iterable, Literal, Optional

from pydantic import Field

from .. import assign, repo, schedule, schedule_pages, schedule_undo, security, versions
from ..models import Employee, Settings
from ..schedule import DayPlan, EmployeeRow, PlannedShift, WeekPlan
from ..schedule_actions import Done
from ..timeutil import parse_iso
from . import pay
from .admin import WeekSpan, WeekVersion, span, touched
from .schemas import ApiModel, LocalTime


def _pay() -> Any:
    return Field(default=None, json_schema_extra=pay.MARK)


Status = Literal["empty", "draft", "published", "changed"]


class PlannedShiftAnswer(ApiModel):
    id: str
    # The week whose file holds it. Send it back with every change.
    week_key: date
    # Its own, for changing it. Everything else sends the week's.
    version: str
    # One of a weekly repeat.
    series: bool
    # Null for an open shift.
    employee_id: Optional[str]
    # "Open shift" for one of those.
    name: str
    department: str
    role_title: str
    start: LocalTime
    end: LocalTime
    break_minutes: int
    # Null while the break has no time planned.
    break_start: Optional[LocalTime]
    # Less the break.
    paid_hours: float
    overtime_hours: float
    holiday_hours: float
    note: str
    # Added or changed since the week was published.
    changed: bool
    # What stops the week being published, what to check, and what to know.
    blocking: list[str]
    warnings: list[str]
    notes: list[str]


class WeekRow(ApiModel):
    """Someone's week. Everyone active with a role has one, shifts or not."""
    employee_id: str
    name: str
    # The section it goes in, and every department it belongs to.
    department: str
    departments: list[str]
    hours: float
    overtime_hours: float
    warnings: list[str]
    shift_ids_by_day: dict[date, list[str]]


class DayNeedAnswer(ApiModel):
    """A standard shift from Staffing needs, on this date."""
    department: str
    role_title: str
    start: LocalTime
    end: LocalTime
    count: int
    filled: int
    # Open shifts planned for it, and how many are still missing.
    open: int
    missing: int
    who: list[str]


class OpenDay(ApiModel):
    """A date's open hours."""
    date: date
    # "11a–11p", "Closed" or "Hours not set".
    open_label: str
    # Null when it's closed.
    open: Optional[LocalTime]
    close: Optional[LocalTime]
    # Where those hours are from: "Regular hours", a season's name or the
    # day's own.
    hours_kind: Literal["regular", "season", "holiday", "special"]
    hours_source: str
    # The weekday (Monday 0) whose staffing needs it has.
    staffed_like: int
    holiday: Optional[str]


class PlannedDay(OpenDay):
    hours: float
    cost: Optional[float] = _pay()
    open_count: int
    shift_count: int
    # What its bars are drawn across, in whole hours.
    window_start: LocalTime
    window_end: LocalTime
    # People on shift, and needed, in each hour of that.
    coverage: list[int]
    needed: list[int]
    needs: list[DayNeedAnswer]
    # Hourly minimums that aren't met.
    gaps: list[str]


class BudgetLine(ApiModel):
    department: str
    cost: float
    budget: float


class WeekTotals(ApiModel):
    hours: float
    overtime_hours: float
    # Wages, and with vacation pay and the employer's costs.
    cost: Optional[float] = _pay()
    full_cost: Optional[float] = _pay()
    # Full cost against each department's budget.
    budget_lines: Optional[list[BudgetLine]] = _pay()


class WeekIssue(ApiModel):
    # "block" stops the week being published.
    level: Literal["block", "warn"]
    where: str
    text: str


class DepartmentColour(ApiModel):
    name: str
    # Its place in the palette: the same on every screen.
    color: int


class PlannedWeek(WeekSpan):
    status: Status
    version: str
    published_at: Optional[LocalTime]
    # Since it was published.
    changed_count: int
    removed_count: int
    totals: WeekTotals
    blocking_count: int
    warning_count: int
    issues: list[WeekIssue]
    # Places in the staffing needs, and how many have no shift.
    needed_total: int
    missing_total: int
    # Shifts with a break that has no time yet.
    unplanned_breaks: int
    # Shifts that undoing the auto-fill would make open again.
    autofill_left: int
    departments: list[DepartmentColour]
    rows: list[WeekRow]
    open_shift_ids: list[str]
    days: list[PlannedDay]
    shifts: list[PlannedShiftAnswer]


class UndoTarget(ApiModel):
    """What Undo (or Redo) would do now."""
    # Send it back, so nothing else is undone.
    id: str
    label: str
    # False: ``why`` says what's in the way.
    ok: bool
    why: str
    # "(made by the manager)", when it was someone else.
    whose: str


class UndoButtons(ApiModel):
    # Null when there's nothing to undo, or to redo.
    undo: Optional[UndoTarget]
    redo: Optional[UndoTarget]


class WeekScreen(PlannedWeek, UndoButtons):
    """A week, and its Undo and Redo."""


class DayScreen(UndoButtons):
    date: date
    prev: date
    next: date
    # The week it's in.
    week_start: date
    status: Status
    version: str
    departments: list[DepartmentColour]
    # Its window has an hour more on each side than in the week.
    day: PlannedDay
    shifts: list[PlannedShiftAnswer]


class CopyWeek(ApiModel):
    week_start: date
    shift_count: int


# --- What a change answers ---------------------------------------------------------------

class ScheduleAnswer(ApiModel):
    """The week it was done on, as it is now, and every week it changed."""
    message: str
    view: WeekScreen
    weeks: list[WeekVersion]


class FillResult(ApiModel):
    """A copy or a template: what was added, and where."""
    created: int
    weeks: list[date]
    # Left alone: they already had shifts.
    skipped_weeks: list[date]
    # Added as open shifts: their people can't work them.
    opened: int
    # Draft shifts that were taken out first.
    replaced: int


class FillAnswer(ScheduleAnswer):
    result: FillResult


# --- Building them --------------------------------------------------------------------------

def shift(p: PlannedShift) -> PlannedShiftAnswer:
    s, rest = p.shift, p.break_span
    return PlannedShiftAnswer(
        id=s.id, week_key=p.week_start, version=versions.of(s), series=bool(s.series_id),
        employee_id=s.employee_id, name=p.name, department=s.department, role_title=s.role_title,
        start=p.start, end=p.end, break_minutes=s.break_minutes,
        break_start=rest[0] if rest else None, paid_hours=round(p.paid_hours, 2),
        overtime_hours=round(p.overtime_hours, 2), holiday_hours=round(p.holiday_hours, 2),
        note=s.note, changed=p.changed, blocking=p.blocking, warnings=p.warnings, notes=p.notes)


def _row(r: EmployeeRow) -> WeekRow:
    return WeekRow(
        employee_id=r.employee.id, name=r.employee.name, department=r.department,
        departments=r.departments, hours=round(r.hours, 2),
        overtime_hours=round(r.overtime_hours, 2), warnings=r.warnings,
        shift_ids_by_day={d: [p.id for p in shifts] for d, shifts in r.shifts_by_day.items()})


def day(d: DayPlan) -> PlannedDay:
    b = d.business
    return PlannedDay(
        date=d.day, open_label=d.open_label, open=b.open, close=b.close, hours_kind=b.kind,
        hours_source=b.source, staffed_like=b.staff_like, holiday=d.holiday,
        hours=round(d.hours, 2), cost=round(d.cost, 2), open_count=d.open_count,
        shift_count=d.shift_count, window_start=d.window_start, window_end=d.window_end,
        coverage=d.coverage, needed=d.needed,
        needs=[DayNeedAnswer(
            department=n.slot.department, role_title=n.slot.role_title, start=n.start, end=n.end,
            count=n.count, filled=n.filled, open=len(n.open), missing=n.missing, who=n.who)
            for n in d.needs],
        gaps=d.gaps)


def departments(wp: WeekPlan, settings: Settings,
                employees: list[Employee]) -> list[DepartmentColour]:
    colours = schedule.department_colors(settings, employees, wp.departments)
    return [DepartmentColour(name=d, color=colours[d]) for d in wp.departments]


def week(wp: WeekPlan, settings: Settings, employees: list[Employee]) -> dict:
    """PlannedWeek's fields."""
    return dict(
        **span(wp.week_start, settings), status=wp.status,
        version=schedule.week_version(wp.week),
        published_at=parse_iso(wp.week.published_at) if wp.week.published_at else None,
        changed_count=wp.changed_count, removed_count=wp.removed_count,
        totals=WeekTotals(
            hours=round(wp.hours, 2), overtime_hours=round(wp.overtime_hours, 2),
            cost=round(wp.cost, 2), full_cost=round(wp.full_cost, 2),
            budget_lines=[BudgetLine(department=d, cost=round(cost, 2), budget=budget)
                          for d, cost, budget in wp.budget_lines]),
        blocking_count=wp.blocking_count, warning_count=wp.warning_count,
        issues=[WeekIssue(level=level, where=where, text=text) for level, where, text in wp.issues],
        needed_total=wp.needed_total, missing_total=wp.missing_total,
        unplanned_breaks=wp.unplanned_breaks, autofill_left=assign.autofill_left(wp.week),
        departments=departments(wp, settings, employees), rows=[_row(r) for r in wp.rows],
        open_shift_ids=[p.id for p in wp.open_shifts], days=[day(d) for d in wp.days],
        shifts=[shift(p) for p in wp.shifts])


def undo_buttons(weeks: Iterable[date]) -> dict:
    """UndoButtons' fields, for a screen showing ``weeks``."""
    undo, redo = schedule_undo.targets(weeks)
    return {"undo": undo and UndoTarget(**undo.to_json()),
            "redo": redo and UndoTarget(**redo.to_json())}


def week_screen(week_start: date, role: str) -> WeekScreen:
    settings, employees = repo.load_settings(), repo.load_employees()
    wp = schedule_pages.week(week_start, settings, employees, role == security.ADMIN)
    return WeekScreen(**week(wp, settings, employees), **undo_buttons([week_start]))


def changed(done: Done, week_start: date, role: str) -> dict:
    """ScheduleAnswer's fields, after an action (schedule_actions.Done) on a
    week."""
    return {"message": done.message, "view": week_screen(week_start, role),
            "weeks": touched(done.weeks)}


def filled(done: Done, week_start: date, role: str) -> FillAnswer:
    r: schedule.FillReport = done.report
    return FillAnswer(
        result=FillResult(created=r.created, weeks=r.weeks, skipped_weeks=r.skipped_weeks,
                          opened=r.opened, replaced=r.replaced),
        **changed(done, week_start, role))
