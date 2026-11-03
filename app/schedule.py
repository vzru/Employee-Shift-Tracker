"""
Shift scheduling: planned shifts, kept apart from worked shifts.

The schedule is a plan only. Worked shifts in shifts.json stay the one record
payroll pays from; nothing here writes to them, and a scheduled end time never
clocks anyone out.

STORAGE: one schedule.json per work week, beside that week's shifts.json
(data/<YYYY>/week-<YYYY-MM-DD>/schedule.json, see models.ScheduleWeek). A
planned shift is filed in the week of its start, as a worked shift is by its
clock-in. The file holds the working draft and, once published, a frozen copy
(``published_shifts``). The kiosk shows only that copy, so edits stay private
until the week is published again. Week templates live in
data/schedule_templates.json.

CHECKS: a week is checked against the same Ontario rules payroll flags after
the fact (payroll.rest_period_flags is shared), plus conflicts that block
publishing: a double-booked employee, an inactive or unknown employee, a
role the employee doesn't hold, or approved time off (app/availability.py).
Pending time off, shifts outside someone's availability and weeks over their
max hours are warnings.

NEEDS: each day is laid out on that date's open hours (app/hours.py: regular
week, season, or holiday/special date) and compared with the staffing needs
(app/staffing.py): which standard shift slots are filled, and where fewer
people than an hourly minimum are on shift.

AUTO-FILL assigns the week's open shifts to the best "who can work it"
candidate (see candidates), as a draft that can be undone; it never publishes.

COST: an estimate of wages before vacation pay. Paid hours (minus the planned
break) at the employee's current role rate; weekly overtime allocated
chronologically per pay week, as payroll does; public holiday hours at premium
pay, outside the overtime count. Open shifts are priced at the lowest current
rate of anyone who holds the role, else the minimum wage.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
from typing import Callable, Optional

from . import availability, hours, paths, payroll, repo, staffing, storage
from .models import (
    Employee, Role, ScheduledShift, ScheduleTemplate, ScheduleWeek, Settings, TemplateShift,
)
from .timeutil import now_local, parse_hhmm, parse_iso, pay_week_start_for, to_iso, week_start_for

# Longest shift the editor accepts.
MAX_SHIFT_HOURS = 24.0
# How far "repeat weekly", "copy forward" and "apply template" may reach.
MAX_REPEAT_WEEKS = 53
MAX_FILL_WEEKS = 26

# What to do with a target week that already has shifts (copy / template).
FILL_MODES = ("skip", "add", "replace")


# --- Small helpers -----------------------------------------------------------

def short_time(dt: datetime) -> str:
    """Compact time for chips: "4p", "4:30p", "12a"."""
    h = dt.hour % 12 or 12
    m = f":{dt.minute:02d}" if dt.minute else ""
    return f"{h}{m}{'a' if dt.hour < 12 else 'p'}"


def build_times(day: date, start_hhmm: str, end_hhmm: str) -> tuple[datetime, datetime]:
    """A shift on ``day`` from start to end ("HH:MM"). An end at or before the
    start is the next morning, the same rule as Settings > Open hours."""
    start = datetime.combine(day, parse_hhmm(start_hhmm))
    end = datetime.combine(day, parse_hhmm(end_hhmm))
    if end <= start:
        end += timedelta(days=1)
    return start, end


def holds_role(employee: Employee, department: str, title: str) -> Optional[Role]:
    """The employee's role matching department + title (case-insensitive)."""
    d, t = department.casefold(), title.casefold()
    return next((r for r in employee.roles
                 if r.department.casefold() == d and r.title.casefold() == t), None)


def role_options(settings: Settings, employees: list[Employee]) -> list[tuple[str, str]]:
    """Every (department, title) a shift can be for: the role catalog plus any
    role an employee holds, sorted by department then title."""
    seen: dict[tuple[str, str], tuple[str, str]] = {}
    for dept, titles in settings.role_catalog.items():
        for title in titles:
            seen.setdefault((dept.casefold(), title.casefold()), (dept, title))
    for e in employees:
        for r in e.roles:
            seen.setdefault((r.department.casefold(), r.title.casefold()), (r.department, r.title))
    return sorted(seen.values(), key=lambda p: (p[0].lower(), p[1].lower()))


def department_colors(settings: Settings, employees: list[Employee],
                      extra: list[str] = ()) -> dict[str, int]:
    """Department -> colour index for the schedule pages, by name, so a
    department keeps its colour across the admin and kiosk pages."""
    names = {d for d, _ in role_options(settings, employees)} | set(extra)
    return {d: i for i, d in enumerate(sorted(names, key=str.lower))}


def default_break_minutes(hours: float, settings: Settings) -> int:
    """The unpaid break payroll's automatic rule would deduct for this length."""
    b = settings.break_rules
    return int(b.duration_minutes) if b.enabled and hours > b.trigger_hours else 0


def _overlaps(a: ScheduledShift, b: ScheduledShift) -> bool:
    return parse_iso(a.start) < parse_iso(b.end) and parse_iso(b.start) < parse_iso(a.end)


# --- Storage -----------------------------------------------------------------

def load_week(week_start: date) -> ScheduleWeek:
    return ScheduleWeek(**storage.read_json(paths.schedule_file(week_start), default={}))


