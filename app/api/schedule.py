"""
The schedule: its screens (app/schedule_pages.py) and everything that changes
it (app/schedule_actions.py). Week templates are in templates.py, and staffing
needs, open hours and time off in step 6's endpoints.

A change sends the version it was made from: an edit the shift's own, and
everything else the version of each week it acts on. Each answers with the
week it was done on and the versions of every week it changed.
"""

from __future__ import annotations

from datetime import date
from typing import Annotated, Any, Iterable, Literal, Optional

from fastapi import Depends, Path, Query, Request
from pydantic import Field, RootModel, SkipValidation

from .. import (
    quick_fill, repo, schedule, schedule_actions, schedule_copy, schedule_pages, security, versions,
)
from ..checks import Invalid
from ..models import ScheduledShift
from ..schedule_actions import Done
from ..schedule_undo import UndoError, week_label
from ..timeutil import elapsed_hours, now_local, parse_iso, week_start_for
from . import edits, idempotency, pay
from . import schedule_schemas as shapes
from .admin import Week, WeekSpan, refused, rules, span
from .auth import Staff
from .errors import ApiError, invalid
from .home import PublishedConflict
from .route import api_router
from .schedule_schemas import (
    BudgetLine, CopyWeek, DayScreen, FillAnswer, PlannedShiftAnswer, PlannedWeek, ScheduleAnswer,
    Status, UndoButtons, WeekScreen,
)
from .schemas import AnyDay, ApiModel, ClockTime, LocalTime, Month

router = api_router(prefix="/admin/schedule")
once = [Depends(idempotency.once)]

WeekStart = Annotated[AnyDay, Path(description="The first day of the week.")]


def _pay() -> Any:
    return Field(default=None, json_schema_extra=pay.MARK)


# --- Weeks and their versions --------------------------------------------------------

def _wsw() -> int:
    return repo.load_settings().overtime.week_start_weekday


def _week_of(day: date) -> date:
    return week_start_for(day, _wsw())


def the_week(week_start: date) -> date:
    """A week named in a path: only its first day will do, so that nothing is
    ever saved to a folder that isn't a week's."""
    if week_start != _week_of(week_start):
        raise ApiError(404, "not_found", f"No week starts on {week_start}.")
    return week_start


def _check_week(week_start: date, version: Optional[str], role: str) -> None:
    """Refuse a change that wasn't made from the week as it is now."""
    what = f"The schedule for {week_label(week_start)}"
    edits.check_version(version, schedule.week_version(schedule.load_week(week_start)), what,
                        lambda: shapes.week_screen(week_start, role).model_dump(mode="json"))


def _check_weeks(sent: dict[date, str], weeks: Iterable[date], role: str) -> None:
    """_check_week for an action that reads several."""
    weeks = sorted(set(weeks))
    missing = [ws.isoformat() for ws in weeks if not (sent.get(ws) or "").strip()]
    if missing:
        raise ApiError(428, "version_required",
                       "Send the version of every week this change was made from.",
                       details={"weeks": missing})
    for ws in weeks:
        _check_week(ws, sent[ws], role)


# --- Looking ---------------------------------------------------------------------------

class WeekSummary(ApiModel):
    week_start: date
    week_end: date
    status: Status
    shift_count: int
    hours: float
    full_cost: Optional[float] = _pay()
    missing_total: int
    open_count: int
    blocking_count: int
    warning_count: int
    # Departments whose full cost is over their budget.
    over_budget: Optional[list[BudgetLine]] = _pay()


class TimeOffToDecide(ApiModel):
    id: str
    employee_id: str
    name: str
    label: str
    reason: str


class OverviewAnswer(ApiModel):
    this_week: date
    weeks: list[WeekSummary]
    pending_time_off: list[TimeOffToDecide]
    published_conflicts: list[PublishedConflict]
    # This week so far.
    late: int
    no_shows: int


class MonthScreen(UndoButtons):
    month: Month
    prev: Month
    next: Month
    this_month: Month
    # The month's own days only.
    month_hours: float
    month_open: int
    month_cost: Optional[float] = _pay()
    weeks: list[PlannedWeek]
    # Weeks a week can be copied into: these, and eight after them.
    copy_weeks: list[CopyWeek]


class CandidateAnswer(ApiModel):
    employee_id: str
    name: str
    # Scheduled already that week.
    hours: float
    hourly_rate: Optional[float] = _pay()
    # Nothing in ``blockers``.
    ok: bool
    blockers: list[str]
    warnings: list[str]
    # The hours a week they'd like at least, and whether they're under it.
    target_hours: Optional[float]
    under_target: bool


class Candidates(ApiModel):
    candidates: list[CandidateAnswer]


class QuickPick(ApiModel):
    label: str
    department: str
    role_title: str
    start_time: ClockTime
    end_time: ClockTime


