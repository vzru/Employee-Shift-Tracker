"""
Staffing needs: standard shift slots ("Server 6p–close: 2 on Fri and Sat") and
hourly minimums ("at least 2 Servers 6p–11p on Fri"), set per weekday on
Schedule > Staffing needs and applied to each date with that date's open
hours (app/hours.py). A holiday can be staffed like another weekday.

A slot's start or end can follow the day's opening or closing ("open",
"close+30"), so seasonal and holiday hours move the staffing with them. On a
date set to Closed nothing is needed. On a regular closed weekday, slots at
fixed times still apply (e.g. maintenance before opening) but slots tied to
opening or closing don't.

Needs are compared with the week's scheduled shifts: a shift in the same role
covering at least half of a slot's time fills one place in it (largest overlap
first). An open (unassigned) shift counts as planned, not filled.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import Optional

from . import paths, storage
from .hours import DayHours, _short, _times
from .models import Settings, StaffingMinimum, StaffingPlan, StaffingSlot
from .timeutil import parse_hhmm

_REL = re.compile(r"^(open|close)([+-]\d+)?$")


def load() -> StaffingPlan:
    return StaffingPlan(**storage.read_json(paths.staffing_file(), default={}))


def save(plan: StaffingPlan) -> None:
    storage.write_json(paths.staffing_file(), plan.model_dump())


def ref_label(ref: str) -> str:
    """"open" -> "Opening", "close+30" -> "Closing + 30m", "16:00" -> "4p"."""
    m = _REL.match(ref)
    if not m:
        return _short(datetime.combine(date(2000, 1, 1), parse_hhmm(ref)))
    word = "Opening" if m.group(1) == "open" else "Closing"
    offset = int(m.group(2) or 0)
    return word if not offset else f"{word} {'+' if offset > 0 else '−'} {abs(offset)}m"


def resolve_ref(ref: str, dh: DayHours) -> Optional[datetime]:
    m = _REL.match(ref)
    if not m:
        return datetime.combine(dh.day, parse_hhmm(ref))
    base = dh.open if m.group(1) == "open" else dh.close
    return base + timedelta(minutes=int(m.group(2) or 0)) if base else None


def need_times(need: StaffingSlot | StaffingMinimum, dh: DayHours) -> Optional[tuple[datetime, datetime]]:
    """When a slot or minimum runs on this date, or None if it doesn't apply
    (date closed, tied to open/close on a closed day, or no time left)."""
    if dh.closed_by_date:
        return None
    start, end = resolve_ref(need.start, dh), resolve_ref(need.end, dh)
    if start is None or end is None:
        return None
    if end <= start and not _REL.match(need.end):
        end += timedelta(days=1)
    return (start, end) if end > start else None


def _same_role(dept: str, title: str, p) -> bool:
    return (p.shift.department.casefold() == dept.casefold()
            and p.shift.role_title.casefold() == title.casefold())


@dataclass
class DayNeed:
    """One slot on one date and how it's covered."""
    slot: StaffingSlot
    start: datetime
    end: datetime
    count: int
    assigned: list[str] = field(default_factory=list)   # filling shift ids
    who: list[str] = field(default_factory=list)        # their employees' names
    open: list[str] = field(default_factory=list)       # open shifts planned for it

    @property
    def missing(self) -> int:
        return max(0, self.count - len(self.assigned) - len(self.open))

    @property
    def filled(self) -> int:
        return len(self.assigned)

    @property
    def label(self) -> str:
        return f"{_short(self.start)}–{_short(self.end)}"


def day_needs(dh: DayHours, plan: StaffingPlan) -> list[DayNeed]:
    needs = []
    for slot in plan.slots:
        count = slot.counts[dh.staff_like]
        times = need_times(slot, dh) if count else None
        if times:
            needs.append(DayNeed(slot=slot, start=times[0], end=times[1], count=count))
    return sorted(needs, key=lambda n: (n.slot.department.lower(), n.start, n.slot.role_title.lower()))


def match(needs: list[DayNeed], shifts: list, used: Optional[set[str]] = None) -> None:
    """Fill each need's places from ``shifts`` (PlannedShift), one shift per
    place: same role, covering at least half the slot, largest overlap first,
    assigned shifts preferred over open ones. ``shifts`` can include the next
    day's: a slot after midnight is filled by a shift starting then. Pass
    one ``used`` set for a whole week so no shift fills two days."""
    used = set() if used is None else used
    for need in sorted(needs, key=lambda n: n.start):
        half = (need.end - need.start) / 2
        for _ in range(need.count):
            best, best_key = None, None
            for p in shifts:
                if p.id in used or not _same_role(need.slot.department, need.slot.role_title, p):
                    continue
                overlap = min(p.end, need.end) - max(p.start, need.start)
                key = (overlap, not p.is_open)
                if overlap >= half and (best_key is None or key > best_key):
                    best, best_key = p, key
            if best is None:
                break
            used.add(best.id)
            if best.is_open:
                need.open.append(best.id)
            else:
                need.assigned.append(best.id)
                need.who.append(best.name)


