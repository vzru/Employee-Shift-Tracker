"""
Everything that changes the schedule, for the web pages (routes/schedule.py)
and the iPad and Mac app (api/schedule.py, api/templates.py) alike: what's
allowed, the change itself, recorded for Undo (app/schedule_undo.py), the
audit entry, and what to say afterwards (Done).

A value that isn't allowed raises checks.Invalid, naming it as the app's
requests do; a shift or template that isn't there raises checks.Gone. Whether the
change was made from the latest version is for the caller to check first: the
web lets a page without versions through, the API doesn't.

``shown`` is the weeks of the page an action was done from, where Undo then
offers it too, even if it changed other weeks only. An action on a week always
counts that week.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import Any, Iterable, Optional

from . import (
    assign, audit, repo, schedule, schedule_changes, schedule_copy, schedule_undo,
)
from .checks import Gone, Invalid
from .models import Employee, ScheduledShift, ScheduleTemplate, TemplateShift
from .schedule_undo import Names, recording, week_label, week_span
from .timeutil import elapsed_hours, parse_hhmm, parse_iso, to_iso, week_start_for

# Most days one "add a shift" takes.
MAX_ADD_DAYS = 7
# A template can repeat every 1 to this many weeks.
MAX_EVERY = 4
# Longest name of a template.
TEMPLATE_NAME = 60
# Longest note on a shift (the web's forms stop there).
NOTE = 80
# By how many days a bulk action moves or duplicates.
BULK_DAYS = (-7, -1, 1, 7)
BULK_ACTIONS = ("open", "assign", "delete", "shift", "copy")

SHIFT_GONE = "That shift no longer exists."
TEMPLATE_GONE = "That template no longer exists."
NOT_ACTIVE = "That employee isn't active."
BREAK_TOO_LONG = "The break must be shorter than the shift."
NO_BREAK = "This shift has no break to set a time for."
BREAK_OUTSIDE = "The break has to fit inside the shift."
LENGTH = "That shift length isn't allowed."


@dataclass
class Done:
    """What an action did."""
    # The sentence to show.
    message: str
    # The weeks it changed: their draft, or what staff can see.
    weeks: list[date] = field(default_factory=list)
    # The shifts it was about, for an action on single shifts.
    shift_ids: list[str] = field(default_factory=list)
    # The counts behind the message: the report of the module that did it.
    report: Any = None


def names() -> Names:
    return Names(repo.load_employees())


def _wsw() -> int:
    return repo.load_settings().overtime.week_start_weekday


# --- What's allowed -----------------------------------------------------------

def role(department: str, role_title: str) -> tuple[str, str]:
    """A role a shift can be for, as the role list spells it."""
    wanted = department.casefold(), role_title.casefold()
    for d, t in schedule.role_options(repo.load_settings(), repo.load_employees()):
        if (d.casefold(), t.casefold()) == wanted:
            return d, t
    raise Invalid({"role_title": "Choose a role from the list."})


def note(text: str) -> str:
    text = text.strip()
    if len(text) > NOTE:
        raise Invalid({"note": f"At most {NOTE} characters."})
    return text


def active(employee_id: str) -> Employee:
    emp = repo.get_employee(employee_id)
    if emp is None or not emp.active:
        raise Invalid({"employee_id": NOT_ACTIVE})
    return emp


def check_person(employee_id: Optional[str], department: str, role_title: str) -> None:
    """Whether someone can be given a shift in this role. None: an open one."""
    if not employee_id:
        return
    emp = active(employee_id)
    if schedule.holds_role(emp, department, role_title) is None:
        raise Invalid({"employee_id": f"{emp.name} doesn't hold the {role_title} role."})


def check_break(start: datetime, end: datetime, minutes: int) -> None:
    if minutes < 0 or minutes >= elapsed_hours(start, end) * 60:
        raise Invalid({"break_minutes": BREAK_TOO_LONG})


def check_length(start: datetime, end: datetime, break_minutes: int) -> None:
    """New times for a shift that keeps its break."""
    minutes = elapsed_hours(start, end) * 60
    if minutes <= break_minutes or minutes > schedule.MAX_SHIFT_HOURS * 60:
        raise Invalid({"end": LENGTH})


def times(day: date, start: str, end: str) -> tuple[datetime, datetime]:
    """A shift on ``day`` from two typed "HH:MM"s (see schedule.build_times)."""
    try:
        parse_hhmm(start), parse_hhmm(end)
    except ValueError:
        raise Invalid({"start_time": "Enter a start and end time."}) from None
    if start == end:
        raise Invalid({"end_time": "A shift can't start and end at the same time."})
    return schedule.build_times(day, start, end)


def break_at(start: datetime, end: datetime, minutes: int, begins: datetime,
             name: str = "break_time") -> int:
    """A break that begins then, as it's stored: in minutes after the shift's
    start. ``name`` is what a refusal calls it."""
    after = int((begins - start).total_seconds() // 60)
    if after < 0 or after + minutes > (end - start).total_seconds() / 60:
        raise Invalid({name: BREAK_OUTSIDE})
    return after


def typed_break_at(start: datetime, end: datetime, minutes: int, text: str) -> Optional[int]:
    """break_at for a typed "HH:MM". None for no break, or no time for it."""
    if not minutes or not text:
        return None
    try:
        begins = datetime.combine(start.date(), parse_hhmm(text))
    except ValueError:
        raise Invalid({"break_time": "Enter the break time as HH:MM."}) from None
    if begins < start:
        begins += timedelta(days=1)          # a break after midnight
    return break_at(start, end, minutes, begins)


def moved_break(old: ScheduledShift, start: datetime, end: datetime,
                minutes: Optional[int] = None) -> Optional[int]:
    """A shift's planned break when its times change: moved with it when the
    whole shift moves, kept at the same clock time when an end does, and
    dropped (to plan again) if it no longer fits. ``minutes``: how long the
    break is from now on, if that changes too."""
    minutes = old.break_minutes if minutes is None else minutes
    if old.break_at is None or not minutes:
        return None
    was_start, was_end = parse_iso(old.start), parse_iso(old.end)
    at = (old.break_at if end - start == was_end - was_start
          else old.break_at + int((was_start - start).total_seconds() // 60))
    fits = 0 <= at and at + minutes <= (end - start).total_seconds() / 60
    return at if fits else None


# --- One shift, and its repeats -------------------------------------------------

def find(week: Optional[date], shift_id: str) -> ScheduledShift:
    shift = schedule.find_shift(week, shift_id) if week else None
    if shift is None:
        raise Gone(SHIFT_GONE)
    return shift


def repeat_count(day: date, until: Optional[date]) -> int:
    """How many weeks a shift on ``day`` is added for."""
    return (until - day).days // 7 + 1 if until else 1


def add(fields: dict, days: Iterable[date], start: str, end: str, until: Optional[date] = None,
        shown: Iterable[date] = ()) -> Done:
    """Add a shift on each of ``days`` (the day it was made on first), each
    repeating weekly on its own until ``until``, for at most
    schedule.MAX_REPEAT_WEEKS. ``fields`` has the rest of the shift, already
    checked; ``start`` and ``end`` are "HH:MM"."""
    first, *_ = days = list(days)
    days = sorted(set(days))
    if until and until < first:
        raise Invalid({"repeat_until": "Repeat-until must be on or after the shift's date."})
    if len(days) > MAX_ADD_DAYS:
        raise Invalid({"dates": f"Add a shift on up to {MAX_ADD_DAYS} days at a time."})
    new = []
    for d in days:
        d_start, d_end = schedule.build_times(d, start, end)
        # Each day is its own series.
        count = max(1, min(repeat_count(d, until), schedule.MAX_REPEAT_WEEKS))
        series = repo.new_id() if count > 1 else None
        new += [ScheduledShift(id=repo.new_id(), series_id=series,
                               start=to_iso(d_start + timedelta(weeks=k)),
                               end=to_iso(d_end + timedelta(weeks=k)), **fields)
                for k in range(count)]
    with recording(_added_label(new, names()), shown) as rec:
        schedule.add_shifts(new, _wsw())
    audit.log("schedule_shift_added", "admin", shift_ids=[s.id for s in new],
              employee_id=fields["employee_id"], department=fields["department"],
              role_title=fields["role_title"], start=new[0].start, end=new[0].end,
              days=[d.isoformat() for d in days],
              repeat_until=until.isoformat() if until else None)
    if len(new) == 1:
        message = "Shift added"
    elif len(days) == 1:
        message = f"{len(new)} weekly shifts added"
    else:
        message = f"{len(new)} shifts added"
    return Done(message, rec.changed_weeks(), [s.id for s in new])


def repeats(week: date, shift: ScheduledShift, following: bool) -> list[tuple[date, ScheduledShift]]:
    """What a change to ``shift`` is for, each with the week it's filed in:
    the shift or, with ``following``, it and its later repeats."""
    if following and shift.series_id:
        return schedule.series_from(shift.series_id, parse_iso(shift.start), _wsw())
    return [(week, shift)]


@dataclass
class Edit:
    """A shift before and after an edit, and the week it was filed in."""
    week: date
    before: ScheduledShift
    after: ScheduledShift


def edits(week: date, shift: ScheduledShift, changes: dict,
          moved: Optional[tuple[datetime, datetime]], following: bool) -> list[Edit]:
    """``shift`` with ``changes`` (its fields) and the times ``moved``, if they
    change; and with ``following`` its later repeats, moved by as much and
    made as long. Nothing is saved yet."""
    out = []
    for ws, s in repeats(week, shift, following):
        after = dict(changes)
        begins, ends = parse_iso(s.start), parse_iso(s.end)
        if moved:
            begins += moved[0] - parse_iso(shift.start)
            ends = begins + (moved[1] - moved[0])
            after.update(start=to_iso(begins), end=to_iso(ends))
        if "break_at" not in changes and (moved or "break_minutes" in changes):
            after["break_at"] = moved_break(s, begins, ends, changes.get("break_minutes"))
        out.append(Edit(ws, s, s.model_copy(update=after)))
    return out


def check_edits(shift: ScheduledShift, edited: list[Edit]) -> None:
    """Whether what ``edits`` made of a shift and its repeats is allowed, each
    checked for what changed on it: an edit that leaves a repeat's person or
    length alone has to suit that one too."""
    for e in edited:
        was, now = e.before, e.after
        begins, ends = parse_iso(now.start), parse_iso(now.end)
        try:
            if (now.start, now.end) != (was.start, was.end):
                if ends <= begins:
                    raise Invalid({"end": "The shift has to end after it starts."})
                if elapsed_hours(begins, ends) > schedule.MAX_SHIFT_HOURS:
                    raise Invalid({"end": LENGTH})
            if (now.start, now.end, now.break_minutes) != (was.start, was.end, was.break_minutes):
                check_break(begins, ends, now.break_minutes)
            if now.break_at is not None and schedule.break_window(now) is None:
                if now.break_at != was.break_at or now.break_minutes != was.break_minutes:
                    raise Invalid({"break_start": BREAK_OUTSIDE})
            if ((now.employee_id, now.department, now.role_title)
                    != (was.employee_id, was.department, was.role_title)):
                check_person(now.employee_id, now.department, now.role_title)
        except Invalid as exc:
            if was.id == shift.id:
                raise
            # A later repeat is why: say which.
            on = schedule_undo.day_label(begins.date())
            raise Invalid({k: f"{on}: {why}" for k, why in exc.fields.items()}) from None


def save_edits(shift: ScheduledShift, edited: list[Edit], following: bool,
               shown: Iterable[date] = ()) -> Done:
    """Save what ``edits`` made of ``shift`` (and its repeats)."""
    wsw, whose = _wsw(), names().shift(shift)
    label = f"Edited {len(edited)} repeats of {whose}" if len(edited) > 1 else f"Edited {whose}"
    with recording(label, shown) as rec:
        for e in edited:
            schedule.replace_shift(e.week, e.after, wsw)
    ids = [e.after.id for e in edited]
    if following and shift.series_id:
        after = next(e.after for e in edited if e.after.id == shift.id)
        audit.log("schedule_shift_edited", "admin", shift_ids=ids, series_id=shift.series_id,
                  before=shift.model_dump(),
                  after=after.model_dump(exclude={"id", "series_id"}))
        return Done(f"{len(ids)} shifts updated", rec.changed_weeks(), ids)
    audit.log("schedule_shift_edited", "admin", shift_id=shift.id, before=shift.model_dump(),
              after=edited[0].after.model_dump())
    return Done("Shift updated", rec.changed_weeks(), ids)


def move(week: date, shift: ScheduledShift, start: datetime, end: datetime) -> Done:
    """New times for one shift, as when it's dragged on the day's timeline."""
    check_length(start, end, shift.break_minutes)
    updated = shift.model_copy(update={"start": to_iso(start), "end": to_iso(end),
                                       "break_at": moved_break(shift, start, end)})
    same_length = end - start == parse_iso(shift.end) - parse_iso(shift.start)
    whose = names().shift(shift)
    with recording(f"Moved {whose}" if same_length else f"Changed the times of {whose}",
                   [week]) as rec:
        schedule.replace_shift(week, updated, _wsw())
    audit.log("schedule_shift_edited", "admin", shift_id=shift.id,
              before={"start": shift.start, "end": shift.end},
              after={"start": updated.start, "end": updated.end})
    return Done("Shift updated", rec.changed_weeks(), [shift.id])


def delete(week: date, shift: ScheduledShift, following: bool,
           shown: Iterable[date] = ()) -> Done:
    """Delete a shift or, with ``following``, it and its later repeats."""
    targets = repeats(week, shift, following)
    by_week: dict[date, set[str]] = {}
    for w, s in targets:
        by_week.setdefault(w, set()).add(s.id)
    whose = names().shift(shift)
    with recording(f"Deleted {len(targets)} repeats of {whose}" if len(targets) > 1
                   else f"Deleted {whose}", shown) as rec:
        for w, ids in by_week.items():
            schedule.remove_shifts(w, ids)
    audit.log("schedule_shift_deleted", "admin", shifts=[s.model_dump() for _, s in targets])
    return Done("Shift deleted" if len(targets) == 1 else f"{len(targets)} shifts deleted",
                rec.changed_weeks(), [s.id for _, s in targets])


def _added_label(new: list[ScheduledShift], who: Names) -> str:
    """"Added a shift for Ana on Fri Nov 13", "Added 3 shifts for Ana"..."""
    s = new[0]
    if len(new) == 1:
        day = schedule_undo.day_label(parse_iso(s.start).date())
        return (f"Added a shift for {who.person(s.employee_id)} on {day}" if s.employee_id
                else f"Added an open {s.role_title} shift on {day}")
    return (f"Added {len(new)} shifts for {who.person(s.employee_id)}" if s.employee_id
            else f"Added {len(new)} open {s.role_title} shifts")


# --- The week view: drag, swap, bulk --------------------------------------------

def move_to(week: date, shift_id: str, day: date, employee_id: Optional[str],
            duplicate: bool) -> Done:
    """Drag a shift to another day and/or person (None: make it open), or a
    copy of it with ``duplicate``."""
    wsw, employees = _wsw(), repo.load_employees()
    before = find(week, shift_id)
    with recording(_drag_label(before, day, employee_id, duplicate, Names(employees)),
                   [week]) as rec:
        err = schedule_changes.move_shift(week, shift_id, day, employee_id, duplicate,
                                          employees, wsw)
    if err:
        raise Invalid({"employee_id": err})
    audit.log("schedule_shift_copied" if duplicate else "schedule_shift_edited", "admin",
              shift_id=shift_id, before=before.model_dump(), day=day.isoformat(),
              employee_id=employee_id)
    # A copy goes at the end of its week's list.
    now = schedule.load_week(week_start_for(day, wsw)).shifts[-1].id if duplicate else shift_id
    return Done("Shift duplicated" if duplicate else "Shift moved", rec.changed_weeks(), [now])


def _drag_label(s: ScheduledShift, day: date, employee_id: Optional[str], copy: bool,
                who: Names) -> str:
    """A week-view drag: "Moved Ana's Fri shift to Ben on Sat", "Copied
    Ana's Fri shift to Sat", "Made Ana's Fri shift open"..."""
    whose = who.shift(s)
    same_day = parse_iso(s.start).date() == day
    on, to = ("", "") if same_day else (f" on {day:%a}", f" to {day:%a}")
    verb = "Copied" if copy else "Moved"
    if employee_id == s.employee_id:
        return f"{verb} {whose}{to}"
    if employee_id:
        return f"{verb} {whose} to {who.person(employee_id)}{on}"
    if not copy and same_day:
        return f"Made {whose} open"
    return f"{verb} {whose}{to} as an open shift"