def _update_week(week_start: date, change: Callable[[ScheduleWeek], None]) -> ScheduleWeek:
    """Atomic read-modify-write of one week's schedule.json."""
    def mutator(current: dict) -> dict:
        week = ScheduleWeek(**current)
        change(week)
        return week.model_dump()

    return ScheduleWeek(**storage.update_json(
        paths.schedule_file(week_start), default={}, mutator=mutator))


def schedule_weeks_on_disk() -> list[date]:
    """Start dates of every week that has a schedule.json, oldest first."""
    root = paths.data_dir()
    weeks: list[date] = []
    if not root.exists():
        return weeks
    for f in root.glob("[0-9][0-9][0-9][0-9]/week-*/schedule.json"):
        try:
            weeks.append(date.fromisoformat(f.parent.name[len("week-"):]))
        except ValueError:
            continue
    return sorted(weeks)


def add_shifts(shifts: list[ScheduledShift], wsw: int) -> None:
    """File new shifts in the week of each one's start."""
    by_week: dict[date, list[ScheduledShift]] = {}
    for s in shifts:
        by_week.setdefault(week_start_for(parse_iso(s.start), wsw), []).append(s)
    for ws, items in by_week.items():
        _update_week(ws, lambda w, new=items: w.shifts.extend(new))


def find_shift(week_start: date, shift_id: str) -> Optional[ScheduledShift]:
    return next((s for s in load_week(week_start).shifts if s.id == shift_id), None)


def remove_shifts(week_start: date, shift_ids: set[str]) -> None:
    def change(w: ScheduleWeek) -> None:
        w.shifts = [s for s in w.shifts if s.id not in shift_ids]
    _update_week(week_start, change)


def replace_shift(old_week: date, shift: ScheduledShift, wsw: int) -> None:
    """Save an edited shift, moving it to another week's file if its start
    now falls in a different week."""
    new_week = week_start_for(parse_iso(shift.start), wsw)
    if new_week == old_week:
        def change(w: ScheduleWeek) -> None:
            w.shifts = [shift if s.id == shift.id else s for s in w.shifts]
        _update_week(old_week, change)
    else:
        remove_shifts(old_week, {shift.id})
        add_shifts([shift], wsw)


def series_from(series_id: str, start: datetime, wsw: int) -> list[tuple[date, ScheduledShift]]:
    """Every shift of a repeating series starting at or after ``start``, with
    the week each is filed in."""
    first = week_start_for(start, wsw)
    found: list[tuple[date, ScheduledShift]] = []
    for ws in schedule_weeks_on_disk():
        if ws < first:
            continue
        for s in load_week(ws).shifts:
            if s.series_id == series_id and parse_iso(s.start) >= start:
                found.append((ws, s))
    return found


# --- Publishing --------------------------------------------------------------

def publish(week_start: date) -> ScheduleWeek:
    """Freeze the current draft as what the kiosk shows."""
    stamp = to_iso(now_local())

    def change(w: ScheduleWeek) -> None:
        w.published_at = stamp
        w.published_shifts = [s.model_copy() for s in w.shifts]
    return _update_week(week_start, change)


def unpublish(week_start: date) -> ScheduleWeek:
    """Hide the week from the kiosk again. The draft is kept."""
    def change(w: ScheduleWeek) -> None:
        w.published_at = None
        w.published_shifts = None
    return _update_week(week_start, change)


def changes_since_published(week: ScheduleWeek) -> tuple[set[str], int]:
    """(ids of draft shifts added or edited since publishing, number of
    published shifts since removed). Nothing for a week never published."""
    if week.published_shifts is None:
        return set(), 0
    before = {s.id: s for s in week.published_shifts}
    changed = {s.id for s in week.shifts if before.get(s.id) != s}
    removed = len(set(before) - {s.id for s in week.shifts})
    return changed, removed


def week_status(week: ScheduleWeek) -> str:
    """"empty", "draft", "published", or "changed" (published, then edited)."""
    if week.published_shifts is None:
        return "draft" if week.shifts else "empty"
    changed, removed = changes_since_published(week)
    return "changed" if changed or removed else "published"


def effective_shifts(week: ScheduleWeek) -> list[ScheduledShift]:
    """What staff were told: the published version if there is one, else the
    draft. Used to compare the schedule with the shifts actually worked."""
    return week.published_shifts if week.published_shifts is not None else week.shifts


def published_on(day: date, wsw: int) -> list[ScheduledShift]:
    """Published shifts that start on ``day``, earliest first (for the kiosk)."""
    shifts = load_week(week_start_for(day, wsw)).published_shifts or []
    return sorted((s for s in shifts if parse_iso(s.start).date() == day),
                  key=lambda s: s.start)


# --- Copy forward and templates ----------------------------------------------

@dataclass
class FillReport:
    """What a copy-forward or template application did."""
    created: int = 0
    weeks: list[date] = field(default_factory=list)
    skipped_weeks: list[date] = field(default_factory=list)
    # Shifts whose employee couldn't be kept (inactive, no longer holds the
    # role, already busy then, or on approved time off), saved as open shifts.
    opened: int = 0

    def message(self) -> str:
        parts = [f"Added {self.created} shift{'s' if self.created != 1 else ''} "
                 f"to {len(self.weeks)} week{'s' if len(self.weeks) != 1 else ''}"]
        if self.opened:
            parts.append(f"{self.opened} left as open shifts (employee unavailable)")
        if self.skipped_weeks:
            days = ", ".join(f"{d:%b} {d.day}" for d in self.skipped_weeks)
            parts.append(f"skipped weeks that already had shifts: {days}")
        return "; ".join(parts) + "."


