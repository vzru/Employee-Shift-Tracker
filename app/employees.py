"""
Adding and changing employees, the same for the Employees page
(routes/admin.py) and the iPad and Mac app (api/employees.py).

A change can reach further than the record: a renamed role takes the person's
future draft shifts along, and someone deactivated stops being paid fixed
weekly hours (app/salaried.py). What's returned says what happened, in the
words both show.

Pay (rates, vacation pay, the student flag) is the admin's. Callers leave it
out of a manager's change: ``keep_rates`` for the roles, and no
``vacation_pay_percent`` or ``student`` in the values.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import Any, Iterable, Optional

from . import audit, repo, salaried, schedule_changes, schedule_undo
from .checks import Checked, Invalid
from .models import Employee, Role, Settings
from .timeutil import parse_hhmm

NAMES_REQUIRED = "First and last name required"
ROLE_REQUIRED = "At least one role is required"
UNKNOWN = "Unknown employee"

# The pay fields of an employee, besides their roles' rates.
PAY_FIELDS = ("vacation_pay_percent", "student")

# Every field an edit can change, in the order the audit log lists them.
FIELDS = ("first_name", "last_name", "preferred_name", "active", "vacation_pay_percent", "student",
          "roles", "phone", "email", "emergency_contact", "excess_hours_agreement", "hire_date",
          "end_date", "birth_date")

LONGEST = {"phone": 40, "email": 120, "emergency_contact": 200}
DATES = {"hire_date": "Hire date", "end_date": "Last day", "birth_date": "Date of birth"}
# A year outside these is a typo, and the far ones can't be counted with: one
# saved would stop the home and Employees pages from loading.
YEARS = range(1900, 2200)
# What details() checks.
DETAILS = (*LONGEST, *DATES)


@dataclass
class Saved:
    employee: Employee
    message: str
    # Future draft shifts that no longer work for them.
    problem_count: int = 0
    # Future draft shifts that followed a renamed role.
    moved: int = 0
    # Future draft shifts made open (release_shifts).
    released: int = 0
    # The schedule weeks whose draft changed.
    weeks: list[date] = field(default_factory=list)


# --- Checking what was entered ----------------------------------------------------

def details(entered: dict[str, str]) -> Checked:
    """The employment details among ``entered``, tidied: dates as text
    ("" for none), and phone, email and emergency contact no longer than they
    may be. Invalid for a date that isn't one."""
    out, wrong = {}, {}
    for key, longest in LONGEST.items():
        if key in entered:
            text = entered[key].strip()
            out[key] = text[:longest]
            if len(text) > longest:
                wrong[key] = f"At most {longest} characters."
    for key, label in DATES.items():
        if key in entered:
            value = entered[key].strip()
            try:
                day = date.fromisoformat(value) if value else None
            except ValueError:
                day = date.min
            if day and day.year not in YEARS:
                raise Invalid({key: f"{label} isn't a valid date."})
            out[key] = day.isoformat() if day else ""
    return Checked(out, wrong)


def check_dates(hire_date: str, end_date: str) -> None:
    if hire_date and end_date and end_date < hire_date:
        raise Invalid({"end_date": "The last day can't be before the hire date."})


def inactive(e: Employee) -> str:
    return f"{e.name} is inactive: activate them first."


def vacation_percent(value: float) -> Checked:
    if value >= 0:
        return Checked(value)
    return Checked(0.0, {"vacation_pay_percent": "Vacation pay can't be negative."})


def keep_rates(roles: list[Role], old_roles: list[Role]) -> list[Role]:
    """For a manager's edit: each role keeps the rate it already had (matched
    by id within this employee); a new role has none until the admin sets it."""
    old = {r.id: r.hourly_rate for r in old_roles}
    return [r.model_copy(update={"hourly_rate": old.get(r.id, 0.0)}) for r in roles]


# --- Saving ---------------------------------------------------------------------------

def add(values: dict[str, Any]) -> Employee:
    """Save a new employee with ``values``, checked as above."""
    if not values["first_name"] or not values["last_name"]:
        raise Invalid({k: NAMES_REQUIRED for k in ("first_name", "last_name") if not values[k]})
    if not values["roles"]:
        raise Invalid({"roles": ROLE_REQUIRED})
    new = Employee(id=repo.new_id(), **values)
    repo.save_employees([*repo.load_employees(), new])
    saved = new.model_dump()
    audit.log("employee_added", "admin", employee_id=new.id, **{k: saved[k] for k in FIELDS})
    return new


