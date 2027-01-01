"""
Staffing needs: the standard shifts and hourly minimums the schedule is
checked against, and the labour budgets, which are the admin's. The rules are
app/schedule_setup.py's.
"""

from __future__ import annotations

from typing import Annotated, Any, Literal, Optional

from fastapi import Depends, Request
from pydantic import Field, RootModel, SkipValidation

from .. import repo, schedule_actions, schedule_setup, security, staffing, versions
from ..checks import Invalid
from ..models import StaffingPlan, StaffingSlot
from ..schedule_setup import Need
from . import edits, idempotency, pay
from .admin import refused, rules
from .auth import Admin, Staff
from .errors import ApiError
from .reference import RoleOption
from .route import api_router
from .schedule_schemas import DepartmentColour
from .schemas import ApiModel, ClockTime

router = api_router(prefix="/admin/schedule/needs")
once = [Depends(idempotency.once)]

Kind = Literal["slot", "minimum"]


# --- The shapes ---------------------------------------------------------------------

class NeedTime(ApiModel):
    """When a need starts or ends: at a set time, or with the day's opening or
    closing. What ``kind`` doesn't use is ignored."""
    kind: Literal["time", "open", "close"]
    # For "time"; null otherwise.
    time: Optional[ClockTime] = None
    # For "open" and "close", minutes after it, or before when negative: -720
    # to 720. Null for "time".
    offset_minutes: Optional[int] = None


class NeedForm(ApiModel):
    department: str
    role_title: str
    start: NeedTime
    # At or before ``start``: the next morning.
    end: NeedTime
    # People on each weekday, 0 to 50: 7 numbers, Monday first whatever day
    # weeks start on.
    counts: list[int]


class StandardShiftForm(NeedForm):
    # Copied onto the open shifts made from it.
    note: str = ""


class NeedRecord(ApiModel):
    id: str
    version: str
    # "4p – Closing + 30m"
    time_label: str


class StandardShift(StandardShiftForm, NeedRecord):
    """A shift you usually run, and how many people it takes each day."""


class HourlyMinimum(NeedForm, NeedRecord):
    """The fewest people in a role on shift for the whole time. It only warns;
    it never adds shifts."""


class StandardShiftChanges(StandardShiftForm):
    """The version, and the fields that change. ``counts`` is replaced whole."""
    model_config = edits.only_required("version")
    version: str


class StandardShiftPatch(RootModel):
    # Merged into the record before it's checked (see edits.patched), so only
    # the schema says what's in it.
    root: Annotated[StandardShiftChanges, SkipValidation]


class HourlyMinimumChanges(NeedForm):
    """The version, and the fields that change. ``counts`` is replaced whole."""
    model_config = edits.only_required("version")
    version: str


class HourlyMinimumPatch(RootModel):
    root: Annotated[HourlyMinimumChanges, SkipValidation]


class WeekdayNeeds(ApiModel):
    """A weekday's needs with the regular week's hours."""
    # Monday is 0.
    weekday: int
    open_label: str
    # When the first number in ``needed`` is for. Each is an hour.
    window_start: ClockTime
    needed: list[int]
    # Places in its standard shifts, and their hours.
    people: int
    people_hours: float


class LabourBudgetsForm(ApiModel):
    # Dollars a week by department, against its full labour cost. One that
    # isn't there has no budget.
    budgets: dict[str, float]
    # On top of wages and vacation pay, 0 to 50.
    employer_cost_percent: float


class LabourBudgets(LabourBudgetsForm):
    version: str
    # Every department that can have one.
    departments: list[str]


class LabourBudgetsChanges(LabourBudgetsForm):
    """The version, and what changes. ``budgets`` is replaced whole."""
    model_config = edits.only_required("version")
    version: str


class LabourBudgetsPatch(RootModel):
    root: Annotated[LabourBudgetsChanges, SkipValidation]


def _pay() -> Any:
    return Field(default=None, json_schema_extra=pay.MARK)