def _fill_week(target: date, planned: list[ScheduledShift], mode: str,
               keep_employees: bool, employees: dict[str, Employee],
               report: FillReport) -> None:
    """Add ``planned`` (already dated inside ``target``) to that week. With
    mode "skip" a week that already has shifts is left alone; "add" adds
    alongside; "replace" removes the week's draft shifts first."""
    current = load_week(target)
    if current.shifts and mode == "skip":
        report.skipped_weeks.append(target)
        return
    time_off = [t for t in availability.load_time_off() if t.status == "approved"]
    busy: dict[str, list[ScheduledShift]] = {}
    if mode != "replace":
        for s in current.shifts:
            if s.employee_id:
                busy.setdefault(s.employee_id, []).append(s)
    for s in planned:
        if not s.employee_id:
            continue
        emp = employees.get(s.employee_id)
        if not keep_employees:
            s.employee_id = None
        elif (emp is None or not emp.active or holds_role(emp, s.department, s.role_title) is None
              or any(_overlaps(s, b) for b in busy.get(s.employee_id, []))
              or availability.time_off_overlapping(
                  s.employee_id, parse_iso(s.start), parse_iso(s.end), time_off)):
            s.employee_id = None
            report.opened += 1
        else:
            busy.setdefault(s.employee_id, []).append(s)

    def change(w: ScheduleWeek) -> None:
        if mode == "replace":
            w.shifts = []
        w.shifts.extend(planned)
    _update_week(target, change)
    report.created += len(planned)
    report.weeks.append(target)


def copy_week_forward(source: date, count: int, keep_employees: bool, mode: str,
                      employees: list[Employee]) -> FillReport:
    """Copy the source week's draft into each of the next ``count`` weeks."""
    report = FillReport()
    by_id = {e.id: e for e in employees}
    src = load_week(source).shifts
    for k in range(1, count + 1):
        offset = timedelta(weeks=k)
        planned = [s.model_copy(update={
            "id": repo.new_id(), "series_id": None,
            "start": to_iso(parse_iso(s.start) + offset),
            "end": to_iso(parse_iso(s.end) + offset),
        }) for s in src]
        _fill_week(source + offset, planned, mode, keep_employees, by_id, report)
    return report


def load_templates() -> list[ScheduleTemplate]:
    raw = storage.read_json(paths.schedule_templates_file(), default=[])
    return sorted((ScheduleTemplate(**t) for t in raw), key=lambda t: t.name.lower())


def get_template(template_id: str) -> Optional[ScheduleTemplate]:
    return next((t for t in load_templates() if t.id == template_id), None)


def save_template_from_week(name: str, week_start: date, keep_employees: bool) -> ScheduleTemplate:
    """Store the week's draft as a named template (days of the week + times)."""
    shifts = []
    for s in sorted(load_week(week_start).shifts, key=lambda s: s.start):
        start, end = parse_iso(s.start), parse_iso(s.end)
        shifts.append(TemplateShift(
            day=(start.date() - week_start).days,
            start=start.strftime("%H:%M"), end=end.strftime("%H:%M"),
            department=s.department, role_title=s.role_title,
            employee_id=s.employee_id if keep_employees else None,
            break_minutes=s.break_minutes, note=s.note,
        ))
    template = ScheduleTemplate(id=repo.new_id(), name=name, shifts=shifts)

    def mutator(current: list[dict]) -> list[dict]:
        current.append(template.model_dump())
        return current
    storage.update_json(paths.schedule_templates_file(), default=[], mutator=mutator)
    return template


def delete_template(template_id: str) -> None:
    def mutator(current: list[dict]) -> list[dict]:
        return [t for t in current if t.get("id") != template_id]
    storage.update_json(paths.schedule_templates_file(), default=[], mutator=mutator)


def apply_template(template: ScheduleTemplate, first_week: date, count: int, every: int,
                   keep_employees: bool, mode: str, employees: list[Employee]) -> FillReport:
    """Lay the template onto ``count`` weeks starting at ``first_week``, every
    ``every`` weeks (2 = alternate weeks, for an A/B rotation)."""
    report = FillReport()
    by_id = {e.id: e for e in employees}
    for i in range(count):
        target = first_week + timedelta(weeks=i * every)
        planned = []
        for t in template.shifts:
            start, end = build_times(target + timedelta(days=t.day), t.start, t.end)
            planned.append(ScheduledShift(
                id=repo.new_id(), employee_id=t.employee_id,
                department=t.department, role_title=t.role_title,
                start=to_iso(start), end=to_iso(end),
                break_minutes=t.break_minutes, note=t.note,
            ))
        _fill_week(target, planned, mode, keep_employees, by_id, report)
    return report


