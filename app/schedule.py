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

HISTORY: publishing keeps the earlier published versions (``history``), so
staff can see what changed. Every change to a week's draft can be undone and
redone (app/schedule_undo.py, data/schedule_undo.json): _update_week, the one
place schedule.json is written, notes the draft before and after for the
action being recorded.

CHECKS: a week is checked against the same Ontario rules payroll flags after
the fact (payroll.rest_period_flags is shared), plus conflicts that block
publishing: a double-booked employee, an inactive or unknown employee, a
role the employee doesn't hold, or approved time off (app/availability.py).
Pending time off, shifts outside someone's availability and weeks over their
max hours are warnings.

NEEDS: each day is laid out on that date's open hours (app/hours.py: regular
week, season, or holiday/special date) and compared with the staffing needs
(app/staffing.py): which standard shift slots are filled, and where fewer
people than an hourly minimum are on shift. slot_needs counts one date's
slots the same way without the rest (the shift dialog's quick fill). The
admin home's "Coming up" card (app/coming_up.py) reports the next 7 days'
open shifts, conflicts, unfilled needs and minimums not met from this same
analysis.

Who can work a shift, and auto-fill, are in app/assign.py; changes that
reach across weeks (an employee leaving or renamed, published conflicts,
drag/swap/bulk edits) are in app/schedule_changes.py; pasting copied or cut
shifts and copying a day to other days are in app/schedule_copy.py. Copy
forward and copying a week into chosen weeks (the month view) are
copy_week_forward and copy_week_to. Copy forward, copying a week,
templates, paste and copy a day share one check of whether a copied shift
can keep its person (Bookings).

COST: an estimate of wages before vacation pay. Paid hours (minus the planned
break) at the employee's current role rate; weekly overtime allocated
chronologically per pay week, as payroll does; public holiday hours at premium
pay, outside the overtime count; a shift under three hours is costed as
three (the ESA three-hour rule). Open shifts are priced at the lowest current
rate of anyone who holds the role, else the minimum wage. The full labour
cost adds vacation pay and the employer costs % (Staffing needs page), and
is what department budgets are compared with.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
from typing import Callable, Iterable, Optional

from . import (
    availability, employment, hours, paths, payroll, repo, schedule_undo, staffing, storage, versions,
)
from .models import (
    Employee, Role, ScheduledShift, ScheduleTemplate, ScheduleWeek, Settings, TemplateShift,
)
from .timeutil import (
    elapsed_hours, now_local, parse_hhmm, parse_iso, pay_week_start_for, to_iso, week_start_for,
)

# Longest shift the editor accepts.
MAX_SHIFT_HOURS = 24.0
# How far "repeat weekly", "copy forward" and "apply template" may reach.
MAX_REPEAT_WEEKS = 53
MAX_FILL_WEEKS = 26

# What to do with a target week that already has shifts (copy / template).
FILL_MODES = ("skip", "add", "replace")
# Earlier published versions kept per week.
PUBLISH_HISTORY = 10
# A shift more than this far outside the day's open hours gets a note.
OUTSIDE_HOURS_SLACK = timedelta(hours=2)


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
    """Atomic read-modify-write of one week's schedule.json, the one place it
    is written. Inside schedule_undo.recording(), the week's draft shifts
    before the first change and after the latest are noted for Undo."""
    rec = schedule_undo.active()

    def mutator(current: dict) -> dict:
        week = ScheduleWeek(**current)
        if rec is not None and rec.wants_before(week_start):
            rec.note_before(week_start, week.shifts)
        change(week)
        return week.model_dump()

    with storage.locked():
        week = ScheduleWeek(**storage.update_json(
            paths.schedule_file(week_start), default={}, mutator=mutator))
        if rec is not None:
            rec.note_after(week_start, week.shifts)
    return week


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
        # Add to the new week before removing from the old, under one lock
        # hold: a crash in between leaves a duplicate, never a lost shift.
        with storage.locked():
            add_shifts([shift], wsw)
            remove_shifts(old_week, {shift.id})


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

def _archive_published(w: ScheduleWeek) -> None:
    """Keep the current published version in the week's history."""
    if w.published_shifts is not None:
        w.history.append({"published_at": w.published_at,
                          "shifts": [s.model_dump() for s in w.published_shifts]})
        w.history = w.history[-PUBLISH_HISTORY:]


def publish(week_start: date) -> ScheduleWeek:
    """Freeze the current draft as what the kiosk shows."""
    stamp = to_iso(now_local())

    def change(w: ScheduleWeek) -> None:
        _archive_published(w)
        w.published_at = stamp
        w.published_shifts = [s.model_copy() for s in w.shifts]
    return _update_week(week_start, change)


def unpublish(week_start: date) -> ScheduleWeek:
    """Hide the week from the kiosk again. The draft is kept, and the
    published version goes into the history."""
    def change(w: ScheduleWeek) -> None:
        _archive_published(w)
        w.published_at = None
        w.published_shifts = None
    return _update_week(week_start, change)


def previous_published(week: ScheduleWeek) -> Optional[list[ScheduledShift]]:
    """The version published before the current one, if any."""
    if not week.history:
        return None
    return [ScheduledShift(**s) for s in week.history[-1]["shifts"]]


def compare_versions(old: list[ScheduledShift], new: list[ScheduledShift]
                     ) -> tuple[set[str], set[str], list[ScheduledShift]]:
    """(ids added in ``new``, ids changed, shifts removed) between versions."""
    before = {s.id: s for s in old}
    after_ids = {s.id for s in new}
    added = {s.id for s in new if s.id not in before}
    changed = {s.id for s in new if s.id in before and before[s.id] != s}
    removed = [s for s in old if s.id not in after_ids]
    return added, changed, removed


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


def week_version(week: ScheduleWeek) -> str:
    """The version the API's week actions are made from: the draft and what's
    published. Absences, history and Undo don't count."""
    return versions.of({"shifts": week.shifts, "published_shifts": week.published_shifts,
                        "published_at": week.published_at})


def effective_shifts(week: ScheduleWeek) -> list[ScheduledShift]:
    """What staff were told: the published version if there is one, else the
    draft. Used to compare the schedule with the shifts actually worked."""
    return week.published_shifts if week.published_shifts is not None else week.shifts


def published_on(day: date, wsw: int) -> list[ScheduledShift]:
    """Published shifts that start on ``day``, earliest first (for the kiosk)."""
    shifts = load_week(week_start_for(day, wsw)).published_shifts or []
    return sorted((s for s in shifts if parse_iso(s.start).date() == day),
                  key=lambda s: s.start)


# --- Copy forward, copy a week, templates -------------------------------------

@dataclass
class FillReport:
    """What a copy-forward, a week copy or a template application did."""
    created: int = 0
    weeks: list[date] = field(default_factory=list)
    skipped_weeks: list[date] = field(default_factory=list)
    # Shifts whose employee couldn't be kept (see Bookings: inactive, not
    # employed that day, no longer holds the role, already busy then, or on
    # approved time off), saved as open shifts.
    opened: int = 0
    unable: list[str] = field(default_factory=list)     # whose they were (an id per shift)
    # Draft shifts that mode "replace" took out of the weeks copied into.
    replaced: int = 0

    def message(self, names: Optional[schedule_undo.Names] = None) -> str:
        """"Added 6 shifts to 2 weeks; 2 left open (Ana and Ben can't work
        them); skipped weeks that already had shifts: Nov 22." (with
        ``names``, the people are named, as paste and copy a day do)."""
        parts = [f"Added {self.created} shift{'s' if self.created != 1 else ''} "
                 f"to {len(self.weeks)} week{'s' if len(self.weeks) != 1 else ''}"]
        if self.opened:
            parts.append(schedule_undo.left_open(self.opened, self.unable, names))
        if self.skipped_weeks:
            days = ", ".join(f"{d:%b} {d.day}" for d in self.skipped_weeks)
            parts.append(f"skipped weeks that already had shifts: {days}")
        return "; ".join(parts) + "."


class Bookings:
    """Who is on shift when, to decide whether a copied shift can keep its
    person (copy forward, copying a week, templates, paste, copy a day). They
    keep it only if they're active, employed that day, hold its role, aren't
    already on shift then and aren't on approved time off; otherwise it
    becomes an open shift. Each shift a person keeps counts as busy for the
    next one checked."""

    def __init__(self, employees: dict[str, Employee], shifts: Iterable[ScheduledShift] = ()):
        self.employees = employees
        self.time_off = [t for t in availability.load_time_off() if t.status == "approved"]
        self.busy: dict[str, list[ScheduledShift]] = {}
        for s in shifts:
            self.book(s)

    def book(self, s: ScheduledShift) -> None:
        """Count ``s`` as time its person is on shift."""
        if s.employee_id:
            self.busy.setdefault(s.employee_id, []).append(s)

    def can_take(self, s: ScheduledShift) -> bool:
        """Whether the shift's person can work it (see the class)."""
        emp = self.employees.get(s.employee_id) if s.employee_id else None
        if emp is None or not emp.active or holds_role(emp, s.department, s.role_title) is None:
            return False
        start, end = parse_iso(s.start), parse_iso(s.end)
        return not (employment.not_employed_on(emp, start.date())
                    or any(_overlaps(s, b) for b in self.busy.get(emp.id, []))
                    or availability.time_off_overlapping(emp.id, start, end, self.time_off))

    def place(self, s: ScheduledShift) -> bool:
        """Keep the shift's person if they can take it (and count them busy
        then), else make it an open shift. False when it was made open; an
        open shift stays open and gives True."""
        if not s.employee_id:
            return True
        if self.can_take(s):
            self.book(s)
            return True
        s.employee_id = None
        return False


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
    bookings = Bookings(employees, current.shifts if mode != "replace" else ())
    for s in planned:
        if not s.employee_id:
            continue
        person = s.employee_id
        if not keep_employees:
            s.employee_id = None
        elif not bookings.place(s):
            report.opened += 1
            report.unable.append(person)

    def change(w: ScheduleWeek) -> None:
        if mode == "replace":
            report.replaced += len(w.shifts)
            w.shifts = []
        w.shifts.extend(planned)
    _update_week(target, change)
    report.created += len(planned)
    report.weeks.append(target)


def copy_week_to(source: date, targets: Iterable[date], keep_employees: bool, mode: str,
                 employees: list[Employee]) -> FillReport:
    """Copy the source week's draft into each of ``targets`` (week starts, in
    that order; repeats and the source itself are skipped). Each shift moves
    by the days between the two week starts, so it lands on the same weekday
    and time. See _fill_week for ``mode`` and who keeps their shift."""
    report = FillReport()
    by_id = {e.id: e for e in employees}
    src = load_week(source).shifts
    done: set[date] = {source}
    for target in targets:
        if target in done:
            continue
        done.add(target)
        offset = target - source
        planned = [s.model_copy(update={
            "id": repo.new_id(), "series_id": None,
            "start": to_iso(parse_iso(s.start) + offset),
            "end": to_iso(parse_iso(s.end) + offset),
        }) for s in src]
        _fill_week(target, planned, mode, keep_employees, by_id, report)
    return report


def copy_week_forward(source: date, count: int, keep_employees: bool, mode: str,
                      employees: list[Employee]) -> FillReport:
    """Copy the source week's draft into each of the next ``count`` weeks."""
    return copy_week_to(source, [source + timedelta(weeks=k) for k in range(1, count + 1)],
                        keep_employees, mode, employees)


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
            break_minutes=s.break_minutes, break_at=s.break_at, note=s.note,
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


def _template_shifts(template: ScheduleTemplate, week: date) -> list[ScheduledShift]:
    planned = []
    for t in template.shifts:
        start, end = build_times(week + timedelta(days=t.day), t.start, t.end)
        planned.append(ScheduledShift(
            id=repo.new_id(), employee_id=t.employee_id,
            department=t.department, role_title=t.role_title,
            start=to_iso(start), end=to_iso(end),
            break_minutes=t.break_minutes, break_at=t.break_at, note=t.note,
        ))
    return planned


def apply_template(template: ScheduleTemplate, first_week: date, count: int, every: int,
                   keep_employees: bool, mode: str, employees: list[Employee]) -> FillReport:
    """Lay the template onto ``count`` weeks starting at ``first_week``, every
    ``every`` weeks (2 = alternate weeks)."""
    report = FillReport()
    by_id = {e.id: e for e in employees}
    for i in range(count):
        target = first_week + timedelta(weeks=i * every)
        _fill_week(target, _template_shifts(template, target), mode, keep_employees, by_id, report)
    return report


def apply_rotation(templates: list[ScheduleTemplate], first_week: date, count: int,
                   keep_employees: bool, mode: str, employees: list[Employee]) -> FillReport:
    """A rotation: week 1 gets the first template, week 2 the second, ...,
    then round again, for ``count`` weeks (e.g. A/B weeks)."""
    report = FillReport()
    by_id = {e.id: e for e in employees}
    for i in range(count):
        target = first_week + timedelta(weeks=i)
        t = templates[i % len(templates)]
        _fill_week(target, _template_shifts(t, target), mode, keep_employees, by_id, report)
    return report


def save_template(template: ScheduleTemplate) -> None:
    """Replace a template (by id) with an edited copy."""
    def mutator(current: list[dict]) -> list[dict]:
        return [template.model_dump() if t.get("id") == template.id else t for t in current]
    storage.update_json(paths.schedule_templates_file(), default=[], mutator=mutator)


def fill_needs(wp: "WeekPlan", settings: Settings, day: Optional[date] = None) -> int:
    """Add an open shift for every unfilled place in the week's staffing needs
    (or one day's). Returns how many were added."""
    new = []
    for d in wp.days:
        if day is not None and d.day != day:
            continue
        for n in d.needs:
            hours_long = elapsed_hours(n.start, n.end)
            new += [ScheduledShift(
                id=repo.new_id(), department=n.slot.department, role_title=n.slot.role_title,
                start=to_iso(n.start), end=to_iso(n.end), note=n.slot.note,
                break_minutes=default_break_minutes(hours_long, settings),
            ) for _ in range(n.missing)]
    add_shifts(new, settings.overtime.week_start_weekday)
    return len(new)


# --- Breaks --------------------------------------------------------------------

def break_window(s: ScheduledShift) -> Optional[tuple[datetime, datetime]]:
    """When a shift's planned break is, or None if it isn't placed yet (or
    no longer fits inside the shift after its times changed)."""
    if not s.break_minutes or s.break_at is None or s.break_at < 0:
        return None
    b0 = parse_iso(s.start) + timedelta(minutes=s.break_at)
    b1 = b0 + timedelta(minutes=s.break_minutes)
    return (b0, b1) if b1 <= parse_iso(s.end) else None


BREAK_STEP = timedelta(minutes=15)
BREAK_EDGE_MINUTES = 60          # not in a shift's first or last hour
BREAK_MAX_WORK_MINUTES = 300     # ESA: an eating period at least every 5 hours


@dataclass
class BreakReport:
    placed: int = 0
    # Breaks that couldn't avoid leaving a role under its staffing minimum.
    short: list[str] = field(default_factory=list)

    def message(self) -> str:
        if not self.placed:
            return "No breaks to plan: no shift with an unpaid break needs a time."
        text = f"Planned {self.placed} break{'s' if self.placed != 1 else ''}"
        if not self.short:
            return text + " without leaving anyone short. Nothing is published until you publish the week."
        text += "; these leave a role under its minimum whenever they go: " + "; ".join(self.short[:5])
        if len(self.short) > 5:
            text += f"; and {len(self.short) - 5} more"
        return text + ". Add someone or shorten the minimum."


def break_options(p: "PlannedShift") -> list[int]:
    """Where a shift's break may start, in minutes after its start, on the
    quarter hour: not in the first or last hour, and with no more than five
    hours worked before or after it if the shift allows that. A shift too
    short for both gets its middle."""
    length = int((p.end - p.start).total_seconds() // 60)
    free = length - p.shift.break_minutes
    if free <= 0:
        return []
    lo = max(BREAK_EDGE_MINUTES, free - BREAK_MAX_WORK_MINUTES)
    hi = min(BREAK_MAX_WORK_MINUTES, free - BREAK_EDGE_MINUTES)
    if lo > hi:
        lo = hi = free // 2
    quarter = [m for m in range(lo, hi + 1) if (p.start + timedelta(minutes=m)).minute % 15 == 0]
    return quarter or [lo]


def place_breaks(week_start: date, settings: Optional[Settings] = None,
                 day: Optional[date] = None, replace: bool = True) -> BreakReport:
    """Plan when each shift's unpaid break starts (the week, or one day), so
    roles stay at their staffing minimums. One shift at a time, those with
    the fewest choices first, each break goes where it leaves the fewest
    15-minute steps under a minimum, then overlaps the fewest same-role
    breaks, then falls in the quietest time by the staffing slots, then sits
    nearest the middle of the shift. ``replace`` False keeps breaks already
    planned. A draft change, which Undo can take back."""
    settings = settings or repo.load_settings()
    employees = repo.load_employees()
    wp = analyze_week(week_start, settings, employees)
    plan = staffing.load()
    emp_by_id = {e.id: e for e in employees}
    role_rates = _lowest_role_rates(employees)
    # Shifts from the weeks either side still count as on the floor.
    nearby = list(wp.shifts) + [
        _plan_shift(s, ws, emp_by_id, role_rates, settings)
        for ws in (week_start - timedelta(weeks=1), week_start + timedelta(weeks=1))
        for s in load_week(ws).shifts]

    def role(p) -> tuple[str, str]:
        return p.shift.department.casefold(), p.shift.role_title.casefold()

    todo = [p for p in wp.shifts
            if p.shift.break_minutes > 0 and (day is None or p.start.date() == day)
            and (replace or p.break_span is None)]
    for p in todo:
        p.shift.break_at = None          # placed afresh below
    by_day = {d.day: d for d in wp.days}
    options = {p.id: break_options(p) for p in todo}
    report = BreakReport()
    for p in sorted(todo, key=lambda p: (len(options[p.id]), p.start)):
        dp = by_day[p.start.date()]
        mins = []
        for m in plan.minimums:
            times = staffing.need_times(m, dp.business) if m.counts[dp.business.staff_like] else None
            if times and (m.department.casefold(), m.role_title.casefold()) == role(p):
                mins.append((*times, m.counts[dp.business.staff_like]))
        busy = [(n.start, n.end, n.count) for n in dp.needs
                if (n.slot.department.casefold(), n.slot.role_title.casefold()) == role(p)]
        peers = [q for q in nearby if q is not p and not q.is_open and role(q) == role(p)
                 and q.start < p.end and p.start < q.end]

        def score(m: int) -> tuple:
            b0 = p.start + timedelta(minutes=m)
            b1 = b0 + timedelta(minutes=p.shift.break_minutes)
            short = overlap = rush = 0
            t = b0
            while t < b1:
                t1 = min(t + BREAK_STEP, b1)
                need = max((c for s, e, c in mins if s <= t < e), default=0)
                others = sum(1 for q in peers if q.working(t, t1))
                if not p.is_open and others < need:
                    short += 1
                overlap += sum(1 for q in peers if q.break_span
                               and q.break_span[0] < t1 and t < q.break_span[1])
                rush += sum(c for s, e, c in busy if s <= t < e)
                t = t1
            middle = abs(m - (int((p.end - p.start).total_seconds() // 60)
                              - p.shift.break_minutes) / 2)
            return short, overlap, rush, middle

        if not options[p.id]:
            continue
        best = min(options[p.id], key=score)
        p.shift.break_at = best
        report.placed += 1
        if score(best)[0]:
            report.short.append(f"{p.name}, {p.shift.role_title} {p.start:%a} {p.label}")

    if report.placed:
        placed = {p.id: p.shift.break_at for p in todo}

        def change(w: ScheduleWeek) -> None:
            for s in w.shifts:
                if s.id in placed:
                    s.break_at = placed[s.id]
        _update_week(week_start, change)
    return report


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
    full_cost: float = 0.0          # cost + vacation pay + employer costs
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

    @property
    def break_span(self) -> Optional[tuple[datetime, datetime]]:
        """See break_window."""
        return break_window(self.shift)

    @property
    def break_label(self) -> str:
        """"break 2:30p–3p", or "" when no break time is planned."""
        b = self.break_span
        return f"break {short_time(b[0])}–{short_time(b[1])}" if b else ""

    def working(self, t0: datetime, t1: datetime) -> bool:
        """On shift and not on break for the whole of [t0, t1)."""
        if not (self.start <= t0 and self.end >= t1):
            return False
        b = self.break_span
        return not (b and b[0] < t1 and t0 < b[1])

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
            "break_time": self.break_span[0].strftime("%H:%M") if self.break_span else "",
            "series": bool(s.series_id), "name": self.name,
            "version": versions.of(s),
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
    open_label: str                 # "11a–11p", "Closed" or "Hours not set" (see app/hours.py)
    holiday: Optional[str]
    business: Optional["hours.DayHours"] = None   # the date's resolved open hours
    hours: float = 0.0
    cost: float = 0.0
    open_count: int = 0
    shift_count: int = 0
    coverage: list[int] = field(default_factory=list)  # people on shift, per hour
    needed: list[int] = field(default_factory=list)    # people needed, per hour
    needs: list["staffing.DayNeed"] = field(default_factory=list)
    min_gaps: list["staffing.Gap"] = field(default_factory=list)   # hourly minimums not met

    @property
    def gaps(self) -> list[str]:
        """The warnings for the hourly minimums not met."""
        return [g.text for g in self.min_gaps]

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
    full_cost: float = 0.0
    overtime_hours: float = 0.0
    budgets: dict[str, float] = field(default_factory=dict)   # department -> weekly $

    @property
    def cost_by_department(self) -> dict[str, float]:
        """Full labour cost per department (what budgets are compared with)."""
        out: dict[str, float] = {}
        for p in self.shifts:
            out[p.shift.department] = out.get(p.shift.department, 0.0) + p.full_cost
        return out

    @property
    def budget_lines(self) -> list[tuple[str, float, float]]:
        """(department, est. full cost, budget) for departments with a budget."""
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
    def has_breaks(self) -> bool:
        return any(p.shift.break_minutes for p in self.shifts)

    @property
    def unplanned_breaks(self) -> int:
        """Shifts with an unpaid break that has no time planned yet."""
        return sum(1 for p in self.shifts if p.shift.break_minutes and p.break_span is None)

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

    def hide_pay(self) -> None:
        """Strip rates, costs, budgets and the warnings that quote them, for a
        manager's view (hours only). Call it after the analysis is done."""
        self.cost = self.full_cost = 0.0
        self.budgets = {}
        for p in self.shifts:
            p.rate = p.cost = p.full_cost = 0.0
            p.warnings = [t for t in p.warnings if not _quotes_pay(t)]
            p.notes = [t for t in p.notes if not _quotes_pay(t)]
        for r in self.rows:
            r.warnings = [t for t in r.warnings if not _quotes_pay(t)]
        for d in self.days:
            d.cost = 0.0


def _quotes_pay(text: str) -> bool:
    """A warning or note about a pay rate ("Rate $15.00 is below minimum
    wage", "No pay rate entered")."""
    return "$" in text or text == "No pay rate entered"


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
    hours = max(0.0, elapsed_hours(start, end))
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


def _near_day(shifts: list[PlannedShift], d: date) -> list[PlannedShift]:
    """The shifts that can fill ``d``'s staffing needs: those running that
    day or starting the next (a slot after midnight)."""
    day0 = datetime.combine(d, time(0))
    return [p for p in shifts if p.start < day0 + timedelta(days=2) and p.end > day0]


def slot_needs(day: date, settings: Optional[Settings] = None,
               employees: Optional[list[Employee]] = None) -> list["staffing.DayNeed"]:
    """``day``'s staffing slots and how the draft fills them, as the week and
    day pages count them (analyze_week): the week's earlier days are matched
    first, since one shift fills only one place. A date set to Closed, or a
    slot tied to opening or closing on a day with no hours, has none."""
    settings = settings or repo.load_settings()
    employees = employees if employees is not None else repo.load_employees()
    emp_by_id = {e.id: e for e in employees}
    ws = week_start_for(day, settings.overtime.week_start_weekday)
    # The week either side too: an overnight shift from the day before, or
    # one after midnight, can be in another week's file.
    context = [_plan_shift(s, w, emp_by_id, {}, settings)
               for w in (ws - timedelta(weeks=1), ws, ws + timedelta(weeks=1))
               for s in load_week(w).shifts]
    days = [ws + timedelta(days=i) for i in range((day - ws).days + 1)]
    day_hours = hours.days_hours(days, settings)
    plan = staffing.load()
    used: set[str] = set()
    needs: list[staffing.DayNeed] = []
    for d in days:
        needs = staffing.day_needs(day_hours[d], plan)
        staffing.match(needs, _near_day(context, d), used)
    return needs


def analyze_week(week_start: date, settings: Optional[Settings] = None,
                 employees: Optional[list[Employee]] = None) -> WeekPlan:
    """Load a week's draft and work out hours, cost and every issue."""
    settings = settings or repo.load_settings()
    employees = employees if employees is not None else repo.load_employees()
    emp_by_id = {e.id: e for e in employees}
    role_rates = _lowest_role_rates(employees)
    week = load_week(week_start)
    changed_ids, removed = changes_since_published(week)
    days = [week_start + timedelta(days=i) for i in range(7)]
    day_hours = hours.days_hours(days, settings)
    plan = staffing.load()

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
        why = employment.not_employed_on(p.employee, p.start.date())
        if why:
            (p.blocking if why.startswith("After") else p.warnings).append(why)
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
    employer = 1 + plan.employer_cost_percent / 100.0
    for p in context:
        base = p.paid_hours - p.holiday_hours - p.overtime_hours
        # Three-hour rule: a shift under 3h is costed as 3h.
        top_up = (max(0.0, payroll.SHORT_SHIFT_HOURS - p.paid_hours)
                  if 0 < p.hours < payroll.SHORT_SHIFT_HOURS else 0.0)
        p.cost = p.rate * (base + top_up + p.overtime_hours * ot.multiplier
                           + p.holiday_hours * hp.premium_multiplier)
        vacation = p.employee.vacation_pay_percent if p.employee else 4.0
        p.full_cost = p.cost * (1 + vacation / 100.0) * employer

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
    holders = {(r.department.casefold(), r.title.casefold())
               for e in employees if e.active for r in e.roles}
    for p in this_week:
        dh = day_hours[p.start.date()]
        if dh.closed_by_date:
            p.warnings.append(f"The business is closed {p.start:%a %b} {p.start.day} ({dh.source})")
        elif dh.unset:
            pass  # no open hours entered yet: nothing to compare with
        elif not dh.is_open:
            p.notes.append(f"Outside open hours ({dh.source}: closed that day)")
        elif p.start < dh.open - OUTSIDE_HOURS_SLACK or p.end > dh.close + OUTSIDE_HOURS_SLACK:
            p.notes.append(f"Over 2h outside open hours ({dh.label})")
        if p.is_open and (p.shift.department.casefold(), p.shift.role_title.casefold()) not in holders:
            p.warnings.append("No active employee holds this role")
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
            p.notes.append("Under 3h: costed as 3h (three-hour rule may apply)")
        if p.shift.break_minutes and p.shift.break_at is not None and p.break_span is None:
            p.notes.append("The planned break no longer fits the shift: plan breaks again")
        hday = holidays.get(p.start.date())
        if hday:
            p.notes.append(f"{hday}: public holiday" + (", premium pay" if hp.enabled else ""))

    # Rows: every active employee with a role, plus anyone else scheduled.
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
        if (row and not row.employee.excess_hours_agreement
                and total > payroll.ESA_WEEKLY_HOURS + 0.005
                and any(p.week_start == week_start for p in items)):
            row.warnings.append(f"{total:.1f}h in the pay week of {pw_start:%b} {pw_start.day}: "
                                "over 48h needs their written excess hours agreement")
    for row in rows:
        a = avail.get(row.employee.id)
        if a and a.max_hours is not None and row.hours > a.max_hours + 0.005:
            row.warnings.append(f"{row.hours:.1f}h is over their max of {a.max_hours:g}h a week")
    rows.sort(key=lambda r: (r.department.lower(), r.employee.name.lower()))

    # Days: open hours, staffing needs, drawing window, totals, coverage.
    # Needs are checked against every shift near the day, not only those
    # starting on it: a slot after midnight (closing at 2a, cleaning from
    # midnight) is filled by a shift starting the next date, which can be
    # in next week's file.
    day_plans = []
    used: set[str] = set()
    for d in days:
        todays = [p for p in this_week if p.start.date() == d]
        nearby = _near_day(context, d)
        dh = day_hours[d]
        needs = staffing.day_needs(dh, plan)
        staffing.match(needs, nearby, used)
        w0, w1 = _day_window(dh, todays, needs)
        dp = DayPlan(day=d, window_start=w0, window_end=w1, open_label=dh.label,
                     holiday=holidays.get(d), business=dh, needs=needs,
                     min_gaps=staffing.minimum_gaps(dh, plan, nearby))
        dp.hours = sum(p.paid_hours for p in todays)
        dp.cost = sum(p.cost for p in todays)
        dp.open_count = sum(1 for p in todays if p.is_open)
        dp.shift_count = len(todays)
        t = w0
        while t < w1:
            nxt = t + timedelta(hours=1)
            dp.coverage.append(sum(1 for p in nearby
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
        full_cost=sum(p.full_cost for p in this_week),
        overtime_hours=sum(p.overtime_hours for p in this_week),
        budgets=dict(plan.budgets),
    )