class QuickSlot(QuickPick):
    """A standard shift from Staffing needs."""
    # The next day for one that starts after midnight.
    date: date
    count: int
    missing: int
    # Open shifts planned for it already.
    open: int


class QuickRecent(QuickPick):
    """One of the person's earlier shifts."""
    break_minutes: int


class QuickShifts(ApiModel):
    slots: list[QuickSlot]
    recent: list[QuickRecent]


class ChangedLine(ApiModel):
    before: str
    after: str


class WeekChanges(ApiModel):
    """What changed between two versions, a line for each shift."""
    added: list[str]
    changed: list[ChangedLine]
    removed: list[str]


class PublishedVersion(ApiModel):
    published_at: Optional[LocalTime]
    shift_count: int
    # What the kiosk shows now.
    current: bool
    # Since the version before it. Null for the first.
    changes: Optional[WeekChanges]


class WeekHistory(WeekSpan):
    # Newest first.
    versions: list[PublishedVersion]
    # What publishing now would change. Null while nothing is published.
    unpublished: Optional[WeekChanges]


class PrintDay(ApiModel):
    date: date
    open_label: str
    # A season's or the day's own name; empty for regular hours.
    hours_source: str
    open_shifts: list[str]


class PrintRow(ApiModel):
    name: str
    hours: float
    # "4p–11p (break 7p)", with the role for someone who holds several.
    shifts: dict[date, list[str]]


class PrintGroup(ApiModel):
    department: str
    rows: list[PrintRow]


class PrintAnswer(WeekSpan):
    business_name: str
    is_draft: bool
    # Whether there's a published version.
    published: bool
    days: list[PrintDay]
    groups: list[PrintGroup]
    printed_at: LocalTime


def _changes(d: Optional[schedule_pages.Diff]) -> Optional[WeekChanges]:
    return d and WeekChanges(added=d.added, removed=d.removed,
                         changed=[ChangedLine(before=a, after=b) for a, b in d.changed])


@router.get("/overview", operation_id="admin_schedule_overview", responses=refused())
def overview(role: Staff) -> OverviewAnswer:
    """The next 8 weeks, and what needs attention now."""
    page = schedule_pages.overview(role == security.ADMIN)
    return OverviewAnswer(
        this_week=page.this_week,
        weeks=[WeekSummary(
            week_start=wp.week_start, week_end=wp.week_end, status=wp.status,
            shift_count=len(wp.shifts), hours=round(wp.hours, 2), full_cost=round(wp.full_cost, 2),
            missing_total=wp.missing_total, open_count=len(wp.open_shifts),
            blocking_count=wp.blocking_count, warning_count=wp.warning_count,
            over_budget=[BudgetLine(department=d, cost=round(cost, 2), budget=budget)
                         for d, cost, budget in wp.over_budget]) for wp in page.weeks],
        pending_time_off=[TimeOffToDecide(
            id=p.time_off.id, employee_id=p.time_off.employee_id, name=p.name, label=p.label,
            reason=p.time_off.reason) for p in page.pending],
        published_conflicts=[PublishedConflict(
            week_start=c["week"], name=c["name"], label=c["label"], role_title=c["role_title"],
            reasons=c["reasons"]) for c in page.conflicts],
        late=page.late, no_shows=page.no_shows)


@router.get("/week", operation_id="admin_schedule_week", responses=refused())
def read_week(role: Staff, week: Week = None) -> WeekScreen:
    """A week's draft: its shifts, and everything worked out about them."""
    return shapes.week_screen(_week_of(week or now_local().date()), role)


@router.get("/day", operation_id="admin_schedule_day", responses=refused())
def read_day(role: Staff, on: Annotated[Optional[AnyDay], Query(
        alias="date", description="Today unless given.")] = None) -> DayScreen:
    """A day's timeline."""
    settings, employees = repo.load_settings(), repo.load_employees()
    on = on or now_local().date()
    wp, dp, shifts = schedule_pages.day(on, settings, employees, role == security.ADMIN)
    return DayScreen(
        date=on, prev=date.fromordinal(on.toordinal() - 1), next=date.fromordinal(on.toordinal() + 1),
        week_start=wp.week_start, status=wp.status, version=schedule.week_version(wp.week),
        departments=shapes.departments(wp, settings, employees), day=shapes.day(dp),
        shifts=[shapes.shift(p) for p in shifts], **shapes.undo_buttons([wp.week_start]))


