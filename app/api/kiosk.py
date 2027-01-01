"""
Clocking in and out, for every approved device, without a sign-in: the board,
the staff schedule, punches (as they happen, in a batch after being offline,
and undone), and breaks.

What a punch does is decided in app/punches.py, and a break in app/breaks.py;
the board's data comes from app/board.py, as the web board's does. The models here are the only things
sent: never an Employee, a Role or a Shift as it is, since those hold pay and
personal details.
"""

from __future__ import annotations

from contextlib import contextmanager
from datetime import date, timedelta
from typing import Annotated, Any, Iterator, Literal, Optional
from uuid import UUID

from fastapi import Query, Request, Response
from pydantic import Field, SkipValidation, ValidationError

from .. import board, breaks, punches, repo, versions
from ..checks import Gone, Invalid
from ..models import Employee, Settings, Shift
from ..timeutil import elapsed_hours, now_local, parse_iso
from .errors import ApiError, ErrorBody, ErrorEnvelope, invalid, unreadable
from .route import open_router
from .schemas import ApiModel, AnyDay, LocalTime

router = open_router()


# --- Shared shapes --------------------------------------------------------------

class ShiftBreakAnswer(ApiModel):
    """A break taken at the kiosk instead of clocking out."""
    id: str
    start: LocalTime
    end: LocalTime
    minutes: int


class KioskShift(ApiModel):
    """A recorded shift. ``clock_out`` and ``hours`` are null while it's open."""
    id: str
    week_key: date
    employee_id: str
    role_id: Optional[str]
    role_title: Optional[str]
    department: Optional[str]
    clock_in: LocalTime
    clock_out: Optional[LocalTime]
    # Less the breaks in ``breaks``.
    hours: Optional[float]
    auto_clocked_out: bool
    # Earliest first.
    breaks: list[ShiftBreakAnswer]


def _break(b: breaks.Span) -> ShiftBreakAnswer:
    return ShiftBreakAnswer(id=b.id, start=b.start, end=b.end, minutes=b.minutes)


def _shift(week_key: date, s: Shift) -> dict:
    began = parse_iso(s.clock_in)
    ended = parse_iso(s.clock_out) if s.clock_out else None
    worked = elapsed_hours(began, ended) - breaks.taken_minutes(s) / 60 if ended else None
    return {
        "id": s.id, "week_key": week_key, "employee_id": s.employee_id, "role_id": s.role_id,
        "role_title": s.role_title, "department": s.department, "clock_in": began,
        "clock_out": ended, "hours": None if worked is None else round(worked, 2),
        "auto_clocked_out": s.auto_clocked_out, "breaks": [*map(_break, breaks.taken(s))]}


class BoardShift(KioskShift):
    # Still open, and it began before the current pay week.
    started_earlier: bool


class OpenShift(KioskShift):
    # When it will be closed automatically, if closing times are on.
    scheduled_close: Optional[LocalTime]


class ShiftTimes(ApiModel):
    start: LocalTime
    end: LocalTime
    # Both null when no break is placed.
    break_start: Optional[LocalTime]
    break_end: Optional[LocalTime]


class UpcomingShift(ShiftTimes):
    department: str
    role_title: str


def _times(p: board.Planned) -> dict:
    starts, ends = p.break_window or (None, None)
    return {"start": p.start, "end": p.end, "break_start": starts, "break_end": ends}


# --- The board --------------------------------------------------------------------

class Card(ApiModel):
    """One employee in one of their roles."""
    employee_id: str
    role_id: str
    display_name: str
    role_title: str
    department: str
    clocked_in: bool
    # A shift for another role is open, so this card can't clock in.
    blocked: bool
    since: Optional[LocalTime]
    open_shift: Optional[OpenShift]
    scheduled_today: list[ShiftTimes]
    week_shifts: list[BoardShift]
    upcoming_shifts: list[UpcomingShift]


class Department(ApiModel):
    name: str
    color_index: int
    cards: list[Card]


class DialogRules(ApiModel):
    max_future_seconds: int
    max_past_days: int
    short_shift_hours: int
    long_shift_hours: int
    past_warning_hours: int
    long_running_hours: int


class ClockSafety(ApiModel):
    enabled: bool
    buffer_minutes: int


class BreakChoices(ApiModel):
    # The lengths to offer, and the one to offer first.
    minutes: list[int]
    default_minutes: int
    # A break can start this far ahead of the main PC's clock.
    max_future_seconds: int


class Board(ApiModel):
    departments: list[Department]
    # The day the current pay week began: what ``week_shifts`` goes back to.
    pay_week_start: date
    dialog_rules: DialogRules
    clock_safety: ClockSafety
    break_choices: BreakChoices
    # Changes whenever anything above does.
    version: str = ""


