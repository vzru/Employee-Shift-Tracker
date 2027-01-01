"""
When people can work: everyone's usual week, and their time off. The rules are
app/schedule_setup.py's.
"""

from __future__ import annotations

from datetime import date
from typing import Annotated, Literal, Optional

from fastapi import Depends, Query, Request
from pydantic import RootModel, SkipValidation

from .. import availability, employees, payroll, repo, schedule_setup, versions
from ..checks import Invalid
from ..models import Availability, Employee, TimeOff
from ..schedule_setup import TimeOffRow
from ..timeutil import parse_iso
from . import edits, idempotency
from .admin import refused, rules
from .auth import Staff
from .errors import ApiError
from .route import api_router
from .schemas import ApiModel, ClockTime, LocalTime

router = api_router(prefix="/admin/schedule")

ShowAll = Annotated[bool, Query(
    alias="all", description="Also time off that ended over 30 days ago.")]
Status = Literal["approved", "pending", "denied"]


# --- The shapes ---------------------------------------------------------------------

class UsualDay(ApiModel):
    """A weekday. ``start`` and ``end`` are only for "between", where an end at
    or before the start is after midnight."""
    mode: Literal["any", "off", "between"]
    start: Optional[ClockTime] = None
    end: Optional[ClockTime] = None


class AvailabilityForm(ApiModel):
    # 7, Monday first whatever day weeks start on.
    days: list[UsualDay]
    # Hours a week they'd like at least, and the most they want; null for none.
    target_hours: Optional[float]
    max_hours: Optional[float]
    note: str


class EmployeeAvailability(AvailabilityForm):
    employee_id: str
    name: str
    # A student is checked against ``student_max_hours`` as well.
    student: bool
    # Send it to change this, whether anything is set yet or not.
    version: str
    # Each of ``days`` in words: "Any time", "Not available" or "4p–11p".
    labels: list[str]


class AvailabilityScreen(ApiModel):
    # Everyone active with a role, by name.
    employees: list[EmployeeAvailability]
    student_max_hours: float


class AvailabilityChanges(AvailabilityForm):
    """The version, and the fields that change. ``days`` is replaced whole."""
    model_config = edits.only_required("version")
    version: str


class AvailabilityPatch(RootModel):
    # Merged into the record before it's checked (see edits.patched), so only
    # the schema says what's in it.
    root: Annotated[AvailabilityChanges, SkipValidation]


class TimeOffForm(ApiModel):
    employee_id: str
    start: date
    # The last day.
    end: date
    # On the first day, when it starts; on the last, when they're back. Null:
    # the whole day.
    start_time: Optional[ClockTime] = None
    end_time: Optional[ClockTime] = None
    reason: str = ""
    status: Status = "approved"


class NewTimeOff(TimeOffForm):
    # One day unless given.
    end: Optional[date] = None


class TimeOffAnswer(TimeOffForm):
    id: str
    version: str
    name: str
    # "Tue Dec 15 to Wed Dec 16"
    label: str
    created_at: Optional[LocalTime]


class TimeOffList(ApiModel):
    # By when it starts.
    time_off: list[TimeOffAnswer]


class TimeOffChanges(TimeOffForm):
    """The version, and the fields that change."""
    model_config = edits.only_required("version")
    version: str


class TimeOffPatch(RootModel):
    root: Annotated[TimeOffChanges, SkipValidation]


class SetTimeOffStatus(ApiModel):
    status: Status
    version: Optional[str] = None


class TimeOffId(ApiModel):
    id: str


class TimeOffAction(ApiModel):
    result: TimeOffId
    message: str
    view: TimeOffList


# --- Usual availability ----------------------------------------------------------------

def _form(a: Availability) -> dict:
    return dict(
        days=[UsualDay(mode=d.mode, start=d.start or None, end=d.end or None) for d in a.days],
        target_hours=a.min_hours, max_hours=a.max_hours, note=a.note)


def _usual(e: Employee, saved: Optional[Availability]) -> EmployeeAvailability:
    a = saved or Availability()
    return EmployeeAvailability(
        employee_id=e.id, name=e.name, student=e.student, version=versions.of(saved),
        labels=[availability.day_label(a, weekday) for weekday in range(7)], **_form(a))


@router.get("/availability", operation_id="admin_availability", responses=refused())
def read(role: Staff) -> AvailabilityScreen:
    """When everyone can usually work."""
    return AvailabilityScreen(
        employees=[_usual(e, a) for e, a in schedule_setup.scheduled_people()],
        student_max_hours=payroll.STUDENT_WEEKLY_HOURS)


@router.patch("/availability/{employee_id}", operation_id="admin_availability_update",
              responses=refused("fields", "not_found", "stale", "version"))
