"""
Copying shifts the quick way on the week, day and month views: pasting
shifts that were copied or cut on the page, and copying one day's shifts to
other days and to the same days of later weeks ("Copy day to...", or a day
dragged onto another on the month view).

THE CLIPBOARD lives in the browser (localStorage "schedule.clipboard", see
static/js/schedule.js), so it survives moving to another week or day. It
holds only the shifts' ids and weeks; pasting reads each shift as it is now.

PASTE: the earliest copied shift lands on the day pasted on and the others
keep their distance from it in days (Mon-Fri pasted on a Wednesday lands
Wed-Sun, the last ones in the next week). Times, role, break and note are
kept; each copy gets a new id and isn't part of a weekly series. Pasting on
a person's row gives them the shifts when the copied ones were all one
person's (or all open); shifts of several people keep their own people.
Pasting on the open shifts row makes them open. A cut is a move: the
originals still there are removed in the same action.

COPY A DAY: the draft shifts starting on that day (only one department's,
when the page is filtered to it) are copied to each ticked day, and for the
next N weeks to the ticked days and the day itself. A day that already has
shifts gets the copies alongside, has its draft shifts (of that department)
replaced, or is left alone.

Both keep a person on a shift only when they can take it (schedule.Bookings:
active, employed that day, holding the role, not already on shift then, not
on approved time off); otherwise it is added as an open shift and counted.
The routes record each paste or copy as one Undo entry.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, timedelta
from typing import Optional

from . import repo, storage
from .models import Employee, ScheduledShift, ScheduleWeek
from .schedule import Bookings, _update_week, load_week
from .schedule_undo import Names, day_label, left_open, plural, week_label
from .timeutil import parse_iso, to_iso, week_start_for

# Most shifts one paste takes.
MAX_PASTE = 200
# "Also on the same days for the next N weeks" (copy a day).
MAX_COPY_WEEKS = 12
# Most days ticked in one copy (each day of the week, for 13 weeks).
MAX_COPY_DAYS = 7 * (MAX_COPY_WEEKS + 1)
COPY_DAY_MODES = ("add", "replace", "skip")


@dataclass
class CopyReport:
    """What a paste or a day copy did, for its message and Undo label."""
    created: int = 0
    # Shifts whose person couldn't take them, added as open shifts, and who
    # those people were (an id per shift).
    opened: int = 0
    unable: list[str] = field(default_factory=list)
    # Paste: copied shifts no longer on the schedule (skipped), originals a
    # cut removed, and who the shifts went to: "" kept each one's person,
    # "open", or an employee id.
    missing: int = 0
    removed: int = 0
    given_to: str = ""
    several_people: bool = False      # pasted on a person, kept as each one's own
    # Paste: how many landed in each week after the one pasted on (a person's
    # Mon-Fri pasted on a Thursday goes on into the next week).
    later_weeks: list[tuple[date, int]] = field(default_factory=list)
    # Copy a day: days that got shifts, days left alone, shifts replaced.
    days: list[date] = field(default_factory=list)
    skipped_days: list[date] = field(default_factory=list)
    replaced: int = 0

    def _left_open(self, names: Names) -> str:
        return left_open(self.opened, self.unable, names) if self.opened else ""


def _moved(s: ScheduledShift, days: int, **update) -> ScheduledShift:
    """A copy of ``s`` ``days`` later (earlier if negative): a new id, not in
    a weekly series, the same clock times and length."""
    step = timedelta(days=days)
    return s.model_copy(update={
        "id": repo.new_id(), "series_id": None,
        "start": to_iso(parse_iso(s.start) + step), "end": to_iso(parse_iso(s.end) + step),
        **update})


def _write(adds: dict[date, list[ScheduledShift]], removes: dict[date, set[str]]) -> None:
    """Save the new shifts and take out the removed ones, one write per week.
    Weeks gaining shifts go first: a crash part way leaves a duplicate,
    never a lost shift."""
    order = sorted(adds) + sorted(set(removes) - set(adds))
    for ws in order:
        new, gone = adds.get(ws, []), removes.get(ws, set())

        def change(w: ScheduleWeek, new=new, gone=gone) -> None:
            w.shifts = [s for s in w.shifts if s.id not in gone] + new
        _update_week(ws, change)


# --- Paste ---------------------------------------------------------------------

def parse_items(values: list[str], wsw: int) -> Optional[list[tuple[date, str]]]:
    """The clipboard's "WEEK|SHIFT_ID" values as (week start, shift id), in
    order and without repeats, or None if one can't be read."""
    out: list[tuple[date, str]] = []
    seen: set[str] = set()
    for value in values:
        week, sep, shift_id = value.partition("|")
        try:
            ws = week_start_for(date.fromisoformat(week), wsw)
        except ValueError:
            return None
        if not sep or not shift_id.strip():
            return None
        if shift_id not in seen:
            seen.add(shift_id)
            out.append((ws, shift_id))
    return out