def swap(week: date, a: str, b: str) -> Done:
    """Swap the people on two shifts of a week."""
    employees = repo.load_employees()
    sa, sb = find(week, a), find(week, b)
    who = Names(employees)
    label = (f"Swapped {who.person(sa.employee_id)} and {who.person(sb.employee_id)}"
             if sa.employee_id and sb.employee_id
             else f"Swapped {who.shift(sa)} and {who.shift(sb)}")
    with recording(label, [week]) as rec:
        err = schedule_changes.swap_shifts(week, a, b, employees)
    if err:
        raise Invalid({"shift_ids": err})
    audit.log("schedule_shifts_swapped", "admin", week=week.isoformat(), shifts=[a, b])
    return Done("Shifts swapped", rec.changed_weeks(), [a, b])


def check_bulk(shift_ids: list[str], action: str, employee_id: Optional[str], days: int) -> None:
    if not shift_ids or action not in BULK_ACTIONS:
        raise Invalid({"action" if shift_ids else "shift_ids": "Select some shifts and an action."})
    if action in ("shift", "copy") and days not in BULK_DAYS:
        raise Invalid({"days": "Move or duplicate by a day or a week."})
    if action == "assign" and not employee_id:
        raise Invalid({"employee_id": "Choose who to assign them to."})


