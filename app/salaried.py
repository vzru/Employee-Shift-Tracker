"""
Salaried employees: a fixed number of hours paid every pay week, for people
who don't clock in (Employee.fixed_hours; Admin > Employees > Salaried
employees).

Each entry says what one position is paid from a pay week on, until that
position's next entry; 0 hours stops it. So a change never touches the weeks
before it, and an entry keeps the pay rate it was made with, as a shift does.
An entry made before its pay rate was entered ($0) takes the rate once it is.

Payroll (payroll.compute_payroll) pays them as regular hours. The kiosk has
no card for a position with fixed hours (board.load), so nobody is paid twice
for it.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timedelta

from . import repo
from .models import Employee, FixedHours, Role, Settings
from .timeutil import now_local, parse_hhmm, pay_week_start_for

DEFAULT_HOURS = 40.0
MAX_HOURS = 168.0

# The pay weeks offered as a starting week: this many back and ahead.
WEEKS_BACK = 12
WEEKS_AHEAD = 4


def pay_week(settings: Settings, at: datetime | None = None) -> date:
    """The first day of the pay week containing ``at`` (now)."""
    pw = settings.pay_week
    return pay_week_start_for(at or now_local(), pw.weekday, parse_hhmm(pw.start_time)).date()


def week_choices(settings: Settings) -> list[date]:
    """Pay weeks fixed hours can start from, latest first."""
    this = pay_week(settings)
    return [this + timedelta(days=7 * n) for n in range(WEEKS_AHEAD, -WEEKS_BACK - 1, -1)]


def in_effect(e: Employee, week: date) -> list[FixedHours]:
    """The entries that pay the pay week starting on ``week``, at most one a
    position. None for a week starting after their last day."""
    last_day = e.on_date("end_date")
    if last_day and week > last_day:
        return []
    latest: dict[str, FixedHours] = {}
    for f in sorted(e.fixed_hours, key=lambda f: f.start):
        if f.start <= week.isoformat():
            latest[f.role_id] = f
    return [f for f in latest.values() if f.hours > 0]


def coming(e: Employee, week: date) -> list[FixedHours]:
    """Changes set to start in a pay week after ``week``, soonest first."""
    return sorted((f for f in e.fixed_hours if f.start > week.isoformat()), key=lambda f: f.start)


@dataclass
class Position:
    """One of someone's salaried positions, now or before."""
    role_id: str
    title: str
    department: str
    current: FixedHours | None      # what the week given pays
    coming: list[FixedHours]        # set to start later, soonest first
    held: bool                      # its hours can be changed
    history: list[FixedHours]       # every entry, latest first


def positions(e: Employee, week: date) -> list[Position]:
    """The positions ``e`` has ever had fixed hours in, as of a pay week."""
    now = {f.role_id: f for f in in_effect(e, week)}
    out = []
    for role_id in dict.fromkeys(f.role_id for f in e.fixed_hours):
        mine = [f for f in e.fixed_hours if f.role_id == role_id]
        out.append(Position(
            role_id, mine[-1].role_title, mine[-1].department, now.get(role_id),
            [f for f in coming(e, week) if f.role_id == role_id],
            e.active and any(r.id == role_id for r in e.roles), mine[::-1]))
    return out


def set_hours(e: Employee, role: Role, week: date, hours: float) -> None:
    """Pay ``role`` this many hours a week from ``week`` on, at its rate now
    (0 stops it). Replaces what was set to start that same week."""
    start = week.isoformat()
    e.fixed_hours = sorted(
        [f for f in e.fixed_hours if (f.role_id, f.start) != (role.id, start)]
        + [FixedHours(id=repo.new_id(), start=start, hours=hours, role_id=role.id,
                      role_title=role.title, department=role.department,
                      hourly_rate=role.hourly_rate)],
        key=lambda f: f.start)


def stop(e: Employee, week: date, role_id: str | None = None) -> bool:
    """No more fixed hours from ``week`` on (in one position, or all).
    Whether there were any to stop."""
    def mine(f: FixedHours) -> bool:
        return role_id is None or f.role_id == role_id

    if not any(mine(f) and f.hours > 0 for f in in_effect(e, week) + coming(e, week)):
        return False
    start = week.isoformat()
    before = [f for f in in_effect(e, week - timedelta(days=7)) if mine(f)]
    e.fixed_hours = [f for f in e.fixed_hours if not (mine(f) and f.start >= start)]
    e.fixed_hours += [f.model_copy(update={"id": repo.new_id(), "start": start, "hours": 0.0})
                      for f in before]
    return True


def follow_roles(e: Employee, week: date) -> None:
    """After an edit of ``e.roles``: fixed hours take the position's new name
    and rate from the pay week ``week`` on. One removed stops the week after."""
    roles = {r.id: r for r in e.roles}
    for gone in {f.role_id for f in e.fixed_hours} - roles.keys():
        stop(e, week + timedelta(days=7), gone)
    start = week.isoformat()
    for f in list(e.fixed_hours):
        role = roles.get(f.role_id)
        if role is None:
            continue
        now = {"role_title": role.title, "department": role.department,
               "hourly_rate": role.hourly_rate}
        if f.start >= start:
            for key, value in now.items():
                setattr(f, key, value)
        elif not f.hourly_rate:
            f.hourly_rate = role.hourly_rate      # it wasn't entered yet
    for f in in_effect(e, week):
        role = roles.get(f.role_id)
        if role and f.start < start and (f.role_title, f.department, f.hourly_rate) != (
                role.title, role.department, role.hourly_rate):
            set_hours(e, role, week, f.hours)