def fill_needs(wp: "WeekPlan", settings: Settings, day: Optional[date] = None) -> int:
    """Add an open shift for every unfilled place in the week's staffing needs
    (or one day's). Returns how many were added."""
    new = []
    for d in wp.days:
        if day is not None and d.day != day:
            continue
        for n in d.needs:
            hours_long = (n.end - n.start).total_seconds() / 3600.0
            new += [ScheduledShift(
                id=repo.new_id(), department=n.slot.department, role_title=n.slot.role_title,
                start=to_iso(n.start), end=to_iso(n.end), note=n.slot.note,
                break_minutes=default_break_minutes(hours_long, settings),
            ) for _ in range(n.missing)]
    add_shifts(new, settings.overtime.week_start_weekday)
    return len(new)


# --- Week analysis (checks, hours, cost) -------------------------------------

@dataclass
class PlannedShift:
    """A scheduled shift with its computed hours, cost and issues."""
    shift: ScheduledShift
    week_start: date
    start: datetime
    end: datetime
    employee: Optional[Employee]
    name: str                       # full name, or "Open shift"
    hours: float                    # start to end
    paid_hours: float               # minus the planned break
    rate: float
    rate_estimated: bool = False    # open shift: priced at the role's lowest rate
    holiday_hours: float = 0.0
    overtime_hours: float = 0.0
    cost: float = 0.0
    blocking: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    changed: bool = False           # added or edited since the week was published

    @property
    def id(self) -> str:
        return self.shift.id

    @property
    def is_open(self) -> bool:
        return self.shift.employee_id is None

    @property
    def label(self) -> str:
        return f"{short_time(self.start)}–{short_time(self.end)}"

    def to_form(self) -> dict:
        """The fields the edit dialog needs."""
        s = self.shift
        return {
            "id": s.id, "week": self.week_start.isoformat(),
            "employee_id": s.employee_id or "",
            "role": f"{s.department}||{s.role_title}",
            "date": self.start.date().isoformat(),
            "start": self.start.strftime("%H:%M"), "end": self.end.strftime("%H:%M"),
            "break_minutes": s.break_minutes, "note": s.note,
            "series": bool(s.series_id), "name": self.name,
        }


@dataclass
class EmployeeRow:
    employee: Employee
    department: str                 # the section the row sits in
    departments: list[str]          # every department they hold a role in
    shifts_by_day: dict[date, list[PlannedShift]]
    hours: float = 0.0              # paid hours this week
    overtime_hours: float = 0.0
    warnings: list[str] = field(default_factory=list)


@dataclass
class DayPlan:
    day: date
    window_start: datetime          # the hours the day's bars are drawn across
    window_end: datetime
    open_label: str                 # "11a–11p" or "Closed" (see app/hours.py)
    holiday: Optional[str]
    business: Optional["hours.DayHours"] = None   # the date's resolved open hours
    hours: float = 0.0
    cost: float = 0.0
    open_count: int = 0
    shift_count: int = 0
    coverage: list[int] = field(default_factory=list)  # people on shift, per hour
    needed: list[int] = field(default_factory=list)    # people needed, per hour
    needs: list["staffing.DayNeed"] = field(default_factory=list)
    gaps: list[str] = field(default_factory=list)      # hourly minimums not met

    @property
    def needed_total(self) -> int:
        return sum(n.count for n in self.needs)

    @property
    def filled_total(self) -> int:
        return sum(n.filled for n in self.needs)

    @property
    def missing_total(self) -> int:
        return sum(n.missing for n in self.needs)

    @property
    def short_hours(self) -> list[bool]:
        """Per hour: fewer people on shift than needed."""
        return [c < n for c, n in zip(self.coverage, self.needed)]

    def span(self, p: PlannedShift) -> tuple[float, float]:
        """(left %, width %) of a shift's bar within this day's window."""
        total = (self.window_end - self.window_start).total_seconds()
        left = max(0.0, (p.start - self.window_start).total_seconds() / total)
        right = min(1.0, (p.end - self.window_start).total_seconds() / total)
        return round(left * 100, 2), round(max(0.0, right - left) * 100, 2)

    @property
    def window_hours(self) -> list[datetime]:
        """Each hour mark across the window (for axis labels)."""
        marks, t = [], self.window_start
        while t <= self.window_end:
            marks.append(t)
            t += timedelta(hours=1)
        return marks


