"""
What the schedule is planned from: staffing needs (app/staffing.py), open
hours (app/hours.py), and everyone's availability and time off
(app/availability.py). For the web pages (routes/schedule_setup.py) and the
iPad and Mac app (api/needs.py, api/open_hours.py, api/availability.py)
alike: what each screen shows, what's allowed, and the changes, each with its
audit entry and what to say afterwards.

A value that isn't allowed raises checks.Invalid, naming it as the app's
requests do; something to delete that isn't there raises checks.Gone. Whether
a change was made from the latest version is for the caller to check first:
the web lets a page without one through, the API doesn't.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import date, timedelta
from typing import Iterable, Optional

from pydantic import ValidationError

from . import audit, availability, hours, payroll, repo, schedule, staffing
from .checks import Gone, Invalid
from .employees import YEARS
from .models import (
    Availability, AvailabilityDay, BusinessHours, Employee, OpenHoursDay, OpenHoursSettings,
    Season, Settings, SpecialDay, StaffingMinimum, StaffingPlan, StaffingSlot, TimeOff,
)
from .timeutil import now_local, to_iso, week_start_for

# How far from opening or closing a need can start or end, in minutes.
MAX_OFFSET = 720
# The most people one need can ask for.
MAX_COUNT = 50
# Most employer costs on top of wages, in percent.
MAX_EMPLOYER_COSTS = 50
# Longest texts (the web's forms stop there).
NEED_NOTE = 80
HOURS_NAME = 40
AVAILABILITY_NOTE = 120
REASON = 80
# How long ago time off may have ended to still be listed.
RECENT_DAYS = 30

NEED_GONE = "That item no longer exists."
NO_TIMES = "Enter a start and an end."
SEASON_GONE = "That season no longer exists."
REGULAR_DAYS = ("Give each open day both an opening and a closing time (different times), or leave "
                "both blank if closed.")
SEASON_DATES = ("Check the season's dates (end on or after start) and that each open day has both "
                "times.")
DATE_GONE = "That date has nothing set."
CUSTOM_HOURS = "Custom hours need an opening and a closing time (different times)."
BETWEEN_DAYS = 'Give each "between" day a start and an end time, and max hours as a number.'
NO_EMPLOYEE = "Choose an employee."
TIME_OFF_GONE = "That time off no longer exists."
TIME_OFF_DATES = "Time off needs a start date, and must end after it starts."


def short_enough(name: str, text: str, longest: int) -> str:
    if len(text) > longest:
        raise Invalid({name: f"At most {longest} characters."})
    return text


# --- Staffing needs ---------------------------------------------------------------

Need = StaffingSlot | StaffingMinimum


@dataclass
class NeedsPage:
    # Both by department, role and start.
    slots: list[StaffingSlot]
    minimums: list[StaffingMinimum]
    # The regular week's days, in the order weeks run.
    previews: list[staffing.WeekdayPreview]
    # Every (department, title) a need can be for.
    roles: list[tuple[str, str]]
    colors: dict[str, int]
    plan: StaffingPlan
    # The departments to ask a labour budget for.
    budget_departments: list[str]


def needs_page(settings: Settings, employees: list[Employee]) -> NeedsPage:
    plan = staffing.load()
    roles = schedule.role_options(settings, employees)

    def in_order(items: list) -> list:
        return sorted(items, key=lambda n: (n.department.lower(), n.role_title.lower(), n.start))

    return NeedsPage(
        slots=in_order(plan.slots), minimums=in_order(plan.minimums),
        previews=staffing.preview(settings, plan, week_start_for(
            now_local().date(), settings.overtime.week_start_weekday)),
        roles=roles,
        colors=schedule.department_colors(
            settings, employees, [n.department for n in plan.slots + plan.minimums]),
        plan=plan,
        budget_departments=sorted({d for d, _t in roles} | set(plan.budgets), key=str.lower))


def _items(plan: StaffingPlan, kind: str) -> list:
    return plan.slots if kind == "slot" else plan.minimums


def find_need(kind: str, need_id: str) -> Optional[Need]:
    """A standard shift (``kind`` "slot") or an hourly minimum."""
    return next((n for n in _items(staffing.load(), kind) if n.id == need_id), None)


def need(kind: str, need_id: str, department: str, role_title: str, start: str, end: str,
         counts: list[int], note: str = "") -> Need:
    """A need as it will be saved. ``start`` and ``end`` are staffing times
    (staffing.make_ref), and ``counts`` is Monday first."""
    if any(not 0 <= c <= MAX_COUNT for c in counts):
        raise Invalid({"counts": f"Each day takes 0 to {MAX_COUNT} people."})
    fields = dict(id=need_id, department=department, role_title=role_title, start=start, end=end,
                  counts=counts)
    try:
        made = (StaffingSlot(note=short_enough("note", note, NEED_NOTE), **fields)
                if kind == "slot" else StaffingMinimum(**fields))
    except ValidationError as exc:
        raise Invalid({str(exc.errors()[0]["loc"][0]): NO_TIMES}) from None
    if made.start == made.end:
        raise Invalid({"end": "Start and end can't be the same."})
    if not any(made.counts):
        raise Invalid({"counts": "Set how many people on at least one day."})
    return made


def save_need(item: Need) -> str:
    """Add it, or replace the one with its id."""
    kind = "slot" if isinstance(item, StaffingSlot) else "minimum"
    plan = staffing.load()
    items = _items(plan, kind)
    at = next((i for i, n in enumerate(items) if n.id == item.id), None)
    if at is None:
        items.append(item)
    else:
        items[at] = item
    staffing.save(plan)
    audit.log(f"staffing_{kind}_saved", "admin", **item.model_dump())
    return f"{'Shift' if kind == 'slot' else 'Minimum'} saved"


def delete_need(kind: str, need_id: str) -> str:
    plan = staffing.load()
    items = _items(plan, kind)
    gone = next((n for n in items if n.id == need_id), None)
    if gone is None:
        raise Gone(NEED_GONE)
    items.remove(gone)
    staffing.save(plan)
    audit.log(f"staffing_{'slot' if kind == 'slot' else 'minimum'}_deleted", "admin",
              **gone.model_dump())
    return "Deleted"


def budgets(plan: StaffingPlan) -> dict:
    """The labour budgets as they're edited: one version covers both."""
    return {"budgets": plan.budgets, "employer_cost_percent": plan.employer_cost_percent}


