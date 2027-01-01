"""
Attendance: a week's scheduled shifts beside the ones worked
(app/attendance.py), and the fixes for what doesn't match
(app/attendance_actions.py). Staff never see any of it.
"""

from __future__ import annotations

from datetime import date
from typing import Annotated, Literal, Optional

from fastapi import Depends
from pydantic import RootModel, SkipValidation

from .. import attendance, attendance_actions, repo, schedule, shift_records, storage, versions
from ..attendance import AttendanceItem
from ..models import SchedulingSettings, Settings
from ..timeutil import now_local, to_iso, week_start_for
from . import edits, idempotency
from .admin import Week, WeekSpan, refused, rules, span
from .auth import Staff
from .route import api_router
from .schemas import ApiModel, LocalTime
from .shifts import ShiftId, ShiftRef, check_recorded

router = api_router(prefix="/admin")
URL = "/schedule/attendance"


# --- The shapes ---------------------------------------------------------------------

class ThresholdsForm(ApiModel):
    """In minutes."""
    # After the start, or before the end: late, or left early. At most 120.
    late_grace_minutes: int
    # After the start without a clock-in: a no-show. At most 480.
    no_show_minutes: int
    # After the end: stayed late. At most 480.
    stayed_late_minutes: int


class Thresholds(ThresholdsForm):
    version: str


class ThresholdsChanges(ThresholdsForm):
    """The version, and the fields that change."""
    model_config = edits.only_required("version")
    version: str


class ThresholdsPatch(RootModel):
    # Merged into the record before it's checked (see edits.patched), so only
    # the schema says what's in it.
    root: Annotated[ThresholdsChanges, SkipValidation]


class ScheduledPart(ApiModel):
    """What was planned."""
    shift_id: str
    week_key: date
    department: str
    role_title: str
    start: LocalTime
    end: LocalTime


class WorkedPart(ApiModel):
    """What was clocked: a shift of /admin/shifts, which is where to correct
    it."""
    shift_id: str
    # Can be the week before, for a clock-in just ahead of a week's first
    # shift.
    week_key: date
    version: str
    department: Optional[str]
    role_title: Optional[str]
    clock_in: LocalTime
    # Null while they're still clocked in.
    clock_out: Optional[LocalTime]
    auto_clocked_out: bool


class AttendanceEntry(ApiModel):
    """A scheduled shift with the one worked for it, or either on its own."""
    # The day it was scheduled for, or else worked.
    date: date
    employee_id: str
    name: str
    status: Literal["on_time", "late", "upcoming", "due", "not_in", "no_show", "sick", "excused",
                    "unscheduled"]
    # "Late 14m", "Left 2h early", "Still clocked in"
    flags: list[str]
    absence_note: str
    # Null for an unscheduled shift.
    scheduled: Optional[ScheduledPart]
    # Null if nobody clocked in.
    worked: Optional[WorkedPart]
    # Each less its breaks. Worked is 0 while they're still clocked in.
    scheduled_hours: float
    worked_hours: float
    # Which fixes to offer.
    can_add_worked: bool
    can_mark_absent: bool
    can_clear_absence: bool
    can_use_scheduled_end: bool


class AttendancePerson(ApiModel):
    """Someone's week: hours, and how often each happened."""
    employee_id: str
    name: str
    scheduled_hours: float
    worked_hours: float
    late: int
    no_show: int
    # Sick or excused.
    absent: int
    left_early: int
    unscheduled: int


class AttendanceWeek(WeekSpan):
    # False: the week was never published, so this compares with its draft.
    published: bool
    # By name.
    summary: list[AttendancePerson]
    # By time.
    entries: list[AttendanceEntry]
    thresholds: Thresholds


class ScheduledRef(ApiModel):
    # The week the scheduled shift is in.
    week_key: date


class AbsenceForm(ScheduledRef):
    # Null: clear it, so it counts as a no-show again.
    reason: Optional[Literal["sick", "excused"]]
    note: str = ""


class ScheduledEnd(ShiftRef):
    # The scheduled end (``scheduled.end``).
    end: LocalTime


class AttendanceFix(ApiModel):
    # The recorded shift.
    result: ShiftId
    message: str
    view: AttendanceWeek


class ScheduledShiftId(ApiModel):
    scheduled_shift_id: str
    week_key: date


class AbsenceAction(ApiModel):
    result: ScheduledShiftId
    message: str
    view: AttendanceWeek


# --- Building them --------------------------------------------------------------------

def _thresholds(s: SchedulingSettings) -> Thresholds:
    return Thresholds(**s.model_dump(), version=versions.of(s))


