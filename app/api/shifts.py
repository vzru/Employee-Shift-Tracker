"""
Recorded shifts, as on the Shifts page: a week of them, and adding,
correcting, voiding and restoring one (app/shift_records.py), and bringing
shifts in from a payroll CSV (app/shift_import.py), which is the admin's.

A shift stays in the week file it was recorded in, whatever its times become.
``week_key`` says which that is, and every change sends it back.
"""

from __future__ import annotations

from datetime import date, datetime
from typing import Annotated, Any, Literal, Optional

from fastapi import Depends, File, UploadFile
from pydantic import Field, RootModel, SkipValidation

from .. import employees, repo, shift_import, shift_records, storage, versions
from ..models import Settings
from ..timeutil import elapsed, now_local, parse_iso, to_iso, week_start_for
from . import edits, idempotency, pay
from .admin import Week, WeekSpan, refused, rules, span
from .auth import Admin, Staff
from .errors import ApiError, invalid
from .route import api_router
from .schemas import ApiModel, LocalTime

router = api_router(prefix="/admin/shifts")


# --- The shapes ---------------------------------------------------------------------

def _pay() -> Any:
    return Field(default=None, json_schema_extra=pay.MARK)


class ShiftBreakAnswer(ApiModel):
    """A break taken at the kiosk instead of clocking out."""
    id: str
    start: LocalTime
    end: LocalTime
    minutes: int


class RecordedShift(ApiModel):
    id: str
    # The week whose file holds it. Send it back with every change.
    week_key: date
    version: str
    employee_id: str
    name: str
    role_id: Optional[str]
    role_title: Optional[str]
    department: Optional[str]
    # What payroll pays it at, as it was at clock-in.
    hourly_rate: Optional[float] = _pay()
    clock_in: LocalTime
    # Null while it's open, like both hours.
    clock_out: Optional[LocalTime]
    hours: Optional[float]
    # Less the unpaid break.
    paid_hours: Optional[float]
    # The unpaid break payroll takes off; 0 while it's open.
    break_minutes: int
    # That break set by hand, or null for the automatic one.
    break_override_minutes: Optional[int]
    breaks: list[ShiftBreakAnswer]
    # On shift right now: open for less than 12 hours. Open and not working is
    # likely a forgotten clock-out.
    open: bool
    working: bool
    # Under three hours: Ontario's three-hour rule may owe a top-up.
    short: bool
    auto_clocked_out: bool
    edited: bool
    # Left out of payroll and the totals, but kept.
    voided: bool


class EmployeeTotals(ApiModel):
    """Someone's week. Voided shifts are only in ``voided_count``."""
    employee_id: str
    name: str
    total_hours: float
    paid_hours: float
    shift_count: int
    open_count: int
    working_count: int
    auto_count: int
    edited_count: int
    voided_count: int


class ShiftsWeek(WeekSpan):
    summary: list[EmployeeTotals]
    shifts: list[RecordedShift]
    # Open ones that need fixing, and people on shift right now.
    open_count: int
    working_count: int


class NewShift(ApiModel):
    employee_id: str
    role_id: str
    clock_in: LocalTime
    clock_out: LocalTime


class ShiftForm(ApiModel):
    clock_in: LocalTime
    clock_out: Optional[LocalTime]
    break_override_minutes: Optional[int]


class ShiftChanges(ShiftForm):
    """The shift's ``week_key`` and version, and the fields that change.
    ``clock_out`` null: still open. ``break_override_minutes`` null: the
    automatic break."""
    model_config = edits.only_required("week_key", "version")
    week_key: date
    version: str


class ShiftPatch(RootModel):
    # Merged into the record before it's checked (see edits.patched), so only
    # the schema says what's in it.
    root: Annotated[ShiftChanges, SkipValidation]


class ShiftRef(ApiModel):
    week_key: date
    version: Optional[str] = None


class ShiftId(ApiModel):
    id: str
    week_key: date


