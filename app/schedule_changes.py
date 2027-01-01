"""
Changes that reach across the schedule: an employee leaving or having a role
renamed (their future shifts follow or are released as open shifts),
published shifts that no longer work (time off approved later, a day marked
closed, an inactive employee), and editing on the week view (drag to move or
copy, drop on a shift to swap people, bulk actions on selected shifts; copy,
cut and paste, and copying a day, are in app/schedule_copy.py).
The routes record each of these for Undo (app/schedule_undo.py).
"""

from __future__ import annotations

from datetime import date, datetime, timedelta
from typing import NamedTuple, Optional

from . import availability, hours, repo, storage
from .models import Employee, ScheduledShift, ScheduleWeek, Settings
from .schedule import (
    _update_week, add_shifts, find_shift, holds_role, load_week, replace_shift,
    schedule_weeks_on_disk, short_time,
)
from .timeutil import now_local, parse_iso, to_iso, week_start_for


# --- Employees changing, and conflicts with published weeks -----------------

def future_shifts(employee_id: str, since: datetime, wsw: int) -> list[tuple[date, ScheduledShift]]:
    """The employee's draft shifts starting at or after ``since``."""
    first = week_start_for(since, wsw)
    return [(ws, s) for ws in schedule_weeks_on_disk() if ws >= first
            for s in load_week(ws).shifts
            if s.employee_id == employee_id and parse_iso(s.start) >= since]


def release_problem_shifts(employee: Employee, since: datetime, wsw: int) -> int:
    """Make the employee's future draft shifts that no longer work for them
    open shifts: all of them if they're inactive, else those after their last
    day or for a role they no longer hold. Returns how many."""
    def bad(s: ScheduledShift) -> bool:
        return (s.employee_id == employee.id and parse_iso(s.start) >= since
                and (not employee.active
                     or bool(employee.end_date and parse_iso(s.start).date().isoformat() > employee.end_date)
                     or holds_role(employee, s.department, s.role_title) is None))

    weeks = {ws for ws, s in future_shifts(employee.id, since, wsw) if bad(s)}
    count = []
    for ws in sorted(weeks):
        def change(w: ScheduleWeek) -> None:
            for s in w.shifts:
                if bad(s):
                    s.employee_id = None
                    count.append(s.id)
        _update_week(ws, change)
    return len(count)


def rename_role(employee_id: str, old: tuple[str, str], new: tuple[str, str],
                since: datetime, wsw: int) -> int:
    """After an employee's role is renamed or moved to another department,
    carry the change to their future draft shifts. Returns how many."""
    weeks = {ws for ws, _s in future_shifts(employee_id, since, wsw)}
    count = []
    for ws in sorted(weeks):
        def change(w: ScheduleWeek) -> None:
            for s in w.shifts:
                if (s.employee_id == employee_id and parse_iso(s.start) >= since
                        and s.department.casefold() == old[0].casefold()
                        and s.role_title.casefold() == old[1].casefold()):
                    s.department, s.role_title = new
                    count.append(s.id)
        _update_week(ws, change)
    return len(count)


class Problem(NamedTuple):
    """A future draft shift that no longer works for whoever has it."""
    week: date
    shift: ScheduledShift
    why: str


def employee_problems(employees: list[Employee], since: datetime, wsw: int) -> dict[str, list[str]]:
    """Employee id -> why their future draft shifts need attention (see
    problem_shifts)."""
    return {emp_id: [p.why for p in found]
            for emp_id, found in problem_shifts(employees, since, wsw).items()}


def problem_shifts(employees: list[Employee], since: datetime, wsw: int) -> dict[str, list[Problem]]:
    """Employee id -> their future draft shifts that need attention: they're
    inactive, the shift is after their last day, or it's for a role they no
    longer hold."""
    by_id = {e.id: e for e in employees}
    out: dict[str, list[Problem]] = {}
    first = week_start_for(since, wsw)
    for ws in schedule_weeks_on_disk():
        if ws < first:
            continue
        for s in load_week(ws).shifts:
            e = by_id.get(s.employee_id) if s.employee_id else None
            if e is None or parse_iso(s.start) < since:
                continue
            if not e.active:
                why = "inactive"
            elif e.end_date and parse_iso(s.start).date().isoformat() > e.end_date:
                why = "after their last day"
            elif holds_role(e, s.department, s.role_title) is None:
                why = f"no longer holds {s.role_title} ({s.department})"
            else:
                continue
            out.setdefault(e.id, []).append(Problem(ws, s, why))
    return out


def published_conflicts(settings: Settings, employees: list[Employee],
                        now: Optional[datetime] = None) -> list[dict]:
    """Published, upcoming shifts that no longer work: on approved time off,
    the employee inactive or no longer in the role, or the business closed
    that day. Staff still see these on the kiosk until the week is fixed and
    published again."""
    now = now or now_local()
    wsw = settings.overtime.week_start_weekday
    by_id = {e.id: e for e in employees}
    time_off = [t for t in availability.load_time_off() if t.status == "approved"]
    bh = hours.load()
    out = []
    first = week_start_for(now, wsw)
    for ws in schedule_weeks_on_disk():
        if ws < first:
            continue
        for s in load_week(ws).published_shifts or []:
            st, en = parse_iso(s.start), parse_iso(s.end)
            if st < now:
                continue
            reasons = []
            e = by_id.get(s.employee_id) if s.employee_id else None
            if s.employee_id and (e is None or not e.active):
                reasons.append("employee inactive")
            elif e and holds_role(e, s.department, s.role_title) is None:
                reasons.append(f"no longer holds {s.role_title}")
            if s.employee_id and availability.time_off_overlapping(s.employee_id, st, en, time_off):
                reasons.append("approved time off")
            dh = hours.day_hours(st.date(), settings, bh)
            if dh.closed_by_date:
                reasons.append(f"closed ({dh.source})")
            if reasons:
                out.append({"week": ws, "name": e.name if e else "Open shift",
                            "label": f"{st:%a %b} {st.day} {short_time(st)}–{short_time(en)}",
                            "role_title": s.role_title, "reasons": reasons})
    return out


