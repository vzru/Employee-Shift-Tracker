"""
Repository layer: typed read/write helpers for each data file, plus the
clock-in / clock-out domain logic. Everything goes through storage.py so writes
are atomic and serialized.
"""

from __future__ import annotations

import os
import threading
import time
import uuid
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Callable, Iterable, Iterator, Optional

from . import audit, paths, storage
from .checks import Invalid
from .models import AdminData, Employee, Settings, Shift, ShiftBreak
from .timeutil import (
    elapsed, elapsed_hours, hours_between, instant, now_local, parse_iso,
    scheduled_clockout_after, to_iso, week_start_for,
)

# How many work weeks back the open-shift scan looks (clock actions, kiosk/admin
# page sweeps, and the admin's 12h+ alert). Generous enough to cover any
# realistic forgotten clock-out while auto-clockout is enabled, without reading
# the whole history on every page load.
_OPEN_SCAN_WEEKS = 6

# A currently-open shift (within the routine scan window) running at least this
# long is surfaced to the admin as a specific warning (it may be a forgotten
# clock-out). Matches the kiosk's 12-hour card highlight, and fires before
# auto-clockout's 24h default.
LONG_OPEN_HOURS = 12.0


def new_id() -> str:
    """Short opaque id for employees and shifts."""
    return uuid.uuid4().hex[:12]


# --- Employees ---------------------------------------------------------------

def load_employees() -> list[Employee]:
    raw = storage.read_json(paths.employees_file(), default=[])
    return [Employee(**_migrate_employee(e)) for e in raw]


def _migrate_employee(e: dict) -> dict:
    """
    Back-compat for employees.json written before two schema changes:

    1. A single "name" field split into first_name/last_name. Splits on the
       first space; a single-word name (e.g. "Alex") becomes
       first_name="Alex", last_name="".
    2. A single flat "hourly_rate" replaced by a list of Roles (title,
       department, rate). A legacy flat rate becomes one "General" role in a
       "General" department, so existing employees keep working unchanged
       until an admin edits them to add real roles/departments.
    """
    if "name" in e and "first_name" not in e:
        e = dict(e)
        first, _, last = e.pop("name").partition(" ")
        e["first_name"] = first
        e["last_name"] = last
    if "roles" not in e and "hourly_rate" in e:
        e = dict(e)
        e["roles"] = [{
            "id": new_id(), "title": "General", "department": "General",
            "hourly_rate": e.pop("hourly_rate"),
        }]
    return e


def save_employees(employees: list[Employee]) -> None:
    storage.write_json(
        paths.employees_file(), [e.model_dump() for e in employees]
    )


def get_employee(employee_id: str) -> Optional[Employee]:
    for e in load_employees():
        if e.id == employee_id:
            return e
    return None


def display_names(employees: list[Employee]) -> dict[str, str]:
    """
    employee_id -> name for admin lists, payroll and the CSV. Employees who
    share a full name get their role titles added so the rows can be told
    apart, e.g. "Jordan Pike (Cashier)" and "Jordan Pike (Cashier,
    Outside Work)"; if their roles match too, the inactive one says so.
    """
    by_name: dict[str, list[Employee]] = {}
    for e in employees:
        by_name.setdefault(e.name.casefold(), []).append(e)
    out: dict[str, str] = {}
    for group in by_name.values():
        if len(group) == 1:
            out[group[0].id] = group[0].name
            continue
        roles = {e.id: ", ".join(dict.fromkeys(r.title for r in e.roles)) or "no role"
                 for e in group}
        for e in group:
            label = roles[e.id]
            if not e.active and list(roles.values()).count(label) > 1:
                label += ", inactive"
            out[e.id] = f"{e.name} ({label})"
    return out


# --- Admin / settings --------------------------------------------------------

def load_admin() -> AdminData:
    raw = storage.read_json(paths.admin_file(), default=None)
    if raw is None:
        return AdminData()  # first run: no password, default settings
    return AdminData(**raw)


def save_admin(admin: AdminData) -> None:
    storage.write_json(paths.admin_file(), admin.model_dump())


def load_settings() -> Settings:
    return load_admin().settings


def save_settings(settings: Settings) -> None:
    update_admin(lambda admin: setattr(admin, "settings", settings))


def update_admin(change) -> AdminData:
    """Read admin.json, change it and write it back under one lock hold, so
    a settings save and a password change at the same moment can't undo
    each other."""
    with storage.locked():
        admin = load_admin()
        change(admin)
        save_admin(admin)
        return admin