class ShiftAction(ApiModel):
    result: ShiftId
    message: str
    # The week the shift is in.
    view: ShiftsWeek


def _shift(week_key: date, r: shift_records.Row) -> RecordedShift:
    s = r.shift
    return RecordedShift(
        id=s.id, week_key=week_key, version=r.version, employee_id=s.employee_id, name=r.name,
        role_id=s.role_id, role_title=s.role_title, department=s.department,
        hourly_rate=s.hourly_rate, clock_in=r.clock_in, clock_out=r.clock_out, hours=r.hours,
        paid_hours=r.hours if r.paid_hours is None else r.paid_hours,
        break_minutes=r.break_minutes, break_override_minutes=r.break_override,
        breaks=[ShiftBreakAnswer(id=b.id, start=b.start, end=b.end, minutes=b.minutes)
                for b in r.breaks],
        open=r.open, working=r.working, short=r.short, auto_clocked_out=s.auto_clocked_out,
        edited=s.edited, voided=s.voided)


def _load(ws: date, settings: Settings) -> shift_records.Week:
    return shift_records.week(ws, settings, repo.load_employees(), now_local())


def _week(ws: date, settings: Settings) -> ShiftsWeek:
    week = _load(ws, settings)
    return ShiftsWeek(
        **span(ws, settings),
        summary=[EmployeeTotals(**{**t, "paid_hours": t["total_hours"] if t["paid_hours"] is None
                                   else t["paid_hours"]}) for t in week.summary],
        shifts=[_shift(ws, r) for r in week.rows],
        open_count=week.open_count, working_count=week.working_count)


def _one(ws: date, shift_id: str, settings: Settings) -> RecordedShift:
    return next(_shift(ws, r) for r in _load(ws, settings).rows if r.shift.id == shift_id)


# --- A week of them -----------------------------------------------------------------

@router.get("", operation_id="admin_shifts_week", responses=refused())
def read_week(role: Staff, week: Week = None) -> ShiftsWeek:
    """Every recorded shift of a week, voided ones included, and each
    person's totals."""
    settings = repo.load_settings()
    repo.auto_close_stale_shifts(settings)
    return _week(week_start_for(week or now_local(), settings.overtime.week_start_weekday),
                 settings)


@router.post("", operation_id="admin_shifts_add", status_code=201,
             dependencies=[Depends(idempotency.once)], responses=refused("validation"))
def add(body: NewShift, role: Staff) -> RecordedShift:
    """Add a finished shift that was never clocked. It's filed in the week of
    its clock-in."""
    settings = repo.load_settings()
    who = repo.get_employee(body.employee_id)
    if who is not None and not who.active:
        raise invalid({"employee_id": employees.inactive(who)})
    with rules():
        new = shift_records.add(body.employee_id, body.role_id, to_iso(body.clock_in),
                                to_iso(body.clock_out), settings)
    return _one(week_start_for(body.clock_in, settings.overtime.week_start_weekday), new.id,
                settings)


# --- Changing one -------------------------------------------------------------------

def _gone() -> ApiError:
    return ApiError(404, "not_found", "That shift isn't in that week.")


def _check(ws: date, shift_id: str, version: Optional[str], settings: Settings) -> ShiftForm:
    """The shift as it's edited, if the change was made from it as it is now.
    The caller holds storage.locked()."""
    shift, override = shift_records.find(ws, shift_id)
    if shift is None:
        raise _gone()
    edits.check_version(version, versions.of(shift_records.record(shift, override)), "This shift",
                        lambda: _one(ws, shift_id, settings).model_dump(mode="json"))
    return ShiftForm(clock_in=parse_iso(shift.clock_in),
                     clock_out=parse_iso(shift.clock_out) if shift.clock_out else None,
                     break_override_minutes=override)


def _stored(sent: datetime, before: Optional[datetime]) -> str:
    """A time as it's stored. One that's the same to the minute, sent without
    seconds, keeps the ones it was clocked with."""
    if (before is not None and not sent.second and sent == before.replace(second=0)
            and not elapsed(before.replace(second=0), sent)):
        return to_iso(before)
    return to_iso(sent)