def paste(items: list[tuple[date, str]], cut: bool, day: date, row: str,
          employees: list[Employee], wsw: int) -> CopyReport:
    """Paste the shifts ``items`` (week start, id) so the earliest starts on
    ``day``. ``row``: "" keeps each one's person, "open" makes them open, an
    employee id gives them to that person (only when they were all one
    person's, or all open). ``cut`` removes the originals."""
    report = CopyReport()
    by_id = {e.id: e for e in employees}
    with storage.locked():
        drafts: dict[date, list[ScheduledShift]] = {}

        def draft(ws: date) -> list[ScheduledShift]:
            if ws not in drafts:
                drafts[ws] = load_week(ws).shifts
            return drafts[ws]

        sources: list[tuple[date, ScheduledShift]] = []
        for ws, shift_id in items:
            s = next((x for x in draft(ws) if x.id == shift_id), None)
            if s is None:
                report.missing += 1
            else:
                sources.append((ws, s))
        if not sources:
            return report
        sources.sort(key=lambda p: parse_iso(p[1].start))
        offset = (day - parse_iso(sources[0][1].start).date()).days

        people = {s.employee_id for _, s in sources if s.employee_id}
        if row == "open":
            report.given_to = "open"
        elif row and len(people) <= 1:
            report.given_to = row
        elif row:
            report.several_people = True
        new = [_moved(s, offset, employee_id=(None if report.given_to == "open"
                                              else report.given_to or s.employee_id))
               for _, s in sources]

        # The people must be free in the weeks the copies land in (the
        # originals of a cut don't count: they're going).
        going = {s.id for _, s in sources} if cut else set()
        landing = {week_start_for(parse_iso(n.start), wsw) for n in new}
        bookings = Bookings(by_id, [s for ws in sorted(landing) for s in draft(ws)
                                    if s.id not in going])
        adds: dict[date, list[ScheduledShift]] = {}
        for n in new:
            person = n.employee_id
            if not bookings.place(n):
                report.opened += 1
                report.unable.append(person)
            adds.setdefault(week_start_for(parse_iso(n.start), wsw), []).append(n)
        removes: dict[date, set[str]] = {}
        for ws, s in sources if cut else ():
            removes.setdefault(ws, set()).add(s.id)
        _write(adds, removes)
    report.created = len(new)
    report.removed = len(going)
    here = week_start_for(day, wsw)
    report.later_weeks = [(ws, len(adds[ws])) for ws in sorted(adds) if ws != here]
    return report


def paste_label(report: CopyReport, cut: bool, day: date, names: Names) -> str:
    """The Undo label: "Pasted 3 shifts on Wed Nov 11", "Pasted 2 shifts
    for Ben on ...", "Moved 3 shifts to Wed Nov 11", "Moved 2 shifts to
    Wed Nov 11 as open shifts"..."""
    on = day_label(day)
    n = plural(report.created, "shift")
    if report.given_to == "open":
        if cut:
            return f"Moved {n} to {on} as {'an open shift' if report.created == 1 else 'open shifts'}"
        return f"Pasted {plural(report.created, 'open shift')} on {on}"
    if report.given_to:
        who = names.person(report.given_to)
        return f"Moved {n} to {who} on {on}" if cut else f"Pasted {n} for {who} on {on}"
    return f"Moved {n} to {on}" if cut else f"Pasted {n} on {on}"


def them(n: int) -> str:
    """"it" for one shift, else "them" ("Undo puts it back.")."""
    return "it" if n == 1 else "them"


def paste_message(report: CopyReport, cut: bool, day: date, names: Names) -> str:
    """"Pasted 5 shifts; 2 left open (Ben can't work them); 2 of them are in
    the week of Nov 15. Undo takes them out again." and so on."""
    parts = [paste_label(report, cut, day, names)]
    if report.several_people:
        parts.append("they were for several people, so each kept their own")
    left = report._left_open(names)
    if left:
        parts.append(left)
    for ws, n in report.later_weeks:
        parts.append(f"{n} of them {'is' if n == 1 else 'are'} in {week_label(ws)}")
    if report.missing:
        parts.append(f"{plural(report.missing, 'copied shift')} skipped (no longer on the schedule)")
    it = them(report.created)
    undo = f"Undo puts {it} back." if cut else f"Undo takes {it} out again."
    return "; ".join(parts) + ". " + undo