@router.get("/kiosk/board", operation_id="kiosk_board")
def kiosk_board() -> Board:
    """Everyone who can clock in or out, and who is in now."""
    settings = repo.load_settings()
    data = board.load(settings)

    def card(c: board.Card) -> Card:
        employee_id, open_shift = c.employee.id, None
        if c.open is not None:
            open_shift = OpenShift(**_shift(c.open.week_key, c.open.shift),
                                   scheduled_close=repo.scheduled_close(c.open.shift, settings))
        return Card(
            employee_id=employee_id, role_id=c.role_id, display_name=c.employee.short_name,
            role_title=c.role_title, department=c.department, clocked_in=c.open is not None,
            blocked=c.blocked, since=open_shift.clock_in if open_shift else None,
            open_shift=open_shift,
            scheduled_today=[ShiftTimes(**_times(p)) for p in c.scheduled],
            week_shifts=[BoardShift(**_shift(w.week_key, w.shift), started_earlier=w.started_earlier)
                         for w in data.week_shifts.get(employee_id, [])],
            upcoming_shifts=[UpcomingShift(**_times(p), department=p.department,
                                           role_title=p.role_title)
                             for p in data.upcoming.get(employee_id, [])])

    safety = settings.clock_safety
    out = Board(
        departments=[Department(name=name, color_index=data.colors[name], cards=[*map(card, cards)])
                     for name, cards in data.departments],
        pay_week_start=data.pay_week_start.date(),
        dialog_rules=DialogRules(**board.dialog_rules()),
        clock_safety=ClockSafety(enabled=safety.enabled, buffer_minutes=safety.buffer_minutes),
        break_choices=BreakChoices(
            minutes=breaks.OPTIONS, default_minutes=breaks.default_minutes(settings),
            max_future_seconds=int(breaks.MAX_AHEAD.total_seconds())))
    out.version = versions.of(out)
    return out


# --- The staff schedule -----------------------------------------------------------

class Person(ApiModel):
    id: str
    name: str


class StaffShift(ShiftTimes):
    # Null for an open shift, whose name is empty.
    employee_id: Optional[str]
    name: str
    open: bool
    department: str
    role_title: str
    note: str
    badge: Optional[Literal["New", "Changed"]]


class StaffDay(ApiModel):
    date: date
    open_hours_label: str
    special_name: str
    shifts: list[StaffShift]


class StaffSchedule(ApiModel):
    week_start: date
    week_end: date
    prev: date
    next: date
    this_week: date
    published: bool
    removed_count: int
    departments: list[str]
    people: list[Person]
    days: list[StaffDay]


@router.get("/kiosk/schedule", operation_id="kiosk_schedule")
def kiosk_schedule(week: Annotated[Optional[AnyDay], Query(
        description="Any date in the week; this week unless given.")] = None) -> StaffSchedule:
    """The published schedule for a week. A draft week has no shifts here."""
    shown = board.staff_week(week)
    first, seven = shown.week_start, timedelta(days=7)
    return StaffSchedule(
        week_start=first, week_end=first + timedelta(days=6), prev=first - seven,
        next=first + seven, this_week=shown.this_week, published=shown.published,
        removed_count=shown.removed_count, departments=shown.departments,
        people=[Person(id=i, name=n) for i, n in shown.people],
        days=[StaffDay(
            date=d.day, open_hours_label=d.hours_label, special_name=d.special_name,
            shifts=[StaffShift(
                **_times(s.planned), employee_id=s.shift.employee_id, name=s.name,
                open=s.shift.employee_id is None, department=s.shift.department,
                role_title=s.shift.role_title, note=s.shift.note, badge=s.badge or None)
                for s in d.shifts]) for d in shown.days])


# --- Punches ----------------------------------------------------------------------

# Ids here are 12 characters. A limit, since refused punches are kept.
_Id = Annotated[str, Field(max_length=64)]


class Punch(ApiModel):
    """A clock-in or a clock-out. ``punch_id`` is made by the device, a new
    one for each tap, and is the same when it's sent again."""
    punch_id: UUID
    employee_id: _Id
    action: Literal["in", "out"]
    time: LocalTime
    # Required for "in".
    role_id: Optional[_Id] = None
    recorded_offline: bool

    def domain(self) -> punches.Punch:
        return punches.Punch(
            id=str(self.punch_id), employee_id=self.employee_id, action=self.action,
            time=self.time, role_id=self.role_id, recorded_offline=self.recorded_offline)