def bulk(week: date, shift_ids: list[str], action: str, employee_id: str = "", days: int = 0,
         shown: Iterable[date] = ()) -> Done:
    """One action on several shifts of a week (see schedule_changes.bulk_change,
    whose BulkResult is the report)."""
    check_bulk(shift_ids, action, employee_id, days)
    employees = repo.load_employees()
    who = Names(employees)
    with recording("Changed shifts", [*shown, week]) as rec:
        res = schedule_changes.bulk_change(week, shift_ids, action, employees, employee_id, days,
                                           _wsw())
        rec.label = _bulk_label(action, res.done, days, employee_id, who)
    audit.log("schedule_bulk_change", "admin", week=week.isoformat(), bulk_action=action,
              shift_ids=shift_ids, employee_id=employee_id or None, days=days, done=res.done)
    return Done(_bulk_message(action, res, days, who.person(employee_id)), rec.changed_weeks(),
                report=res)


_COPY_TO = {1: "to the next day", -1: "to the day before", 7: "into next week", -7: "into last week"}


def _was(n: int) -> str:
    return "was" if n == 1 else "were"


def _bulk_message(action: str, res: schedule_changes.BulkResult, days: int, who: str) -> str:
    """What a bulk action changed and that Undo puts it back, then what was
    left as it was and why ("3 shift(s) made open; 2 were already open. Undo
    puts them back."). When nothing changed it says so, without a word of
    Undo: this action left nothing to undo, and Undo would take back an
    earlier change."""
    verbs = {"open": "made open", "assign": "assigned", "delete": "deleted", "shift": "moved",
             "copy": f"duplicated {_COPY_TO.get(days, '')}"}

    def n(k: int) -> str:
        return str(k) if res.done else schedule_undo.plural(k, "shift")
    notes = []
    if res.unchanged:
        notes.append(f"{n(res.unchanged)} {_was(res.unchanged)} already "
                     + ("open" if action == "open" else f"{who}'s"))
    if res.skipped:
        notes.append(f"{n(res.skipped)} skipped (they don't hold that role)")
    if res.missing:
        notes.append(f"{n(res.missing)} {_was(res.missing)} no longer on the schedule "
                     "(changed on another PC or page)")
    if not res.done:
        return "Nothing changed" + (f": {'; '.join(notes)}." if notes else ".")
    text = "; ".join([f"{res.done} shift(s) {verbs[action]}", *notes])
    if action == "copy":
        return f"{text}. Undo takes the {'copy' if res.done == 1 else 'copies'} out again."
    return f"{text}. Undo puts {schedule_copy.them(res.done)} back."