def _week_key(sent: dict) -> date:
    try:
        return date.fromisoformat(sent.pop("week_key"))
    except (KeyError, TypeError, ValueError):
        raise ApiError(422, "invalid_request", "Something in that request couldn't be read.",
                       fields={"week_key": "Send the shift's week_key, like 2026-12-20."}) from None


@router.patch("/{shift_id}", operation_id="admin_shifts_update",
              responses=refused("fields", "not_found", "stale", "version"))
def change(shift_id: str, body: ShiftPatch, role: Staff) -> RecordedShift:
    """Correct a shift's times or its unpaid break."""
    sent, version = edits.raw(body)
    ws = _week_key(sent)
    settings = repo.load_settings()
    # Held to the end: a clock-out at the kiosk or an automatic one can't
    # land between the check and the save.
    with storage.locked():
        before = _check(ws, shift_id, version, settings)
        form = edits.patched(ShiftForm, before, sent)
        with rules():
            shift_records.edit(
                ws, shift_id, _stored(form.clock_in, before.clock_in),
                _stored(form.clock_out, before.clock_out) if form.clock_out else None,
                form.break_override_minutes)
    return _one(ws, shift_id, settings)


def _void(shift_id: str, body: ShiftRef, voided: bool) -> ShiftAction:
    settings = repo.load_settings()
    with storage.locked():
        _check(body.week_key, shift_id, body.version, settings)
        message = shift_records.set_voided(body.week_key, shift_id, voided)
    return ShiftAction(result=ShiftId(id=shift_id, week_key=body.week_key), message=message,
                       view=_week(body.week_key, settings))


@router.post("/{shift_id}/void", operation_id="admin_shifts_void",
             responses=refused("not_found", "stale", "version"))
def void(shift_id: str, body: ShiftRef, role: Staff) -> ShiftAction:
    """Leave a shift out of payroll and the totals. It's kept, and can be
    restored exactly as it was."""
    return _void(shift_id, body, True)


@router.post("/{shift_id}/restore", operation_id="admin_shifts_restore",
             responses=refused("not_found", "stale", "version"))
def restore(shift_id: str, body: ShiftRef, role: Staff) -> ShiftAction:
    return _void(shift_id, body, False)


# --- Importing a payroll CSV --------------------------------------------------------

class ImportRowAnswer(ApiModel):
    """A row of the file: its texts as they're written there, and what
    importing would do with it."""
    line: int
    employee: str
    date: str
    clock_in: str
    clock_out: str
    role: str
    status: Literal["new", "duplicate", "conflict", "skipped", "error"]
    # Why, or a note on a new one; empty for nothing to say.
    reason: str


class ImportRole(ApiModel):
    title: str
    department: str
    hourly_rate: Optional[float] = _pay()


class MissingEmployeeAnswer(ApiModel):
    """A name in the file that no employee has."""
    key: str
    name: str
    # The name split for the form, to be corrected there.
    first_name: str
    last_name: str
    # What the file shows them working: added with them.
    roles: list[ImportRole]
    rows: int


class MissingRoleAnswer(ImportRole):
    """A role the file shows an employee working that they don't have."""
    key: str
    employee_id: str
    employee_name: str
    rows: int


class ImportCounts(ApiModel):
    new: int
    duplicate: int
    conflict: int
    skipped: int
    error: int


class ImportPreview(ApiModel):
    # For the next step. Works once, for an hour.
    token: str
    filename: str
    counts: ImportCounts
    rows: list[ImportRowAnswer]
    missing_employees: list[MissingEmployeeAnswer]
    missing_roles: list[MissingRoleAnswer]


class NewEmployeeName(ApiModel):
    # A key from ``missing_employees``.
    key: str
    first_name: str
    last_name: str


class AddMissing(ApiModel):
    token: str
    employees: list[NewEmployeeName] = Field(default_factory=list)
    # Keys from ``missing_roles``.
    roles: list[str] = Field(default_factory=list)