def _entry(it: AttendanceItem, week_start: date, breaks: dict[date, dict]) -> AttendanceEntry:
    s, w = it.scheduled, it.worked
    return AttendanceEntry(
        date=it.day, employee_id=it.employee_id, name=it.name, status=it.status, flags=it.flags,
        absence_note=it.absence_note,
        scheduled=s and ScheduledPart(
            shift_id=s.id, week_key=week_start, department=s.department, role_title=s.role_title,
            start=it.sched_start, end=it.sched_end),
        worked=w and WorkedPart(
            shift_id=w.id, week_key=it.worked_week, department=w.department,
            version=versions.of(shift_records.record(
                w, breaks[it.worked_week].get(w.id, {}).get("minutes"))),
            role_title=w.role_title, clock_in=it.clock_in, clock_out=it.clock_out,
            auto_clocked_out=w.auto_clocked_out),
        scheduled_hours=round(it.scheduled_hours, 2), worked_hours=round(it.worked_hours, 2),
        can_add_worked=it.can_add_worked, can_mark_absent=it.can_mark_absent,
        can_clear_absence=it.status in attendance.ABSENCE_REASONS,
        can_use_scheduled_end=it.can_use_scheduled_end)


def _week(week_start: date, settings: Settings) -> AttendanceWeek:
    items = attendance.week_attendance(week_start, settings)
    breaks = {ws: repo.load_adjustments(ws) for ws in {it.worked_week for it in items if it.worked}}
    return AttendanceWeek(
        **span(week_start, settings),
        published=schedule.load_week(week_start).published_shifts is not None,
        summary=[AttendancePerson(
            employee_id=p.employee_id, name=p.name, scheduled_hours=round(p.scheduled_hours, 2),
            worked_hours=round(p.worked_hours, 2), late=p.late, no_show=p.no_show, absent=p.absent,
            left_early=p.left_early, unscheduled=p.unscheduled)
            for p in attendance.summarize(items)],
        entries=[_entry(it, week_start, breaks) for it in items],
        thresholds=_thresholds(settings.scheduling))


def _week_of(day: date, settings: Settings) -> date:
    return week_start_for(day, settings.overtime.week_start_weekday)


@router.get(URL, operation_id="admin_attendance", responses=refused())
def read(role: Staff, week: Week = None) -> AttendanceWeek:
    """A week's scheduled shifts beside what was worked."""
    settings = repo.load_settings()
    repo.auto_close_stale_shifts(settings)
    return _week(_week_of(week or now_local().date(), settings), settings)


# --- Fixing what doesn't match ----------------------------------------------------------

@router.post(URL + "/{scheduled_shift_id}/add-worked", operation_id="admin_attendance_add_worked",
             dependencies=[Depends(idempotency.once)], responses=refused("validation", "not_found"))
def add_worked(scheduled_shift_id: str, body: ScheduledRef, role: Staff) -> AttendanceFix:
    """Record a no-show as worked, at its scheduled times: they were there but
    forgot to clock in."""
    with rules():
        shift, message = attendance_actions.add_worked(body.week_key, scheduled_shift_id)
    return AttendanceFix(result=ShiftId(id=shift.id, week_key=body.week_key), message=message,
                       view=_week(body.week_key, repo.load_settings()))


@router.post(URL + "/{scheduled_shift_id}/absence", operation_id="admin_attendance_absence",
             responses=refused("validation", "not_found"))
def absence(scheduled_shift_id: str, body: AbsenceForm, role: Staff) -> AbsenceAction:
    """Say why someone wasn't there, so it isn't a no-show."""
    with rules():
        message = attendance_actions.set_absence(body.week_key, scheduled_shift_id,
                                                 body.reason or "", body.note)
    return AbsenceAction(
        result=ScheduledShiftId(scheduled_shift_id=scheduled_shift_id, week_key=body.week_key),
        message=message, view=_week(body.week_key, repo.load_settings()))


@router.post("/shifts/{shift_id}/use-scheduled-end", operation_id="admin_shifts_use_scheduled_end",
             responses=refused("validation", "not_found", "stale", "version"))
def use_scheduled_end(shift_id: str, body: ScheduledEnd, role: Staff,
                      week: Week = None) -> AttendanceFix:
    """Set the clock-out of a shift that was closed automatically to its
    scheduled end. ``week`` is the week of Attendance to answer with: the
    recorded shift's own unless given."""
    settings = repo.load_settings()
    with storage.locked(), rules():
        check_recorded(body.week_key, shift_id, body.version, settings)
        message = attendance_actions.use_scheduled_end(body.week_key, shift_id, to_iso(body.end))
    return AttendanceFix(result=ShiftId(id=shift_id, week_key=body.week_key), message=message,
                       view=_week(_week_of(week or body.week_key, settings), settings))


@router.patch(URL + "/settings", operation_id="admin_attendance_settings_update",
              responses=refused("fields", "stale", "version"))
def change_thresholds(body: ThresholdsPatch, role: Staff) -> Thresholds:
    """Change when someone counts as late, a no-show or staying late."""
    sent, version = edits.raw(body)
    before = repo.load_settings().scheduling
    edits.check_version(version, versions.of(before), "The late and no-show thresholds",
                        lambda: _thresholds(before).model_dump(mode="json"))
    form = edits.patched(ThresholdsForm, ThresholdsForm(**before.model_dump()), sent)
    new = SchedulingSettings(**form.model_dump())
    with rules():
        attendance_actions.save_thresholds(new)
    return _thresholds(new)