@router.get("/month", operation_id="admin_schedule_month", responses=refused())
def read_month(role: Staff, month: Annotated[Optional[Month], Query(
        description="This month unless given.")] = None) -> MonthScreen:
    """A month, as every week with a day in it."""
    settings, employees = repo.load_settings(), repo.load_employees()
    today = now_local().date()
    page = schedule_pages.month(month or today.replace(day=1), settings, employees,
                                role == security.ADMIN)
    return MonthScreen(
        month=page.first, prev=page.prev, next=page.next, this_month=today.replace(day=1),
        month_hours=round(page.hours, 2), month_open=page.open_count,
        month_cost=round(page.cost, 2),
        weeks=[PlannedWeek(**shapes.week(wp, settings, employees)) for wp in page.weeks],
        copy_weeks=[CopyWeek(week_start=ws, shift_count=n) for ws, n in page.copy_weeks],
        **shapes.undo_buttons(page.shown))


@router.get("/candidates", operation_id="admin_schedule_candidates",
            responses=refused("validation"))
def candidates(role: Staff, department: str, role_title: str,
               on: Annotated[AnyDay, Query(alias="date")],
               start_time: ClockTime, end_time: ClockTime, break_minutes: int = 0,
               shift_id: Annotated[str, Query(
                   description="The shift being edited, so it isn't in its own way.")] = "",
               ) -> Candidates:
    """Who can work a shift, best first."""
    with rules():
        begins, ends = schedule_actions.times(on, start_time, end_time)
    found = schedule_pages.candidates(department, role_title, begins, ends, break_minutes,
                                      shift_id, role == security.ADMIN)
    return Candidates(candidates=[CandidateAnswer(
        employee_id=c["id"], name=c["name"], hours=c["hours"], hourly_rate=c.get("rate"),
        ok=c["ok"], blockers=c["blockers"], warnings=c["warnings"], target_hours=c["target"],
        under_target=c["under_target"]) for c in found])


def _pick(p: dict) -> dict:
    return {"label": p["label"], "department": p["department"], "role_title": p["role_title"],
            "start_time": p["start"], "end_time": p["end"]}


@router.get("/quick-shifts", operation_id="admin_schedule_quick_shifts", responses=refused())
def quick_shifts(role: Staff, on: Annotated[AnyDay, Query(alias="date")],
                 employee_id: Annotated[str, Query(
                     description="Nobody: an open shift.")] = "",
                 shift_id: Annotated[str, Query(
                     description="The shift being edited.")] = "") -> QuickShifts:
    """What fills in the add-a-shift form in one tap: the date's standard
    shifts, those still missing first, and the person's recent ones."""
    got = quick_fill.quick_shifts(on, employee_id, shift_id)
    return QuickShifts(
        slots=[QuickSlot(**_pick(s), date=s["day"], count=s["count"], missing=s["missing"],
                         open=s["open"]) for s in got["slots"]],
        recent=[QuickRecent(**_pick(s), break_minutes=s["break_minutes"]) for s in got["recent"]])


@router.get("/weeks/{week_start}/history", operation_id="admin_schedule_history",
            responses=refused("not_found"))
def history(week_start: WeekStart, role: Staff) -> WeekHistory:
    """The week's last published versions, and what changed between them."""
    ws = the_week(week_start)
    saved, unpublished = schedule_pages.history(ws)
    return WeekHistory(
        **span(ws, repo.load_settings()),
        versions=[PublishedVersion(published_at=v.at, shift_count=v.count, current=v.current,
                                   changes=_changes(v.diff)) for v in saved],
        unpublished=_changes(unpublished))


@router.get("/weeks/{week_start}/print", operation_id="admin_schedule_print",
            responses=refused("not_found"))
def print_week(week_start: WeekStart, role: Staff,
               version: Annotated[Literal["published", "draft"], Query(
                   description="A week that isn't published gives its draft.")] = "published",
               ) -> PrintAnswer:
    """What goes on the printed page for the wall."""
    ws, settings = the_week(week_start), repo.load_settings()
    page = schedule_pages.printed(ws, version == "draft", settings, repo.load_employees())
    return PrintAnswer(
        **span(ws, settings), business_name=settings.business_name.strip(),
        is_draft=page.is_draft, published=page.published, printed_at=now_local(),
        days=[PrintDay(date=d, open_label=page.open_hours[d].label,
                       hours_source="" if page.open_hours[d].kind == "regular"
                       else page.open_hours[d].source, open_shifts=page.open_by_day[d])
              for d in page.days],
        groups=[PrintGroup(department=name, rows=[
            PrintRow(name=r.name, hours=round(r.hours, 2), shifts=r.days) for r in rows])
            for name, rows in page.groups.items()])


# --- One shift ----------------------------------------------------------------------------

Scope = Annotated[Literal["one", "following"], Field(
    description="`following`: the later ones of its weekly repeat too.")]
Versions = Annotated[dict[date, str], Field(
    default_factory=dict, description="Each week's first day, and its version.")]