def budget(department: str, amount: float) -> float:
    if not math.isfinite(amount):
        raise Invalid({f"budgets.{department}": f"{department}: enter the budget as a number."})
    if amount < 0:
        raise Invalid({f"budgets.{department}": f"{department}: a budget can't be negative."})
    return round(amount, 2)


def check_employer_costs(percent: float) -> None:
    if not 0 <= percent <= MAX_EMPLOYER_COSTS:
        raise Invalid({"employer_cost_percent":
                       f"Employer costs must be between 0 and {MAX_EMPLOYER_COSTS}%."})


def save_budgets(amounts: dict[str, float], employer_cost_percent: float) -> str:
    """``amounts`` by department, each from budget(). One that's left out has
    no budget."""
    plan = staffing.load()
    plan.budgets = amounts
    plan.employer_cost_percent = round(employer_cost_percent, 2)
    staffing.save(plan)
    audit.log("staffing_budgets_saved", "admin", budgets=amounts,
              employer_cost_percent=employer_cost_percent)
    return "Budgets saved"


# --- Open hours --------------------------------------------------------------------

@dataclass
class DateSetting:
    """A date's own hours, and what it has without them."""
    day: date
    # None: nothing set.
    entry: Optional[SpecialDay]
    # The public holiday on it, if any.
    holiday: Optional[str]
    # Its season's hours, or the regular week's.
    normal: OpenHoursDay

    @property
    def now(self) -> SpecialDay:
        return self.entry or SpecialDay()

    @property
    def name(self) -> str:
        return self.now.name or self.holiday or ""

    @property
    def normal_label(self) -> str:
        return hours.hours_label(self.day, self.normal)

    @property
    def hours_label(self) -> str:
        """Its custom hours, or ""."""
        e = self.now
        return (hours.hours_label(self.day, OpenHoursDay(open=e.open, close=e.close))
                if e.mode == "custom" else "")


@dataclass
class HoursPage:
    # The month on the calendar, and the ones around it, by their first day.
    first: date
    prev: date
    next: date
    regular: OpenHoursSettings
    # By their start.
    seasons: list[Season]
    # The year's public holidays and special dates.
    year: int
    dates: list[tuple[hours.DateRow, DateSetting]]
    # The month in whole weeks, so with a few days of the months around it.
    calendar: list[tuple[hours.DayHours, DateSetting]]


def date_setting(day: date) -> DateSetting:
    return _date_setting(day, repo.load_settings(), hours.load(), _holidays([day.year]))


def _holidays(years: Iterable[int]) -> dict[date, str]:
    return {d: name for y in set(years) for d, name in payroll.ontario_public_holidays(y)}


def _date_setting(day: date, settings: Settings, bh: BusinessHours,
                  holidays: dict[date, str]) -> DateSetting:
    return DateSetting(day, bh.dates.get(day.isoformat()), holidays.get(day),
                       hours.normal_day(day, settings, bh))