@dataclass
class WeekPlan:
    week_start: date
    week: ScheduleWeek
    status: str
    days: list[DayPlan]
    shifts: list[PlannedShift]      # this week's, by start
    rows: list[EmployeeRow]
    open_shifts: list[PlannedShift]
    departments: list[str]
    changed_count: int = 0
    removed_count: int = 0
    hours: float = 0.0
    cost: float = 0.0
    overtime_hours: float = 0.0
    budgets: dict[str, float] = field(default_factory=dict)   # department -> weekly $

    @property
    def cost_by_department(self) -> dict[str, float]:
        out: dict[str, float] = {}
        for p in self.shifts:
            out[p.shift.department] = out.get(p.shift.department, 0.0) + p.cost
        return out

    @property
    def budget_lines(self) -> list[tuple[str, float, float]]:
        """(department, est. wages, budget) for departments with a budget."""
        cost = self.cost_by_department
        return [(d, cost.get(d, 0.0), b)
                for d, b in sorted(self.budgets.items(), key=lambda x: x[0].lower())]

    @property
    def over_budget(self) -> list[tuple[str, float, float]]:
        return [line for line in self.budget_lines if line[1] > line[2] + 0.005]

    @property
    def week_end(self) -> date:
        return self.week_start + timedelta(days=6)

    @property
    def blocking_count(self) -> int:
        return sum(len(p.blocking) for p in self.shifts)

    @property
    def warning_count(self) -> int:
        return (sum(len(p.warnings) for p in self.shifts)
                + sum(len(r.warnings) for r in self.rows)
                + sum(len(d.gaps) for d in self.days)
                + len(self.over_budget))

    @property
    def needed_total(self) -> int:
        return sum(d.needed_total for d in self.days)

    @property
    def missing_total(self) -> int:
        return sum(d.missing_total for d in self.days)

    @property
    def issues(self) -> list[tuple[str, str, str]]:
        """(level, where, text) for the warnings list, by shift start."""
        out = []
        for p in self.shifts:
            where = f"{p.start:%a %b} {p.start.day} {p.label} · {p.name} ({p.shift.role_title})"
            out += [("block", where, t) for t in p.blocking]
            out += [("warn", where, t) for t in p.warnings]
        for r in self.rows:
            out += [("warn", r.employee.name, t) for t in r.warnings]
        for d in self.days:
            out += [("warn", f"{d.day:%a %b} {d.day.day}", t) for t in d.gaps]
        for dept, cost, budget in self.over_budget:
            out.append(("warn", f"{dept} budget",
                        f"est. ${cost:,.0f} is ${cost - budget:,.0f} over the ${budget:,.0f} weekly budget"))
        return out

    def day_shifts(self, day: date) -> list[PlannedShift]:
        return [p for p in self.shifts if p.start.date() == day]


def _holidays_near(week_start: date) -> dict[date, str]:
    years = {(week_start - timedelta(days=21)).year, (week_start + timedelta(days=28)).year}
    return {d: n for y in years for d, n in payroll.ontario_public_holidays(y)}


def _lowest_role_rates(employees: list[Employee]) -> dict[tuple[str, str], float]:
    rates: dict[tuple[str, str], float] = {}
    for e in employees:
        if not e.active:
            continue
        for r in e.roles:
            if r.hourly_rate > 0:
                key = (r.department.casefold(), r.title.casefold())
                rates[key] = min(rates.get(key, r.hourly_rate), r.hourly_rate)
    return rates


def _plan_shift(s: ScheduledShift, ws: date, emp_by_id: dict[str, Employee],
                role_rates: dict[tuple[str, str], float], settings: Settings) -> PlannedShift:
    start, end = parse_iso(s.start), parse_iso(s.end)
    hours = max(0.0, (end - start).total_seconds() / 3600.0)
    emp = emp_by_id.get(s.employee_id) if s.employee_id else None
    if s.employee_id is None:
        rate = (role_rates.get((s.department.casefold(), s.role_title.casefold()))
                or settings.min_wage.rate_on(start.date()))
        estimated, name = True, "Open shift"
    else:
        role = holds_role(emp, s.department, s.role_title) if emp else None
        rate = role.hourly_rate if role else 0.0
        estimated = False
        name = emp.name if emp else f"(unknown {s.employee_id})"
    return PlannedShift(
        shift=s, week_start=ws, start=start, end=end, employee=emp, name=name,
        hours=hours, paid_hours=max(0.0, hours - s.break_minutes / 60.0),
        rate=rate, rate_estimated=estimated,
    )


def _day_window(dh: "hours.DayHours", shifts: list[PlannedShift],
                needs: list["staffing.DayNeed"]) -> tuple[datetime, datetime]:
    """The span a day's bars are drawn across: the open hours, every shift
    starting that day and every staffing need, widened to whole hours (at
    least 6)."""
    starts = [p.start for p in shifts] + [n.start for n in needs]
    ends = [p.end for p in shifts] + [n.end for n in needs]
    if dh.is_open:
        starts.append(dh.open)
        ends.append(dh.close)
    if not starts:
        return datetime.combine(dh.day, time(9)), datetime.combine(dh.day, time(17))
    w0 = min(starts).replace(minute=0, second=0)
    w1 = max(ends)
    if w1.minute or w1.second:
        w1 = w1.replace(minute=0, second=0) + timedelta(hours=1)
    if w1 - w0 < timedelta(hours=6):
        w1 = w0 + timedelta(hours=6)
    return w0, w1


