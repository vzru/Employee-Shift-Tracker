"""
Scheduled vs worked, for admins only (nothing here is shown on the kiosk).

Each scheduled shift, as published (what staff were told; the draft if the
week was never published), is paired with the shift the employee actually
clocked: the same employee, overlapping it or clocking in within three hours
of its start, largest overlap first, one to one. From the pair come late
arrivals, early departures and stays past the end; an unpaired scheduled shift
is upcoming, due, not in yet, or a no-show; an unpaired worked shift is
unscheduled. Thresholds are in Settings.scheduling.

Nothing changes on its own: the attendance page offers to add a no-show as
worked (a forgotten clock-in) or to use the scheduled end on an auto-closed
shift, and each is the admin's choice.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
from typing import Optional

from . import breaks, repo, schedule
from .models import Employee, ScheduledShift, Settings, Shift
from .timeutil import elapsed_hours, now_local, parse_iso, week_start_for

MATCH_WINDOW = timedelta(hours=3)


@dataclass
class AttendanceItem:
    employee_id: str
    name: str
    scheduled: Optional[ScheduledShift] = None
    sched_start: Optional[datetime] = None
    sched_end: Optional[datetime] = None
    worked: Optional[Shift] = None
    worked_week: Optional[date] = None      # the worked shift's storage week
    clock_in: Optional[datetime] = None
    clock_out: Optional[datetime] = None    # None while still clocked in
    # on_time, late, upcoming, due, not_in, no_show, sick, excused, unscheduled
    status: str = ""
    flags: list[str] = field(default_factory=list)
    absence_note: str = ""

    @property
    def day(self) -> date:
        return (self.sched_start or self.clock_in).date()

    @property
    def sort_key(self):
        return (self.sched_start or self.clock_in, self.name.lower())

    @property
    def scheduled_hours(self) -> float:
        if not self.scheduled:
            return 0.0
        span = elapsed_hours(self.sched_start, self.sched_end)
        return max(0.0, span - self.scheduled.break_minutes / 60.0)

    @property
    def worked_hours(self) -> float:
        """Clocked hours less the breaks taken at the kiosk (the scheduled
        hours are without breaks too), 0 while still open."""
        if not (self.clock_in and self.clock_out):
            return 0.0
        taken = breaks.taken_minutes(self.worked) if self.worked else 0
        return elapsed_hours(self.clock_in, self.clock_out) - taken / 60.0

    @property
    def can_add_worked(self) -> bool:
        return self.status == "no_show"

    @property
    def can_mark_absent(self) -> bool:
        return self.status in ("no_show", "not_in", "due")

    @property
    def can_use_scheduled_end(self) -> bool:
        return bool(self.worked and self.worked.auto_clocked_out and self.sched_end
                    and self.clock_out and self.clock_out != self.sched_end
                    and self.sched_end > self.clock_in)


def _short(dt: datetime) -> str:
    return schedule.short_time(dt)


def _duration(td: timedelta) -> str:
    """"14m", "1h 20m", "12h"."""
    mins = int(round(td.total_seconds() / 60))
    h, m = divmod(mins, 60)
    return f"{h}h {m}m" if h and m else (f"{h}h" if h else f"{m}m")


def week_attendance(week_start: date, settings: Optional[Settings] = None,
                    employees: Optional[list[Employee]] = None,
                    now: Optional[datetime] = None) -> list[AttendanceItem]:
    """Every scheduled and worked shift of the week, paired up, by time."""
    settings = settings or repo.load_settings()
    employees = employees if employees is not None else repo.load_employees()
    now = now or now_local()
    names = repo.display_names(employees)
    sc = settings.scheduling
    grace = timedelta(minutes=sc.late_grace_minutes)
    w0 = datetime.combine(week_start, time(0))
    w1 = w0 + timedelta(days=7)

    week = schedule.load_week(week_start)
    planned = [(s, parse_iso(s.start), parse_iso(s.end))
               for s in schedule.effective_shifts(week) if s.employee_id]
    worked: list[tuple[Shift, date, datetime, Optional[datetime]]] = []
    near = repo.shifts_of_weeks([week_start + timedelta(weeks=k) for k in (-1, 0, 1)],
                                settings.overtime.week_start_weekday)
    for ws, shifts in sorted(near.items()):
        for sh in shifts:
            ci = parse_iso(sh.clock_in)
            if sh.voided or not (w0 - MATCH_WINDOW <= ci < w1 + MATCH_WINDOW):
                continue
            worked.append((sh, ws, ci, parse_iso(sh.clock_out) if sh.clock_out else None))

    # Pair, best overlap first.
    options = []
    for i, (s, ss, se) in enumerate(planned):
        for j, (sh, _ws, ci, co) in enumerate(worked):
            if sh.employee_id != s.employee_id:
                continue
            overlap = (min(se, co or now) - max(ss, ci)).total_seconds()
            if overlap > 0 or abs(ci - ss) <= MATCH_WINDOW:
                options.append((max(overlap, 0), -abs((ci - ss).total_seconds()), i, j))
    pair_of_planned: dict[int, int] = {}
    used: set[int] = set()
    for *_score, i, j in sorted(options, reverse=True):
        if i not in pair_of_planned and j not in used:
            pair_of_planned[i] = j
            used.add(j)

    items = []
    for i, (s, ss, se) in enumerate(planned):
        item = AttendanceItem(employee_id=s.employee_id, name=names.get(s.employee_id, "(unknown)"),
                              scheduled=s, sched_start=ss, sched_end=se)
        j = pair_of_planned.get(i)
        absence = week.absences.get(s.id)
        if j is None and absence:
            item.status = absence.get("reason", "excused")
            item.absence_note = absence.get("note", "")
            items.append(item)
            continue
        if j is None:
            if now < ss:
                item.status = "upcoming"
            elif now <= ss + grace:
                item.status = "due"
            elif now < ss + timedelta(minutes=sc.no_show_minutes):
                item.status = "not_in"
            else:
                item.status = "no_show"
            items.append(item)
            continue
        sh, ws, ci, co = worked[j]
        item.worked, item.worked_week, item.clock_in, item.clock_out = sh, ws, ci, co
        if ci > ss + grace:
            item.status = "late"
            item.flags.append(f"Late {_duration(ci - ss)}")
        else:
            item.status = "on_time"
        if co is None:
            item.flags.append("Still clocked in")
        else:
            if co < se - grace:
                item.flags.append(f"Left {_duration(se - co)} early")
            elif co > se + timedelta(minutes=sc.stayed_late_minutes):
                item.flags.append(f"Stayed {_duration(co - se)} late")
            if sh.auto_clocked_out:
                item.flags.append("Auto clock-out")
        if (sh.role_title or "").casefold() != s.role_title.casefold():
            item.flags.append(f"Scheduled as {s.role_title}, clocked in as {sh.role_title or 'no role'}")
        items.append(item)

    for j, (sh, ws, ci, co) in enumerate(worked):
        if j in used or not (w0 <= ci < w1):
            continue
        items.append(AttendanceItem(
            employee_id=sh.employee_id, name=names.get(sh.employee_id, "(unknown)"),
            worked=sh, worked_week=ws, clock_in=ci, clock_out=co, status="unscheduled",
            flags=["Still clocked in"] if co is None else []))
    return sorted(items, key=lambda it: it.sort_key)


@dataclass
class PersonSummary:
    employee_id: str
    name: str
    scheduled_hours: float = 0.0
    worked_hours: float = 0.0
    late: int = 0
    no_show: int = 0
    absent: int = 0                 # sick or excused
    left_early: int = 0
    unscheduled: int = 0


def summarize(items: list[AttendanceItem]) -> list[PersonSummary]:
    by: dict[str, PersonSummary] = {}
    for it in items:
        p = by.setdefault(it.employee_id, PersonSummary(it.employee_id, it.name))
        p.scheduled_hours += it.scheduled_hours
        p.worked_hours += it.worked_hours
        p.late += it.status == "late"
        p.no_show += it.status == "no_show"
        p.absent += it.status in ("sick", "excused")
        p.left_early += any(f.startswith("Left") for f in it.flags)
        p.unscheduled += it.status == "unscheduled"
    return sorted(by.values(), key=lambda p: p.name.lower())


def overdue_today(settings: Optional[Settings] = None, employees: Optional[list[Employee]] = None,
                  now: Optional[datetime] = None) -> list[AttendanceItem]:
    """Scheduled in the last day and not clocked in past the grace time (for
    the admin home page)."""
    settings = settings or repo.load_settings()
    now = now or now_local()
    ws = week_start_for(now, settings.overtime.week_start_weekday)
    items = []
    for w in (ws - timedelta(weeks=1), ws):
        items += [it for it in week_attendance(w, settings, employees, now)
                  if it.status in ("not_in", "no_show") and now - it.sched_start < timedelta(hours=24)]
    return items


def scheduled_hours_by_employee(start: datetime, end: datetime, wsw: int) -> dict[str, float]:
    """Paid scheduled hours (minus planned breaks) per employee for shifts
    starting in [start, end), from each week's published version (else its
    draft). For the payroll preview."""
    out: dict[str, float] = {}
    ws = week_start_for(start, wsw)
    while datetime.combine(ws, time(0)) < end:
        for s in schedule.effective_shifts(schedule.load_week(ws)):
            st = parse_iso(s.start)
            if s.employee_id and start <= st < end:
                hrs = elapsed_hours(st, parse_iso(s.end)) - s.break_minutes / 60.0
                out[s.employee_id] = out.get(s.employee_id, 0.0) + max(0.0, hrs)
        ws += timedelta(weeks=1)
    return out


def around_holiday(holiday: date, settings: Optional[Settings] = None,
                   employees: Optional[list[Employee]] = None,
                   weeks: int = 4) -> dict[str, tuple[Optional[AttendanceItem], Optional[AttendanceItem]]]:
    """Per employee, their last scheduled shift before the holiday and first
    after it (within ``weeks``), each with whether it was worked — what the
    ESA "last and first" eligibility rule asks about."""
    settings = settings or repo.load_settings()
    employees = employees if employees is not None else repo.load_employees()
    wsw = settings.overtime.week_start_weekday
    hw = week_start_for(holiday, wsw)
    items = [it for k in range(-weeks, weeks + 1)
             for it in week_attendance(hw + timedelta(weeks=k), settings, employees)
             if it.scheduled]
    out: dict[str, tuple[Optional[AttendanceItem], Optional[AttendanceItem]]] = {}
    for it in sorted(items, key=lambda it: it.sched_start):
        last, first = out.get(it.employee_id, (None, None))
        if it.day < holiday:
            last = it
        elif it.day > holiday and first is None:
            first = it
        out[it.employee_id] = (last, first)
    return out


ABSENCE_REASONS = ("sick", "excused")


def set_absence(week_start: date, shift_id: str, reason: str, note: str = "") -> None:
    """Record why a scheduled shift wasn't worked ("sick" or "excused"), or
    clear it with reason "". It then no longer counts as a no-show."""
    def change(w) -> None:
        if reason:
            w.absences[shift_id] = {"reason": reason, "note": note}
        else:
            w.absences.pop(shift_id, None)
    schedule._update_week(week_start, change)