# --- Shifts ------------------------------------------------------------------

# Held while shifts are swept (closed automatically), and by a whole batch of
# punches from the app (app/punches.py), so no shift is closed between two of
# them. Always taken before storage.locked(), never while holding it: a sweep
# in another thread takes them in that order.
_SWEEPING = threading.RLock()


def sweeping():
    """The sweep lock, to keep shifts from being closed automatically while a
    clock action is worked out::

        with repo.sweeping():
            ...
    """
    return _SWEEPING


def _load_week_shifts_raw(week_start: date) -> list[dict]:
    return storage.read_json(paths.shifts_file(week_start), default=[])


def load_week_shifts(week_start: date) -> list[Shift]:
    return [Shift(**s) for s in _load_week_shifts_raw(week_start)]


# Week file -> ((time changed, size), the weeks of the clock-ins in it), so
# finding corrected shifts doesn't read every week there is each time.
_weeks_in_file: dict[tuple[str, int], tuple[tuple[int, int], frozenset[date]]] = {}


def _weeks_of_shifts_in(file: str, wsw: int) -> frozenset[date]:
    """The weeks the shifts in a week file were clocked in to in."""
    try:
        stat = os.stat(file)
        stamp = (stat.st_mtime_ns, stat.st_size)
        known = _weeks_in_file.get((file, wsw))
        if known is not None and known[0] == stamp:
            return known[1]
        found = frozenset(week_start_for(parse_iso(s["clock_in"]), wsw)
                          for s in storage.read_json(Path(file), default=[]))
    except (OSError, ValueError, KeyError, TypeError):
        return frozenset()      # no shifts, or a damaged file: it mustn't stop the other weeks
    # One saved this moment could be saved again with the same time and size.
    if time.time() - stat.st_mtime > 5:
        _weeks_in_file[file, wsw] = (stamp, found)
    return found


def _week_files(wsw: int) -> Iterator[tuple[date, str]]:
    """Every week there's a folder for, and where its shifts would be. Not the
    folders from before "Week starts on" was changed: those wait for
    tools/rebucket_weeks.py (see find_misaligned_week_folders)."""
    root = paths.data_dir()
    for year in (os.listdir(root) if root.exists() else []):
        if not (len(year) == 4 and year.isdigit()):
            continue
        folder = os.path.join(root, year)
        for name in (os.listdir(folder) if os.path.isdir(folder) else []):
            try:
                week = date.fromisoformat(name.removeprefix("week-"))
            except ValueError:
                continue
            if week.weekday() == wsw and name == f"week-{week}" and year == f"{week.year:04d}":
                yield week, os.path.join(folder, name, "shifts.json")


def shifts_of_weeks(weeks: Iterable[date], wsw: int) -> dict[date, list[Shift]]:
    """
    The shifts of ``weeks``, by the week whose file holds them: all of those
    weeks' own files, and any shift clocked in to in one of them that's in
    another week's file. Correcting a shift's times leaves it in the file it
    was recorded in (see update_shift).

    A corrected shift that was entered again in its right week, with the same
    person and times, is left out: it's the same work, and would be paid twice.
    """
    weeks = set(weeks)
    found = {week: load_week_shifts(week) for week in sorted(weeks)}
    for week, file in _week_files(wsw):
        if week not in weeks and not weeks.isdisjoint(_weeks_of_shifts_in(file, wsw)):
            found[week] = [s for s in load_week_shifts(week)
                           if week_start_for(parse_iso(s.clock_in), wsw) in weeks]

    def work(s: Shift) -> tuple:
        return s.employee_id, parse_iso(s.clock_in), parse_iso(s.clock_out) if s.clock_out else None

    def in_place(week: date, s: Shift) -> bool:
        return week_start_for(parse_iso(s.clock_in), wsw) == week

    entered = {work(s) for week, shifts in found.items() for s in shifts
               if s.clock_out and not s.voided and in_place(week, s)}
    return {week: [s for s in shifts if in_place(week, s) or work(s) not in entered]
            for week, shifts in found.items()}


def _week_start_weekday() -> int:
    return load_settings().overtime.week_start_weekday