def analyze_week(week_start: date, settings: Optional[Settings] = None,
                 employees: Optional[list[Employee]] = None) -> WeekPlan:
    """Load a week's draft and work out hours, cost and every issue."""
    settings = settings or repo.load_settings()
    employees = employees if employees is not None else repo.load_employees()
    emp_by_id = {e.id: e for e in employees}
    role_rates = _lowest_role_rates(employees)
    week = load_week(week_start)
    changed_ids, removed = changes_since_published(week)

    # Two weeks either side too: rest periods and a pay week can run across
    # the week's edges.
    context: list[PlannedShift] = []
    for k in range(-2, 3):
        ws = week_start + timedelta(weeks=k)
        for s in (week if k == 0 else load_week(ws)).shifts:
            context.append(_plan_shift(s, ws, emp_by_id, role_rates, settings))
    this_week = sorted((p for p in context if p.week_start == week_start),
                       key=lambda p: (p.start, p.name))
    for p in this_week:
        p.changed = p.id in changed_ids
    assigned = [p for p in context if not p.is_open]

    # Blocking conflicts.
    by_emp: dict[str, list[PlannedShift]] = {}
    for p in assigned:
        by_emp.setdefault(p.shift.employee_id, []).append(p)
    for p in this_week:
        if p.is_open:
            continue
        if p.employee is None:
            p.blocking.append("Employee not found")
            continue
        if not p.employee.active:
            p.blocking.append(f"{p.employee.name} is inactive")
        if holds_role(p.employee, p.shift.department, p.shift.role_title) is None:
            p.blocking.append(f"{p.employee.name} doesn't hold the "
                              f"{p.shift.role_title} ({p.shift.department}) role")
        for other in by_emp[p.shift.employee_id]:
            if other is not p and other.start < p.end and p.start < other.end:
                p.blocking.append(f"Overlaps their {other.start:%a} {other.label} shift")

    # Holiday hours, then overtime per employee per pay week, chronologically.
    holidays = _holidays_near(week_start)
    hp, ot = settings.holiday_pay, settings.overtime
    if hp.enabled:
        hset = set(holidays)
        for p in context:
            if p.hours > 0:
                p.holiday_hours = (p.paid_hours
                                   * payroll._holiday_overlap_hours(p.start, p.end, hset) / p.hours)
    pw_day, pw_time = settings.pay_week.weekday, parse_hhmm(settings.pay_week.start_time)
    pay_weeks: dict[tuple[str, datetime], list[PlannedShift]] = {}
    for p in assigned:
        key = (p.shift.employee_id, pay_week_start_for(p.start, pw_day, pw_time))
        pay_weeks.setdefault(key, []).append(p)
    for items in pay_weeks.values():
        running = 0.0
        for p in sorted(items, key=lambda p: p.start):
            regular = p.paid_hours - p.holiday_hours
            if ot.enabled:
                p.overtime_hours = regular - min(regular, max(0.0, ot.weekly_threshold - running))
            running += regular
    for p in context:
        base = p.paid_hours - p.holiday_hours - p.overtime_hours
        p.cost = p.rate * (base + p.overtime_hours * ot.multiplier
                           + p.holiday_hours * hp.premium_multiplier)

    # Time off and availability.
    avail = availability.load_availability()
    time_off = availability.load_time_off()
    for p in this_week:
        if p.is_open or p.employee is None:
            continue
        for t in availability.time_off_overlapping(p.shift.employee_id, p.start, p.end, time_off):
            label = availability.time_off_label(t) + (f" ({t.reason})" if t.reason else "")
            if t.status == "approved":
                p.blocking.append(f"On approved time off: {label}")
            else:
                p.warnings.append(f"Time off requested (pending): {label}")
        why = availability.outside_availability(avail.get(p.shift.employee_id), p.start, p.end)
        if why:
            p.warnings.append(why)

    # ESA warnings and notes on this week's shifts.
    intervals: dict[str, list[tuple[datetime, datetime, str]]] = {}
    for p in assigned:
        if p.end > p.start:
            intervals.setdefault(p.shift.employee_id, []).append((p.start, p.end, p.id))
    ws_dt = datetime.combine(week_start, time(0))
    rest = payroll.rest_period_flags(intervals, ws_dt, ws_dt + timedelta(days=7),
                                     settings, datetime.max)
    for p in this_week:
        if p.hours > payroll.EATING_PERIOD_HOURS and p.shift.break_minutes == 0:
            p.warnings.append("Over 5h with no eating period planned")
        if p.employee is not None and not p.is_open:
            if p.rate > 0:
                minimum = settings.min_wage.rate_on(p.start.date(), student=p.employee.student)
                if p.rate < minimum:
                    p.warnings.append(f"Rate ${p.rate:.2f} is below minimum wage (${minimum:.2f})")
            else:
                p.notes.append("No pay rate entered")
        if p.overtime_hours > 0.005:
            p.warnings.append(f"{p.overtime_hours:.1f}h overtime")
        p.warnings.extend(rest.get(p.id, []))
        if 0 < p.hours < payroll.SHORT_SHIFT_HOURS:
            p.notes.append("Under 3h (three-hour rule may apply)")
        hday = holidays.get(p.start.date())
        if hday:
            p.notes.append(f"{hday}: public holiday" + (", premium pay" if hp.enabled else ""))

    # Rows: every active employee with a role, plus anyone else scheduled.
    days = [week_start + timedelta(days=i) for i in range(7)]
    scheduled_ids = {p.shift.employee_id for p in this_week if not p.is_open}
    rows: list[EmployeeRow] = []
    for e in employees:
        if not ((e.active and e.roles) or e.id in scheduled_ids):
            continue
        depts = sorted({r.department for r in e.roles}, key=str.lower)
        rows.append(EmployeeRow(
            employee=e,
            department=e.roles[0].department if e.roles else "(no role)",
            departments=depts, shifts_by_day={d: [] for d in days},
        ))
    row_by_id = {r.employee.id: r for r in rows}
    for p in this_week:
        if p.is_open or p.shift.employee_id not in row_by_id:
            continue
        row = row_by_id[p.shift.employee_id]
        row.shifts_by_day[p.start.date()].append(p)
        row.hours += p.paid_hours
        row.overtime_hours += p.overtime_hours
        if p.shift.department not in row.departments:
            row.departments.append(p.shift.department)
    for (emp_id, pw_start), items in pay_weeks.items():
        row = row_by_id.get(emp_id)
        total = sum(p.paid_hours for p in items)
        if (row and row.employee.student and total > payroll.STUDENT_WEEKLY_HOURS
                and any(p.week_start == week_start for p in items)):
            row.warnings.append(f"Student: {total:.1f}h in the pay week of "
                                f"{pw_start:%b} {pw_start.day} (over 28h)")
    for row in rows:
        a = avail.get(row.employee.id)
        if a and a.max_hours is not None and row.hours > a.max_hours + 0.005:
            row.warnings.append(f"{row.hours:.1f}h is over their max of {a.max_hours:g}h a week")
    rows.sort(key=lambda r: (r.department.lower(), r.employee.name.lower()))

    # Days: open hours, staffing needs, drawing window, totals, coverage.
    day_hours = hours.days_hours(days, settings)
    plan = staffing.load()
    day_plans = []
    for d in days:
        todays = [p for p in this_week if p.start.date() == d]
        dh = day_hours[d]
        needs = staffing.day_needs(dh, plan)
        staffing.match(needs, todays)
        w0, w1 = _day_window(dh, todays, needs)
        dp = DayPlan(day=d, window_start=w0, window_end=w1, open_label=dh.label,
                     holiday=holidays.get(d), business=dh, needs=needs,
                     gaps=staffing.minimum_gaps(dh, plan, todays))
        dp.hours = sum(p.paid_hours for p in todays)
        dp.cost = sum(p.cost for p in todays)
        dp.open_count = sum(1 for p in todays if p.is_open)
        dp.shift_count = len(todays)
        t = w0
        while t < w1:
            nxt = t + timedelta(hours=1)
            dp.coverage.append(sum(1 for p in this_week
                                   if not p.is_open and p.start < nxt and p.end > t))
            t = nxt
        dp.needed = staffing.needed_per_hour(dh, plan, needs, w0, len(dp.coverage))
        day_plans.append(dp)

    departments = sorted({r.department for r in rows}
                         | {p.shift.department for p in this_week}, key=str.lower)
    return WeekPlan(
        week_start=week_start, week=week, status=week_status(week),
        days=day_plans, shifts=this_week, rows=rows,
        open_shifts=[p for p in this_week if p.is_open],
        departments=departments,
        changed_count=len(changed_ids), removed_count=removed,
        hours=sum(p.paid_hours for p in this_week),
        cost=sum(p.cost for p in this_week),
        overtime_hours=sum(p.overtime_hours for p in this_week),
        budgets=dict(plan.budgets),
    )