def hours_page(first: date, year: int, settings: Settings) -> HoursPage:
    bh = hours.load()
    nxt = (first + timedelta(days=32)).replace(day=1)
    days = []
    d = week_start_for(first, settings.overtime.week_start_weekday)
    while d < nxt or len(days) % 7:
        days.append(d)
        d += timedelta(days=1)
    resolved = hours.days_hours(days, settings)
    holidays = _holidays([year, *(x.year for x in days)])
    return HoursPage(
        first=first, prev=(first - timedelta(days=1)).replace(day=1), next=nxt,
        regular=settings.open_hours, seasons=sorted(bh.seasons, key=lambda s: s.start), year=year,
        dates=[(r, _date_setting(r.day, settings, bh, holidays))
               for r in hours.date_rows(year, bh)],
        calendar=[(resolved[x], _date_setting(x, settings, bh, holidays)) for x in days])


def open_days(times: Iterable[tuple[str, str]], why: str) -> list[OpenHoursDay]:
    """A week's (open, close) times, Monday first, both "" for closed.
    ``why`` is the refusal for a day without both."""
    out = []
    for i, (opens, closes) in enumerate(times):
        try:
            out.append(OpenHoursDay(open=opens, close=closes))
        except ValidationError:
            raise Invalid({f"days.{i}": why}) from None
    return out


def save_regular(days: list[OpenHoursDay]) -> str:
    settings = repo.load_settings()
    before = settings.open_hours.model_dump()
    settings.open_hours = OpenHoursSettings(days=days)
    repo.save_settings(settings)
    audit.log("open_hours_saved", "admin", before=before, after=settings.open_hours.model_dump())
    return "Regular hours saved"


def find_season(season_id: str) -> Optional[Season]:
    return next((s for s in hours.load().seasons if s.id == season_id), None)


def season(season_id: str, name: str, start: str, end: str, days: list[OpenHoursDay]) -> Season:
    """A season as it will be saved."""
    name = name.strip()
    try:
        made = Season(id=season_id, name=name, start=start, end=end, days=days)
    except ValueError:
        raise Invalid({"end": SEASON_DATES}) from None
    if not name:
        raise Invalid({"name": "Give the season a name."})
    short_enough("name", name, HOURS_NAME)
    return made


def save_season(made: Season) -> str:
    """Add it, or replace the one with its id."""
    bh = hours.load()
    bh.seasons = [s for s in bh.seasons if s.id != made.id] + [made]
    hours.save(bh)
    audit.log("hours_season_saved", "admin", **made.model_dump())
    return f"Saved {made.name}"


def delete_season(season_id: str) -> str:
    bh = hours.load()
    gone = next((s for s in bh.seasons if s.id == season_id), None)
    if gone is None:
        raise Gone(SEASON_GONE)
    bh.seasons.remove(gone)
    hours.save(bh)
    audit.log("hours_season_deleted", "admin", **gone.model_dump())
    return f"Deleted {gone.name}"


def special_day(day: date, name: str, mode: str, opens: str, closes: str,
                staff_like: Optional[int]) -> SpecialDay:
    """A date's setting as it will be saved. The times only count for
    "custom" hours."""
    name = name.strip()
    try:
        made = SpecialDay(name=name, mode=mode, open=opens, close=closes, staff_like=staff_like)
    except ValueError:
        raise Invalid({"open": CUSTOM_HOURS}) from None
    holiday = _holidays([day.year]).get(day)
    if holiday and name == holiday:
        made.name = ""
    if not holiday and not name:
        raise Invalid({"name": "Give the special date a name, e.g. Christmas Eve."})
    short_enough("name", name, HOURS_NAME)
    return made


def save_date(day: date, made: SpecialDay) -> str:
    bh = hours.load()
    holiday = _holidays([day.year]).get(day)
    if holiday and made == SpecialDay():
        bh.dates.pop(day.isoformat(), None)     # back to normal: nothing to store
    else:
        bh.dates[day.isoformat()] = made
    hours.save(bh)
    audit.log("hours_date_saved", "admin", day=day.isoformat(), **made.model_dump())
    return f"Saved {made.name or holiday} ({day:%b} {day.day})"


def clear_date(day: Optional[date]) -> str:
    """Back to the date's normal hours."""
    bh = hours.load()
    gone = bh.dates.pop(day.isoformat(), None) if day else None
    if gone is None:
        raise Gone(DATE_GONE)
    hours.save(bh)
    audit.log("hours_date_deleted", "admin", day=day.isoformat(), **gone.model_dump())
    return "Removed"