def _recent_week_keys(count: int = _OPEN_SCAN_WEEKS, wsw: int | None = None) -> list[date]:
    """Start dates of the current work week and the prior ``count-1`` weeks.

    ``wsw`` (week-start weekday) can be passed by callers that already loaded
    settings, to avoid re-reading admin.json.
    """
    if wsw is None:
        wsw = _week_start_weekday()
    cursor = now_local()
    keys = [week_start_for(cursor, wsw)]
    for _ in range(count - 1):
        cursor -= timedelta(days=7)
        keys.append(week_start_for(cursor, wsw))
    return keys


def find_open_shift(employee_id: str, wsw: int | None = None) -> Optional[tuple[date, Shift]]:
    """
    Locate an employee's currently-open shift (clock_out is None), scanning the
    most recent weeks. Returns (week_start, shift) or None. Voided shifts are
    ignored — a voided shift is treated as if removed for clock-state purposes.
    """
    for week_start in _recent_week_keys(wsw=wsw):
        for s in load_week_shifts(week_start):
            if s.employee_id == employee_id and s.clock_out is None and not s.voided:
                return (week_start, s)
    return None


def last_shift(employee_id: str, wsw: int | None = None) -> Optional[Shift]:
    """The employee's latest shift by clock-in, voided ones left out, from the
    recent weeks."""
    theirs = [Shift(**s) for _week, s in recent_shifts(wsw)
              if s["employee_id"] == employee_id and not s.get("voided")]
    return max(theirs, key=lambda s: instant(parse_iso(s.clock_in)), default=None)


def find_recent_closed_shift(
    employee_id: str, before_iso: str, buffer_minutes: float,
    role_id: Optional[str] = None, wsw: int | None = None,
) -> Optional[tuple[date, Shift]]:
    """
    The most recently CLOSED, non-voided shift for the employee whose clock_out
    falls within ``buffer_minutes`` before ``before_iso`` (and whose role_id
    matches ``role_id`` when given). Used to re-open a shift after an accidental
    clock-out — see kiosk clock handling. Returns (week_start, shift) or None.
    """
    before = parse_iso(before_iso)
    best: Optional[tuple[date, Shift]] = None
    best_out = None
    for week_start in _recent_week_keys(wsw=wsw):
        for s in load_week_shifts(week_start):
            if s.employee_id != employee_id or s.voided or s.clock_out is None:
                continue
            if role_id is not None and s.role_id != role_id:
                continue
            out = parse_iso(s.clock_out)
            gap_minutes = elapsed(out, before).total_seconds() / 60.0
            if 0 <= gap_minutes <= buffer_minutes and (best_out is None or out > best_out):
                best, best_out = (week_start, s), out
    return best


def reopen_shift(week_start: date, shift_id: str) -> None:
    """Re-open a closed shift (undo a clock-out): clear clock_out/hours and the
    auto-clockout flag so the original shift simply continues."""
    now_iso = to_iso(now_local())

    def mutator(current: list[dict]) -> list[dict]:
        for s in current:
            if s["id"] == shift_id:
                s["clock_out"] = None
                s["hours"] = None
                s["auto_clocked_out"] = False
                s["opened_at"] = now_iso
        return current

    storage.update_json(paths.shifts_file(week_start), default=[], mutator=mutator)


def remove_shift(week_start: date, shift_id: str) -> None:
    """Hard-delete a shift from its week file. Used only to undo an accidental
    clock-in within the safety buffer — the shift was never a real one, so
    (unlike voiding) nothing is kept. The action is recorded in the audit log
    by the caller.

    SAFETY: only removes the shift if it is still OPEN (clock_out is None),
    re-checked here under the storage lock. If a real clock-out landed between
    the caller's read and this write, the now-closed shift is a genuine record
    and is kept — never hard-deleted. A voided shift is likewise left alone.
    """
    def mutator(current: list[dict]) -> list[dict]:
        return [
            s for s in current
            if not (s["id"] == shift_id
                    and s.get("clock_out") is None
                    and not s.get("voided"))
        ]

    storage.update_json(paths.shifts_file(week_start), default=[], mutator=mutator)


def open_shifts_by_employee(wsw: int | None = None) -> dict[str, Shift]:
    """Map employee_id -> their open Shift, across recent weeks (for the kiosk).
    Voided shifts are ignored."""
    result: dict[str, Shift] = {}
    for week_start in _recent_week_keys(wsw=wsw):
        for s in load_week_shifts(week_start):
            if s.clock_out is None and not s.voided and s.employee_id not in result:
                result[s.employee_id] = s
    return result