# --- Copy a day ------------------------------------------------------------------

def copy_targets(day: date, targets: list[date], weeks: int) -> list[date]:
    """Every day a copy of ``day`` goes to: the ticked ``targets``, and for
    each of the next ``weeks`` weeks the same days plus ``day``'s own
    weekday. Sorted, without repeats or ``day`` itself."""
    out = set(targets)
    for k in range(1, weeks + 1):
        out |= {d + timedelta(weeks=k) for d in [day, *targets]}
    out.discard(day)
    return sorted(out)


def day_sources(day: date, department: str, wsw: int) -> list[ScheduledShift]:
    """The draft shifts starting on ``day`` (of one department, if given),
    earliest first."""
    return sorted((s for s in load_week(week_start_for(day, wsw)).shifts
                   if _on(s, day, department)), key=lambda s: parse_iso(s.start))


def _on(s: ScheduledShift, day: date, department: str) -> bool:
    return (parse_iso(s.start).date() == day
            and (not department or s.department.casefold() == department.casefold()))


def copy_day(day: date, dates: list[date], keep_employees: bool, mode: str, department: str,
             employees: list[Employee], wsw: int) -> CopyReport:
    """Copy the draft shifts starting on ``day`` (of ``department`` only, if
    given) to each of ``dates`` (see copy_targets). A day that already has
    such shifts gets the copies alongside (mode "add"), has them replaced
    ("replace"), or is left alone ("skip")."""
    report = CopyReport()
    by_id = {e.id: e for e in employees}
    with storage.locked():
        sources = day_sources(day, department, wsw)
        if not sources:
            return report
        drafts: dict[date, list[ScheduledShift]] = {}
        planned: list[tuple[date, list[ScheduledShift], set[str]]] = []
        for d in dates:
            ws = week_start_for(d, wsw)
            if ws not in drafts:
                drafts[ws] = load_week(ws).shifts
            there = [s for s in drafts[ws] if _on(s, d, department)]
            if there and mode == "skip":
                report.skipped_days.append(d)
                continue
            offset = (d - day).days
            new = [_moved(s, offset, employee_id=s.employee_id if keep_employees else None)
                   for s in sources]
            planned.append((d, new, {s.id for s in there} if mode == "replace" else set()))

        going = {i for _, _, gone in planned for i in gone}
        bookings = Bookings(by_id, [s for ws in sorted(drafts) for s in drafts[ws]
                                    if s.id not in going])
        adds: dict[date, list[ScheduledShift]] = {}
        removes: dict[date, set[str]] = {}
        for d, new, gone in planned:
            for n in new:
                person = n.employee_id
                if not bookings.place(n):
                    report.opened += 1
                    report.unable.append(person)
                adds.setdefault(week_start_for(parse_iso(n.start), wsw), []).append(n)
            if gone:
                removes.setdefault(week_start_for(d, wsw), set()).update(gone)
            report.days.append(d)
            report.created += len(new)
        report.replaced = len(going)
        _write(adds, removes)
    return report


def copy_day_label(report: CopyReport, day: date, department: str) -> str:
    """The Undo label: "Copied Fri Nov 13 to 4 days", "Copied Fri Nov 13's
    Bowling shifts to Sat Nov 14"..."""
    what = day_label(day) + (f"'s {department} shifts" if department else "")
    to = day_label(report.days[0]) if len(report.days) == 1 else plural(len(report.days), "day")
    return f"Copied {what} to {to}"


def copy_day_message(report: CopyReport, keep_employees: bool, names: Names) -> str:
    """"Copied 5 shifts to 4 days; 1 left open (Ben can't work it); left
    Sat Nov 14 alone (it already had shifts). Undo takes them out again."""
    parts = [f"Copied {plural(report.created, 'shift')} to {plural(len(report.days), 'day')}"
             + ("" if keep_employees else " as open shifts")]
    if report.replaced:
        parts.append(f"replacing {plural(report.replaced, 'shift')} already there")
    left = report._left_open(names)
    if left:
        parts.append(left)
    if report.skipped_days:
        days = ", ".join(day_label(d) for d in report.skipped_days)
        had = "it already had" if len(report.skipped_days) == 1 else "they already had"
        parts.append(f"left {days} alone ({had} shifts)")
    undo = ("Undo puts back what was there." if report.replaced
            else f"Undo takes {them(report.created)} out again.")
    return "; ".join(parts) + ". " + undo
