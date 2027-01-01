"""
Employees, as on the Employees page: their details, roles and pay, and the
fixed weekly hours of those who are salaried. The rules are app/employees.py's.

A manager's answers have no pay, and a manager who sends some is refused.
"""

from __future__ import annotations

from datetime import date
from typing import Annotated, Any, Iterable, Optional

from fastapi import Depends, Request
from pydantic import Field, RootModel, SkipValidation

from .. import employees, employment, home, repo, salaried, schedule_changes, security, versions
from ..checks import Invalid
from ..models import Employee, FixedHours, Role, Settings
from ..timeutil import now_local, parse_iso
from . import edits, idempotency, pay
from .admin import WeekVersion, refused, rules, touched
from .auth import Staff
from .errors import ApiError, invalid
from .route import api_router
from .schemas import AnyDay, ApiModel, LocalTime

router = api_router(prefix="/admin/employees")


# --- What's sent --------------------------------------------------------------------

class RoleForm(ApiModel):
    # A role they already have: its id. A new one: leave it out.
    id: Optional[str] = None
    title: str
    department: str
    # Left out: a role they have keeps its rate, and a new one gets 0.
    hourly_rate: Optional[float] = Field(default=None, json_schema_extra=pay.MARK)


def _day() -> Any:
    return Field(default=None, json_schema_extra={"examples": ["2026-12-25"]},
                 description="YYYY-MM-DD, or null for none.")


class EmployeeForm(ApiModel):
    first_name: str
    last_name: str
    # What they go by, on the kiosk instead of the first name.
    preferred_name: str = ""
    active: bool = True
    roles: list[RoleForm]
    vacation_pay_percent: float = Field(
        default=Employee.model_fields["vacation_pay_percent"].default, json_schema_extra=pay.MARK)
    # Paid at the student minimum wage. Only the admin can change it.
    student: bool = False
    hire_date: Optional[str] = _day()
    end_date: Optional[str] = _day()
    birth_date: Optional[str] = _day()
    phone: str = ""
    email: str = ""
    emergency_contact: str = ""
    # A signed agreement to work over 48 hours in a week.
    excess_hours_agreement: bool = False


class EmployeeChanges(EmployeeForm):
    """The version, and the fields that change. ``roles`` is replaced whole."""
    model_config = edits.only_required("version")
    version: str


class EmployeePatch(RootModel):
    # Merged into the record before it's checked (see edits.patched), so only
    # the schema says what's in it.
    root: Annotated[EmployeeChanges, SkipValidation]


class SetActive(ApiModel):
    active: bool
    # Only when deactivating: also make their future draft shifts open.
    release_shifts: bool = False
    version: Optional[str] = None


class FixedHoursForm(ApiModel):
    role_id: str
    hours: float
    # Any date in the pay week to start from (see ``pay_weeks`` in the list).
    start: AnyDay
    version: Optional[str] = None


class FixedHoursStop(ApiModel):
    role_id: str
    start: AnyDay
    version: Optional[str] = None


# --- What's answered ----------------------------------------------------------------

def _pay() -> Any:
    return Field(default=None, json_schema_extra=pay.MARK)


class EmployeeRole(ApiModel):
    id: str
    title: str
    department: str
    hourly_rate: Optional[float] = _pay()


class EmployeeReminder(ApiModel):
    text: str
    # False: coming up, nothing to do yet.
    due: bool


class ScheduleProblem(ApiModel):
    """A future draft shift that no longer works for them, and why."""
    shift_id: str
    week_key: date
    start: LocalTime
    end: LocalTime
    department: str
    role_title: str
    why: str


class FixedHoursEntry(ApiModel):
    """Hours paid from a pay week on, until the position's next entry.
    0 hours: stopped."""
    id: str
    start: date
    hours: float
    hourly_rate: Optional[float] = _pay()