class NewPlannedShift(ApiModel):
    # Left out or null: an open shift.
    employee_id: Optional[str] = None
    department: str
    role_title: str
    # Up to 7 days. Each repeats on its own.
    dates: list[AnyDay]
    start_time: ClockTime
    # At or before ``start_time``: the next morning.
    end_time: ClockTime
    # Left out: the usual break for a shift that long.
    break_minutes: Optional[int] = None
    break_time: Optional[ClockTime] = None
    note: str = ""
    # Every week up to this day.
    repeat_until: Optional[AnyDay] = None


class PlannedShiftForm(ApiModel):
    employee_id: Optional[str]
    department: str
    role_title: str
    start: LocalTime
    end: LocalTime
    break_minutes: int
    break_start: Optional[LocalTime]
    note: str


class PlannedShiftChanges(PlannedShiftForm):
    """The shift's ``week_key`` and its own version, and the fields that
    change. ``employee_id`` null: an open shift. New times without a
    ``break_start`` move the break along."""
    model_config = edits.only_required("week_key", "version")
    week_key: date
    version: str
    scope: Scope = "one"


class PlannedShiftPatch(RootModel):
    # Merged into the shift before it's checked (see edits.patched), so only
    # the schema says what's in it.
    root: Annotated[PlannedShiftChanges, SkipValidation]


class ShiftsResult(ApiModel):
    # Every shift added, changed or deleted.
    shift_ids: list[str]
    # The one it was done on, as it is now, in the week it's filed in now.
    # Null once it's deleted.
    week_key: Optional[date]
    shift: Optional[PlannedShiftAnswer]


class ShiftsAnswer(ScheduleAnswer):
    result: ShiftsResult


class NewTimes(ApiModel):
    week_key: date
    version: Optional[str] = None
    start: LocalTime
    end: LocalTime


class MoveTo(ApiModel):
    week_key: date
    versions: Versions
    date: AnyDay
    # Null makes it open.
    employee_id: Optional[str]
    duplicate: bool = False


class Swap(ApiModel):
    week_key: date
    versions: Versions
    # The two shifts.
    shift_ids: list[str]


class Bulk(ApiModel):
    version: Optional[str] = None
    shift_ids: list[str]
    action: Literal["open", "assign", "delete", "move", "copy"]
    # For "assign".
    employee_id: Optional[str] = None
    # For "move" and "copy": -7, -1, 1 or 7 days.
    days: int = 0


class BulkResult(ApiModel):
    done: int
    # Not assigned: they don't hold that role.
    skipped: int
    # Already as asked.
    unchanged: int
    # Not in the week any more.
    missing: int


class BulkAnswer(ScheduleAnswer):
    result: BulkResult


def _shifts(done: Done, week_start: date, role: str, at: Optional[date] = None) -> ShiftsAnswer:
    """The answer about a single shift: the one ``done`` names first, which is
    filed in the week ``at`` now."""
    answer = shapes.changed(done, week_start, role)
    found = None if at is None else next(
        s for s in (answer["view"].shifts if at == week_start else _planned(at, role))
        if s.id == done.shift_ids[0])
    return ShiftsAnswer(result=ShiftsResult(shift_ids=done.shift_ids, week_key=at, shift=found),
                        **answer)


def _planned(ws: date, role: str) -> list[PlannedShiftAnswer]:
    return [shapes.shift(p) for p in schedule_pages.week(
        ws, repo.load_settings(), repo.load_employees(), role == security.ADMIN).shifts]


@router.post("/shifts", operation_id="admin_schedule_shift_add", status_code=201,
             dependencies=once, responses=refused("validation"))
def add_shift(body: NewPlannedShift, role: Staff) -> ShiftsAnswer:
    """Add a shift, on up to 7 days at once and repeating weekly if asked.
    ``view`` is the week of the first."""
    settings, days = repo.load_settings(), sorted(set(body.dates))
    with rules():
        if not days:
            raise Invalid({"dates": "Choose a date."})
        department, role_title = schedule_actions.role(body.department, body.role_title)
        begins, ends = schedule_actions.times(days[0], body.start_time, body.end_time)
        minutes = body.break_minutes
        if minutes is None:
            minutes = schedule.default_break_minutes(elapsed_hours(begins, ends), settings)
        schedule_actions.check_break(begins, ends, minutes)
        if body.break_time and not minutes:
            raise Invalid({"break_time": schedule_actions.NO_BREAK})
        fields = {"employee_id": body.employee_id or None, "department": department,
                  "role_title": role_title, "break_minutes": minutes, "note": schedule_actions.note(body.note),
                  "break_at": schedule_actions.typed_break_at(begins, ends, minutes,
                                                              body.break_time or "")}
        schedule_actions.check_person(body.employee_id, department, role_title)
        if schedule_actions.repeat_count(days[0], body.repeat_until) > schedule.MAX_REPEAT_WEEKS:
            raise Invalid({"repeat_until": "A shift can repeat for up to "
                                           f"{schedule.MAX_REPEAT_WEEKS} weeks."})
        first = _week_of(days[0])
        done = schedule_actions.add(fields, days, body.start_time, body.end_time,
                                    body.repeat_until, [first])
    return _shifts(done, first, role, first)