def _bulk_label(action: str, done: int, days: int, employee_id: str, who: Names) -> str:
    """"Deleted 4 shifts", "Assigned 3 shifts to Ben", "Moved 3 shifts a day
    later", "Duplicated 3 shifts into next week"..."""
    n = schedule_undo.plural(done, "shift")
    if action == "open":
        return f"Made {n} open"
    if action == "assign":
        return f"Assigned {n} to {who.person(employee_id)}"
    if action == "delete":
        return f"Deleted {n}"
    if action == "copy":
        return f"Duplicated {n} {_COPY_TO[days]}"
    step = "a week" if abs(days) == 7 else "a day"
    return f"Moved {n} {step} {'later' if days > 0 else 'earlier'}"


# --- A whole week ----------------------------------------------------------------

def publish(week: date) -> Done:
    """Show the week's draft on the kiosk. Refused while it has conflicts."""
    wp = schedule.analyze_week(week, repo.load_settings())
    if wp.blocking_count:
        raise Invalid({"week_start": f"Fix the {wp.blocking_count} conflict(s) marked in red "
                                     "before publishing."})
    schedule.publish(week)
    audit.log("schedule_published", "admin", week=week.isoformat(), shifts=len(wp.shifts))
    return Done(f"Week of {week:%b} {week.day} published to the kiosk", [week])


