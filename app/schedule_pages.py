"""
What the schedule's screens show, for the web pages (routes/schedule.py) and
the iPad and Mac app (api/schedule.py) alike: a week, a day, a month, the
overview, a week's published versions, the printed week, and who can work a
shift. Everything that changes the schedule is in app/schedule_actions.py.

``show_pay`` False is a manager looking: hours, but no rates, costs or
budgets, and no warning that gives one away.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Optional

from . import assign, attendance, availability, hours, repo, schedule, schedule_changes
from .models import Employee, ScheduledShift, ScheduleWeek, Settings, TimeOff
from .schedule import DayPlan, PlannedShift, WeekPlan, short_time
from .timeutil import elapsed_hours, now_local, parse_iso, week_start_for

# A week of the month view can be copied into the other weeks shown and this
# many weeks after them.
MONTH_COPY_AHEAD = 8
# How many weeks the overview covers.
OVERVIEW_WEEKS = 8


# --- A week, a day and a month ---------------------------------------------------

def week(week_start: date, settings: Settings, employees: list[Employee],
         show_pay: bool) -> WeekPlan:
    wp = schedule.analyze_week(week_start, settings, employees)
    if not show_pay:
        wp.hide_pay()
    return wp


def day(on: date, settings: Settings, employees: list[Employee],
        show_pay: bool) -> tuple[WeekPlan, DayPlan, list[PlannedShift]]:
    """The week a day is in, the day, and its shifts in the timeline's order.
    The day has an hour more on each side, to drag a shift a little past the
    usual hours."""
    wp = week(week_start_for(on, settings.overtime.week_start_weekday), settings, employees,
              show_pay)
    dp = next(d for d in wp.days if d.day == on)
    dp.window_start -= timedelta(hours=1)
    dp.window_end += timedelta(hours=1)
    dp.coverage = [0] + dp.coverage + [0]
    dp.needed = [0] + dp.needed + [0]
    shifts = sorted(wp.day_shifts(on), key=lambda p: (p.is_open, p.shift.department.lower(),
                                                      p.start, p.name.lower()))
    return wp, dp, shifts


@dataclass
class Month:
    first: date
    prev: date
    next: date
    # Every week with a day of the month in it.
    weeks: list[WeekPlan]
    # The weeks a week can be copied into, each with how many draft shifts it
    # has: the ones shown, then MONTH_COPY_AHEAD more.
    copy_weeks: list[tuple[date, int]]

    @property
    def _days(self) -> list[DayPlan]:
        return [d for wp in self.weeks for d in wp.days if d.day.month == self.first.month]

    @property
    def shown(self) -> list[date]:
        return [wp.week_start for wp in self.weeks]

    # These count the month's own days only.
    @property
    def hours(self) -> float:
        return sum(d.hours for d in self._days)

    @property
    def cost(self) -> float:
        return sum(d.cost for d in self._days)

    @property
    def open_count(self) -> int:
        return sum(d.open_count for d in self._days)


def month(first: date, settings: Settings, employees: list[Employee], show_pay: bool) -> Month:
    """The month that starts on ``first``."""
    nxt = (first + timedelta(days=32)).replace(day=1)
    shown, ws = [], week_start_for(first, settings.overtime.week_start_weekday)
    while ws < nxt:
        shown.append(ws)
        ws += timedelta(weeks=1)
    weeks = [week(w, settings, employees, show_pay) for w in shown]
    later = [shown[-1] + timedelta(weeks=k) for k in range(1, MONTH_COPY_AHEAD + 1)]
    return Month(first=first, prev=(first - timedelta(days=1)).replace(day=1), next=nxt,
                 weeks=weeks,
                 copy_weeks=[(wp.week_start, len(wp.shifts)) for wp in weeks]
                 + [(w, len(schedule.load_week(w).shifts)) for w in later])


# --- The overview ------------------------------------------------------------------

@dataclass
class PendingTimeOff:
    time_off: TimeOff
    name: str
    label: str


@dataclass
class Overview:
    this_week: date
    weeks: list[WeekPlan]
    # Time off to approve or deny that falls in those weeks.
    pending: list[PendingTimeOff]
    # Published shifts that no longer work (schedule_changes).
    conflicts: list[dict]
    # This week so far.
    late: int
    no_shows: int


def overview(show_pay: bool) -> Overview:
    """The next weeks at a glance, plus what needs attention now."""
    settings, employees = repo.load_settings(), repo.load_employees()
    today = now_local().date()
    this_week = week_start_for(today, settings.overtime.week_start_weekday)
    weeks = [week(this_week + timedelta(weeks=k), settings, employees, show_pay)
             for k in range(OVERVIEW_WEEKS)]
    names = repo.display_names(employees)
    horizon = (this_week + timedelta(weeks=OVERVIEW_WEEKS)).isoformat()
    so_far = [it.status for it in attendance.week_attendance(this_week, settings, employees)]
    return Overview(
        this_week=this_week, weeks=weeks,
        pending=[PendingTimeOff(t, names.get(t.employee_id, "(unknown)"),
                                availability.time_off_label(t))
                 for t in availability.load_time_off()
                 if t.status == "pending" and today.isoformat() <= t.end and t.start < horizon],
        conflicts=schedule_changes.published_conflicts(settings, employees),
        late=so_far.count("late"), no_shows=so_far.count("no_show"))


# --- Who can work a shift ------------------------------------------------------------

def candidates(department: str, role_title: str, start: datetime, end: datetime,
               break_minutes: int, shift_id: str, show_pay: bool) -> list[dict]:
    """Who can work a shift, best first (assign.Candidate.to_json). A manager
    gets no rate, and no word of one below minimum wage."""
    found = [c.to_json() for c in assign.candidates(department, role_title, start, end,
                                                    break_minutes, shift_id)]
    if not show_pay:
        for c in found:
            c.pop("rate", None)
            c["warnings"] = [w for w in c["warnings"] if w != assign.BELOW_MIN_WAGE]
    return found


# --- Published versions -----------------------------------------------------------------

@dataclass
class Diff:
    """What changed between two versions of a week, a line per shift."""
    added: list[str]
    changed: list[tuple[str, str]]      # before and after
    removed: list[str]


@dataclass
class Version:
    at: Optional[datetime]
    count: int
    # What the kiosk shows now.
    current: bool
    # Since the version before it, or None for the first one.
    diff: Optional[Diff]


def _shift_line(s: ScheduledShift, names: dict[str, str]) -> str:
    st, en = parse_iso(s.start), parse_iso(s.end)
    who = names.get(s.employee_id, "(unknown)") if s.employee_id else "Open shift"
    return f"{st:%a %b} {st.day} {short_time(st)}–{short_time(en)} · {s.role_title} · {who}"


def _diff(old: list[ScheduledShift], new: list[ScheduledShift], names: dict[str, str]) -> Diff:
    added, changed, removed = schedule.compare_versions(old, new)
    before = {s.id: s for s in old}
    return Diff(
        added=[_shift_line(s, names) for s in sorted(new, key=lambda s: s.start) if s.id in added],
        changed=[(_shift_line(before[s.id], names), _shift_line(s, names))
                 for s in sorted(new, key=lambda s: s.start) if s.id in changed],
        removed=[_shift_line(s, names) for s in sorted(removed, key=lambda s: s.start)])


def history(week_start: date) -> tuple[list[Version], Optional[Diff]]:
    """(the week's published versions, newest first; what publishing its draft
    would change, or None while it isn't published)"""
    w = schedule.load_week(week_start)
    names = repo.display_names(repo.load_employees())
    saved = [(v["published_at"], [ScheduledShift(**s) for s in v["shifts"]]) for v in w.history]
    published = w.published_shifts is not None
    if published:
        saved.append((w.published_at, w.published_shifts))
    rows, prev = [], []
    for i, (at, shifts) in enumerate(saved):
        rows.append(Version(at=parse_iso(at) if at else None, count=len(shifts),
                            current=published and i == len(saved) - 1,
                            diff=_diff(prev, shifts, names) if i else None))
        prev = shifts
    return rows[::-1], _diff(w.published_shifts, w.shifts, names) if published else None


# --- The printed week ----------------------------------------------------------------------

@dataclass
class PrintRow:
    name: str
    department: str
    # Their role goes after each time only when they hold several.
    multi: bool
    days: dict[date, list[str]]
    hours: float = 0.0


@dataclass
class PrintedWeek:
    days: list[date]
    open_hours: dict[date, hours.DayHours]
    groups: dict[str, list[PrintRow]]       # by department
    open_by_day: dict[date, list[str]]
    is_draft: bool
    # Whether there's a published version to print instead.
    published: bool


def printed(week_start: date, draft: bool, settings: Settings,
            employees: list[Employee]) -> PrintedWeek:
    """One page to post on the wall: the published version, or the draft when
    asked for, or when nothing is published."""
    w: ScheduleWeek = schedule.load_week(week_start)
    use_draft = draft or w.published_shifts is None
    days = [week_start + timedelta(days=i) for i in range(7)]
    by_id = {e.id: e for e in employees}
    rows: dict[str, PrintRow] = {}
    open_by_day: dict[date, list[str]] = {d: [] for d in days}
    for s in sorted(w.shifts if use_draft else w.published_shifts, key=lambda s: s.start):
        st, en = parse_iso(s.start), parse_iso(s.end)
        label = f"{short_time(st)}–{short_time(en)}"
        b = schedule.break_window(s)
        if b:
            label += f" (break {short_time(b[0])})"
        if not s.employee_id:
            open_by_day[st.date()].append(f"{label} {s.role_title}")
            continue
        e = by_id.get(s.employee_id)
        row = rows.setdefault(s.employee_id, PrintRow(
            name=e.short_name if e else "(unknown)",
            department=e.roles[0].department if e and e.roles else s.department,
            multi=bool(e and len(e.roles) > 1), days={d: [] for d in days}))
        row.days[st.date()].append(label + (f" {s.role_title}" if row.multi else ""))
        row.hours += max(0.0, elapsed_hours(st, en) - s.break_minutes / 60)
    groups: dict[str, list[PrintRow]] = {}
    for r in sorted(rows.values(), key=lambda r: (r.department.lower(), r.name.lower())):
        groups.setdefault(r.department, []).append(r)
    return PrintedWeek(days=days, open_hours=hours.days_hours(days, settings), groups=groups,
                       open_by_day=open_by_day, is_draft=use_draft,
                       published=w.published_shifts is not None)