def long_open_shifts(
    open_map: dict[str, Shift], min_hours: float = LONG_OPEN_HOURS,
) -> list[dict]:
    """
    From an employee_id -> open Shift map (as returned by
    sweep_and_open_shifts, covering the recent scan window), the shifts that
    have been open at least ``min_hours`` — a likely forgotten clock-out.
    Returns dicts with the employee id, shift location and how long it's been
    open, sorted longest-open first. Pure (no I/O); names are resolved by the
    caller.
    """
    now = now_local()
    out: list[dict] = []
    for shift in open_map.values():
        hours_open = elapsed_hours(parse_iso(shift.clock_in), now)
        if hours_open >= min_hours:
            out.append({
                "employee_id": shift.employee_id,
                "shift_id": shift.id,
                "clock_in": shift.clock_in,
                "hours_open": hours_open,
                "role_title": shift.role_title,
                "department": shift.department,
            })
    out.sort(key=lambda x: x["hours_open"], reverse=True)
    return out


def find_misaligned_week_folders(wsw: int | None = None) -> list[str]:
    """
    Week folders on disk whose start date doesn't fall on the configured
    week-start weekday (or on ``wsw``, one being considered). This happens
    when Settings > "Week starts on" is changed after shifts exist: lookups
    compute keys under the NEW scheme, so files stored under the old scheme
    silently stop being found by the Shifts page and payroll. Surfaced as a
    warning banner in the admin panel; the fix is to re-bucket the files
    (tools/rebucket_weeks.py).
    """
    if wsw is None:
        wsw = _week_start_weekday()
    misaligned: list[str] = []
    root = paths.data_dir()
    if not root.exists():
        return misaligned
    for year_dir in root.iterdir():
        if not (year_dir.is_dir() and year_dir.name.isdigit()):
            continue
        for week_dir in year_dir.iterdir():
            if not (week_dir.is_dir() and week_dir.name.startswith("week-")):
                continue
            try:
                start = date.fromisoformat(week_dir.name[len("week-"):])
            except ValueError:
                continue  # not a week folder we recognize
            if start.weekday() != wsw:
                misaligned.append(f"{year_dir.name}/{week_dir.name}")
    return sorted(misaligned)


def _still_open(s: dict) -> bool:
    return s.get("clock_out") is None and not s.get("voided")


def scheduled_close(shift: Shift | dict, settings: Settings) -> Optional[datetime]:
    """When the clock-out schedule closes this open shift: the first scheduled
    closing time after it became open (the later of clock-in and opened_at —
    see Shift.opened_at). None if the schedule is off or has no times.

    With ``follow_open_hours``, the closing time is that business day's close
    from Schedule > Open hours (seasons, holidays and special dates included)
    plus ``after_close_minutes``; a day with no open hours falls back to the
    fixed times."""
    ac = settings.auto_clockout
    if not ac.schedule_enabled:
        return None
    get = shift.get if isinstance(shift, dict) else lambda k: getattr(shift, k)
    start = parse_iso(get("clock_in"))
    if get("opened_at"):
        start = max(start, parse_iso(get("opened_at")))
    if ac.follow_open_hours:
        from . import hours   # here, not at the top: hours -> payroll -> repo
        bh = hours.load()
        after = timedelta(minutes=ac.after_close_minutes)
        # Yesterday's close covers a shift begun after midnight on a late night.
        for day in (start.date() - timedelta(days=1), start.date()):
            dh = hours.day_hours(day, settings, bh)
            if dh.close and dh.close + after > start:
                return dh.close + after
    return scheduled_clockout_after(start, ac.schedule)


def sweep_and_open_shifts(
    settings: Optional[Settings] = None,
) -> tuple[list[Shift], dict[str, Shift]]:
    """Close shifts left open too long; returns (closed_shifts,
    open_by_employee). See sweep."""
    closed, open_map = sweep(settings)
    return closed, {emp_id: shift for emp_id, (_week, shift) in open_map.items()}