class FixedHoursPosition(ApiModel):
    role_id: str
    role_title: str
    department: str
    # What this pay week pays. Null: nothing.
    current: Optional[FixedHoursEntry]
    # Changes set to start later, soonest first.
    coming: list[FixedHoursEntry]
    # Whether its hours can be changed: active, and still one of their roles.
    held: bool
    # Every entry, latest first.
    history: list[FixedHoursEntry]


class EmployeeAnswer(ApiModel):
    id: str
    version: str
    first_name: str
    last_name: str
    preferred_name: str
    # First and last name.
    name: str
    # The same, with the role added when someone else has that name.
    display_name: str
    active: bool
    roles: list[EmployeeRole]
    vacation_pay_percent: Optional[float] = _pay()
    student: bool
    hire_date: Optional[date]
    end_date: Optional[date]
    birth_date: Optional[date]
    phone: str
    email: str
    emergency_contact: str
    excess_hours_agreement: bool
    # "3 yrs 2 mo"; empty without a hire date.
    service_label: str
    reminders: list[EmployeeReminder]
    min_wage_today: Optional[float] = _pay()
    schedule_problems: list[ScheduleProblem]
    # Salaried: paid without clocking in. Empty for everyone else.
    fixed_hours: list[FixedHoursPosition]


class PayWeeks(ApiModel):
    """The pay weeks fixed hours can start from, by their first day."""
    this_week: date
    choices: list[date]


class MinWages(ApiModel):
    general: float
    student: float


class EmployeesAnswer(ApiModel):
    # By name.
    employees: list[EmployeeAnswer]
    pay_weeks: PayWeeks
    # What the fixed hours form starts with, and the most it takes.
    default_fixed_hours: float
    max_fixed_hours: float
    # Today's minimum wages.
    min_wage: Optional[MinWages] = _pay()


class EmployeeResult(ApiModel):
    # Future draft shifts that now need someone else.
    schedule_problem_count: int
    # Future draft shifts that followed a renamed role.
    moved_to_renamed_role: int
    # Future draft shifts made open, with ``release_shifts``.
    released: int


class EmployeeAction(ApiModel):
    result: EmployeeResult
    message: str
    view: EmployeeAnswer
    weeks: list[WeekVersion]


class ReleaseResult(ApiModel):
    count: int


class ReleaseAction(ApiModel):
    result: ReleaseResult
    message: str
    view: EmployeeAnswer
    weeks: list[WeekVersion]


class FixedHoursResult(ApiModel):
    # The pay weeks it changes: from this one on.
    start: date


class FixedHoursAction(ApiModel):
    result: FixedHoursResult
    message: str
    view: EmployeeAnswer


def _entry(f: FixedHours) -> FixedHoursEntry:
    return FixedHoursEntry(id=f.id, start=date.fromisoformat(f.start), hours=f.hours,
                           hourly_rate=f.hourly_rate)


def _answers(who: Iterable[Employee], everyone: list[Employee], settings: Settings,
             role: str) -> list[EmployeeAnswer]:
    now = now_local()
    today, week = now.date(), salaried.pay_week(settings)
    names = repo.display_names(everyone)
    problems = schedule_changes.problem_shifts(everyone, now, settings.overtime.week_start_weekday)
    reminders: dict[str, list[EmployeeReminder]] = {}
    for r in employment.reminders(everyone, today):
        if role == security.ADMIN or not r.pay:
            reminders.setdefault(r.employee.id, []).append(EmployeeReminder(text=r.text, due=r.due))
    return [EmployeeAnswer(
        id=e.id, version=versions.of(e), first_name=e.first_name, last_name=e.last_name,
        preferred_name=e.preferred_name, name=e.name, display_name=names[e.id], active=e.active,
        roles=[EmployeeRole(**r.model_dump()) for r in e.roles],
        vacation_pay_percent=e.vacation_pay_percent, student=e.student,
        hire_date=e.on_date("hire_date"), end_date=e.on_date("end_date"),
        birth_date=e.on_date("birth_date"), phone=e.phone, email=e.email,
        emergency_contact=e.emergency_contact, excess_hours_agreement=e.excess_hours_agreement,
        service_label=employment.service_label(e, today), reminders=reminders.get(e.id, []),
        min_wage_today=home.min_wage_today(settings, e, today),
        schedule_problems=[ScheduleProblem(
            shift_id=p.shift.id, week_key=p.week, start=parse_iso(p.shift.start),
            end=parse_iso(p.shift.end), department=p.shift.department,
            role_title=p.shift.role_title, why=p.why) for p in problems.get(e.id, [])],
        fixed_hours=[FixedHoursPosition(
            role_id=p.role_id, role_title=p.title, department=p.department,
            current=_entry(p.current) if p.current else None,
            coming=[_entry(f) for f in p.coming], held=p.held,
            history=[_entry(f) for f in p.history]) for p in salaried.positions(e, week)],
    ) for e in who]