def unpublish(week: date) -> Done:
    schedule.unpublish(week)
    audit.log("schedule_unpublished", "admin", week=week.isoformat())
    return Done("Week hidden from the kiosk; the draft is kept", [week])


def autofill(week: date, allow_warnings: bool, include_needs: bool, show_pay: bool,
             shown: Iterable[date] = ()) -> Done:
    """Assign the week's open shifts to the best free candidates (a draft)."""
    with recording("Auto-filled open shifts", [*shown, week]) as rec:
        report = assign.autofill(week, repo.load_settings(), allow_warnings=allow_warnings,
                                 include_needs=include_needs, show_pay=show_pay)
    audit.log("schedule_autofilled", "admin", week=week.isoformat(), allow_warnings=allow_warnings,
              include_needs=include_needs, assigned=len(report.assigned),
              left_open=len(report.left_open), needs_added=report.needs_added)
    return Done(report.message(), rec.changed_weeks(), report=report)


def undo_autofill(week: date, shown: Iterable[date] = ()) -> Done:
    """Make the last auto-fill's shifts open again, where they're as it left
    them. The report is how many."""
    with recording("Undid auto-fill", [*shown, week]) as rec:
        n = assign.undo_autofill(week)
    audit.log("schedule_autofill_undone", "admin", week=week.isoformat(), reverted=n)
    return Done(f"Auto-fill undone: {n} shift(s) are open again", rec.changed_weeks(), report=n)


