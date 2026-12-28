"""
What the clock in/out board and the staff schedule show, as data: raw times
and records. The web pages (routes/kiosk.py) turn it into the text they show;
the iPad and Mac app (api/kiosk.py) gets the values and does its own.

Anyone can see these without a login, so nothing here is for showing as it
is: the records inside (Employee, Shift) also hold pay and contact details.
Shown are names (Employee.short_name), roles and times, never weekly totals.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import Optional

from . import hours, payroll, punches, repo, salaried, schedule
from .models import Employee, ScheduledShift, Settings, Shift
from .timeutil import (
    instant, now_local, parse_hhmm, parse_iso, pay_week_start_for, week_start_for,
)

UPCOMING = timedelta(days=7)


# --- The clock in/out board ----------------------------------------------------

@dataclass(frozen=True)
class Planned:
    """A published shift."""
    department: str
    role_title: str
    start: datetime
    end: datetime
    break_window: Optional[tuple[datetime, datetime]]    # None: no break placed

    @classmethod
    def of(cls, sh: ScheduledShift) -> "Planned":
        return cls(sh.department, sh.role_title, parse_iso(sh.start), parse_iso(sh.end),
                   schedule.break_window(sh))


@dataclass(frozen=True)
class Worked:
    """A recorded shift and the storage week whose file holds it."""
    week_key: date
    shift: Shift
    # Still open, and it began before the pay week shown.
    started_earlier: bool = False


@dataclass(frozen=True)
class Card:
    """One employee in one of their roles."""
    employee: Employee
    role_id: str
    role_title: str
    department: str
    open: Optional[Worked]      # clocked in on this card
    blocked: bool               # clocked in on another one
    scheduled: list[Planned]    # today, for this role


@dataclass(frozen=True)
class Board:
    departments: list[tuple[str, list[Card]]]
    colors: dict[str, int]                  # department -> colour index
    pay_week_start: datetime
    week_shifts: dict[str, list[Worked]]    # employee id -> this pay week's, oldest first
    upcoming: dict[str, list[Planned]]      # employee id -> the next 7 days, soonest first
    clocked_in_count: int


def week_shifts(settings: Settings, now: datetime,
                open_map: Optional[dict[str, tuple[date, Shift]]] = None,
                ) -> tuple[datetime, dict[str, list[Worked]]]:
    """(pay-week start, employee_id -> that employee's non-voided shifts
    clocked in this pay week, oldest first). A shift still open (``open_map``:
    employee_id -> (week, open Shift)) is listed even when it began before the
    pay week, so someone clocking out after an overnight shift sees it rather
    than "No shifts yet this week"."""
    start = pay_week_start_for(now, settings.pay_week.weekday,
                               parse_hhmm(settings.pay_week.start_time))
    end = start + timedelta(days=7)
    found: dict[str, list[Worked]] = {}
    # The pay week can straddle two storage weeks.
    for ws in sorted(payroll._week_keys_for_range(start, end, settings.overtime.week_start_weekday)):
        for sh in repo.load_week_shifts(ws):
            if not sh.voided and start <= parse_iso(sh.clock_in) < end:
                found.setdefault(sh.employee_id, []).append(Worked(ws, sh))
    for emp_id, (ws, sh) in (open_map or {}).items():
        if parse_iso(sh.clock_in) < start:
            found.setdefault(emp_id, []).append(Worked(ws, sh, started_earlier=True))
    for shifts in found.values():
        shifts.sort(key=lambda w: instant(parse_iso(w.shift.clock_in)))
    return start, found


def _upcoming(settings: Settings, now: datetime) -> dict[str, list[Planned]]:
    """employee_id -> their published shifts for the next 7 days."""
    wsw = settings.overtime.week_start_weekday
    found: dict[str, list[Planned]] = {}
    for ws in sorted({week_start_for(now, wsw), week_start_for(now + UPCOMING, wsw)}):
        for sh in schedule.load_week(ws).published_shifts or []:
            planned = Planned.of(sh)
            if sh.employee_id and planned.end > now and planned.start < now + UPCOMING:
                found.setdefault(sh.employee_id, []).append(planned)
    return {emp_id: sorted(shifts, key=lambda p: p.start) for emp_id, shifts in found.items()}


def _cards(employee: Employee, open_shift: Optional[Worked],
           today: dict[tuple[str, str, str], list[Planned]], salaried_roles: set[str]) -> list[Card]:
    """A card for each role the employee holds, except ones they're paid fixed
    weekly hours for (``salaried_roles``), which nobody clocks in to. They can
    still clock out of a shift in one."""
    cards = []
    for role in employee.roles:
        here = open_shift is not None and open_shift.shift.role_id == role.id
        if role.id in salaried_roles and not here:
            continue
        cards.append(Card(
            employee=employee, role_id=role.id, role_title=role.title, department=role.department,
            open=open_shift if here else None, blocked=open_shift is not None and not here,
            scheduled=today.get((employee.id, role.department.casefold(), role.title.casefold()), [])))
    if open_shift is not None and not any(c.open for c in cards):
        # The open shift's role was since edited/removed from the employee.
        # Still a card (from the shift's own snapshot) so they can clock out:
        # never stuck with no way to close an open shift.
        shift = open_shift.shift
        cards.append(Card(
            employee=employee, role_id=shift.role_id or "",
            role_title=shift.role_title or "(role removed)",
            department=shift.department or "(no department)",
            open=open_shift, blocked=False, scheduled=[]))
    return cards


def load(settings: Settings, now: Optional[datetime] = None) -> Board:
    """The board as it is ``now``. Closes shifts left open too long first."""
    # One pass: auto-close stale shifts AND get the current open map (avoids
    # scanning the week files twice).
    _closed, open_map = repo.sweep(settings)
    now = now or now_local()
    everyone = repo.load_employees()
    employees = [e for e in everyone if e.active]
    pay_week_start, worked = week_shifts(settings, now, open_map)

    # Today's published shifts, by (employee, department, role title).
    today: dict[tuple[str, str, str], list[Planned]] = {}
    for sh in schedule.published_on(now.date(), settings.overtime.week_start_weekday):
        if sh.employee_id:
            key = (sh.employee_id, sh.department.casefold(), sh.role_title.casefold())
            today.setdefault(key, []).append(Planned.of(sh))

    # Section by department (alphabetical), then by name/role. Cards keep their
    # place when someone clocks in, so staff always find themselves in the
    # same spot.
    sections: dict[str, list[Card]] = {}
    for e in employees:
        open_shift = Worked(*open_map[e.id]) if e.id in open_map else None
        paid_anyway = {f.role_id for f in salaried.in_effect(e, pay_week_start.date())}
        for card in _cards(e, open_shift, today, paid_anyway):
            sections.setdefault(card.department, []).append(card)
    for cards in sections.values():
        cards.sort(key=lambda c: (c.employee.short_name.lower(), c.role_title.lower()))
    names = sorted(sections, key=str.lower)

    # The colours every other screen uses, and then one each for departments
    # left only on a card for a removed role.
    colors = schedule.department_colors(settings, everyone)
    for name in names:
        colors.setdefault(name, len(colors))

    ids = {e.id for e in employees}      # only employees with a card
    return Board(
        departments=[(name, sections[name]) for name in names],
        colors=colors,
        pay_week_start=pay_week_start,
        week_shifts={k: v for k, v in worked.items() if k in ids},
        upcoming={k: v for k, v in _upcoming(settings, now).items() if k in ids},
        clocked_in_count=len(ids & open_map.keys()),
    )


# --- The clock dialog's checks -------------------------------------------------

# A clock-out this soon after the clock-in, or this long after, is asked about.
SHORT_SHIFT_HOURS = 3
LONG_SHIFT_HOURS = 24
# A time this far back is asked about too.
PAST_WARNING_HOURS = 24
# A shift running this long is highlighted: likely a forgotten clock-out.
LONG_RUNNING_HOURS = int(repo.LONG_OPEN_HOURS)


def dialog_rules() -> dict[str, int]:
    """What the clock in/out dialog checks before it sends anything, with the
    app's limits on the time picked. The web board allows a time further
    ahead (routes/kiosk._MAX_FUTURE)."""
    return {
        "max_future_seconds": int(punches.MAX_AHEAD.total_seconds()),
        "max_past_days": punches.MAX_PAST.days,
        "short_shift_hours": SHORT_SHIFT_HOURS,
        "long_shift_hours": LONG_SHIFT_HOURS,
        "past_warning_hours": PAST_WARNING_HOURS,
        "long_running_hours": LONG_RUNNING_HOURS,
    }


# --- The staff schedule --------------------------------------------------------

@dataclass(frozen=True)
class StaffShift:
    shift: ScheduledShift
    planned: Planned
    name: str                   # "" for an open shift
    badge: str                  # "New", "Changed" or "": since the last version


@dataclass(frozen=True)
class StaffDay:
    day: date
    hours_label: str            # "10 AM – 5 PM", "Closed", or "" when not set
    special_name: str           # a season's, holiday's or special date's name
    shifts: list[StaffShift] = field(default_factory=list)


@dataclass(frozen=True)
class StaffWeek:
    week_start: date
    this_week: date
    published: bool
    removed_count: int          # shifts taken out since the last version
    departments: list[str]
    people: list[tuple[str, str]]       # (employee id, name), by name
    colors: dict[str, int]
    days: list[StaffDay]


def compact_time(dt: datetime) -> str:
    """"4 PM" / "4:30 PM", short enough for a seven-column week."""
    h = dt.hour % 12 or 12
    m = f":{dt.minute:02d}" if dt.minute else ""
    return f"{h}{m} {'AM' if dt.hour < 12 else 'PM'}"


def _hours_label(dh: hours.DayHours) -> str:
    if dh.is_open:
        return f"{compact_time(dh.open)} – {compact_time(dh.close)}"
    return "" if dh.unset else "Closed"


def staff_week(day: Optional[date] = None, today: Optional[date] = None) -> StaffWeek:
    """The published schedule of the week with ``day`` (today unless given).
    A week still being drafted has no shifts here."""
    settings = repo.load_settings()
    wsw = settings.overtime.week_start_weekday
    today = today or now_local().date()
    ws = week_start_for(day or today, wsw)
    week = schedule.load_week(ws)
    published = week.published_shifts or []
    # New or changed since the version published before this one.
    previous = schedule.previous_published(week)
    added, changed, removed = set(), set(), []
    if week.published_shifts is not None and previous is not None:
        added, changed, removed = schedule.compare_versions(previous, published)
    employees = repo.load_employees()
    names = {e.id: e.short_name for e in employees}
    week_days = [ws + timedelta(days=i) for i in range(7)]
    open_hours = hours.days_hours(week_days, settings)

    by_day: dict[date, list[StaffShift]] = {d: [] for d in week_days}
    for sh in sorted(published, key=lambda s: (s.start, s.department.lower())):
        planned = Planned.of(sh)
        if planned.start.date() in by_day:
            by_day[planned.start.date()].append(StaffShift(
                shift=sh, planned=planned, name=names.get(sh.employee_id or "", ""),
                badge="New" if sh.id in added else "Changed" if sh.id in changed else ""))

    departments = sorted({sh.department for sh in published}, key=str.lower)
    return StaffWeek(
        week_start=ws, this_week=week_start_for(today, wsw),
        published=week.published_shifts is not None, removed_count=len(removed),
        departments=departments,
        people=sorted({(sh.employee_id, names.get(sh.employee_id, "")) for sh in published
                       if sh.employee_id}, key=lambda p: (p[1].lower(), p[0])),
        colors=schedule.department_colors(settings, employees, departments),
        days=[StaffDay(d, _hours_label(open_hours[d]),
                       open_hours[d].source if open_hours[d].kind != "regular" else "", by_day[d])
              for d in week_days])