def sweep(
    settings: Optional[Settings] = None, now: Optional[datetime] = None,
) -> tuple[list[Shift], dict[str, tuple[date, Shift]]]:
    """
    In ONE pass over the recent weeks: auto-close any shift left open past
    its scheduled clock-out time (Settings.auto_clockout.schedule — recorded
    AT the scheduled time) or past Settings.auto_clockout.threshold_hours
    (recorded at "now", when the app noticed), and return
    (closed_shifts, employee_id -> (week, open Shift)) for the remaining state
    — so a page can sweep and read the current open shifts without scanning
    the files twice.

    Only weeks that actually have a stale shift are rewritten, and each such
    write goes through storage.update_json (atomic, re-checked under the lock)
    so a concurrent clock action can't be clobbered. Runs every minute
    (app/autoclose.py) and whenever a page that shows open shifts loads, one
    sweep at a time. Closed shifts are logged to the audit trail as actor
    "system".
    """
    with _SWEEPING:
        return _sweep(settings or load_settings(), now or now_local())


def _sweep(settings: Settings, now: datetime) -> tuple[list[Shift], dict[str, tuple[date, Shift]]]:
    ac = settings.auto_clockout
    wsw = settings.overtime.week_start_weekday
    now_iso = to_iso(now)
    closed: list[Shift] = []
    open_map: dict[str, tuple[date, Shift]] = {}

    for week_start in _recent_week_keys(wsw=wsw):
        raw = _load_week_shifts_raw(week_start)  # single read per week

        # Stale open shifts -> the clock-out time to record for each.
        stale: dict[str, str] = {}
        for s in raw:
            if s.get("clock_out") is not None or s.get("voided"):
                continue
            ci = parse_iso(s["clock_in"])
            scheduled = scheduled_close(s, settings)
            if scheduled is not None and scheduled <= now:
                stale[s["id"]] = to_iso(scheduled)
            elif ac.enabled and elapsed_hours(ci, now) > ac.threshold_hours:
                stale[s["id"]] = now_iso
        stale_ids = set(stale)

        if stale_ids:
            def mutator(current: list[dict], _stale=stale) -> list[dict]:
                for s in current:
                    # Re-check clock_out under the lock so a clock-out that
                    # landed between our read and this write isn't overwritten.
                    if s["id"] in _stale and _still_open(s):
                        s["clock_out"] = _stale[s["id"]]
                        s["hours"] = round(hours_between(s["clock_in"], s["clock_out"]), 2)
                        s["auto_clocked_out"] = True
                return current

            raw = storage.update_json(paths.shifts_file(week_start), default=[], mutator=mutator)

        for s in raw:
            if s.get("voided"):
                continue
            if s.get("clock_out") is None:
                open_map.setdefault(s["employee_id"], (week_start, Shift(**s)))
            elif s["id"] in stale_ids and s.get("auto_clocked_out"):
                closed.append(Shift(**s))

    for shift in closed:
        audit.log(
            "shift_auto_clocked_out", "system",
            shift_id=shift.id, employee_id=shift.employee_id,
            clock_in=shift.clock_in, clock_out=shift.clock_out, hours=shift.hours,
        )
    return closed, open_map


def closed_at_closing_time(shift: Shift, settings: Settings) -> bool:
    """The shift was closed by the clock-out schedule, at its closing time,
    and nobody has changed it since."""
    if not (shift.auto_clocked_out and shift.clock_out) or shift.edited or shift.voided:
        return False
    close = scheduled_close(shift, settings)
    return close is not None and instant(parse_iso(shift.clock_out)) == instant(close)


def auto_close_stale_shifts(settings: Optional[Settings] = None) -> list[Shift]:
    """Close stale open shifts and return them (see sweep_and_open_shifts).
    Kept for callers that only need the sweep, not the open map."""
    closed, _ = sweep_and_open_shifts(settings)
    return closed