def plan_breaks(week: date, day: Optional[date] = None, keep: bool = False,
                shown: Iterable[date] = ()) -> Done:
    """Plan when each shift's break starts (the week, or one day) so roles
    stay at their minimums. ``keep``: leave the ones already planned."""
    with recording("Planned breaks" + (f" on {day:%a}" if day else ""), [*shown, week]) as rec:
        report = schedule.place_breaks(week, repo.load_settings(), day=day, replace=not keep)
    audit.log("schedule_breaks_planned", "admin", week=week.isoformat(),
              day=day.isoformat() if day else None, placed=report.placed, short=len(report.short))
    return Done(report.message(), rec.changed_weeks(), report=report)


def fill_needs(week: date, day: Optional[date] = None, shown: Iterable[date] = ()) -> Done:
    """Add an open shift for every unfilled place in the staffing needs (the
    week's, or one day's). The report is how many."""
    settings = repo.load_settings()
    wp = schedule.analyze_week(week, settings)
    with recording("Added open shifts for staffing needs" + (f" on {day:%a}" if day else ""),
                   [*shown, week]) as rec:
        added = schedule.fill_needs(wp, settings, day)
    if not added:
        return Done("Every staffing need already has a shift.", report=0)
    audit.log("schedule_needs_filled", "admin", week=week.isoformat(),
              day=day.isoformat() if day else None, added=added)
    return Done(f"Added {added} open shift(s) for the unfilled needs. Assign them by clicking "
                "each one.", rec.changed_weeks(), report=added)


# --- Copying weeks and days, and pasting -------------------------------------------

def check_fill(count: int, mode: str, message: str) -> None:
    """How many weeks a copy or template fills, and what it does with one that
    already has shifts (schedule.FILL_MODES)."""
    if not 1 <= count <= schedule.MAX_FILL_WEEKS:
        raise Invalid({"count": message})
    if mode not in schedule.FILL_MODES:
        raise Invalid({"mode": message})


def copy_forward(week: date, count: int, keep_employees: bool, mode: str,
                 shown: Iterable[date] = ()) -> Done:
    """Copy a week's draft into each of the next ``count`` weeks."""
    check_fill(count, mode, "Check the number of weeks.")
    with recording(f"Copied {week_label(week)}", [*shown, week]) as rec:
        report = schedule.copy_week_forward(week, count, keep_employees, mode,
                                            repo.load_employees())
        # Named by the weeks it filled, not the number asked for (some may
        # have been left alone).
        rec.label = _week_copy_label(week, report.weeks)
    audit.log("schedule_copied", "admin", week=week.isoformat(), weeks=count,
              keep_employees=keep_employees, mode=mode, created=report.created)
    return Done(report.message(names()), rec.changed_weeks(), report=report)


def copy_week(week: date, into: Iterable[date], keep_employees: bool, mode: str,
              shown: Iterable[date] = ()) -> Done:
    """Copy a week's draft into the chosen weeks (the month view). Both are
    the weeks' first days; ``mode`` is copy forward's."""
    weeks = sorted(set(into))
    if not weeks:
        raise Invalid({"weeks": "Choose at least one week to copy it to."})
    if week in weeks:
        raise Invalid({"weeks": "Choose weeks other than the one you're copying."})
    if len(weeks) > schedule.MAX_FILL_WEEKS:
        raise Invalid({"weeks": f"Copy into at most {schedule.MAX_FILL_WEEKS} weeks at a time."})
    if mode not in schedule.FILL_MODES:
        raise Invalid({"mode": "Choose what to do with weeks that already have shifts."})
    if not schedule.load_week(week).shifts:
        raise Invalid({"week_start": f"There are no shifts in {week_label(week)} to copy."})
    with recording(f"Copied {week_label(week)}", [*shown, week]) as rec:
        report = schedule.copy_week_to(week, weeks, keep_employees, mode, repo.load_employees())
        rec.label = _week_copy_label(week, report.weeks)
    audit.log("schedule_week_copied", "admin", week=week.isoformat(),
              targets=[w.isoformat() for w in weeks], keep_employees=keep_employees, mode=mode,
              created=report.created, opened=report.opened,
              skipped=[w.isoformat() for w in report.skipped_weeks])
    if not report.created:
        spans = ", ".join(week_span(w) for w in report.skipped_weeks)
        raise Invalid({"weeks": f"Nothing was copied: every week already had shifts ({spans})."})
    undo = ("Undo puts back what was there." if report.replaced
            else f"Undo takes {schedule_copy.them(report.created)} out again.")
    return Done(f"{report.message(names())} {undo}", rec.changed_weeks(), report=report)


