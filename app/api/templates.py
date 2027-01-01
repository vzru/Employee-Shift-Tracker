"""
Week templates (Schedule > Templates): days of the week and times, to lay onto
real weeks. Applying one is a change to the schedule (app/schedule_actions.py);
a template itself is a record with a version of its own.
"""

from __future__ import annotations

from datetime import date, timedelta
from typing import Annotated, Optional

from fastapi import Depends, Request
from pydantic import RootModel, SkipValidation

from .. import schedule, schedule_actions, versions
from ..checks import Invalid
from ..models import ScheduleTemplate, TemplateShift
from . import edits, idempotency
from . import schedule_schemas as shapes
from .admin import refused, rules
from .auth import Staff
from .route import api_router
from .schedule import FillMode, the_week
from .schedule_schemas import FillAnswer
from .schemas import AnyDay, ApiModel, ClockTime

router = api_router(prefix="/admin/schedule/templates")
once = [Depends(idempotency.once)]

# A template's times are on no date. To measure a shift, one without a change
# to or from daylight saving.
ANY_DAY = date(2026, 1, 10)
MINUTES_A_DAY = 24 * 60


class TemplateSummary(ApiModel):
    id: str
    name: str
    version: str
    shift_count: int


class TemplateList(ApiModel):
    templates: list[TemplateSummary]


class TemplateShiftAnswer(ApiModel):
    # 0 is the week's first day.
    day: int
    start_time: ClockTime
    # At or before ``start_time``: the next morning.
    end_time: ClockTime
    department: str
    role_title: str
    # Null for an open shift.
    employee_id: Optional[str] = None
    break_minutes: int = 0
    # When the break starts, in minutes after the shift does. Null: not
    # planned.
    break_after_minutes: Optional[int] = None
    note: str = ""


class TemplateForm(ApiModel):
    name: str
    # Replaced whole when they're sent.
    shifts: list[TemplateShiftAnswer]


class TemplateAnswer(TemplateForm):
    id: str
    version: str


class NewTemplate(ApiModel):
    name: str
    # The week to save, by its first day.
    week_start: AnyDay
    keep_employees: bool = False


class TemplateChanges(TemplateForm):
    model_config = edits.only_required("version")
    version: str


class TemplatePatch(RootModel):
    root: Annotated[TemplateChanges, SkipValidation]


class TemplateId(ApiModel):
    id: str


class TemplateDeleted(ApiModel):
    result: TemplateId
    message: str
    view: TemplateList


class ApplyTemplate(ApiModel):
    # The first week, by its first day.
    week_start: AnyDay
    # How many weeks, 1 to 26.
    count: int = 1
    # 2 is every other week; up to 4.
    every: int = 1
    keep_employees: bool = False
    mode: FillMode = "skip"


class ApplyRotation(ApiModel):
    # In turn, one a week, then round again. At least two; one can be named
    # more than once.
    template_ids: list[str]
    week_start: AnyDay
    # How many weeks in all, 1 to 26.
    count: int
    keep_employees: bool = False
    mode: FillMode = "skip"


def _shift(s: TemplateShift) -> TemplateShiftAnswer:
    return TemplateShiftAnswer(
        day=s.day, start_time=s.start, end_time=s.end, department=s.department,
        role_title=s.role_title, employee_id=s.employee_id, break_minutes=s.break_minutes,
        break_after_minutes=s.break_at, note=s.note)


def _answer(t: ScheduleTemplate) -> TemplateAnswer:
    return TemplateAnswer(id=t.id, version=versions.of(t), name=t.name,
                          shifts=[_shift(s) for s in t.shifts])


def _list() -> TemplateList:
    return TemplateList(templates=[
        TemplateSummary(id=t.id, name=t.name, version=versions.of(t), shift_count=len(t.shifts))
        for t in schedule.load_templates()])


def _find(template_id: str) -> ScheduleTemplate:
    with rules():
        return schedule_actions.template(template_id)


def _check(version: Optional[str], t: ScheduleTemplate) -> None:
    edits.check_version(version, versions.of(t), f'The template "{t.name}"',
                        lambda: _answer(t).model_dump(mode="json"))


def _name(text: str) -> str:
    if not text.strip():
        raise Invalid({"name": "Give the template a name."})
    if len(text.strip()) > schedule_actions.TEMPLATE_NAME:
        raise Invalid({"name": f"At most {schedule_actions.TEMPLATE_NAME} characters."})
    return text.strip()