def clock_in(
    employee_id: str, timestamp_iso: str, role_id: str,
    wsw: int | None = None, employee: Optional[Employee] = None,
    opened_at: Optional[str] = None, punch_id: Optional[str] = None,
    close_if_due: Optional[tuple[Settings, datetime]] = None,
) -> Shift:
    """
    Open a new shift for the employee, working ``role_id``, at
    ``timestamp_iso``. Refuses if the employee already has an open shift. The
    role's title/department/hourly_rate are SNAPSHOTTED onto the shift so a
    later edit to the role never rewrites the pay of shifts already worked.
    The new shift is filed in the work week (see
    Settings.overtime.week_start_weekday) of its clock-in time. Atomic under
    the storage lock.

    ``wsw`` and ``employee`` may be passed by a caller that already loaded
    them (e.g. the kiosk /clock handler) to avoid re-reading settings/employees.

    ``opened_at`` is when the shift became open (see Shift.opened_at), now
    unless given. ``punch_id`` is the app's punch it came from. With
    ``close_if_due`` (settings, now), for a clock-in sent late, a shift whose
    scheduled closing time has passed by then is filed already closed at it.
    """
    if wsw is None:
        wsw = _week_start_weekday()
    if find_open_shift(employee_id, wsw) is not None:
        raise ValueError("Employee is already clocked in.")

    if employee is None:
        employee = get_employee(employee_id)
    if employee is None:
        raise ValueError("Unknown employee.")
    role = next((r for r in employee.roles if r.id == role_id), None)
    if role is None:
        raise ValueError("Unknown role.")

    when = parse_iso(timestamp_iso)
    week_start = week_start_for(when, wsw)
    shift = Shift(
        id=new_id(),
        employee_id=employee_id,
        clock_in=timestamp_iso,
        clock_out=None,
        role_id=role.id,
        role_title=role.title,
        department=role.department,
        hourly_rate=role.hourly_rate,
        opened_at=opened_at or to_iso(now_local()),
        in_punch_id=punch_id,
    )
    if close_if_due is not None:
        settings, now = close_if_due
        close = scheduled_close(shift, settings)
        if close is not None and instant(close) <= instant(now):
            shift.clock_out = to_iso(close)
            shift.hours = round(hours_between(shift.clock_in, shift.clock_out), 2)
            shift.auto_clocked_out = True

    def mutator(current: list[dict]) -> list[dict]:
        current.append(shift.model_dump())
        return current

    storage.update_json(paths.shifts_file(week_start), default=[], mutator=mutator)
    return shift


def add_shift(
    employee_id: str, clock_in_iso: str, clock_out_iso: str, role_id: str,
    wsw: int | None = None, employee: Optional[Employee] = None,
    opened_at: Optional[str] = None, punch_ids: tuple[Optional[str], Optional[str]] = (None, None),
    auto_clocked_out: bool = False,
) -> Shift:
    """
    Admin manual entry of a COMPLETED historical shift (both times required).
    Snapshots the role's title/department/hourly_rate like clock_in, files the
    shift in the work week of its clock-in time, and computes the raw "hours".
    Unlike the kiosk this has no past-date bound — the admin is entering
    corrected history. Atomic under the storage lock.

    Also a clock-in and clock-out the app saved while offline, filed as the
    one closed shift they are: ``punch_ids`` names the two, ``opened_at`` is
    the clock-in, and ``auto_clocked_out`` says it ends at closing time.
    """
    if wsw is None:
        wsw = _week_start_weekday()
    if employee is None:
        employee = get_employee(employee_id)
    if employee is None:
        raise Invalid({"employee_id": "Unknown employee."})
    role = next((r for r in employee.roles if r.id == role_id), None)
    if role is None:
        raise Invalid({"role_id": "Unknown role."})
    if elapsed(parse_iso(clock_in_iso), parse_iso(clock_out_iso)) < timedelta(0):
        raise Invalid({"clock_out": "Clock-out time cannot be before clock-in time."})

    when = parse_iso(clock_in_iso)
    week_start = week_start_for(when, wsw)
    shift = Shift(
        id=new_id(),
        employee_id=employee_id,
        clock_in=clock_in_iso,
        clock_out=clock_out_iso,
        role_id=role.id,
        role_title=role.title,
        department=role.department,
        hourly_rate=role.hourly_rate,
        hours=round(hours_between(clock_in_iso, clock_out_iso), 2),
        auto_clocked_out=auto_clocked_out,
        opened_at=opened_at,
        in_punch_id=punch_ids[0],
        out_punch_id=punch_ids[1],
    )

    def mutator(current: list[dict]) -> list[dict]:
        current.append(shift.model_dump())
        return current

    storage.update_json(paths.shifts_file(week_start), default=[], mutator=mutator)
    return shift


def add_imported_shifts(
    shifts: list[Shift], break_overrides: dict[str, int], wsw: int | None = None,
) -> None:
    """
    Bulk-save completed shifts from a CSV import (see shift_import.py), each
    filed in the work week of its clock-in, with any per-shift break overrides.
    One atomic read-modify-write per affected week file rather than per shift.
    """
    if wsw is None:
        wsw = _week_start_weekday()
    by_week: dict[date, list[Shift]] = {}
    for s in shifts:
        by_week.setdefault(week_start_for(parse_iso(s.clock_in), wsw), []).append(s)

    for week_start, week_shifts in by_week.items():
        def add(current: list[dict], new=week_shifts) -> list[dict]:
            current.extend(s.model_dump() for s in new)
            return current

        storage.update_json(paths.shifts_file(week_start), default=[], mutator=add)

        week_overrides = {s.id: break_overrides[s.id]
                          for s in week_shifts if s.id in break_overrides}
        if week_overrides:
            def set_breaks(current: dict, new=week_overrides) -> dict:
                current.update({sid: {"minutes": int(m)} for sid, m in new.items()})
                return current

            storage.update_json(
                _adjustments_file(week_start), default={}, mutator=set_breaks
            )