def change(employee_id: str, body: AvailabilityPatch, role: Staff) -> EmployeeAvailability:
    sent, version = edits.raw(body)
    who = repo.get_employee(employee_id)
    if who is None:
        raise ApiError(404, "not_found", employees.UNKNOWN)
    saved = availability.load_availability().get(who.id)
    edits.check_version(version, versions.of(saved), f"{who.name}'s availability",
                        lambda: _usual(who, saved).model_dump(mode="json"))
    form = edits.patched(AvailabilityForm, AvailabilityForm(**_form(saved or Availability())), sent)
    with rules():
        if len(form.days) != 7:
            raise Invalid({"days": "Send 7 days, Monday first."})
        made = schedule_setup.usual(
            [(d.mode, d.start or "", d.end or "") for d in form.days], form.target_hours,
            form.max_hours, form.note)
        schedule_setup.save_usual(who, made)
    return _usual(who, made)


# --- Time off ----------------------------------------------------------------------------

def _off(t: TimeOff) -> dict:
    return dict(employee_id=t.employee_id, start=t.start, end=t.end,
                start_time=t.start_time or None, end_time=t.end_time or None, reason=t.reason,
                status=t.status)


def _answer(row: TimeOffRow) -> TimeOffAnswer:
    t = row.time_off
    return TimeOffAnswer(id=t.id, version=versions.of(t), name=row.name, label=row.label,
                         created_at=parse_iso(t.created_at) if t.created_at else None, **_off(t))


def _one(t: TimeOff) -> TimeOffAnswer:
    return _answer(schedule_setup.time_off_rows(True, [t])[0])


def _list(show_all: bool) -> TimeOffList:
    return TimeOffList(time_off=[_answer(r) for r in schedule_setup.time_off_rows(show_all)])


def _find(item_id: str) -> TimeOff:
    found = schedule_setup.find_time_off(item_id)
    if found is None:
        raise ApiError(404, "not_found", schedule_setup.TIME_OFF_GONE)
    return found


def _check(version: Optional[str], t: TimeOff) -> None:
    edits.check_version(version, versions.of(t), "This time off",
                        lambda: _one(t).model_dump(mode="json"))


def _save(item_id: str, form: TimeOffForm, before: Optional[TimeOff] = None) -> TimeOffAnswer:
    with rules():
        who = schedule_setup.person(form.employee_id)
        if not who.active and (before is None or before.employee_id != who.id):
            raise Invalid({"employee_id": employees.inactive(who)})
        made = schedule_setup.time_off(
            item_id, who, form.start.isoformat(), (form.end or form.start).isoformat(),
            form.start_time or "", form.end_time or "", form.reason, form.status, before)
        schedule_setup.save_time_off(who, made)
    return _one(made)


@router.get("/time-off", operation_id="admin_time_off_list", responses=refused())
def read_time_off(role: Staff, show_all: ShowAll = False) -> TimeOffList:
    """Time off that's ahead, or ended in the last 30 days."""
    return _list(show_all)


@router.post("/time-off", operation_id="admin_time_off_add", status_code=201,
             dependencies=[Depends(idempotency.once)], responses=refused("validation"))
def add_time_off(body: NewTimeOff, role: Staff) -> TimeOffAnswer:
    return _save(repo.new_id(), body)


@router.patch("/time-off/{item_id}", operation_id="admin_time_off_update",
              responses=refused("fields", "not_found", "stale", "version"))
def change_time_off(item_id: str, body: TimeOffPatch, role: Staff) -> TimeOffAnswer:
    sent, version = edits.raw(body)
    before = _find(item_id)
    _check(version, before)
    return _save(item_id, edits.patched(TimeOffForm, TimeOffForm(**_off(before)), sent), before)


@router.delete("/time-off/{item_id}", operation_id="admin_time_off_delete",
               responses=refused("not_found", "stale", "if_match"))
def delete_time_off(item_id: str, request: Request, role: Staff,
                    show_all: ShowAll = False) -> TimeOffAction:
    _check(edits.if_match(request), _find(item_id))
    message = schedule_setup.delete_time_off(item_id)
    return TimeOffAction(result=TimeOffId(id=item_id), message=message, view=_list(show_all))


@router.post("/time-off/{item_id}/set-status", operation_id="admin_time_off_set_status",
             responses=refused("not_found", "stale", "version"))
def set_status(item_id: str, body: SetTimeOffStatus, role: Staff,
               show_all: ShowAll = False) -> TimeOffAction:
    """Approve or deny a request, or put it back to pending."""
    _check(body.version, _find(item_id))
    message = schedule_setup.set_time_off_status(item_id, body.status)
    return TimeOffAction(result=TimeOffId(id=item_id), message=message, view=_list(show_all))