def _form(s: ScheduledShift) -> PlannedShiftForm:
    rest = schedule.break_window(s)
    return PlannedShiftForm(
        employee_id=s.employee_id, department=s.department, role_title=s.role_title,
        start=parse_iso(s.start), end=parse_iso(s.end), break_minutes=s.break_minutes,
        break_start=rest[0] if rest else None, note=s.note)


def _changed(sent: dict, before: PlannedShiftForm, form: PlannedShiftForm) -> tuple[dict, Any]:
    """What a PATCH changes, as schedule_actions.edits takes it: the shift's
    fields, and its new times or None."""
    fields: dict[str, Any] = {}
    if "employee_id" in sent:
        fields["employee_id"] = form.employee_id or None
    if {"department", "role_title"} & set(sent):
        fields["department"], fields["role_title"] = form.department, form.role_title
        if (form.department, form.role_title) != (before.department, before.role_title):
            fields["department"], fields["role_title"] = schedule_actions.role(
                form.department, form.role_title)
    if "note" in sent:
        fields["note"] = schedule_actions.note(form.note)
    if "break_minutes" in sent:
        fields["break_minutes"] = form.break_minutes
    if "break_start" in sent:
        if form.break_start and not form.break_minutes:
            raise Invalid({"break_start": schedule_actions.NO_BREAK})
        fields["break_at"] = schedule_actions.break_at(
            form.start, form.end, form.break_minutes, form.break_start, "break_start",
        ) if form.break_start else None
    return fields, (form.start, form.end) if {"start", "end"} & set(sent) else None


def _take(sent: dict, name: str, read: Any, fallback: Any = None) -> Any:
    """A PATCH's own field, that isn't the record's."""
    try:
        return read(sent.pop(name, fallback))
    except (TypeError, ValueError):
        raise ApiError(422, "invalid_request", "Something in that request couldn't be read.",
                       fields={name: "Send the shift's week_key, like 2026-12-20."
                               if name == "week_key" else "Send one or following."}) from None


def _scope(value: Any) -> bool:
    if value not in ("one", "following"):
        raise ValueError
    return value == "following"


def _find(week_key: date, shift_id: str) -> ScheduledShift:
    with rules():
        return schedule_actions.find(week_key, shift_id)


@router.patch("/shifts/{shift_id}", operation_id="admin_schedule_shift_update",
              responses=refused("fields", "not_found", "stale", "version"))
def change_shift(shift_id: str, body: PlannedShiftPatch, role: Staff) -> ShiftsAnswer:
    """Change the fields sent, on this shift or on its later repeats too.
    ``view`` is the week it was in."""
    sent, version = edits.raw(body)
    week_key = _take(sent, "week_key", date.fromisoformat)
    following = _take(sent, "scope", _scope, "one")
    shift = _find(week_key, shift_id)
    edits.check_version(
        version, versions.of(shift), "This shift", lambda: next(
            s for s in _planned(week_key, role) if s.id == shift_id).model_dump(mode="json"))
    before = _form(shift)
    form = edits.patched(PlannedShiftForm, before, sent)
    with rules():
        fields, times = _changed(sent, before, form)
        edited = schedule_actions.edits(week_key, shift, fields, times, following)
        schedule_actions.check_edits(shift, edited)
        done = schedule_actions.save_edits(shift, edited, following, [week_key])
    done.shift_ids.sort(key=lambda i: i != shift_id)
    return _shifts(done, week_key, role, _week_of(form.start))


@router.delete("/shifts/{shift_id}", operation_id="admin_schedule_shift_delete",
               responses=refused("not_found", "stale", "if_match"))
def delete_shift(shift_id: str, week_key: date, request: Request, role: Staff,
                 scope: Scope = "one") -> ShiftsAnswer:
    """Delete a shift, or its later repeats too. ``If-Match`` is the version of
    the week it's in."""
    shift = _find(week_key, shift_id)
    _check_week(week_key, edits.if_match(request), role)
    return _shifts(schedule_actions.delete(week_key, shift, scope == "following", [week_key]),
                   week_key, role)


@router.post("/shifts/{shift_id}/move", operation_id="admin_schedule_shift_move",
             responses=refused("validation", "not_found", "stale", "version"))
def move_shift(shift_id: str, body: NewTimes, role: Staff) -> ShiftsAnswer:
    """New times, as when it's dragged on the timeline. The break moves along."""
    shift = _find(body.week_key, shift_id)
    _check_week(body.week_key, body.version, role)
    with rules():
        done = schedule_actions.move(body.week_key, shift, body.start, body.end)
    return _shifts(done, body.week_key, role, _week_of(body.start))