def _answer(e: Employee, everyone: list[Employee], settings: Settings,
            role: str) -> EmployeeAnswer:
    return _answers([e], everyone, settings, role)[0]


def _find(employee_id: str) -> tuple[list[Employee], Employee]:
    everyone = repo.load_employees()
    found = next((e for e in everyone if e.id == employee_id), None)
    if found is None:
        raise ApiError(404, "not_found", employees.UNKNOWN)
    return everyone, found


def _check(version: Optional[str], e: Employee, everyone: list[Employee], settings: Settings,
           role: str) -> None:
    edits.check_version(version, versions.of(e), e.name,
                        lambda: _answer(e, everyone, settings, role).model_dump(mode="json"))


# --- Reading ------------------------------------------------------------------------

@router.get("", operation_id="admin_employees_list", responses=refused())
def read_all(role: Staff) -> EmployeesAnswer:
    """Everyone, inactive included."""
    settings = repo.load_settings()
    everyone = sorted(repo.load_employees(), key=lambda e: (e.name.casefold(), not e.active))
    rates = settings.min_wage.in_effect(now_local().date())
    return EmployeesAnswer(
        employees=_answers(everyone, everyone, settings, role),
        pay_weeks=PayWeeks(this_week=salaried.pay_week(settings),
                           choices=salaried.week_choices(settings)),
        default_fixed_hours=salaried.DEFAULT_HOURS, max_fixed_hours=salaried.MAX_HOURS,
        min_wage=MinWages(general=rates.general, student=rates.student))


@router.get("/{employee_id}", operation_id="admin_employees_get", responses=refused("not_found"))
def read(employee_id: str, role: Staff) -> EmployeeAnswer:
    everyone, e = _find(employee_id)
    return _answer(e, everyone, repo.load_settings(), role)


# --- Adding and changing ------------------------------------------------------------

def _no_pay(role: str, sent: dict[str, Any]) -> None:
    """Refuse pay from a manager, whatever it says."""
    if role == security.ADMIN:
        return
    fields = [name for name in employees.PAY_FIELDS if name in sent]
    roles = sent.get("roles")
    fields += [f"roles.{i}.hourly_rate" for i, r in enumerate(roles if isinstance(roles, list) else [])
               if isinstance(r, dict) and "hourly_rate" in r]
    if fields:
        raise ApiError(403, "admin_only", "Only the admin can set pay.", field=fields[0])


def _roles(entered: list[RoleForm], held: list[Role], wrong: dict[str, str]) -> list[Role]:
    rates = {r.id: r.hourly_rate for r in held}
    out: list[Role] = []
    for i, r in enumerate(entered):
        title, department, at = r.title.strip(), r.department.strip(), f"roles.{i}."
        if not title:
            wrong[at + "title"] = "Give each role a title."
        if not department:
            wrong[at + "department"] = "Give each role a department."
        if r.id and (r.id not in rates or any(o.id == r.id for o in out)):
            wrong[at + "id"] = "Leave the id out for a new role."
        if r.hourly_rate is not None and r.hourly_rate < 0:
            wrong[at + "hourly_rate"] = "A pay rate can't be negative."
        rate = rates.get(r.id or "", 0.0) if r.hourly_rate is None else r.hourly_rate
        out.append(Role(id=r.id or repo.new_id(), title=title, department=department,
                        hourly_rate=rate))
    if not out:
        wrong["roles"] = employees.ROLE_REQUIRED
    return out


