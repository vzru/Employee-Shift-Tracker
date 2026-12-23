"""
"Coming up" on the admin home page: the gaps in the draft schedule for today
and the 6 days after, so they get noticed before the day without opening the
schedule, and whether staff can see those weeks yet.

Each day lists only what the week analysis (schedule.analyze_week) itself
reports, as the week and day pages show it: open shifts (nobody assigned,
grouped when alike), shifts with a conflict (the person is on approved time
off, inactive, double-booked ...: the red marks that stop publishing),
staffing-need places with no shift at all (an open shift planned for a need
counts as planned, so it's only listed once, as an open shift), and hourly
minimums not met. Today leaves out what has already ended.

So that real gaps stand out, the card leaves out two kinds of minimum the
week and day pages still list:
- a dip only breaks cause (staffing.Gap.breaks_only: enough people are on
  shift all through it). A role of one person dips every time they take
  their break; one quiet line under the days says on how many days that
  happens, and each day's timeline shows when.
- a minimum the same day's unfilled needs or open shifts of that role
  already fill from start to end, with as many places as it's short: it's
  the same hole, told once. (One open shift for a minimum two short isn't
  enough: the minimum stays listed.)
A day with nothing left to tell isn't listed, so with none the card says
every shift is covered.

The 7 days lie in this week and maybe next week: one analysis each, so at most
two. Next week's publishing status is always given, as the home page's Schedule
tile used to give it. Nothing here quotes pay, so managers see the same card.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import Optional

from . import schedule
from .models import Employee, Settings
from .schedule_undo import day_label as short_day, week_span
from .timeutil import week_start_for

DAYS = 7


@dataclass
class ComingDay:
    """One date with something to report."""
    day: date
    label: str                      # "Today", "Tomorrow" or "Wed Dec 23"
    open_shifts: list[str] = field(default_factory=list)   # "2 × Server 4p–11p"
    # "Ana Ruiz, Server 4p–11p — On approved time off: Wed Nov 11"
    conflicts: list[str] = field(default_factory=list)
    needs: list[str] = field(default_factory=list)         # "Cook 4p–1a, 1 more needed"
    gaps: list[str] = field(default_factory=list)          # "Server: only 1 of 2 on shift 6p–9p"
    # Breaks alone take a role below its minimum (not in ``gaps``).
    breaks: bool = False

    @property
    def listed(self) -> bool:
        """Something to tell on the card."""
        return bool(self.open_shifts or self.conflicts or self.needs or self.gaps)

    @property
    def url(self) -> str:
        return f"/admin/schedule/day?date={self.day.isoformat()}"

    @property
    def title(self) -> str:
        """The full date, for the tooltip on "Today" and "Tomorrow"."""
        return f"{self.day:%A, %B} {self.day.day}"


@dataclass
class WeekNote:
    """A week's publishing status, when it's worth a line."""
    week_start: date
    name: str                       # "This week" or "Next week"
    status: str                     # schedule.week_status
    text: str                       # "isn't published yet: staff can't see it."

    @property
    def url(self) -> str:
        return f"/admin/schedule?week={self.week_start.isoformat()}"

    @property
    def dates(self) -> str:
        return week_span(self.week_start)

    @property
    def attention(self) -> bool:
        """Staff can't see (all of) it yet."""
        return self.status in ("draft", "changed")


@dataclass
class ComingUp:
    days: list[ComingDay]           # only the dates with something to report
    weeks: list[WeekNote]
    shift_count: int                # draft shifts starting in the 7 days, not ended yet
    # The dates where breaks alone take a role below its minimum.
    break_days: list[ComingDay] = field(default_factory=list)

    @property
    def nothing_scheduled(self) -> bool:
        return self.shift_count == 0

    @property
    def breaks_note(self) -> str:
        """The one line for break-only dips, or ""."""
        n = len(self.break_days)
        if not n:
            return ""
        return (f"Breaks take a role below its minimum for a short time on {n} "
                f"day{'' if n == 1 else 's'} (see {'that' if n == 1 else 'each'} day's timeline).")

    @property
    def break_day_labels(self) -> str:
        """"Today, Fri Nov 13 and Sat Nov 14", for the line's tooltip."""
        labels = [d.label for d in self.break_days]
        return labels[0] if len(labels) == 1 else ", ".join(labels[:-1]) + " and " + labels[-1]


# What a week's status means for staff (the home card's own words: fuller
# than the Schedule overview's short "Not published yet." and so on).
_WEEK_TEXT = {
    "draft": "isn't published yet: staff can't see it.",
    "changed": "has changes that aren't published yet: staff still see the old version.",
    "published": "is published: staff can see it.",
    "empty": "has no shifts yet.",
}


def day_label(d: date, today: date) -> str:
    if d == today:
        return "Today"
    if d == today + timedelta(days=1):
        return "Tomorrow"
    return short_day(d)


def _counted(labels: list[str]) -> list[str]:
    """Alike entries once, with how many: "2 × Server 4p–11p"."""
    counts: dict[str, int] = {}
    for label in labels:
        counts[label] = counts.get(label, 0) + 1
    return [f"{n} × {label}" if n > 1 else label for label, n in counts.items()]