class NeedsScreen(ApiModel):
    # Both by department, role and start.
    slots: list[StandardShift]
    minimums: list[HourlyMinimum]
    # The regular week, from its first day.
    preview: list[WeekdayNeeds]
    # The roles a need can be for.
    roles: list[RoleOption]
    # Departments with a need, and their colours.
    departments: list[DepartmentColour]
    labour_budgets: Optional[LabourBudgets] = _pay()


class NeedId(ApiModel):
    id: str


class NeedDeleted(ApiModel):
    result: NeedId
    message: str
    view: NeedsScreen


# --- Building them --------------------------------------------------------------------

def _time(ref: str) -> NeedTime:
    kind, time, offset = staffing.ref_parts(ref)
    return (NeedTime(kind="time", time=time) if kind == "time"
            else NeedTime(kind=kind, offset_minutes=offset))


def _form(n: Need) -> dict:
    form = dict(department=n.department, role_title=n.role_title, start=_time(n.start),
                end=_time(n.end), counts=n.counts)
    return {**form, "note": n.note} if isinstance(n, StaffingSlot) else form


def _answer(n: Need) -> StandardShift | HourlyMinimum:
    shape = StandardShift if isinstance(n, StaffingSlot) else HourlyMinimum
    return shape(id=n.id, version=versions.of(n),
                 time_label=f"{staffing.ref_label(n.start)} – {staffing.ref_label(n.end)}",
                 **_form(n))


def _budgets(plan: StaffingPlan, departments: list[str]) -> LabourBudgets:
    return LabourBudgets(**schedule_setup.budgets(plan), departments=departments,
                         version=versions.of(schedule_setup.budgets(plan)))


def _page() -> schedule_setup.NeedsPage:
    return schedule_setup.needs_page(repo.load_settings(), repo.load_employees())


def _screen(role: str) -> NeedsScreen:
    page = _page()
    return NeedsScreen(
        slots=[_answer(n) for n in page.slots], minimums=[_answer(n) for n in page.minimums],
        preview=[WeekdayNeeds(
            weekday=p.weekday, open_label=p.hours_label, window_start=f"{p.window_start:%H:%M}",
            needed=p.needed, people=p.people, people_hours=round(p.people_hours, 2))
            for p in page.previews],
        roles=[RoleOption(department=d, role_title=t) for d, t in page.roles],
        departments=[DepartmentColour(name=d, color=page.colors[d]) for d in sorted(
            {n.department for n in page.slots + page.minimums}, key=str.lower)],
        labour_budgets=(_budgets(page.plan, page.budget_departments) if role == security.ADMIN
                        else None))


@router.get("", operation_id="admin_needs", responses=refused())
def read(role: Staff) -> NeedsScreen:
    return _screen(role)


# --- Standard shifts and hourly minimums -----------------------------------------------

def _find(kind: Kind, need_id: str) -> Need:
    found = schedule_setup.find_need(kind, need_id)
    if found is None:
        raise ApiError(404, "not_found", schedule_setup.NEED_GONE)
    return found


def _check(version: Optional[str], n: Need) -> None:
    edits.check_version(
        version, versions.of(n),
        "This standard shift" if isinstance(n, StaffingSlot) else "This hourly minimum",
        lambda: _answer(n).model_dump(mode="json"))


def _ref(name: str, sent: NeedTime, before: Optional[str]) -> str:
    """A start or end as it's stored."""
    if sent.kind == "time":
        if sent.time is None:
            raise Invalid({f"{name}.time": schedule_setup.NO_TIMES})
        return sent.time
    offset, most = sent.offset_minutes or 0, schedule_setup.MAX_OFFSET
    ref = staffing.make_ref(sent.kind, "", offset)
    if abs(offset) > most and ref != before:
        raise Invalid({f"{name}.offset_minutes": f"At most {most} minutes before or after."})
    return ref


def _save(kind: Kind, need_id: str, form: NeedForm, before: Optional[Need] = None) -> Need:
    """Save a need, if every field is allowed. One that's changed may keep a
    role nobody has any more."""
    with rules():
        role = form.department, form.role_title
        if before is None or role != (before.department, before.role_title):
            role = schedule_actions.role(*role)
        if len(form.counts) != 7:
            raise Invalid({"counts": "Send 7 numbers, Monday first."})
        item = schedule_setup.need(
            kind, need_id, *role, _ref("start", form.start, before and before.start),
            _ref("end", form.end, before and before.end), form.counts,
            getattr(form, "note", "").strip())
        schedule_setup.save_need(item)
    return item