# --- Who can take a shift ----------------------------------------------------

@dataclass
class Candidate:
    """An employee who holds a shift's role, with what's in the way."""
    employee: Employee
    rate: float
    week_hours: float               # paid hours already scheduled this week
    blockers: list[str] = field(default_factory=list)   # can't take it
    warnings: list[str] = field(default_factory=list)   # could, but check

    def to_json(self) -> dict:
        return {"id": self.employee.id, "name": self.employee.name,
                "hours": round(self.week_hours, 2), "rate": self.rate,
                "ok": not self.blockers, "blockers": self.blockers, "warnings": self.warnings}


def _new_flags(before: dict[str, list[str]], after: dict[str, list[str]]) -> list[str]:
    """Rest-rule texts in ``after`` that weren't already in ``before``."""
    old = [t for texts in before.values() for t in texts]
    new = []
    for t in (t for texts in after.values() for t in texts):
        if t in old:
            old.remove(t)
        else:
            new.append(t)
    return new


def candidates(department: str, role_title: str, start: datetime, end: datetime,
               break_minutes: int = 0, exclude_id: str = "",
               settings: Optional[Settings] = None,
               employees: Optional[list[Employee]] = None) -> list[Candidate]:
    """Everyone active who holds the role, best first: those who can take the
    shift, by fewest warnings, then fewest hours this week, then lowest rate;
    then those who can't. ``exclude_id`` is the shift being edited."""
    settings = settings or repo.load_settings()
    employees = employees if employees is not None else repo.load_employees()
    wsw = settings.overtime.week_start_weekday
    ws = week_start_for(start, wsw)
    ws_dt = datetime.combine(ws, time(0))
    context = [s for k in range(-2, 3) for s in load_week(ws + timedelta(weeks=k)).shifts
               if s.id != exclude_id and s.employee_id]
    avail = availability.load_availability()
    time_off = availability.load_time_off()
    pw_start = pay_week_start_for(start, settings.pay_week.weekday,
                                  parse_hhmm(settings.pay_week.start_time))
    paid = max(0.0, (end - start).total_seconds() / 3600.0 - break_minutes / 60.0)
    ot = settings.overtime

    out = []
    for e in employees:
        role = holds_role(e, department, role_title) if e.active else None
        if role is None:
            continue
        spans = [(parse_iso(s.start), parse_iso(s.end), s) for s in context if s.employee_id == e.id]
        c = Candidate(employee=e, rate=role.hourly_rate, week_hours=0.0)
        pay_week_hours = 0.0
        for a, b, s in spans:
            hrs = max(0.0, (b - a).total_seconds() / 3600.0 - s.break_minutes / 60.0)
            if ws_dt <= a < ws_dt + timedelta(days=7):
                c.week_hours += hrs
            if pw_start <= a < pw_start + timedelta(days=7):
                pay_week_hours += hrs
            if a < end and start < b:
                c.blockers.append(f"Already working {a:%a} {short_time(a)}–{short_time(b)}")
        for t in availability.time_off_overlapping(e.id, start, end, time_off):
            label = availability.time_off_label(t)
            if t.status == "approved":
                c.blockers.append(f"On time off: {label}")
            else:
                c.warnings.append(f"Time off requested: {label}")
        why = availability.outside_availability(avail.get(e.id), start, end)
        if why:
            c.warnings.append(why)
        if ot.enabled and pay_week_hours + paid > ot.weekly_threshold:
            c.warnings.append(f"{pay_week_hours + paid - ot.weekly_threshold:.1f}h overtime")
        if e.student and pay_week_hours + paid > payroll.STUDENT_WEEKLY_HOURS:
            c.warnings.append(f"Student: {pay_week_hours + paid:.1f}h this week (over 28h)")
        a = avail.get(e.id)
        if a and a.max_hours is not None and c.week_hours + paid > a.max_hours:
            c.warnings.append(f"Over their max of {a.max_hours:g}h a week")
        if 0 < role.hourly_rate < settings.min_wage.rate_on(start.date(), student=e.student):
            c.warnings.append("Rate below minimum wage")
        intervals = [(a_, b_, s.id) for a_, b_, s in spans]
        w0, w1 = ws_dt - timedelta(days=7), ws_dt + timedelta(days=14)
        before = payroll.rest_period_flags({e.id: intervals}, w0, w1, settings, datetime.max)
        after = payroll.rest_period_flags({e.id: intervals + [(start, end, "_new")]},
                                          w0, w1, settings, datetime.max)
        c.warnings.extend(_new_flags(before, after))
        out.append(c)
    out.sort(key=lambda c: (bool(c.blockers), len(c.warnings), c.week_hours, c.rate,
                            c.employee.name.lower()))
    return out


