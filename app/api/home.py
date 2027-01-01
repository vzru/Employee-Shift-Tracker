"""
The admin home: its counts, warnings, reminders and "Coming up"
(app/home.py), and the review list, clock-ins and clock-outs from the app
that someone should look at (app/review.py).
"""

from __future__ import annotations

from datetime import date
from typing import Any, Literal, Optional

from pydantic import Field

from .. import home as home_page
from .. import repo, review, security
from ..coming_up import ComingUp
from ..models import Employee
from ..timeutil import now_local, parse_iso
from . import pay
from .admin import refused
from .auth import Staff
from .errors import ApiError
from .route import api_router
from .schemas import ApiModel, LocalTime

router = api_router(prefix="/admin")


def _pay() -> Any:
    return Field(default=None, json_schema_extra=pay.MARK)


class ReviewItem(ApiModel):
    id: str
    kind: Literal["late_out_after_edit", "offline_punch_refused", "long_offline_pair"]
    punch_id: str
    employee_id: str
    name: str
    # The shift it's about, if there is one, and the week whose file holds it.
    shift_id: Optional[str]
    week_key: Optional[date]
    action: Literal["in", "out"]
    time: LocalTime
    device: str
    code: str
    created: LocalTime
    # What happened, in a sentence.
    text: str


class Who(ApiModel):
    id: str
    name: str


class LongOpenShift(ApiModel):
    """A shift open so long that the clock-out was probably forgotten."""
    shift_id: str
    week_key: date
    employee_id: str
    name: str
    role_title: Optional[str]
    department: Optional[str]
    clock_in: LocalTime
    hours_open: float


class OverdueShift(ApiModel):
    """Scheduled in the last day, but not clocked in."""
    employee_id: str
    name: str
    role_title: str
    department: str
    start: LocalTime
    minutes_late: int
    no_show: bool


class PublishedConflict(ApiModel):
    """An upcoming shift staff can see that no longer works, and why."""
    week_start: date
    name: str
    # "Fri Nov 13 4p–11p"
    label: str
    role_title: str
    reasons: list[str]


class EmploymentReminder(ApiModel):
    employee_id: str
    name: str
    text: str


class ComingDayAnswer(ApiModel):
    """A date with a gap in the draft schedule, each a ready sentence."""
    date: date
    # "Today", "Tomorrow" or "Wed Dec 23".
    label: str
    open_shifts: list[str]
    conflicts: list[str]
    # Staffing needs with nobody planned, and hourly minimums not met.
    needs: list[str]
    gaps: list[str]


class ComingWeek(ApiModel):
    week_start: date
    name: str
    dates: str
    status: Literal["empty", "draft", "changed", "published"]
    # Goes after the name: "isn't published yet: staff can't see it."
    text: str
    # Staff can't see all of it yet.
    attention: bool


class ComingUpAnswer(ApiModel):
    """The next 7 days. No ``days``: every shift is covered, unless nothing
    is scheduled."""
    days: list[ComingDayAnswer]
    weeks: list[ComingWeek]
    shift_count: int
    # One line for the days breaks alone take a role below its minimum, and
    # those dates. Empty for none.
    breaks_note: str
    break_days: list[date]


class Home(ApiModel):
    employee_count: int
    clocked_in_count: int
    # Active employees with a rate below today's minimum wage, or with none.
    below_min_wage: Optional[list[Who]] = _pay()
    no_rate: Optional[list[Who]] = _pay()
    min_wage: Optional[float] = _pay()
    # Weeks hidden since the setting for when weeks start was changed.
    misaligned_weeks: list[str]
    long_open_shifts: list[LongOpenShift]
    # Hours open from which a shift is listed there.
    long_open_hours: float
    overdue: list[OverdueShift]
    published_conflicts: list[PublishedConflict]
    employment_reminders: list[EmploymentReminder]
    coming: ComingUpAnswer
    review: list[ReviewItem]


class ReviewList(ApiModel):
    review: list[ReviewItem]


class Dismissed(ApiModel):
    id: str


class DismissAnswer(ApiModel):
    result: Dismissed
    message: str
    view: ReviewList


def _review(rows: list[dict]) -> list[ReviewItem]:
    return [ReviewItem(**{**row, "time": parse_iso(row["time"]),
                          "created": parse_iso(row["created"])}) for row in rows]


def _coming(c: ComingUp) -> ComingUpAnswer:
    return ComingUpAnswer(
        days=[ComingDayAnswer(date=d.day, label=d.label, open_shifts=d.open_shifts,
                              conflicts=d.conflicts, needs=d.needs, gaps=d.gaps) for d in c.days],
        weeks=[ComingWeek(week_start=w.week_start, name=w.name, dates=w.dates, status=w.status,
                          text=w.text, attention=w.attention) for w in c.weeks],
        shift_count=c.shift_count, breaks_note=c.breaks_note,
        break_days=[d.day for d in c.break_days])


def _who(employees: list[Employee]) -> list[Who]:
    return [Who(id=e.id, name=e.name) for e in employees]


@router.get("/home", operation_id="admin_home", responses=refused())
def home(role: Staff) -> Home:
    data = home_page.load(now_local(), show_pay=role == security.ADMIN)
    return Home(
        employee_count=data.employee_count, clocked_in_count=data.clocked_in_count,
        below_min_wage=_who(data.below_min_wage), no_rate=_who(data.no_rate),
        min_wage=data.min_wage, misaligned_weeks=data.misaligned_weeks,
        long_open_shifts=[LongOpenShift(
            shift_id=o.shift.id, week_key=o.week, employee_id=o.shift.employee_id, name=o.name,
            role_title=o.shift.role_title, department=o.shift.department,
            clock_in=parse_iso(o.shift.clock_in), hours_open=round(o.hours_open, 2))
            for o in data.long_open],
        long_open_hours=repo.LONG_OPEN_HOURS,
        overdue=[OverdueShift(
            employee_id=o.item.employee_id, name=o.item.name,
            role_title=o.item.scheduled.role_title, department=o.item.scheduled.department,
            start=o.item.sched_start, minutes_late=o.minutes, no_show=o.no_show)
            for o in data.overdue],
        published_conflicts=[PublishedConflict(
            week_start=c["week"], name=c["name"], label=c["label"], role_title=c["role_title"],
            reasons=c["reasons"]) for c in data.published_conflicts],
        employment_reminders=[EmploymentReminder(employee_id=r.employee.id, name=r.employee.name,
                                                 text=r.text) for r in data.reminders],
        coming=_coming(data.coming), review=_review(data.review))


@router.post("/review/{item_id}/dismiss", operation_id="admin_review_dismiss",
             responses=refused("not_found"))
def dismiss(item_id: str, role: Staff) -> DismissAnswer:
    """Take an item off the review list. It changes no shift."""
    if not review.dismiss(item_id):
        raise ApiError(404, "not_found", review.GONE)
    names = repo.display_names(repo.load_employees())
    return DismissAnswer(result=Dismissed(id=item_id), message=review.DISMISSED,
                         view=ReviewList(review=_review(review.rows(names))))