def _week_copy_label(week: date, into: list[date]) -> str:
    """"Copied the week of Nov 8 into next week", "... to the week of Nov
    29", "... into 3 weeks": the weeks the copy filled."""
    what = f"Copied {week_label(week)}"
    if into == [week + timedelta(weeks=1)]:
        return f"{what} into next week"
    if len(into) == 1:
        return f"{what} to {week_label(into[0])}"
    return f"{what} into {len(into)} weeks"


def copy_day(day: date, to: list[date], more_weeks: int, keep_employees: bool, mode: str,
             department: str = "", shown: Iterable[date] = ()) -> Done:
    """Copy a day's draft shifts (one department's, if given) to the days
    ``to``, and to the same days for the next ``more_weeks`` weeks."""
    if day in to:
        raise Invalid({"dates": "Tick days other than the one you're copying."})
    if len(to) > schedule_copy.MAX_COPY_DAYS:
        raise Invalid({"dates": f"Copy to at most {schedule_copy.MAX_COPY_DAYS} days at a time."})
    if not 0 <= more_weeks <= schedule_copy.MAX_COPY_WEEKS:
        raise Invalid({"more_weeks": f"Copy into up to {schedule_copy.MAX_COPY_WEEKS} more weeks."})
    if mode not in schedule_copy.COPY_DAY_MODES:
        raise Invalid({"mode": "Choose what to do with days that already have shifts."})
    dates = schedule_copy.copy_targets(day, to, more_weeks)
    if not dates:
        raise Invalid({"dates": "Tick at least one day to copy it to, or choose more weeks."})
    wsw, department = _wsw(), department.strip()
    if not schedule_copy.day_sources(day, department, wsw):
        what = f"{department} shifts" if department else "shifts"
        raise Invalid({"date": f"There are no {what} on {schedule_undo.day_label(day)} to copy."})
    employees = repo.load_employees()
    with recording("Copied a day", [*shown, week_start_for(day, wsw)]) as rec:
        report = schedule_copy.copy_day(day, dates, keep_employees, mode, department, employees, wsw)
        if report.days:
            rec.label = schedule_copy.copy_day_label(report, day, department)
    if not report.created:
        days = ", ".join(schedule_undo.day_label(x) for x in report.skipped_days)
        raise Invalid({"dates": f"Nothing was copied: every day already had shifts ({days})."})
    audit.log("schedule_day_copied", "admin", day=day.isoformat(),
              targets=[x.isoformat() for x in report.days], weeks=more_weeks,
              keep_employees=keep_employees, copy_mode=mode, department=department or None,
              created=report.created, opened=report.opened, replaced=report.replaced,
              skipped=[x.isoformat() for x in report.skipped_days])
    return Done(schedule_copy.copy_day_message(report, keep_employees, Names(employees)),
                rec.changed_weeks(), report=report)


def check_paste(items: list) -> None:
    if not items:
        raise Invalid({"items": "Copy or cut some shifts first."})
    if len(items) > schedule_copy.MAX_PASTE:
        raise Invalid({"items": f"Paste up to {schedule_copy.MAX_PASTE} shifts at a time."})


def paste(items: list[tuple[date, str]], cut: bool, day: date, row: str,
          shown: Iterable[date] = ()) -> Done:
    """Paste copied (or ``cut``) shifts, ``items`` being (week, shift id), so
    that the earliest lands on ``day``. ``row``: "" keeps each one's person,
    "open" makes them open, an employee id gives them to that person. See
    app/schedule_copy.py."""
    check_paste(items)
    if row not in ("", "open"):
        active(row)
    wsw, employees = _wsw(), repo.load_employees()
    who = Names(employees)
    with recording("Pasted shifts", [*shown, week_start_for(day, wsw)]) as rec:
        report = schedule_copy.paste(items, cut, day, row, employees, wsw)
        rec.label = schedule_copy.paste_label(report, cut, day, who)
    if not report.created:
        raise Invalid({"items": "Nothing was pasted: the copied shifts are no longer on the "
                                "schedule (deleted or moved since). Copy them again."})
    audit.log("schedule_pasted", "admin", paste_mode="cut" if cut else "copy", day=day.isoformat(),
              row=row or None, shift_ids=[i for _, i in items], created=report.created,
              opened=report.opened, missing=report.missing, removed=report.removed)
    return Done(schedule_copy.paste_message(report, cut, day, who), rec.changed_weeks(),
                report=report)