# --- Auto-fill ---------------------------------------------------------------

@dataclass
class AutofillReport:
    assigned: list[tuple[str, str]] = field(default_factory=list)    # (shift label, name)
    left_open: list[tuple[str, str]] = field(default_factory=list)   # (shift label, why)
    needs_added: int = 0

    def message(self) -> str:
        total = len(self.assigned) + len(self.left_open)
        if not total:
            return "There were no open shifts to fill."
        text = f"Assigned {len(self.assigned)} of {total} open shift{'s' if total > 1 else ''}"
        if self.needs_added:
            text += f" ({self.needs_added} created from unfilled staffing needs)"
        if self.left_open:
            text += "; still open: " + "; ".join(f"{label} ({why})" for label, why in self.left_open[:5])
            if len(self.left_open) > 5:
                text += f"; and {len(self.left_open) - 5} more"
        return text + ". Nothing is published until you publish the week."


def autofill(week_start: date, settings: Optional[Settings] = None,
             allow_warnings: bool = False, include_needs: bool = True) -> AutofillReport:
    """Assign the week's open shifts, earliest first, each to the best
    candidate who is free (and, unless ``allow_warnings``, has no warnings).
    Each assignment is saved before the next is chosen, so hours and overlaps
    add up as it goes. A draft; ``undo_autofill`` reverts it."""
    settings = settings or repo.load_settings()
    employees = repo.load_employees()
    wsw = settings.overtime.week_start_weekday
    report = AutofillReport()
    if include_needs:
        report.needs_added = fill_needs(analyze_week(week_start, settings, employees), settings)
    batch = []
    for s in sorted((s for s in load_week(week_start).shifts if s.employee_id is None),
                    key=lambda s: s.start):
        st, en = parse_iso(s.start), parse_iso(s.end)
        label = f"{s.role_title} {st:%a} {short_time(st)}–{short_time(en)}"
        found = candidates(s.department, s.role_title, st, en, s.break_minutes, s.id,
                           settings, employees)
        pick = next((c for c in found if not c.blockers and (allow_warnings or not c.warnings)), None)
        if pick is None:
            if not found:
                why = "no one holds the role"
            elif all(c.blockers for c in found):
                why = "everyone is busy or off"
            else:
                best = next(c for c in found if not c.blockers)
                why = f"best fit {best.employee.name}: {best.warnings[0][0].lower()}{best.warnings[0][1:]}"
            report.left_open.append((label, why))
            continue
        replace_shift(week_start, s.model_copy(update={"employee_id": pick.employee.id}), wsw)
        batch.append({"shift_id": s.id, "employee_id": pick.employee.id})
        report.assigned.append((label, pick.employee.name))

    def remember(w: ScheduleWeek) -> None:
        w.last_autofill = batch
    _update_week(week_start, remember)
    return report


def undo_autofill(week_start: date) -> int:
    """Make the last auto-fill's shifts open again where they're still
    assigned as it left them. Returns how many were reverted."""
    reverted = []

    def change(w: ScheduleWeek) -> None:
        mine = {b["shift_id"]: b["employee_id"] for b in w.last_autofill}
        for s in w.shifts:
            if s.id in mine and s.employee_id == mine[s.id]:
                s.employee_id = None
                reverted.append(s.id)
        w.last_autofill = []
    _update_week(week_start, change)
    return len(reverted)