Result = Literal["clocked_in", "clocked_out", "closed_at_closing_time", "undone"]


class PunchAnswer(ApiModel):
    result: Result
    # Sent before: nothing was done again.
    duplicate: bool
    # As it is now; null if it was removed since.
    shift: Optional[KioskShift]
    message: str


class UndoAnswer(ApiModel):
    result: Literal["undone"]
    # The shift, open again; null after undoing a clock-in, which removes it.
    shift: Optional[KioskShift]
    message: str


class Batch(ApiModel):
    # Each is checked on its own, so one that can't be read doesn't stop the
    # rest: only the schema says they're Punches.
    punches: list[Annotated[Punch, SkipValidation]]


class BatchItem(ApiModel):
    """One punch's answer. ``result``, ``shift`` and ``message`` are there
    when it was done, ``error`` when it wasn't."""
    punch_id: Optional[str]
    status: int
    duplicate: bool
    result: Optional[Result] = None
    shift: Optional[KioskShift] = None
    message: Optional[str] = None
    error: Optional[ErrorBody] = None


class BatchAnswer(ApiModel):
    results: list[BatchItem]


def _sender(request: Request) -> punches.Sender:
    device = request.state.device
    return punches.Sender(device.id, device.name)


def _answer_shift(a: punches.Answer) -> Optional[KioskShift]:
    return KioskShift(**_shift(a.week_key, a.shift)) if a.shift else None


def _refusal(a: punches.Answer) -> ApiError:
    """The envelope of a refused punch. In ``details``: the shift that's in
    the way, ``duplicate`` for an answer given before, and why undoing it was
    refused."""
    details: dict[str, Any] = {}
    if a.shift:
        details["shift"] = _answer_shift(a).model_dump(mode="json")
    if a.duplicate:
        details["duplicate"] = True
    if a.reason:
        details["reason"] = a.reason
    return ApiError(a.status, a.code, a.message, details=details or None)


@router.post("/kiosk/punches", operation_id="kiosk_punches_create",
             responses={201: {"model": PunchAnswer, "description": "A clock-in: it made a shift."}})
def kiosk_punch(body: Punch, request: Request, response: Response) -> PunchAnswer:
    """Clock someone in or out. Safe to send again with the same
    ``punch_id``: it's done once, and gets the same answer."""
    done = punches.punch(body.domain(), _sender(request))
    if done.code:
        raise _refusal(done)
    response.status_code = done.status
    return PunchAnswer(result=done.result, duplicate=done.duplicate, shift=_answer_shift(done),
                       message=done.message)


def _read_item(item: Any) -> tuple[Any, Optional[punches.Punch], Optional[BatchItem]]:
    """What one of a batch's punches says, or its refusal."""
    sent_id = item.get("punch_id") if isinstance(item, dict) else None
    sent_id = sent_id if isinstance(sent_id, str) and len(sent_id) <= 64 else None
    try:
        return sent_id, Punch.model_validate(item).domain(), None
    except ValidationError as exc:
        refused = unreadable(exc.errors())
        return sent_id, None, BatchItem(punch_id=sent_id, status=refused.status, duplicate=False,
                                        error=ErrorBody(**refused.inner()))


def _batch_item(sent_id: str, a: punches.Answer) -> BatchItem:
    shared = {"punch_id": sent_id, "status": a.status, "duplicate": a.duplicate}
    if a.code:
        return BatchItem(**shared, error=ErrorBody(**_refusal(a).inner()))
    return BatchItem(**shared, result=a.result, shift=_answer_shift(a), message=a.message)


@router.post("/kiosk/punches/batch", operation_id="kiosk_punches_batch",
             response_model_exclude_unset=True)
def kiosk_punches(body: Batch, request: Request) -> BatchAnswer:
    """Punches saved while the device was offline, oldest first: an answer
    for each, in the order sent."""
    if len(body.punches) > punches.MAX_BATCH:
        raise ApiError(400, "too_many_punches",
                       f"Send at most {punches.MAX_BATCH} clock-ins and clock-outs at once.")
    read = [_read_item(item) for item in body.punches]
    answers = iter(punches.batch([p for _, p, _ in read if p], _sender(request)))
    return BatchAnswer(results=[refused or _batch_item(sent_id, next(answers))
                                for sent_id, _, refused in read])


@router.post("/kiosk/punches/{punch_id}/undo", operation_id="kiosk_punches_undo")
def kiosk_punch_undo(punch_id: UUID, request: Request) -> UndoAnswer:
    """Take back a mistaken tap, within ``clock_safety.buffer_minutes`` of it."""
    done = punches.undo(str(punch_id), _sender(request))
    if done.code:
        raise _refusal(done)
    return UndoAnswer(result="undone", shift=_answer_shift(done), message=done.message)