# --- Undo and redo -----------------------------------------------------------------

def undo_or_redo(kind: str, entry_id: str, weeks: Iterable[date]) -> Done:
    """Undo (or "redo") the newest change to ``weeks``, if it's still
    ``entry_id``. Raises schedule_undo.UndoError when it isn't, or can't be.
    The report is the change's label."""
    weeks = sorted(set(weeks))
    if not weeks or not entry_id:
        raise Invalid({"weeks" if entry_id else "entry_id": f"There's nothing to {kind}."})
    apply = schedule_undo.apply_undo if kind == "undo" else schedule_undo.apply_redo
    entry = apply(entry_id, weeks)
    label = entry.get("label", "")
    audit.log("schedule_undone" if kind == "undo" else "schedule_redone", "admin",
              label=label, weeks=sorted(entry["weeks"]))
    # Someone else's change (another person, or another PC): say whose.
    done = f"{'Undone' if kind == 'undo' else 'Redone'}: {label} {schedule_undo.whose(entry)}"
    return Done(done.strip(), [date.fromisoformat(w) for w in sorted(entry["weeks"])],
                report=label)


# --- Templates ----------------------------------------------------------------------

def template(template_id: str) -> ScheduleTemplate:
    t = schedule.get_template(template_id)
    if t is None:
        raise Gone(TEMPLATE_GONE)
    return t


def save_template(name: str, week: date, keep_employees: bool) -> tuple[ScheduleTemplate, str]:
    """A week's draft as a new template, and what to say."""
    name = name.strip()
    if not name:
        raise Invalid({"name": "Give the template a name."})
    t = schedule.save_template_from_week(name, week, keep_employees)
    audit.log("schedule_template_saved", "admin", template_id=t.id, name=name,
              week=week.isoformat(), shifts=len(t.shifts))
    return t, f"Saved template \"{name}\" ({len(t.shifts)} shifts)"


def edit_template(t: ScheduleTemplate, name: str, shifts: list[TemplateShift]
                  ) -> tuple[ScheduleTemplate, str]:
    """Save an edited template: its name (blank keeps the old one) and every
    shift. Returns it, and what to say."""
    edited = t.model_copy(update={"name": name.strip()[:TEMPLATE_NAME] or t.name, "shifts": shifts})
    schedule.save_template(edited)
    audit.log("schedule_template_edited", "admin", template_id=t.id, name=edited.name,
              shifts=len(shifts))
    return edited, f"Saved \"{edited.name}\" ({len(shifts)} shifts)"


def delete_template(t: ScheduleTemplate) -> str:
    schedule.delete_template(t.id)
    audit.log("schedule_template_deleted", "admin", template_id=t.id, name=t.name)
    return f"Deleted template \"{t.name}\""


def apply_template(t: ScheduleTemplate, week: date, count: int, every: int, keep_employees: bool,
                   mode: str, shown: Iterable[date] = ()) -> Done:
    """Lay a template onto ``count`` weeks from ``week`` on, every ``every``
    weeks."""
    wrong = "Check the template, weeks and repeat options."
    check_fill(count, mode, wrong)
    if not 1 <= every <= MAX_EVERY:
        raise Invalid({"every": wrong})
    with recording(f'Applied template "{t.name}"', [*shown, week]) as rec:
        report = schedule.apply_template(t, week, count, every, keep_employees, mode,
                                         repo.load_employees())
    audit.log("schedule_template_applied", "admin", template_id=t.id, name=t.name,
              week=week.isoformat(), weeks=count, every=every, keep_employees=keep_employees,
              mode=mode, created=report.created)
    return Done(report.message(names()), rec.changed_weeks(), report=report)


def apply_rotation(chosen: list[ScheduleTemplate], week: date, count: int, keep_employees: bool,
                   mode: str, shown: Iterable[date] = ()) -> Done:
    """Apply templates in turn, one per week (A, B, A, B...)."""
    wrong = "Choose at least two templates, a start week and how many weeks."
    if len(chosen) < 2:
        raise Invalid({"template_ids": wrong})
    check_fill(count, mode, wrong)
    title = " / ".join(t.name for t in chosen)
    with recording(f"Applied the {title} rotation", shown) as rec:
        report = schedule.apply_rotation(chosen, week, count, keep_employees, mode,
                                         repo.load_employees())
    audit.log("schedule_rotation_applied", "admin", templates=[t.name for t in chosen],
              week=week.isoformat(), weeks=count, mode=mode, created=report.created)
    return Done(report.message(names()), rec.changed_weeks(), report=report)