@router.post("/shifts/{shift_id}/move-to", operation_id="admin_schedule_shift_move_to",
             dependencies=once,
             responses=refused("validation", "not_found", "stale", "version"))
def move_shift_to(shift_id: str, body: MoveTo, role: Staff) -> ShiftsAnswer:
    """Another day or person, at the same times, as when it's dragged on the
    week. ``duplicate`` leaves the shift and adds a copy there. It reads the
    week it's in and the week it goes to."""
    _find(body.week_key, shift_id)
    landing = _week_of(body.date)
    _check_weeks(body.versions, [body.week_key, landing], role)
    with rules():
        done = schedule_actions.move_to(body.week_key, shift_id, body.date,
                                        body.employee_id or None, body.duplicate)
    return _shifts(done, body.week_key, role, landing)


@router.post("/shifts/swap", operation_id="admin_schedule_shifts_swap",
             responses=refused("validation", "not_found", "stale", "version"))
def swap_shifts(body: Swap, role: Staff) -> ShiftsAnswer:
    """Swap the people on two shifts of a week."""
    if len(body.shift_ids) != 2:
        raise invalid({"shift_ids": "Choose two shifts to swap."})
    for shift_id in body.shift_ids:
        _find(body.week_key, shift_id)
    _check_weeks(body.versions, [body.week_key], role)
    with rules():
        done = schedule_actions.swap(body.week_key, *body.shift_ids)
    return _shifts(done, body.week_key, role, body.week_key)


@router.post("/weeks/{week_start}/bulk", operation_id="admin_schedule_bulk", dependencies=once,
             responses=refused("validation", "not_found", "stale", "version"))
def bulk(week_start: WeekStart, body: Bulk, role: Staff) -> BulkAnswer:
    """One action on several of a week's shifts. It does what it can: what it
    didn't do is counted, and ``message`` says why."""
    ws = the_week(week_start)
    action = "shift" if body.action == "move" else body.action
    with rules():
        schedule_actions.check_bulk(body.shift_ids, action, body.employee_id, body.days)
        if action == "assign":
            schedule_actions.active(body.employee_id)
    _check_week(ws, body.version, role)
    done = schedule_actions.bulk(ws, body.shift_ids, action, body.employee_id or "", body.days)
    return BulkAnswer(result=BulkResult(**done.report._asdict()), **shapes.changed(done, ws, role))


# --- The week ------------------------------------------------------------------------------

class WeekAction(ApiModel):
    # The week's.
    version: Optional[str] = None


class Autofill(WeekAction):
    # Also give a shift to someone with a warning, like overtime.
    allow_warnings: bool = False
    # First add open shifts for what the staffing needs are missing.
    include_needs: bool = False


class PlanBreaks(WeekAction):
    # One day of the week, or all of it.
    date: Optional[AnyDay] = None
    # Leave the breaks that have a time.
    keep_planned: bool = False


class FillNeeds(WeekAction):
    # One day of the week, or all of it.
    date: Optional[AnyDay] = None


FillMode = Annotated[Literal["skip", "add", "replace"], Field(
    description="For a week that already has shifts: leave it alone, add to them, "
                "or take its draft shifts out first.")]


class CopyForward(WeekAction):
    # How many weeks after this one.
    count: int
    keep_employees: bool = False
    mode: FillMode = "skip"


class CopyWeekTo(WeekAction):
    # Any date in each.
    weeks: list[AnyDay]
    keep_employees: bool = False
    mode: FillMode = "skip"


class PublishResult(ApiModel):
    status: Status


class PublishAnswer(ScheduleAnswer):
    result: PublishResult


class LeftOpen(ApiModel):
    # "Desk Fri 4p–11p"
    shift: str
    why: str


class AutofillResult(ApiModel):
    assigned: int
    left_open: list[LeftOpen]
    # Open shifts it added first, with ``include_needs``.
    needs_added: int


class AutofillAnswer(ScheduleAnswer):
    result: AutofillResult


class ScheduleCount(ApiModel):
    count: int


class ScheduleCountAnswer(ScheduleAnswer):
    result: ScheduleCount


class BreaksResult(ApiModel):
    placed: int
    # Breaks that leave a role under its minimum whenever they go.
    short: list[str]


class BreaksAnswer(ScheduleAnswer):
    result: BreaksResult


def _in_week(day: Optional[date], ws: date) -> None:
    if day is not None and _week_of(day) != ws:
        raise invalid({"date": "That day isn't in this week."})


@router.post("/weeks/{week_start}/publish", operation_id="admin_schedule_publish",
             responses=refused("validation", "not_found", "stale", "version"))