# --- Breaks -----------------------------------------------------------------------

class NewBreak(ApiModel):
    """A break on the shift someone is clocked in on. ``break_id`` is made by
    the device, like a ``punch_id``."""
    break_id: UUID
    employee_id: _Id
    start: LocalTime
    minutes: int


class BreakChange(ApiModel):
    """Only what changes, besides ``employee_id``."""
    employee_id: _Id
    start: Optional[LocalTime] = None
    minutes: Optional[int] = None


class BreakAnswer(ApiModel):
    result: Literal["break_added", "break_changed", "break_removed"]
    # Sent before: nothing was done again.
    duplicate: bool
    # The id it has is the one to change it by. Null once it's removed.
    saved_break: Annotated[Optional[ShiftBreakAnswer], Field(alias="break")]
    shift: KioskShift
    message: str


def _break_answer(result: str, saved: breaks.Saved, message: str,
                  duplicate: bool = False) -> BreakAnswer:
    return BreakAnswer(**{
        "result": result, "duplicate": duplicate, "message": message,
        "break": None if result == "break_removed" else _break(saved.span),
        "shift": KioskShift(**_shift(saved.week_start, saved.shift))})


@contextmanager
def _on_shift(employee_id: str) -> Iterator[tuple[Employee, Settings]]:
    """Who a break is for. What app/breaks.py refuses becomes the API's."""
    employee = repo.get_employee(employee_id)
    if employee is None:
        raise ApiError(404, "employee_not_found", "Unknown employee")
    try:
        yield employee, repo.load_settings()
    except repo.NotClockedIn:
        raise ApiError(409, "not_clocked_in",
                       f"{employee.short_name} isn't clocked in.") from None
    except Gone as exc:
        raise ApiError(404, "not_found", f"{exc}.") from None
    except Invalid as exc:
        raise invalid({name: f"{why}." for name, why in exc.fields.items()}) from None


def _refused(**also: str) -> dict[int | str, dict]:
    said = {"on_409": "`not_clocked_in`: there's no open shift.", **also}
    return {int(status[-3:]): {"model": ErrorEnvelope, "description": text}
            for status, text in said.items()}


_BAD = "`validation_failed`: see `fields`."
_GONE = "`employee_not_found`, or `not_found`: that break isn't on their open shift."


@router.post("/kiosk/breaks", operation_id="kiosk_breaks_create", status_code=201,
             responses=_refused(on_400=_BAD, on_404="`employee_not_found`.") | {
                 200: {"model": BreakAnswer, "description": "Sent before."}})
def kiosk_break(body: NewBreak, response: Response) -> BreakAnswer:
    """Put a break on someone's open shift, in place of clocking out and in.
    Safe to send again with the same ``break_id``: it's added once."""
    now, new_id = now_local(), str(body.break_id)
    with _on_shift(body.employee_id) as (employee, settings):
        week, shift = breaks.open_shift(employee.id, settings)
        there = next((s for s in breaks.spans(shift) if s.id == new_id), None)
        if there:
            response.status_code = 200
            return _break_answer("break_added", breaks.Saved(week, shift, there, None),
                                 breaks.said(employee, there, now), duplicate=True)
        saved, message = breaks.take(employee, body.start, body.minutes, settings, now=now,
                                     new_id=new_id)
    return _break_answer("break_added", saved, message)


@router.patch("/kiosk/breaks/{break_id}", operation_id="kiosk_breaks_update",
              responses=_refused(on_400=_BAD, on_404=_GONE))
def kiosk_break_change(break_id: str, body: BreakChange) -> BreakAnswer:
    """Change when a break starts, or how long it is, while its shift is open."""
    with _on_shift(body.employee_id) as (employee, settings):
        current = breaks.find(breaks.open_shift(employee.id, settings)[1], break_id)
        saved, message = breaks.take(
            employee, body.start or current.start,
            current.minutes if body.minutes is None else body.minutes, settings, break_id)
    return _break_answer("break_changed", saved, message)


@router.delete("/kiosk/breaks/{break_id}", operation_id="kiosk_breaks_delete",
               responses=_refused(on_404=_GONE))
def kiosk_break_remove(break_id: str, employee_id: _Id) -> BreakAnswer:
    """Take a break off someone's open shift: a mistaken tap."""
    with _on_shift(employee_id) as (employee, settings):
        saved, message = breaks.take_back(employee, break_id, settings)
    return _break_answer("break_removed", saved, message)