def _values(form: EmployeeForm, sent: Iterable[str], held: list[Role]) -> dict[str, Any]:
    """The fields of ``form`` that were ``sent``, checked and as they're saved."""
    wrong: dict[str, str] = {}
    out: dict[str, Any] = {}
    for name in sent:
        value = getattr(form, name)
        if name in ("first_name", "last_name", "preferred_name"):
            value = value.strip()
            if not value and name != "preferred_name":
                wrong[name] = employees.NAMES_REQUIRED
        elif name == "roles":
            value = _roles(value, held, wrong)
        elif name == "vacation_pay_percent":
            checked = employees.vacation_percent(value)
            value = checked.values
            wrong |= checked.wrong
        out[name] = value
    try:
        # Dates and texts: null is none.
        details = employees.details({name: out[name] or "" for name in employees.DETAILS
                                     if name in out})
    except Invalid as exc:
        raise invalid({**wrong, **exc.fields}) from None
    if "hire_date" in out or "end_date" in out:
        with rules():
            employees.check_dates(details.values.get("hire_date", form.hire_date or ""),
                                  details.values.get("end_date", form.end_date or ""))
    if wrong or details.wrong:
        raise invalid({**wrong, **details.wrong})
    return {**out, **details.values}


@router.post("", operation_id="admin_employees_add", status_code=201,
             dependencies=[Depends(idempotency.once)], responses=refused("validation", "pay"))
def add(body: EmployeeForm, role: Staff) -> EmployeeAnswer:
    """Add someone. A manager leaves the pay fields out: a role then has no
    rate until the admin sets it."""
    _no_pay(role, body.model_dump(exclude_unset=True))
    with rules():
        new = employees.add(_values(body, EmployeeForm.model_fields, []))
    return _answer(new, repo.load_employees(), repo.load_settings(), role)


def _form(e: Employee) -> EmployeeForm:
    stored = e.model_dump(include=set(EmployeeForm.model_fields))
    return EmployeeForm(**{**stored, **{k: stored[k] or None for k in employees.DATES}})


@router.patch("/{employee_id}", operation_id="admin_employees_update",
              responses=refused("fields", "pay", "not_found", "stale", "version"))
def change(employee_id: str, body: EmployeePatch, role: Staff) -> EmployeeAction:
    """Change the fields sent. Future draft shifts follow a role that's given
    another title or department."""
    sent, version = edits.raw(body)
    _no_pay(role, sent)
    settings = repo.load_settings()
    everyone, e = _find(employee_id)
    _check(version, e, everyone, settings, role)
    form = edits.patched(EmployeeForm, _form(e), sent)
    with rules():
        saved = employees.edit(everyone, e, _values(form, sent, e.roles), settings, now_local())
    return _action(saved, everyone, settings, role)


def _action(saved: employees.Saved, everyone: list[Employee], settings: Settings,
            role: str) -> EmployeeAction:
    return EmployeeAction(
        result=EmployeeResult(schedule_problem_count=saved.problem_count,
                              moved_to_renamed_role=saved.moved, released=saved.released),
        message=saved.message, view=_answer(saved.employee, everyone, settings, role),
        weeks=touched(saved.weeks))


@router.post("/{employee_id}/set-active", operation_id="admin_employees_set_active",
             responses=refused("validation", "not_found", "stale", "version"))