def publish(week_start: WeekStart, body: WeekAction, role: Staff) -> PublishAnswer:
    """Show the draft on the kiosk. Refused while ``blocking_count`` isn't 0."""
    ws = the_week(week_start)
    _check_week(ws, body.version, role)
    with rules():
        done = schedule_actions.publish(ws)
    return PublishAnswer(result=PublishResult(status="published"),
                         **shapes.changed(done, ws, role))


@router.post("/weeks/{week_start}/unpublish", operation_id="admin_schedule_unpublish",
             responses=refused("not_found", "stale", "version"))
def unpublish(week_start: WeekStart, body: WeekAction, role: Staff) -> PublishAnswer:
    """Hide the week from the kiosk. Its draft is kept."""
    ws = the_week(week_start)
    _check_week(ws, body.version, role)
    answer = shapes.changed(schedule_actions.unpublish(ws), ws, role)
    return PublishAnswer(result=PublishResult(status=answer["view"].status), **answer)


@router.post("/weeks/{week_start}/autofill", operation_id="admin_schedule_autofill",
             dependencies=once, responses=refused("not_found", "stale", "version"))
def autofill(week_start: WeekStart, body: Autofill, role: Staff) -> AutofillAnswer:
    """Give each open shift to the best person who's free. Nothing is
    published."""
    ws = the_week(week_start)
    _check_week(ws, body.version, role)
    done = schedule_actions.autofill(ws, body.allow_warnings, body.include_needs,
                                     role == security.ADMIN)
    return AutofillAnswer(
        result=AutofillResult(assigned=len(done.report.assigned),
                              left_open=[LeftOpen(shift=label, why=why)
                                         for label, why in done.report.left_open],
                              needs_added=done.report.needs_added),
        **shapes.changed(done, ws, role))


@router.post("/weeks/{week_start}/autofill/undo", operation_id="admin_schedule_autofill_undo",
             responses=refused("not_found", "stale", "version"))
def autofill_undo(week_start: WeekStart, body: WeekAction, role: Staff) -> ScheduleCountAnswer:
    """Make the last auto-fill's shifts open again, where they're still as it
    left them."""
    ws = the_week(week_start)
    _check_week(ws, body.version, role)
    done = schedule_actions.undo_autofill(ws)
    return ScheduleCountAnswer(result=ScheduleCount(count=done.report),
                               **shapes.changed(done, ws, role))


@router.post("/weeks/{week_start}/plan-breaks", operation_id="admin_schedule_plan_breaks",
             responses=refused("validation", "not_found", "stale", "version"))
def plan_breaks(week_start: WeekStart, body: PlanBreaks, role: Staff) -> BreaksAnswer:
    """Pick when each break starts, so that roles stay at their minimums."""
    ws = the_week(week_start)
    _in_week(body.date, ws)
    _check_week(ws, body.version, role)
    done = schedule_actions.plan_breaks(ws, body.date, body.keep_planned)
    return BreaksAnswer(result=BreaksResult(placed=done.report.placed, short=done.report.short),
                        **shapes.changed(done, ws, role))


@router.post("/weeks/{week_start}/fill-needs", operation_id="admin_schedule_fill_needs",
             dependencies=once, responses=refused("validation", "not_found", "stale", "version"))
def fill_needs(week_start: WeekStart, body: FillNeeds, role: Staff) -> ScheduleCountAnswer:
    """Add an open shift for every place the staffing needs are missing."""
    ws = the_week(week_start)
    _in_week(body.date, ws)
    _check_week(ws, body.version, role)
    done = schedule_actions.fill_needs(ws, body.date)
    return ScheduleCountAnswer(result=ScheduleCount(count=done.report),
                               **shapes.changed(done, ws, role))


# --- Copying and pasting ----------------------------------------------------------------------

class CopyDay(ApiModel):
    # Of the week the day is in.
    version: Optional[str] = None
    # Days to copy it to.
    dates: list[AnyDay] = Field(default_factory=list)
    # Also to those days, and to this one, in this many weeks after.
    more_weeks: int = 0
    keep_employees: bool = False
    # For a day that already has shifts.
    mode: Literal["add", "replace", "skip"] = "add"
    # Only this department's shifts.
    department: str = ""


class CopyDayResult(ApiModel):
    created: int
    days: list[date]
    # Left alone: they already had shifts.
    skipped_days: list[date]
    # Added as open shifts: their people can't work them.
    opened: int
    replaced: int


class CopyDayAnswer(ScheduleAnswer):
    result: CopyDayResult


class CopiedShift(ApiModel):
    week_key: AnyDay
    shift_id: str


class Paste(ApiModel):
    items: list[CopiedShift]
    # "cut" takes the originals out.
    mode: Literal["copy", "cut"] = "copy"
    # Where the earliest goes. The others keep their distance from it.
    date: AnyDay
    # Each keeps its person, they're all open, or they're ``employee_id``'s.
    assign: Literal["keep", "open", "employee"] = "keep"
    employee_id: Optional[str] = None