# --- Moving shifts on the week view, and bulk actions -----------------------

def move_shift(week: date, shift_id: str, day: date, employee_id: Optional[str],
               copy: bool, employees: list[Employee], wsw: int) -> Optional[str]:
    """Drag on the week view: move (or copy) a shift to another day and/or
    person, keeping its times. ``employee_id`` None makes it open. Returns an
    error message, or None."""
    s = find_shift(week, shift_id)
    if s is None:
        return "That shift no longer exists."
    if employee_id:
        e = next((x for x in employees if x.id == employee_id), None)
        if e is None or not e.active:
            return "That employee isn't active."
        if holds_role(e, s.department, s.role_title) is None:
            return f"{e.name} doesn't hold the {s.role_title} role."
    delta = day - parse_iso(s.start).date()
    moved = s.model_copy(update={
        "start": to_iso(parse_iso(s.start) + delta), "end": to_iso(parse_iso(s.end) + delta),
        "employee_id": employee_id or None,
    })
    if copy:
        add_shifts([moved.model_copy(update={"id": repo.new_id(), "series_id": None})], wsw)
    else:
        replace_shift(week, moved, wsw)
    return None


def swap_shifts(week: date, id_a: str, id_b: str, employees: list[Employee]) -> Optional[str]:
    """Swap the people on two shifts of the same week. Each must hold the
    other's role. Returns an error message, or None."""
    a, b = find_shift(week, id_a), find_shift(week, id_b)
    if a is None or b is None:
        return "That shift no longer exists."
    by_id = {e.id: e for e in employees}
    for person, shift in ((a.employee_id, b), (b.employee_id, a)):
        e = by_id.get(person) if person else None
        if person and (e is None or holds_role(e, shift.department, shift.role_title) is None):
            return f"{e.name if e else 'They'} can't work {shift.role_title}."

    def change(w: ScheduleWeek) -> None:
        for s in w.shifts:
            if s.id == a.id:
                s.employee_id = b.employee_id
            elif s.id == b.id:
                s.employee_id = a.employee_id
    _update_week(week, change)
    return None


class BulkResult(NamedTuple):
    """What a bulk action did with the shifts it was given: ``done`` changed
    (or deleted, moved, duplicated), ``skipped`` not assigned (the person
    doesn't hold the role), ``unchanged`` already as asked (already open, or
    already that person's) and ``missing`` not in the week any more (removed
    or moved on another PC or page since the page was opened)."""
    done: int
    skipped: int = 0
    unchanged: int = 0
    missing: int = 0


def bulk_change(week: date, shift_ids: list[str], action: str, employees: list[Employee],
                employee_id: str = "", days: int = 0, wsw: int = 6) -> BulkResult:
    """Apply one action to several shifts of a week: "open" (unassign),
    "assign" (to ``employee_id``, where they hold the role), "delete",
    "shift" (move ``days`` earlier/later) or "copy" (add a copy ``days``
    earlier/later). Shifts may land in a neighbouring week. A shift already
    as asked (open, or already theirs) isn't counted as changed, so the
    message never promises an Undo for a change that wasn't made."""
    ids = set(shift_ids)
    e = next((x for x in employees if x.id == employee_id), None)
    done, skipped, unchanged, moving = [], [], [], []
    found: set[str] = set()

    def change(w: ScheduleWeek) -> None:
        keep = []
        for s in w.shifts:
            if s.id not in ids:
                keep.append(s)
                continue
            found.add(s.id)
            if action == "delete":
                done.append(s.id)
                continue
            if action == "open":
                if s.employee_id is None:
                    unchanged.append(s.id)
                    keep.append(s)
                    continue
                s.employee_id = None
            elif action == "assign":
                if e is None or not e.active or holds_role(e, s.department, s.role_title) is None:
                    skipped.append(s.id)
                    keep.append(s)
                    continue
                if s.employee_id == e.id:
                    unchanged.append(s.id)
                    keep.append(s)
                    continue
                s.employee_id = e.id
            elif action in ("shift", "copy"):
                moved = s.model_copy(update={
                    "start": to_iso(parse_iso(s.start) + timedelta(days=days)),
                    "end": to_iso(parse_iso(s.end) + timedelta(days=days))})
                if action == "copy":
                    # A one-off copy: its own id, not part of a weekly series.
                    moving.append(moved.model_copy(update={"id": repo.new_id(), "series_id": None}))
                    keep.append(s)
                else:
                    moving.append(moved)
                done.append(s.id)
                continue
            done.append(s.id)
            keep.append(s)
        w.shifts = keep
    with storage.locked():
        _update_week(week, change)
        if moving:
            add_shifts(moving, wsw)
    return BulkResult(len(done), len(skipped), len(unchanged), len(ids - found))