def _plain(value: Any) -> Any:
    return [r.model_dump() for r in value] if isinstance(value, list) else value


def edit(employees: list[Employee], e: Employee, values: dict[str, Any], settings: Settings,
         now: datetime) -> Saved:
    """Change the fields of ``e`` (one of ``employees``) that ``values``
    has, and save."""
    old_roles, old_fixed = e.roles, _plain(e.fixed_hours)
    changes: dict[str, list] = {}
    for key in FIELDS:
        if key in values:
            before, after = _plain(getattr(e, key)), _plain(values[key])
            if before != after:
                changes[key] = [before, after]
            setattr(e, key, values[key])
    week = salaried.pay_week(settings)
    salaried.follow_roles(e, week)
    if "active" in changes and not e.active:
        salaried.stop(e, week + timedelta(days=7))
    fixed_note = ""
    new_fixed = _plain(e.fixed_hours)
    if old_fixed != new_fixed:
        changes["fixed_hours"] = [old_fixed, new_fixed]
        fixed_note = _fixed_stopping(e, week)
    repo.save_employees(employees)
    if changes:
        audit.log("employee_modified", "admin", employee_id=e.id, changes=changes)
    moved, weeks = _rename_on_schedule(employees, e, old_roles, settings, now)
    message = "Employee updated"
    if moved:
        message += f"; {moved} scheduled shift(s) moved to the renamed role"
    left = problem_count(e.id, settings, now)
    return Saved(e, message + fixed_note + _schedule_note(left), problem_count=left, moved=moved,
                 weeks=weeks)


def _rename_on_schedule(employees: list[Employee], e: Employee, old_roles: list[Role],
                        settings: Settings, now: datetime) -> tuple[int, list[date]]:
    """Future draft shifts follow the roles that were renamed or moved to
    another department. (how many, the weeks they're in)"""
    new_by_id = {r.id: r for r in e.roles}
    renamed = [((r.department, r.title), (n.department, n.title)) for r in old_roles
               if (n := new_by_id.get(r.id)) and (n.department, n.title) != (r.department, r.title)]
    if not renamed:
        return 0, []
    who = schedule_undo.Names(employees).person(e.id)
    with schedule_undo.recording(f"Renamed the role on {who}'s shifts") as rec:
        # Undo of the shifts alone would put them back on a role the person
        # no longer holds: the role is changed back here instead.
        rec.refuse = (f"Can't undo \"{rec.label}\" here: change {who}'s role back "
                      f"on the Employees page, and the shifts follow it.")
        wsw = settings.overtime.week_start_weekday
        moved = sum(schedule_changes.rename_role(e.id, old, new, now, wsw) for old, new in renamed)
    return moved, rec.changed_weeks()


def _fixed_stopping(e: Employee, week: date) -> str:
    """What to say when an edit ends fixed weekly hours after ``week``."""
    after = {f.role_id for f in salaried.in_effect(e, week + timedelta(days=7))}
    ending = [f.role_title for f in salaried.in_effect(e, week) if f.role_id not in after]
    return (f". Fixed weekly hours as {', '.join(ending)} stop after this pay week"
            if ending else "")


def problem_count(employee_id: str, settings: Settings, now: datetime) -> int:
    problems = schedule_changes.employee_problems(
        repo.load_employees(), now, settings.overtime.week_start_weekday)
    return len(problems.get(employee_id, []))


def _schedule_note(n: int) -> str:
    """" — N future scheduled shift(s) need someone else" after an edit."""
    return f". {n} future scheduled shift(s) now need someone else (see the note above)" if n else ""


def set_active(employees: list[Employee], e: Employee, active: bool, settings: Settings,
               now: datetime, release: bool = False) -> Saved:
    """Deactivate or reactivate ``e`` (one of ``employees``). Someone
    inactive is off the kiosk, but kept: their shifts must always have a
    name. ``release`` also makes their future draft shifts open."""
    fixed_note, released = "", None
    if e.active != active:
        e.active = active
        if not active:
            week = salaried.pay_week(settings)
            salaried.stop(e, week + timedelta(days=7))
            fixed_note = _fixed_stopping(e, week)
        repo.save_employees(employees)
        audit.log("employee_activated" if active else "employee_deactivated", "admin",
                  employee_id=e.id, first_name=e.first_name, last_name=e.last_name)
    if release:
        released = release_shifts(e, settings, now)
    left = problem_count(e.id, settings, now)
    message = f"Employee {'reactivated' if active else 'deactivated'}" + fixed_note
    if released is None or not released.released:
        return Saved(e, message + _schedule_note(left), problem_count=left)
    return Saved(e, f"{message}. {released.message}" + _schedule_note(left), problem_count=left,
                 released=released.released, weeks=released.weeks)