class PasteResult(ApiModel):
    created: int
    opened: int
    # Copied shifts that aren't on the schedule any more.
    missing: int
    # Originals a cut took out.
    removed: int


class PasteAnswer(ScheduleAnswer):
    result: PasteResult


@router.post("/weeks/{week_start}/copy-forward", operation_id="admin_schedule_copy_forward",
             dependencies=once, responses=refused("validation", "not_found", "stale", "version"))
def copy_forward(week_start: WeekStart, body: CopyForward, role: Staff) -> FillAnswer:
    """Copy the week into each of the next ``count`` weeks, 1 to 26."""
    ws = the_week(week_start)
    _check_week(ws, body.version, role)
    with rules():
        done = schedule_actions.copy_forward(ws, body.count, body.keep_employees, body.mode)
    return shapes.filled(done, ws, role)


@router.post("/weeks/{week_start}/copy-to", operation_id="admin_schedule_copy_week",
             dependencies=once, responses=refused("validation", "not_found", "stale", "version"))
def copy_week(week_start: WeekStart, body: CopyWeekTo, role: Staff) -> FillAnswer:
    """Copy the week into the chosen ones, up to 26."""
    ws = the_week(week_start)
    _check_week(ws, body.version, role)
    with rules():
        done = schedule_actions.copy_week(ws, map(_week_of, body.weeks), body.keep_employees,
                                          body.mode)
    return shapes.filled(done, ws, role)


@router.post("/days/{day}/copy-to", operation_id="admin_schedule_copy_day",
             dependencies=once, responses=refused("validation", "stale", "version"))
def copy_day(day: AnyDay, body: CopyDay, role: Staff) -> CopyDayAnswer:
    """Copy a day's shifts to other days."""
    ws = _week_of(day)
    _check_week(ws, body.version, role)
    with rules():
        done = schedule_actions.copy_day(day, body.dates, body.more_weeks, body.keep_employees,
                                         body.mode, body.department)
    r = done.report
    return CopyDayAnswer(
        result=CopyDayResult(created=r.created, days=r.days, skipped_days=r.skipped_days,
                             opened=r.opened, replaced=r.replaced),
        **shapes.changed(done, ws, role))


@router.post("/paste", operation_id="admin_schedule_paste", dependencies=once,
             responses=refused("validation"))
def paste(body: Paste, role: Staff) -> PasteAnswer:
    """Paste copied or cut shifts, up to 200, as they are now. ``view`` is the
    week pasted on."""
    row = {"keep": "", "open": "open"}.get(body.assign, body.employee_id or "")
    with rules():
        if body.assign == "employee" and not row:
            raise Invalid({"employee_id": "Choose who to give them to."})
        schedule_actions.check_paste(body.items)
        items = schedule_copy.parse_items([f"{i.week_key}|{i.shift_id}" for i in body.items],
                                          _wsw())
        if items is None:
            raise Invalid({"items": "The copied shifts couldn't be read. Copy them again."})
        done = schedule_actions.paste(items, body.mode == "cut", body.date, row)
    r = done.report
    return PasteAnswer(result=PasteResult(created=r.created, opened=r.opened, missing=r.missing,
                                          removed=r.removed),
                       **shapes.changed(done, _week_of(body.date), role))


# --- Undo and redo ------------------------------------------------------------------------------

class UndoRequest(ApiModel):
    # The weeks the screen shows (any date in each), and the ``id`` its Undo
    # or Redo had.
    weeks: list[AnyDay]
    entry_id: str


class UndoResult(ApiModel):
    label: str


class ScheduleUndoAnswer(ScheduleAnswer):
    result: UndoResult


def _undo_or_redo(kind: str, body: UndoRequest, role: str) -> ScheduleUndoAnswer:
    shown = [_week_of(d) for d in body.weeks]
    try:
        with rules():
            done = schedule_actions.undo_or_redo(kind, body.entry_id, shown)
    except UndoError as exc:
        raise ApiError(409, "undo_unavailable", str(exc),
                       details={"reason": "schedule_changed"}) from None
    return ScheduleUndoAnswer(result=UndoResult(label=done.report), **shapes.changed(done, shown[0], role))


@router.post("/undo", operation_id="admin_schedule_undo",
             responses=refused("validation", "undo"))
def undo(body: UndoRequest, role: Staff) -> ScheduleUndoAnswer:
    """Undo the newest change to the weeks a screen shows, if it's still the
    one its Undo named. ``view`` is the first of them."""
    return _undo_or_redo("undo", body, role)


@router.post("/redo", operation_id="admin_schedule_redo",
             responses=refused("validation", "undo"))
def redo(body: UndoRequest, role: Staff) -> ScheduleUndoAnswer:
    """Do what was undone last again."""
    return _undo_or_redo("redo", body, role)