class AddMissingResult(ApiModel):
    created: int
    roles_added: int
    # Names left out: both the first and last name are needed.
    skipped_names: list[str]


class AddMissingAction(ApiModel):
    result: AddMissingResult
    message: str
    # The file planned again, with a new token.
    view: ImportPreview


class ConfirmImport(ApiModel):
    token: str


class ImportResult(ApiModel):
    count: int
    skipped: int


class ImportAction(ApiModel):
    result: ImportResult
    message: str
    # The week of the first shift added (this week if there were none).
    view: ShiftsWeek


def _preview(pending: shift_import.Pending) -> ImportPreview:
    plan = pending.plan
    return ImportPreview(
        token=pending.stash(), filename=pending.filename,
        counts=ImportCounts(**{k: plan.count(k) for k in ImportCounts.model_fields}),
        rows=[ImportRowAnswer(**{k: getattr(r, k) for k in ImportRowAnswer.model_fields})
              for r in plan.rows],
        missing_employees=[MissingEmployeeAnswer(
            key=m.key, name=m.name, first_name=m.first_name, last_name=m.last_name, rows=m.rows,
            roles=[ImportRole(title=t, department=d, hourly_rate=rate)
                   for (t, d), rate in m.roles.items()]) for m in plan.missing_employees.values()],
        missing_roles=[MissingRoleAnswer(
            key=m.key, employee_id=m.employee_id, employee_name=m.employee_name, title=m.title,
            department=m.department, hourly_rate=m.rate, rows=m.rows)
            for m in plan.missing_roles.values()])


def _take(token: str) -> shift_import.Pending:
    try:
        return shift_import.take(token)
    except shift_import.Expired as exc:
        raise ApiError(404, "import_expired", str(exc)) from None


@router.post("/import", operation_id="admin_shifts_import",
             responses=refused("validation", "admin_only", "too_large"))
def import_file(file: Annotated[UploadFile, File(description="A payroll CSV from this app.")],
                role: Admin) -> ImportPreview:
    """What importing a payroll CSV would do. Saves nothing."""
    data = file.file.read(shift_import.MAX_UPLOAD_BYTES + 1)
    if len(data) > shift_import.MAX_UPLOAD_BYTES:
        raise ApiError(413, "body_too_large", shift_import.TOO_LARGE,
                       details={"limit_bytes": shift_import.MAX_UPLOAD_BYTES})
    try:
        return _preview(shift_import.read_upload(file.filename, data))
    except ValueError as exc:
        raise invalid({"file": str(exc)}) from None


@router.post("/import/add-missing", operation_id="admin_shifts_import_add_missing",
             dependencies=[Depends(idempotency.once)], responses=refused("admin_only", "expired"))
def import_add_missing(body: AddMissing, role: Admin) -> AddMissingAction:
    """Add employees and roles the file has and the app doesn't, so that
    their rows can be imported."""
    pending = _take(body.token)
    done = shift_import.add_chosen(
        pending, [(e.key, e.first_name, e.last_name) for e in body.employees], body.roles)
    return AddMissingAction(
        result=AddMissingResult(created=len(done.created), roles_added=len(done.roles),
                                skipped_names=done.skipped),
        message=done.message, view=_preview(pending))


@router.post("/import/confirm", operation_id="admin_shifts_import_confirm",
             dependencies=[Depends(idempotency.once)], responses=refused("admin_only", "expired"))
def import_confirm(body: ConfirmImport, role: Admin) -> ImportAction:
    """Save the new shifts. What was recorded since the preview is a duplicate
    by now, and is skipped."""
    done = shift_import.confirm(_take(body.token))
    settings = repo.load_settings()
    ws = done.week or week_start_for(now_local(), settings.overtime.week_start_weekday)
    return ImportAction(result=ImportResult(count=len(done.shifts), skipped=done.skipped),
                        message=done.message, view=_week(ws, settings))