def _checked(s: TemplateShiftAnswer, before: list[TemplateShift]) -> TemplateShift:
    """A template's shift as it's stored, or Invalid. Its role and person are
    checked only when no shift had them before: a template may still name
    someone who left."""
    if not 0 <= s.day <= 6:
        raise Invalid({"day": "Choose a day from 0, the week's first, to 6."})
    begins, ends = schedule_actions.times(ANY_DAY, s.start_time, s.end_time)
    schedule_actions.check_break(begins, ends, s.break_minutes)
    if s.break_after_minutes is not None:
        if not s.break_minutes:
            raise Invalid({"break_after_minutes": schedule_actions.NO_BREAK})
        after = max(-1, min(s.break_after_minutes, MINUTES_A_DAY))
        schedule_actions.break_at(begins, ends, s.break_minutes, begins + timedelta(minutes=after),
                                  "break_after_minutes")
    note = schedule_actions.note(s.note)
    department, role_title = s.department, s.role_title
    person = s.employee_id or None
    if (department, role_title) not in {(b.department, b.role_title) for b in before}:
        department, role_title = schedule_actions.role(department, role_title)
    if (department, role_title, person) not in {(b.department, b.role_title, b.employee_id)
                                                for b in before}:
        schedule_actions.check_person(person, department, role_title)
    return TemplateShift(
        day=s.day, start=s.start_time, end=s.end_time, department=department,
        role_title=role_title, employee_id=person, break_minutes=s.break_minutes,
        break_at=s.break_after_minutes, note=note)


@router.get("", operation_id="admin_templates_list", responses=refused())
def read_all(role: Staff) -> TemplateList:
    return _list()


@router.post("", operation_id="admin_templates_add", status_code=201, dependencies=once,
             responses=refused("validation", "not_found"))
def add(body: NewTemplate, role: Staff) -> TemplateAnswer:
    """Save a week's draft as a template."""
    with rules():
        name = _name(body.name)
        saved, _message = schedule_actions.save_template(name, the_week(body.week_start),
                                                         body.keep_employees)
    return _answer(saved)


@router.get("/{template_id}", operation_id="admin_templates_get", responses=refused("not_found"))
def read(template_id: str, role: Staff) -> TemplateAnswer:
    return _answer(_find(template_id))


@router.patch("/{template_id}", operation_id="admin_templates_update",
              responses=refused("fields", "not_found", "stale", "version"))
def change(template_id: str, body: TemplatePatch, role: Staff) -> TemplateAnswer:
    """Rename a template, or change its shifts."""
    sent, version = edits.raw(body)
    t = _find(template_id)
    _check(version, t)
    form = edits.patched(TemplateForm, TemplateForm(name=t.name, shifts=[_shift(s) for s in t.shifts]),
                         sent)
    shifts, wrong = t.shifts, {}
    if "shifts" in sent:
        shifts = []
        for i, s in enumerate(form.shifts):
            try:
                shifts.append(_checked(s, t.shifts))
            except Invalid as exc:
                wrong.update({f"shifts.{i}.{k}": why for k, why in exc.fields.items()})
    with rules():
        if wrong:
            raise Invalid(wrong)
        name = _name(form.name) if "name" in sent else t.name
        saved, _message = schedule_actions.edit_template(t, name, shifts)
    return _answer(saved)


@router.delete("/{template_id}", operation_id="admin_templates_delete",
               responses=refused("not_found", "stale", "if_match"))
def delete(template_id: str, request: Request, role: Staff) -> TemplateDeleted:
    """Delete a template. Weeks made from it stay."""
    t = _find(template_id)
    _check(edits.if_match(request), t)
    message = schedule_actions.delete_template(t)
    return TemplateDeleted(result=TemplateId(id=t.id), message=message, view=_list())


@router.post("/apply-rotation", operation_id="admin_templates_apply_rotation", dependencies=once,
             responses=refused("validation", "not_found"))
def apply_rotation(body: ApplyRotation, role: Staff) -> FillAnswer:
    """Apply templates in turn, one a week (A, B, A, B...)."""
    ws = the_week(body.week_start)
    with rules():
        done = schedule_actions.apply_rotation([_find(i) for i in body.template_ids], ws,
                                               body.count, body.keep_employees, body.mode, [ws])
    return shapes.filled(done, ws, role)


@router.post("/{template_id}/apply", operation_id="admin_templates_apply", dependencies=once,
             responses=refused("validation", "not_found"))
def apply(template_id: str, body: ApplyTemplate, role: Staff) -> FillAnswer:
    """Lay a template onto weeks. What's in them already is up to ``mode``."""
    t, ws = _find(template_id), the_week(body.week_start)
    with rules():
        done = schedule_actions.apply_template(t, ws, body.count, body.every, body.keep_employees,
                                               body.mode)
    return shapes.filled(done, ws, role)