def clock_out(
    employee_id: str, timestamp_iso: str,
    wsw: int | None = None,
    located: Optional[tuple[date, Shift]] = None,
    punch_id: Optional[str] = None,
) -> Shift:
    """
    Close the employee's open shift at ``timestamp_iso``. Validates that the
    clock-out is not before the clock-in, and fills in the shift's raw "hours"
    (clock_out - clock_in, not break-adjusted). Atomic under the storage lock,
    where the shift is checked to be still open: one closed in the meantime
    (automatically, say) keeps the time it was closed at. ``punch_id`` is the
    app's punch it came from.

    ``located`` may be passed by a caller that already found the open shift
    (the kiosk /clock handler) to skip re-scanning for it.
    """
    found = located if located is not None else find_open_shift(employee_id, wsw)
    if found is None:
        raise ValueError("Employee is not clocked in.")
    week_start, shift = found

    if elapsed(parse_iso(shift.clock_in), parse_iso(timestamp_iso)) < timedelta(0):
        raise ValueError("Clock-out time cannot be before clock-in time.")

    hours = round(hours_between(shift.clock_in, timestamp_iso), 2)

    def mutator(current: list[dict]) -> list[dict]:
        for s in current:
            if s["id"] == shift.id and _still_open(s):
                s["clock_out"] = timestamp_iso
                s["hours"] = hours
                if punch_id:
                    s["out_punch_id"] = punch_id
                return current
        raise ValueError("Employee is not clocked in.")

    storage.update_json(paths.shifts_file(week_start), default=[], mutator=mutator)
    shift.clock_out = timestamp_iso
    shift.hours = hours
    if punch_id:
        shift.out_punch_id = punch_id
    return shift


class NotClockedIn(ValueError):
    """There's no open shift to do that to."""

    def __init__(self) -> None:
        super().__init__("Not clocked in, so there's no shift to add a break to")


def change_breaks(week_start: date, shift_id: str,
                  change: Callable[[Shift], list[ShiftBreak]]) -> Shift:
    """Set the breaks of a shift that's still open to what ``change`` makes of
    it, worked out under the storage lock so two screens can't undo each
    other. A ValueError from ``change`` leaves everything as it was."""
    changed: list[Shift] = []

    def mutator(current: list[dict]) -> list[dict]:
        for s in current:
            if s["id"] == shift_id and _still_open(s):
                s["breaks"] = [b.model_dump() for b in change(Shift(**s))]
                changed.append(Shift(**s))
                return current
        raise NotClockedIn()

    storage.update_json(paths.shifts_file(week_start), default=[], mutator=mutator)
    return changed[0]


def correct_auto_clock_out(week_start: date, shift_id: str, timestamp_iso: str,
                           punch_id: str) -> Shift:
    """The real clock-out of a shift that was closed automatically, sent late
    by the app: the shift ends at that time instead, as if it had arrived on
    time (so it isn't marked as edited). Only while the shift is still as it
    was closed: re-checked under the storage lock."""
    fixed: list[Shift] = []

    def mutator(current: list[dict]) -> list[dict]:
        for s in current:
            if (s["id"] == shift_id and s.get("auto_clocked_out")
                    and not s.get("edited") and not s.get("voided")):
                s.update(clock_out=timestamp_iso, auto_clocked_out=False, out_punch_id=punch_id,
                         hours=round(hours_between(s["clock_in"], timestamp_iso), 2))
                fixed.append(Shift(**s))
                return current
        raise ValueError("That shift was changed since it was closed.")

    storage.update_json(paths.shifts_file(week_start), default=[], mutator=mutator)
    return fixed[0]


def recent_shifts(wsw: int | None = None) -> list[tuple[date, dict]]:
    """Every shift in the recent weeks (those the open-shift scan covers), as
    stored, each with the week whose file holds it."""
    return [(week_start, s) for week_start in _recent_week_keys(wsw=wsw)
            for s in _load_week_shifts_raw(week_start)]