def _role_names(roles: list[tuple[str, str]]) -> dict[tuple[str, str], str]:
    """Each (department, title) by its title, with the department added when
    the same title is in another department that day."""
    depts: dict[str, set[str]] = {}
    for dept, title in roles:
        depts.setdefault(title.casefold(), set()).add(dept.casefold())
    return {(dept, title): f"{title} ({dept})" if len(depts[title.casefold()]) > 1 else title
            for dept, title in roles}


def _role(dept: str, title: str) -> tuple[str, str]:
    return dept.casefold(), title.casefold()


def _covered(start: datetime, end: datetime, places: int,
             spans: list[tuple[datetime, datetime, int]]) -> bool:
    """Whether ``spans`` ((start, end, places) each) give at least ``places``
    all through ``start``-``end``."""
    cuts = sorted({start, end} | {t for s, e, _ in spans for t in (s, e) if start < t < end})
    return all(sum(n for s, e, n in spans if s <= a and e >= b) >= places
               for a, b in zip(cuts, cuts[1:]))


def _day(dp: schedule.DayPlan, todays: list[schedule.PlannedShift],
         now: Optional[datetime], today: date) -> ComingDay:
    """``todays`` are the shifts starting that day. ``now`` is set for
    today: what ended before it is left out."""
    shifts = sorted((p for p in todays if now is None or p.end > now),
                    key=lambda p: (p.start, p.end, p.shift.role_title.casefold(), p.name))
    open_shifts = [p for p in shifts if p.is_open]
    conflicts = [p for p in shifts if p.blocking]
    needs = [n for n in dp.needs if n.missing and (now is None or n.end > now)]
    names = _role_names([(p.shift.department, p.shift.role_title)
                         for p in open_shifts + conflicts]
                        + [(n.slot.department, n.slot.role_title) for n in needs])
    out = ComingDay(day=dp.day, label=day_label(dp.day, today))
    out.open_shifts = _counted([f"{names[p.shift.department, p.shift.role_title]} {p.label}"
                                for p in open_shifts])
    out.conflicts = [f"{p.name}, {names[p.shift.department, p.shift.role_title]} {p.label}"
                     f" — {'; '.join(p.blocking)}" for p in conflicts]
    missing: dict[str, int] = {}
    for n in sorted(needs, key=lambda n: (n.start, n.end, n.slot.role_title.casefold())):
        label = f"{names[n.slot.department, n.slot.role_title]} {n.label}"
        if n.start.date() > dp.day:
            label += " after midnight"
        missing[label] = missing.get(label, 0) + n.missing
    out.needs = [f"{label}, {n} more needed" for label, n in missing.items()]
    # Minimums: breaks-only dips go in one line under the days, and a gap
    # the day's unfilled needs or open shifts of the role fill (as many
    # places as it's short, all through it) is told there.
    gaps = [g for g in dp.min_gaps if now is None or g.end > now]
    out.breaks = any(g.breaks_only for g in gaps)
    told: dict[tuple[str, str], list[tuple[datetime, datetime, int]]] = {}
    for n in needs:
        told.setdefault(_role(n.slot.department, n.slot.role_title), []).append(
            (n.start, n.end, n.missing))
    for p in open_shifts:
        told.setdefault(_role(p.shift.department, p.shift.role_title), []).append((p.start, p.end, 1))
    out.gaps = [g.text for g in gaps if not g.breaks_only
                and not _covered(max(g.start, now) if now else g.start, g.end, g.short_by,
                                 told.get(_role(g.department, g.role_title), []))]
    return out


def coming_up(now: datetime, settings: Settings, employees: list[Employee]) -> ComingUp:
    """The next 7 days from ``now`` (today included) in the draft schedule."""
    today = now.date()
    wsw = settings.overtime.week_start_weekday
    dates = [today + timedelta(days=i) for i in range(DAYS)]
    this_week = week_start_for(today, wsw)
    next_week = this_week + timedelta(weeks=1)
    plans = {ws: schedule.analyze_week(ws, settings, employees)
             for ws in sorted({week_start_for(d, wsw) for d in dates})}
    by_day = {dp.day: (wp, dp) for wp in plans.values() for dp in wp.days}

    days, break_days, shift_count = [], [], 0
    for d in dates:
        wp, dp = by_day[d]
        todays = wp.day_shifts(d)
        # Shifts already over today don't count: with nothing else in the
        # 7 days, nothing is scheduled, not "every shift is covered".
        shift_count += sum(1 for p in todays if d != today or p.end > now)
        cd = _day(dp, todays, now if d == today else None, today)
        if cd.listed:
            days.append(cd)
        if cd.breaks:
            break_days.append(cd)

    weeks = []
    for ws, name in ((this_week, "This week"), (next_week, "Next week")):
        status = (plans[ws].status if ws in plans
                  else schedule.week_status(schedule.load_week(ws)))
        # This week only when staff can't see it; next week always, as the
        # Schedule tile used to say.
        if status in ("draft", "changed") or ws == next_week:
            weeks.append(WeekNote(week_start=ws, name=name, status=status,
                                  text=_WEEK_TEXT[status]))
    return ComingUp(days=days, weeks=weeks, shift_count=shift_count, break_days=break_days)