# --- Availability ------------------------------------------------------------------

def scheduled_people() -> list[tuple[Employee, Optional[Availability]]]:
    """Everyone who can be scheduled, by name, with their usual availability
    (None: nothing set, so any time)."""
    saved = availability.load_availability()
    people = sorted((e for e in repo.load_employees() if e.active and e.roles),
                    key=lambda e: e.name.lower())
    return [(e, saved.get(e.id)) for e in people]


def person(employee_id: str) -> Employee:
    who = repo.get_employee(employee_id)
    if who is None:
        raise Invalid({"employee_id": NO_EMPLOYEE})
    return who


def usual(days: Iterable[tuple[str, str, str]], target_hours: Optional[float],
          max_hours: Optional[float], note: str) -> Availability:
    """Someone's availability as it will be saved. ``days`` is (mode, start,
    end), Monday first; the times only count for "between"."""
    made = []
    for i, (mode, start, end) in enumerate(days):
        try:
            made.append(AvailabilityDay(mode=mode, start=start, end=end))
        except ValidationError:
            raise Invalid({f"days.{i}": BETWEEN_DAYS}) from None
    if max_hours is not None and not 0 < max_hours <= 100:
        raise Invalid({"max_hours": "Max hours must be between 1 and 100."})
    if target_hours is not None and not 0 < target_hours <= (max_hours or 100):
        raise Invalid({"target_hours": "Target hours must be above 0 and no more than their max."})
    return Availability(days=made, min_hours=target_hours, max_hours=max_hours,
                        note=short_enough("note", note.strip(), AVAILABILITY_NOTE))


def save_usual(who: Employee, a: Availability) -> str:
    availability.save_availability(who.id, a)
    audit.log("availability_saved", "admin", employee_id=who.id, **a.model_dump())
    return f"Saved {who.name}'s availability"


# --- Time off ----------------------------------------------------------------------

@dataclass
class TimeOffRow:
    time_off: TimeOff
    name: str
    # "Tue Dec 15 to Wed Dec 16"
    label: str


def time_off_rows(show_all: bool, items: Optional[list[TimeOff]] = None) -> list[TimeOffRow]:
    """By when it starts. Unless ``show_all``, only what's ahead or ended in
    the last RECENT_DAYS."""
    names = repo.display_names(repo.load_employees())
    cutoff = (now_local().date() - timedelta(days=RECENT_DAYS)).isoformat()
    items = availability.load_time_off() if items is None else items
    return [TimeOffRow(t, names.get(t.employee_id, "(unknown)"), availability.time_off_label(t))
            for t in items if show_all or t.end >= cutoff]


def find_time_off(item_id: str) -> Optional[TimeOff]:
    return next((t for t in availability.load_time_off() if t.id == item_id), None)


def time_off(item_id: str, who: Employee, start: str, end: str, start_time: str, end_time: str,
             reason: str, status: str, before: Optional[TimeOff] = None) -> TimeOff:
    """Time off as it will be saved. ``before`` is what it replaces."""
    try:
        made = TimeOff(id=item_id, employee_id=who.id, start=start, end=end, start_time=start_time,
                       end_time=end_time, reason=short_enough("reason", reason.strip(), REASON),
                       status=status,
                       created_at=before.created_at if before else to_iso(now_local()))
    except ValidationError:
        raise Invalid({"end": TIME_OFF_DATES}) from None
    for name in ("start", "end"):
        # A typo, and one saved could stop the schedule and home pages loading.
        if date.fromisoformat(getattr(made, name)).year not in YEARS:
            raise Invalid({name: "Check the year of that date."})
    return made


def save_time_off(who: Employee, made: TimeOff) -> str:
    """Add it, or replace the one with its id."""
    availability.save_time_off([t for t in availability.load_time_off() if t.id != made.id] + [made])
    audit.log("time_off_saved", "admin", **made.model_dump())
    return f"Saved time off for {who.name}"


def set_time_off_status(item_id: str, status: str) -> str:
    items = availability.load_time_off()
    found = next((t for t in items if t.id == item_id), None)
    if found is None:
        raise Gone(TIME_OFF_GONE)
    found.status = status
    availability.save_time_off(items)
    audit.log("time_off_status", "admin", id=item_id, employee_id=found.employee_id, status=status)
    return f"Time off {status}"


def delete_time_off(item_id: str) -> str:
    items = availability.load_time_off()
    gone = next((t for t in items if t.id == item_id), None)
    if gone is None:
        raise Gone(TIME_OFF_GONE)
    availability.save_time_off([t for t in items if t.id != item_id])
    audit.log("time_off_deleted", "admin", **gone.model_dump())
    return "Time off removed"