def update_shift(
    week_start: date, shift_id: str,
    clock_in_iso: str, clock_out_iso: Optional[str],
    edited: bool = False,
) -> None:
    """Admin correction of a shift's times within a known week file. Recomputes
    the stored "hours" field to match the corrected times. ``edited`` marks
    the shift as changed by hand (see Shift.edited); it's never cleared."""
    if clock_out_iso and elapsed(parse_iso(clock_in_iso), parse_iso(clock_out_iso)) < timedelta(0):
        raise Invalid({"clock_out": "Clock-out time cannot be before clock-in time."})

    hours = round(hours_between(clock_in_iso, clock_out_iso), 2) if clock_out_iso else None
    now_iso = to_iso(now_local())

    def mutator(current: list[dict]) -> list[dict]:
        for s in current:
            if s["id"] == shift_id:
                s["clock_in"] = clock_in_iso
                s["clock_out"] = clock_out_iso if clock_out_iso else None
                s["hours"] = hours
                if edited:
                    s["edited"] = True
                if not clock_out_iso:
                    # Admin left/set it open: closing times already passed
                    # must not re-close it (see Shift.opened_at).
                    s["opened_at"] = now_iso
        return current

    storage.update_json(
        paths.shifts_file(week_start), default=[], mutator=mutator
    )


def set_shift_voided(week_start: date, shift_id: str, voided: bool) -> None:
    """
    Soft-delete (or restore) a shift by flipping its ``voided`` flag. The record
    stays on disk for the historical trail; voided shifts are excluded from
    payroll, the Shifts summary, and clock-state logic (see find_open_shift).
    """
    def mutator(current: list[dict]) -> list[dict]:
        for s in current:
            if s["id"] == shift_id:
                s["voided"] = voided
        return current

    storage.update_json(
        paths.shifts_file(week_start), default=[], mutator=mutator
    )


def mark_edited_from_audit() -> int:
    """
    Mark as edited (Shift.edited) every shift the audit log says was edited,
    for shifts corrected before shifts recorded that themselves. Run at
    start-up; after the first run it finds nothing left to mark, so only week
    files that still need the mark are ever rewritten. Returns how many
    shifts it marked.
    """
    ids = audit.edited_shift_ids()
    root = paths.data_dir()
    if not ids or not root.exists():
        return 0
    marked = 0
    for f in sorted(root.glob("*/week-*/shifts.json")):
        todo = {s.get("id") for s in storage.read_json(f, default=[])
                if s.get("id") in ids and not s.get("edited")}
        if not todo:
            continue

        def mutator(current: list[dict], _todo=todo) -> list[dict]:
            for s in current:
                if s.get("id") in _todo:
                    s["edited"] = True
            return current

        storage.update_json(f, default=[], mutator=mutator)
        marked += len(todo)
    return marked


# --- Per-shift break overrides (adjustments.json per week) -------------------

def load_holiday_ineligible(holiday: date) -> set[str]:
    """Employee ids marked NOT eligible for this public holiday's pay (they
    failed the "last and first" rule). Everyone else is eligible."""
    data = storage.read_json(paths.holidays_file(), default={})
    return set(data.get(holiday.isoformat(), {}).get("ineligible", []))


def set_holiday_ineligible(holiday: date, employee_ids: set[str]) -> None:
    def mutator(current: dict) -> dict:
        entry = current.setdefault(holiday.isoformat(), {})
        entry["ineligible"] = sorted(employee_ids)
        return current

    storage.update_json(paths.holidays_file(), default={}, mutator=mutator)


def _adjustments_file(week_start: date):
    return paths.week_dir(week_start) / "adjustments.json"


def load_adjustments(week_start: date) -> dict[str, dict]:
    return storage.read_json(_adjustments_file(week_start), default={})


def set_break_override(
    week_start: date, shift_id: str, minutes: Optional[int]
) -> None:
    """
    Set (or clear, when minutes is None) the manual unpaid-break minutes for a
    single shift. Stored separately so shifts.json keeps exactly its four fields.
    """
    def mutator(current: dict) -> dict:
        if minutes is None:
            current.pop(shift_id, None)
        else:
            current[shift_id] = {"minutes": int(minutes)}
        return current

    storage.update_json(
        _adjustments_file(week_start), default={}, mutator=mutator
    )