def set_active(employee_id: str, body: SetActive, role: Staff) -> EmployeeAction:
    """Deactivate someone, or bring them back. Someone inactive is off the
    kiosk; their past shifts stay."""
    if body.active and body.release_shifts:
        raise invalid({"release_shifts": "Only when deactivating someone."})
    settings = repo.load_settings()
    everyone, e = _find(employee_id)
    _check(body.version, e, everyone, settings, role)
    saved = employees.set_active(everyone, e, body.active, settings, now_local(),
                                 release=body.release_shifts)
    return _action(saved, everyone, settings, role)


@router.post("/{employee_id}/release-shifts", operation_id="admin_employees_release_shifts",
             responses=refused("not_found"))
def release_shifts(employee_id: str, role: Staff) -> ReleaseAction:
    """Make the future draft shifts in ``schedule_problems`` open."""
    settings = repo.load_settings()
    everyone, e = _find(employee_id)
    done = employees.release_shifts(e, settings, now_local())
    return ReleaseAction(result=ReleaseResult(count=done.released), message=done.message,
                         view=_answer(e, everyone, settings, role), weeks=touched(done.weeks))


# --- Fixed weekly hours -------------------------------------------------------------

def _start(start: date, settings: Settings) -> date:
    """The first day of the pay week ``start`` is in, if it's on offer."""
    with rules():
        week = employees.from_week(start, settings)
    choices = salaried.week_choices(settings)
    if week not in choices:
        raise invalid({"start": f"Choose a pay week from {choices[-1]} to {choices[0]}."})
    return week


@router.post("/{employee_id}/fixed-hours", operation_id="admin_employees_fixed_hours",
             responses=refused("validation", "not_found", "stale", "version"))
def fixed_hours(employee_id: str, body: FixedHoursForm, role: Staff) -> FixedHoursAction:
    """Pay someone these hours every pay week in one of their positions, without
    clocking in, from a pay week on."""
    settings = repo.load_settings()
    everyone, e = _find(employee_id)
    _check(body.version, e, everyone, settings, role)
    week = _start(body.start, settings)
    with rules():
        message = employees.set_fixed_hours(everyone, e, body.role_id, body.hours, week, settings)
    return FixedHoursAction(result=FixedHoursResult(start=week), message=message,
                            view=_answer(e, everyone, settings, role))


@router.post("/{employee_id}/fixed-hours/stop", operation_id="admin_employees_fixed_hours_stop",
             responses=refused("validation", "not_found", "stale", "version"))
def stop_fixed_hours(employee_id: str, body: FixedHoursStop, role: Staff) -> FixedHoursAction:
    """No more fixed hours in a position from a pay week on."""
    settings = repo.load_settings()
    everyone, e = _find(employee_id)
    _check(body.version, e, everyone, settings, role)
    week = _start(body.start, settings)
    with rules():
        message = employees.stop_fixed_hours(everyone, e, body.role_id, week, settings)
    return FixedHoursAction(result=FixedHoursResult(start=week), message=message,
                            view=_answer(e, everyone, settings, role))


@router.delete("/{employee_id}/fixed-hours/{entry_id}",
               operation_id="admin_employees_fixed_hours_remove",
               responses=refused("not_found", "stale", "if_match"))
def remove_fixed_hours(employee_id: str, entry_id: str, request: Request,
                       role: Staff) -> FixedHoursAction:
    """Take back one entry, as if it was never made. Unlike stopping, that
    changes the payroll of the weeks it covered. ``If-Match`` is the
    employee's version."""
    settings = repo.load_settings()
    everyone, e = _find(employee_id)
    _check(edits.if_match(request), e, everyone, settings, role)
    entry = next((f for f in e.fixed_hours if f.id == entry_id), None)
    message = employees.remove_fixed_hours(everyone, e, entry_id)
    if entry is None or message is None:
        raise ApiError(404, "not_found", employees.ENTRY_GONE)
    return FixedHoursAction(result=FixedHoursResult(start=date.fromisoformat(entry.start)),
                            message=message, view=_answer(e, everyone, settings, role))