def _change(kind: Kind, need_id: str, shape: type[NeedForm], body: RootModel) -> Need:
    sent, version = edits.raw(body)
    before = _find(kind, need_id)
    _check(version, before)
    return _save(kind, need_id, edits.patched(shape, shape(**_form(before)), sent), before)


def _delete(kind: Kind, need_id: str, request: Request, role: str) -> NeedDeleted:
    _check(edits.if_match(request), _find(kind, need_id))
    message = schedule_setup.delete_need(kind, need_id)
    return NeedDeleted(result=NeedId(id=need_id), message=message, view=_screen(role))


@router.post("/slots", operation_id="admin_needs_slots_add", status_code=201, dependencies=once,
             responses=refused("validation"))
def add_slot(body: StandardShiftForm, role: Staff) -> StandardShift:
    """Add a standard shift."""
    return _answer(_save("slot", repo.new_id(), body))


@router.patch("/slots/{need_id}", operation_id="admin_needs_slots_update",
              responses=refused("fields", "not_found", "stale", "version"))
def change_slot(need_id: str, body: StandardShiftPatch, role: Staff) -> StandardShift:
    return _answer(_change("slot", need_id, StandardShiftForm, body))


@router.delete("/slots/{need_id}", operation_id="admin_needs_slots_delete",
               responses=refused("not_found", "stale", "if_match"))
def delete_slot(need_id: str, request: Request, role: Staff) -> NeedDeleted:
    """Delete a standard shift. Shifts made from it stay."""
    return _delete("slot", need_id, request, role)


@router.post("/minimums", operation_id="admin_needs_minimums_add", status_code=201,
             dependencies=once, responses=refused("validation"))
def add_minimum(body: NeedForm, role: Staff) -> HourlyMinimum:
    """Add an hourly minimum."""
    return _answer(_save("minimum", repo.new_id(), body))


@router.patch("/minimums/{need_id}", operation_id="admin_needs_minimums_update",
              responses=refused("fields", "not_found", "stale", "version"))
def change_minimum(need_id: str, body: HourlyMinimumPatch, role: Staff) -> HourlyMinimum:
    return _answer(_change("minimum", need_id, NeedForm, body))


@router.delete("/minimums/{need_id}", operation_id="admin_needs_minimums_delete",
               responses=refused("not_found", "stale", "if_match"))
def delete_minimum(need_id: str, request: Request, role: Staff) -> NeedDeleted:
    return _delete("minimum", need_id, request, role)


# --- Labour budgets --------------------------------------------------------------------

@router.patch("/budgets", operation_id="admin_needs_budgets_update",
              responses=refused("fields", "admin_only", "stale", "version"))
def change_budgets(body: LabourBudgetsPatch, role: Admin) -> LabourBudgets:
    """Change the weekly labour budgets, or the employer's costs."""
    sent, version = edits.raw(body)
    page = _page()
    now = schedule_setup.budgets(page.plan)
    edits.check_version(
        version, versions.of(now), "The labour budgets",
        lambda: _budgets(page.plan, page.budget_departments).model_dump(mode="json"))
    form = edits.patched(LabourBudgetsForm, LabourBudgetsForm(**now), sent)
    amounts, wrong = {}, {}
    for department, amount in form.budgets.items():
        try:
            if department not in page.budget_departments:
                raise Invalid({f"budgets.{department}": "There's no department called that."})
            amounts[department] = schedule_setup.budget(department, amount)
        except Invalid as exc:
            wrong.update(exc.fields)
    with rules():
        if wrong:
            raise Invalid(wrong)
        schedule_setup.check_employer_costs(form.employer_cost_percent)
        schedule_setup.save_budgets(amounts, form.employer_cost_percent)
    page = _page()
    return _budgets(page.plan, page.budget_departments)