def release_shifts(e: Employee, settings: Settings, now: datetime,
                   shown: Iterable[date] = ()) -> Saved:
    """Make the future draft shifts that no longer work for ``e`` open.
    ``shown``: the schedule weeks on the page it's done from, for Undo."""
    who = schedule_undo.Names(repo.load_employees()).person(e.id)
    with schedule_undo.recording(f"Made {who}'s shifts open", shown=shown) as rec:
        n = schedule_changes.release_problem_shifts(e, now, settings.overtime.week_start_weekday)
    audit.log("schedule_shifts_released", "admin", employee_id=e.id, count=n)
    return Saved(e, f"{n} of {e.name}'s future shift(s) are now open shifts", released=n,
                 weeks=rec.changed_weeks())


# --- Fixed weekly hours (app/salaried.py) ----------------------------------------------

def from_week(start: Optional[date], settings: Settings) -> date:
    """The first day of the pay week ``start`` is in."""
    if start is None or start.year not in YEARS:
        raise Invalid({"start": "Choose the pay week to start from."})
    begins = parse_hhmm(settings.pay_week.start_time)
    return salaried.pay_week(settings, datetime.combine(start, begins))


def set_fixed_hours(employees: list[Employee], e: Employee, role_id: str, hours: float,
                    start: Optional[date], settings: Settings) -> str:
    """Pay ``e`` these hours every pay week in one of their positions, from
    the pay week of ``start`` (any day in it). Returns what to say."""
    role = next((r for r in e.roles if r.id == role_id), None)
    if role is None:
        raise Invalid({"role_id": f"Choose one of {e.name}'s positions."})
    if not e.active:
        raise Invalid({"active": inactive(e)})
    hours = round(hours, 2)
    if not 0 < hours <= salaried.MAX_HOURS:      # (also refuses "nan")
        raise Invalid({"hours": f"Hours a week must be more than 0 and at most "
                                f"{salaried.MAX_HOURS:g}."})
    week = from_week(start, settings)
    before = _plain(e.fixed_hours)
    salaried.set_hours(e, role, week, hours)
    _save_fixed(employees, e, before)
    return (f"{e.name} is paid {hours:g} hours a week as {role.title}, "
            f"from the pay week of {week:%b} {week.day}")


def stop_fixed_hours(employees: list[Employee], e: Employee, role_id: str,
                     start: Optional[date], settings: Settings) -> str:
    """No more fixed hours in a position from the pay week of ``start`` on."""
    week = from_week(start, settings)
    before = _plain(e.fixed_hours)
    if not salaried.stop(e, week, role_id):
        raise Invalid({"start": f"{e.name} has no fixed weekly hours to stop from the pay week of "
                                f"{week:%b} {week.day}."})
    _save_fixed(employees, e, before)
    return f"{e.name}'s fixed weekly hours stop from the pay week of {week:%b} {week.day}"


ENTRY_GONE = "That entry was already removed."


def remove_fixed_hours(employees: list[Employee], e: Employee, entry_id: str) -> Optional[str]:
    """Take back one entry, as if it had never been made. Unlike stopping,
    that changes the payroll of the weeks it covered. None if it's gone."""
    if not any(f.id == entry_id for f in e.fixed_hours):
        return None
    before = _plain(e.fixed_hours)
    e.fixed_hours = [f for f in e.fixed_hours if f.id != entry_id]
    _save_fixed(employees, e, before)
    return f"Removed that entry from {e.name}'s fixed weekly hours"


def _save_fixed(employees: list[Employee], e: Employee, before: list[dict]) -> None:
    after = _plain(e.fixed_hours)
    if after != before:
        repo.save_employees(employees)
        audit.log("fixed_hours_changed", "admin", employee_id=e.id, old=before, new=after)