@dataclass
class Gap:
    """A stretch of a date where a minimum isn't met, and its warning."""
    start: datetime
    end: datetime
    text: str           # "Server: only 1 of 2 on shift 6p–9p"


def minimum_gaps(dh: DayHours, plan: StaffingPlan, shifts: list) -> list[Gap]:
    """Where fewer people than a minimum are on shift (assigned shifts only,
    and not on their planned break), in 15-minute steps merged into ranges."""
    gaps = []
    step = timedelta(minutes=15)
    for m in plan.minimums:
        need = m.counts[dh.staff_like]
        times = need_times(m, dh) if need else None
        if not times:
            continue
        role = [p for p in shifts if not p.is_open and _same_role(m.department, m.role_title, p)]
        start, end = times
        run_start, run_low, t = None, need, start
        on_break: list[str] = []        # who is on break during the run, in order
        while True:
            done = t >= end
            on = need
            if not done:
                t1 = min(t + step, end)
                there = [p for p in role if p.start <= t and p.end >= t1]
                working = [p for p in there if p.working(t, t1)]
                on = len(working)
            if on < need:
                run_start = run_start or t
                run_low = min(run_low, on)
                for p in there:
                    if p not in working and p.employee and p.employee.name not in on_break:
                        on_break.append(p.employee.name)
            elif run_start is not None:
                run_end = min(t, end)
                span = f"{_short(run_start)}–{_short(run_end)}"
                gaps.append(Gap(run_start, run_end,
                                f"{m.role_title}: only {run_low} of {need} working {span} "
                                f"({', '.join(on_break)} on break)" if on_break else
                                f"{m.role_title}: only {run_low} of {need} on shift {span}"))
                run_start, run_low, on_break = None, need, []
            if done:
                break
            t += step
    return gaps


def needed_per_hour(dh: DayHours, plan: StaffingPlan, needs: list[DayNeed],
                    window_start: datetime, hours: int) -> list[int]:
    """People needed in each hour of the window: per role, the larger of the
    slots running then and any minimum; summed over roles. An hour counts a
    slot or minimum running at its half-hour mark."""
    mins = []
    for m in plan.minimums:
        c = m.counts[dh.staff_like]
        times = need_times(m, dh) if c else None
        if times:
            mins.append((m.department.casefold(), m.role_title.casefold(), *times, c))
    out = []
    for i in range(hours):
        mid = window_start + timedelta(hours=i, minutes=30)
        by_role: dict[tuple[str, str], list[int]] = {}
        for n in needs:
            if n.start <= mid < n.end:
                key = (n.slot.department.casefold(), n.slot.role_title.casefold())
                by_role.setdefault(key, [0, 0])[0] += n.count
        for dept, title, s, e, c in mins:
            if s <= mid < e:
                r = by_role.setdefault((dept, title), [0, 0])
                r[1] = max(r[1], c)
        out.append(sum(max(a, b) for a, b in by_role.values()))
    return out


@dataclass
class WeekdayPreview:
    """A weekday's needs under the regular week's hours (Staffing needs page)."""
    weekday: int
    label: str
    hours_label: str
    window_start: datetime
    needed: list[int]
    people: int
    people_hours: float


def preview(settings: Settings, plan: StaffingPlan, ref_week: date) -> list[WeekdayPreview]:
    """Each weekday's needs with the regular hours, for the dates in the week
    starting ``ref_week`` (used only for the weekday, not its season)."""
    out = []
    for i in range(7):
        day = ref_week + timedelta(days=i)
        wd = day.weekday()
        o, c = _times(day, settings.open_hours.days[wd])
        dh = DayHours(day=day, open=o, close=c, kind="regular", source="Regular hours",
                      holiday=None, closed_by_date=False, staff_like=wd)
        needs = day_needs(dh, plan)
        starts = [n.start for n in needs] + ([o] if o else [])
        ends = [n.end for n in needs] + ([c] if c else [])
        if not starts:
            starts, ends = [datetime.combine(day, parse_hhmm("09:00"))], [datetime.combine(day, parse_hhmm("17:00"))]
        w0 = min(starts).replace(minute=0)
        w1 = max(ends)
        n_hours = max(1, int(-(-(w1 - w0).total_seconds() // 3600)))
        out.append(WeekdayPreview(
            weekday=wd, label=day.strftime("%a"), hours_label=dh.label, window_start=w0,
            needed=needed_per_hour(dh, plan, needs, w0, n_hours),
            people=sum(n.count for n in needs),
            people_hours=sum(n.count * (n.end - n.start).total_seconds() / 3600 for n in needs),
        ))
    return out
