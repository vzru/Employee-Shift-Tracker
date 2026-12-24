"""
Admin shift scheduling (see app/schedule.py): the overview, week roster, day
timeline, month view, templates, version history and printable week, and the
actions behind them — add/edit/delete shifts (optionally repeating weekly),
drag on the timeline and the week view, bulk actions, paste copied or cut
shifts and copy a day to other days (app/schedule_copy.py), copy a week
forward or into chosen weeks (dragging weeks on the month view, which can
also copy and paste days), templates and rotations, and publishing. Each
action that changes draft shifts is recorded for Undo and Redo
(app/schedule_undo.py). The shift dialog also asks here who can work a
shift (app/assign.py) and for its quick fill picks (app/quick_fill.py).
"""

from __future__ import annotations

import json
from datetime import date, datetime, timedelta
from urllib.parse import parse_qs, quote_plus, urlsplit

from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import JSONResponse
from pydantic import ValidationError

from .. import (assign, attendance, audit, availability, hours, quick_fill, repo, schedule,
               schedule_changes, schedule_copy, schedule_undo, versions)
from ..deps import can_see_pay, redirect, require_staff, templates
from ..models import ScheduledShift, TemplateShift
from ..timeutil import (
    elapsed_hours, format_ampm, now_local, parse_hhmm, parse_iso, to_iso, week_start_for,
)

router = APIRouter(prefix="/admin/schedule")


# --- Helpers -----------------------------------------------------------------

def _parse_date(value: str | None) -> date | None:
    try:
        return date.fromisoformat(value) if value else None
    except ValueError:
        return None


def _back(return_to: str, ok: str = "", err: str = ""):
    """Redirect to the page the form came from, with a flash message. Only
    schedule pages are allowed as targets."""
    if not return_to.startswith("/admin/schedule"):
        return_to = "/admin/schedule"
    sep = "&" if "?" in return_to else "?"
    if err:
        return redirect(f"{return_to}{sep}err={quote_plus(err)}")
    if ok:
        return redirect(f"{return_to}{sep}ok={quote_plus(ok)}")
    return redirect(return_to)


def _editor_context(settings, employees, wp: schedule.WeekPlan) -> dict:
    """What the shift dialog needs: employees with their roles (those who can
    be given a shift), who is inactive (to say so when editing one of their
    shifts), every role, the break rule for the default break, and the
    week's shifts by id."""
    roles = schedule.role_options(settings, employees)
    b = settings.break_rules
    return {
        "dialog_employees": [
            {"id": e.id, "name": e.name,
             "roles": [f"{r.department}||{r.title}" for r in e.roles]}
            for e in sorted(employees, key=lambda e: e.name.lower()) if e.active and e.roles
        ],
        "dialog_inactive": [e.id for e in employees if not e.active],
        "dialog_roles": [{"value": f"{d}||{t}", "label": f"{t} — {d}"} for d, t in roles],
        "break_rule": {"enabled": b.enabled, "trigger_hours": b.trigger_hours,
                       "minutes": b.duration_minutes},
        "shift_forms": {p.id: p.to_form() for p in wp.shifts},
        "dept_color": schedule.department_colors(settings, employees, wp.departments),
        "week_start_weekday": settings.overtime.week_start_weekday,
    }


def _undo_context(weeks: list[date]) -> dict:
    """The Undo and Redo buttons (_schedule_undo.html) for a page showing
    ``weeks``: each {id, label, ok, why}, or None when there's nothing."""
    undo, redo = schedule_undo.targets(weeks)
    return {"undo": undo.to_json() if undo else None,
            "redo": redo.to_json() if redo else None,
            "undo_weeks": [w.isoformat() for w in weeks]}


def _month_weeks(first: date, wsw: int) -> list[date]:
    """Start dates of the weeks the month view of ``first``'s month shows."""
    nxt = (first + timedelta(days=32)).replace(day=1)
    weeks, ws = [], week_start_for(first, wsw)
    while ws < nxt:
        weeks.append(ws)
        ws += timedelta(weeks=1)
    return weeks


def _page_weeks(return_to: str) -> list[date]:
    """The week the week or day view at ``return_to`` shows, or [] for any
    other page. The month view gives [] too: it shows five or six weeks, and
    taking them all would offer a change made there on the week and day
    pages of every one of them, in front of each week's own last change.
    What's done on the month view names the week it was done on instead
    (the week copied, the day copied or pasted on: see _recording), and the
    month view offers every change to any week it shows (_undo_context)."""
    parts = urlsplit(return_to)
    if parts.path not in ("/admin/schedule", "/admin/schedule/day"):
        return []
    arg = (parse_qs(parts.query).get("week" if parts.path == "/admin/schedule" else "date") or [""])[0]
    wsw = repo.load_settings().overtime.week_start_weekday
    return [week_start_for(_parse_date(arg) or now_local().date(), wsw)]


def _recording(label: str, return_to: str = "", weeks: list[date] = ()):
    """Record an action for Undo (see app/schedule_undo.py), to be offered
    on the page it came from (``return_to``, the week or day view) and on
    ``weeks`` (the week it was done on, e.g. the one copied from) as well as
    on the weeks it changes."""
    return schedule_undo.recording(label, shown=[*weeks, *_page_weeks(return_to)])


def _names() -> schedule_undo.Names:
    return schedule_undo.Names(repo.load_employees())


def _added_label(new: list[ScheduledShift], names: schedule_undo.Names) -> str:
    """"Added a shift for Ana on Fri Nov 13", "Added 3 shifts for Ana"..."""
    s = new[0]
    if len(new) == 1:
        day = schedule_undo.day_label(parse_iso(s.start).date())
        return (f"Added a shift for {names.person(s.employee_id)} on {day}" if s.employee_id
                else f"Added an open {s.role_title} shift on {day}")
    return (f"Added {len(new)} shifts for {names.person(s.employee_id)}" if s.employee_id
            else f"Added {len(new)} open {s.role_title} shifts")


def _drag_label(s: ScheduledShift | None, day: date, employee_id: str | None, copy: bool,
                names: schedule_undo.Names) -> str:
    """A week-view drag: "Moved Ana's Fri shift to Ben on Sat", "Copied
    Ana's Fri shift to Sat", "Made Ana's Fri shift open"..."""
    if s is None:
        return "Copied a shift" if copy else "Moved a shift"
    whose = names.shift(s)
    same_day = parse_iso(s.start).date() == day
    on, to = ("", "") if same_day else (f" on {day:%a}", f" to {day:%a}")
    verb = "Copied" if copy else "Moved"
    if (employee_id or None) == s.employee_id:
        return f"{verb} {whose}{to}"
    if employee_id:
        return f"{verb} {whose} to {names.person(employee_id)}{on}"
    if not copy and same_day:
        return f"Made {whose} open"
    return f"{verb} {whose}{to} as an open shift"


# --- Pages -------------------------------------------------------------------

@router.get("")
def week_page(request: Request, week: str | None = None, ok: str | None = None,
              err: str | None = None, staff: str = Depends(require_staff)):
    settings = repo.load_settings()
    employees = repo.load_employees()
    wsw = settings.overtime.week_start_weekday
    ws = week_start_for(_parse_date(week) or now_local().date(), wsw)
    wp = schedule.analyze_week(ws, settings, employees)
    if not can_see_pay(staff):
        wp.hide_pay()
    max_cov = max([max(d.coverage + d.needed + [0]) for d in wp.days] + [1])
    return templates.TemplateResponse(request, "admin_schedule.html", {
        "wp": wp, "max_cov": max_cov,
        "bulk_employees": [{"id": e.id, "name": e.name}
                           for e in sorted(employees, key=lambda e: e.name.lower()) if e.active],
        "prev_week": ws - timedelta(weeks=1), "next_week": ws + timedelta(weeks=1),
        "today": now_local().date(),
        "this_week": week_start_for(now_local().date(), wsw),
        "templates_list": schedule.load_templates(),
        # The "Undo auto-fill" quick fix, while it would still reopen something.
        "autofill_left": assign.autofill_left(wp.week),
        # Employee id -> the departments their row shows under (selecting a
        # whole day selects only what the department filter shows).
        "row_depts": {r.employee.id: r.departments for r in wp.rows},
        "return_to": f"/admin/schedule?week={ws.isoformat()}",
        "ok": ok, "err": err,
        **_editor_context(settings, employees, wp),
        **_undo_context([ws]),
    })


@router.get("/day")
def day_page(request: Request, ok: str | None = None, err: str | None = None,
             staff: str = Depends(require_staff)):
    # Read ?date= directly: a parameter named "date" would shadow the import.
    day = _parse_date(request.query_params.get("date")) or now_local().date()
    settings = repo.load_settings()
    employees = repo.load_employees()
    wsw = settings.overtime.week_start_weekday
    wp = schedule.analyze_week(week_start_for(day, wsw), settings, employees)
    if not can_see_pay(staff):
        wp.hide_pay()
    dp = next(d for d in wp.days if d.day == day)
    # Room to drag a shift a little past the usual hours.
    dp.window_start -= timedelta(hours=1)
    dp.window_end += timedelta(hours=1)
    dp.coverage = [0] + dp.coverage + [0]
    dp.needed = [0] + dp.needed + [0]
    shifts = sorted(wp.day_shifts(day),
                    key=lambda p: (p.is_open, p.shift.department.lower(), p.start, p.name.lower()))
    return templates.TemplateResponse(request, "admin_schedule_day.html", {
        "wp": wp, "dp": dp, "day": day, "shifts": shifts,
        "prev_day": day - timedelta(days=1), "next_day": day + timedelta(days=1),
        "today": now_local().date(),
        "window_minutes": int((dp.window_end - dp.window_start).total_seconds() // 60),
        "max_cov": max(dp.coverage + dp.needed + [1]),
        "return_to": f"/admin/schedule/day?date={day.isoformat()}",
        "ok": ok, "err": err,
        **_editor_context(settings, employees, wp),
        **_undo_context([wp.week_start]),
    })


# "Copy to..." on a week of the month view offers the other weeks shown and
# this many weeks after it.
MONTH_COPY_AHEAD = 8


_week_span = schedule_undo.week_span            # "Nov 29 – Dec 5"


@router.get("/month")
def month_page(request: Request, month: str | None = None, ok: str | None = None,
               err: str | None = None, staff: str = Depends(require_staff)):
    settings = repo.load_settings()
    employees = repo.load_employees()
    wsw = settings.overtime.week_start_weekday
    today = now_local().date()
    try:
        y, m = (int(x) for x in month.split("-")) if month else (today.year, today.month)
        first = date(y, m, 1)
    except ValueError:
        first = today.replace(day=1)
    nxt = (first + timedelta(days=32)).replace(day=1)
    prev = (first - timedelta(days=1)).replace(day=1)
    shown = _month_weeks(first, wsw)
    weeks = [schedule.analyze_week(ws, settings, employees) for ws in shown]
    if not can_see_pay(staff):
        for wp in weeks:
            wp.hide_pay()
    in_month = [d for wp in weeks for d in wp.days if d.day.month == first.month]
    # For copying from the grid: the draft shifts starting on each day shown
    # (what a day's Copy puts on the clipboard), and each week a week can be
    # copied into with how many draft shifts it has (the weeks shown, then
    # MONTH_COPY_AHEAD more after the last).
    day_shifts: dict[str, list[dict]] = {}
    for wp in weeks:
        for p in wp.shifts:
            day_shifts.setdefault(p.start.date().isoformat(), []).append(
                {"id": p.id, "week": wp.week_start.isoformat()})
    counts = {wp.week_start: len(wp.shifts) for wp in weeks}
    copy_weeks = []
    for k in range(len(shown) + MONTH_COPY_AHEAD):
        ws = shown[0] + timedelta(weeks=k)
        if ws not in counts:
            counts[ws] = len(schedule.load_week(ws).shifts)
        copy_weeks.append({"iso": ws.isoformat(), "label": _week_span(ws),
                           "short": f"{ws:%b} {ws.day}", "count": counts[ws], "page": ws in shown})
    this_month = today.replace(day=1)
    return templates.TemplateResponse(request, "admin_schedule_month.html", {
        "weeks": weeks, "first": first, "today": today,
        "prev_month": prev, "next_month": nxt,
        "weekday_names": [(weeks[0].week_start + timedelta(days=i)).strftime("%a") for i in range(7)],
        "month_hours": sum(d.hours for d in in_month),
        "month_cost": sum(d.cost for d in in_month),
        "month_open": sum(d.open_count for d in in_month),
        "day_shifts": day_shifts, "copy_weeks": copy_weeks, "copy_ahead": MONTH_COPY_AHEAD,
        "week_start_weekday": wsw,
        "month_urls": {
            "prev": f"/admin/schedule/month?month={prev:%Y-%m}",
            "next": f"/admin/schedule/month?month={nxt:%Y-%m}",
            "today": "/admin/schedule/month" if first != this_month else "",
        },
        "return_to": f"/admin/schedule/month?month={first:%Y-%m}",
        "ok": ok, "err": err,
        **_undo_context(shown),
    })


@router.get("/candidates")
def candidates_json(request: Request, role: str = "", day: str = "", start: str = "",
                    end: str = "", break_minutes: str = "0", shift_id: str = "",
                    staff: str = Depends(require_staff)):
    """Who can work a shift, best first (the shift dialog's list). A manager
    gets no pay in it: no rate, and no word of a rate below minimum wage."""
    department, _sep, title = role.partition("||")
    d = _parse_date(day)
    try:
        parse_hhmm(start), parse_hhmm(end)
        brk = int(break_minutes or 0)
    except ValueError:
        return JSONResponse({"candidates": []})
    if not department or not title or d is None or start == end:
        return JSONResponse({"candidates": []})
    st, en = schedule.build_times(d, start, end)
    found = [c.to_json() for c in assign.candidates(department, title, st, en, brk, shift_id)]
    if not can_see_pay(staff):
        for c in found:
            c.pop("rate", None)
            c["warnings"] = [w for w in c["warnings"] if w != assign.BELOW_MIN_WAGE]
    return JSONResponse({"candidates": found})


@router.get("/quick-shifts")
def quick_shifts_json(request: Request, day: str = "", employee_id: str = "", shift_id: str = "",
                      _: str = Depends(require_staff)):
    """The shift dialog's quick fill (app/quick_fill.py): the date's standard
    shifts from Staffing needs and the person's recent shifts. No pay in it,
    for admins and managers alike; anything unreadable gets empty lists."""
    d = _parse_date(day)
    if d is None:
        return JSONResponse({"slots": [], "recent": []})
    try:
        return JSONResponse(quick_fill.quick_shifts(d, employee_id, shift_id))
    except (OverflowError, ValueError):     # a date at either end of the calendar
        return JSONResponse({"slots": [], "recent": []})


# --- Shift actions -----------------------------------------------------------

@router.post("/shift/save")
def shift_save(
    request: Request,
    return_to: str = Form("/admin/schedule"),
    shift_id: str = Form(""),
    week: str = Form(""),
    employee_id: str = Form(""),
    role: str = Form(""),
    day: str = Form(...),
    start: str = Form(...),
    end: str = Form(...),
    break_minutes: str = Form("0"),
    break_time: str = Form(""),
    note: str = Form(""),
    repeat_until: str = Form(""),
    scope: str = Form("one"),
    version: str = Form(""),
    also: list[str] = Form([]),
    _: str = Depends(require_staff),
):
    """Create a shift — also on the ``also`` dates, and optionally repeating
    weekly — or edit one, or, for a repeating shift with scope "following",
    it and the later repeats."""
    settings = repo.load_settings()
    wsw = settings.overtime.week_start_weekday
    department, _sep, role_title = role.partition("||")
    if not department or not role_title:
        return _back(return_to, err="Choose a role.")
    shift_day = _parse_date(day)
    if shift_day is None:
        return _back(return_to, err="Choose a date.")
    try:
        parse_hhmm(start), parse_hhmm(end)
    except ValueError:
        return _back(return_to, err="Enter a start and end time.")
    if start == end:
        return _back(return_to, err="A shift can't start and end at the same time.")
    st, en = schedule.build_times(shift_day, start, end)
    length_min = elapsed_hours(st, en) * 60
    try:
        brk = int(break_minutes or 0)
    except ValueError:
        return _back(return_to, err="Break must be a whole number of minutes.")
    if brk < 0 or brk >= length_min:
        return _back(return_to, err="The break must be shorter than the shift.")
    break_at = None
    if brk and break_time:
        try:
            bt = datetime.combine(shift_day, parse_hhmm(break_time))
        except ValueError:
            return _back(return_to, err="Enter the break time as HH:MM.")
        if bt < st:
            bt += timedelta(days=1)          # a break after midnight
        break_at = int((bt - st).total_seconds() // 60)
        if break_at + brk > (en - st).total_seconds() / 60:
            return _back(return_to, err="The break has to fit inside the shift.")

    emp_id = employee_id or None
    if emp_id:
        emp = repo.get_employee(emp_id)
        if emp is None or not emp.active:
            return _back(return_to, err="That employee isn't active.")
        if schedule.holds_role(emp, department, role_title) is None:
            return _back(return_to, err=f"{emp.name} doesn't hold the {role_title} role.")

    fields = {"employee_id": emp_id, "department": department, "role_title": role_title,
              "break_minutes": brk, "break_at": break_at, "note": note.strip()}

    if not shift_id:
        until = _parse_date(repeat_until)
        if repeat_until and (until is None or until < shift_day):
            return _back(return_to, err="Repeat-until must be on or after the shift's date.")
        days = [shift_day]
        for value in also:
            extra = _parse_date(value)
            if extra is None:
                return _back(return_to, err="One of the extra days isn't a date.")
            if extra not in days:
                days.append(extra)
        if len(days) > 7:
            return _back(return_to, err="Add a shift on up to 7 days at a time.")
        new = []
        for d in sorted(days):
            d_st, d_en = schedule.build_times(d, start, end)
            # Each day repeats weekly on its own, as its own series.
            count = max(1, min((until - d).days // 7 + 1, schedule.MAX_REPEAT_WEEKS)) if until else 1
            series = repo.new_id() if count > 1 else None
            new += [ScheduledShift(id=repo.new_id(), series_id=series,
                                   start=to_iso(d_st + timedelta(weeks=k)),
                                   end=to_iso(d_en + timedelta(weeks=k)), **fields)
                    for k in range(count)]
        with _recording(_added_label(new, _names()), return_to):
            schedule.add_shifts(new, wsw)
        audit.log("schedule_shift_added", "admin", shift_ids=[s.id for s in new],
                  employee_id=emp_id, department=department, role_title=role_title,
                  start=new[0].start, end=new[0].end, days=[d.isoformat() for d in sorted(days)],
                  repeat_until=until.isoformat() if until else None)
        if len(new) == 1:
            msg = "Shift added"
        elif len(days) == 1:
            msg = f"{len(new)} weekly shifts added"
        else:
            msg = f"{len(new)} shifts added"
        return _back(return_to, ok=msg)

    old_week = _parse_date(week)
    old = schedule.find_shift(old_week, shift_id) if old_week else None
    if old is None:
        return _back(return_to, err="That shift no longer exists.")
    if versions.stale(version, old):
        return _back(return_to, err=versions.message("This shift"))

    if scope == "following" and old.series_id:
        delta = st - parse_iso(old.start)
        length = en - st
        targets = schedule.series_from(old.series_id, parse_iso(old.start), wsw)
        whose = _names().shift(old)
        label = f"Edited {len(targets)} repeats of {whose}" if len(targets) > 1 else f"Edited {whose}"
        with _recording(label, return_to):
            for ws, s in targets:
                new_start = parse_iso(s.start) + delta
                schedule.replace_shift(ws, s.model_copy(update={
                    **fields, "start": to_iso(new_start), "end": to_iso(new_start + length)}), wsw)
        audit.log("schedule_shift_edited", "admin", shift_ids=[s.id for _, s in targets],
                  series_id=old.series_id, before=old.model_dump(),
                  after={**fields, "start": to_iso(st), "end": to_iso(en)})
        return _back(return_to, ok=f"{len(targets)} shifts updated")

    updated = old.model_copy(update={**fields, "start": to_iso(st), "end": to_iso(en)})
    with _recording(f"Edited {_names().shift(old)}", return_to):
        schedule.replace_shift(old_week, updated, wsw)
    audit.log("schedule_shift_edited", "admin", shift_id=shift_id,
              before=old.model_dump(), after=updated.model_dump())
    return _back(return_to, ok="Shift updated")


def _moved_break(old: ScheduledShift, st: datetime, en: datetime) -> int | None:
    """A dragged shift's break: moved with it when the whole shift moves,
    kept at the same clock time when an end is dragged, and dropped (to plan
    again) if it no longer fits."""
    if old.break_at is None:
        return None
    o_st, o_en = parse_iso(old.start), parse_iso(old.end)
    at = old.break_at if en - st == o_en - o_st else old.break_at + int((o_st - st).total_seconds() // 60)
    fits = 0 <= at and at + old.break_minutes <= (en - st).total_seconds() / 60
    return at if fits else None


@router.post("/shift/move")
def shift_move(
    request: Request,
    shift_id: str = Form(...),
    week: str = Form(...),
    start: str = Form(...),
    end: str = Form(...),
    version: str = Form(""),
    _: str = Depends(require_staff),
):
    """Drag on the day timeline: new start/end for one shift. JSON reply.
    Refused when the shift was changed since the page was opened (``version``)."""
    wsw = repo.load_settings().overtime.week_start_weekday
    old_week = _parse_date(week)
    old = schedule.find_shift(old_week, shift_id) if old_week else None
    if old is None:
        return JSONResponse({"error": "That shift no longer exists."}, status_code=404)
    if versions.stale(version, old):
        return _drag_stale()
    try:
        st, en = parse_iso(start), parse_iso(end)
    except ValueError:
        return JSONResponse({"error": "Invalid time."}, status_code=400)
    minutes = elapsed_hours(st, en) * 60
    if minutes <= old.break_minutes or minutes > schedule.MAX_SHIFT_HOURS * 60:
        return JSONResponse({"error": "That shift length isn't allowed."}, status_code=400)
    updated = old.model_copy(update={"start": to_iso(st), "end": to_iso(en),
                                     "break_at": _moved_break(old, st, en)})
    same_length = en - st == parse_iso(old.end) - parse_iso(old.start)
    whose = _names().shift(old)
    with schedule_undo.recording(f"Moved {whose}" if same_length else f"Changed the times of {whose}",
                                 shown=[old_week]):
        schedule.replace_shift(old_week, updated, wsw)
    audit.log("schedule_shift_edited", "admin", shift_id=shift_id,
              before={"start": old.start, "end": old.end},
              after={"start": updated.start, "end": updated.end})
    return JSONResponse({"ok": True})


@router.post("/shift/delete")
def shift_delete(
    request: Request,
    return_to: str = Form("/admin/schedule"),
    shift_id: str = Form(...),
    week: str = Form(...),
    scope: str = Form("one"),
    version: str = Form(""),
    _: str = Depends(require_staff),
):
    """The shift dialog's Delete. Refused, like a save, when the shift was
    changed since the page was opened (``version``, see app/versions.py)."""
    wsw = repo.load_settings().overtime.week_start_weekday
    ws = _parse_date(week)
    old = schedule.find_shift(ws, shift_id) if ws else None
    if old is None:
        return _back(return_to, err="That shift no longer exists.")
    if versions.stale(version, old):
        return _back(return_to, err="This shift was changed by someone else after you opened this "
                                    "page, so it wasn't deleted. This is the latest version: check "
                                    "it and try again.")
    if scope == "following" and old.series_id:
        targets = schedule.series_from(old.series_id, parse_iso(old.start), wsw)
    else:
        targets = [(ws, old)]
    by_week: dict[date, set[str]] = {}
    for w, s in targets:
        by_week.setdefault(w, set()).add(s.id)
    whose = _names().shift(old)
    with _recording(f"Deleted {len(targets)} repeats of {whose}" if len(targets) > 1
                    else f"Deleted {whose}", return_to):
        for w, ids in by_week.items():
            schedule.remove_shifts(w, ids)
    audit.log("schedule_shift_deleted", "admin", shifts=[s.model_dump() for _, s in targets])
    return _back(return_to, ok="Shift deleted" if len(targets) == 1 else f"{len(targets)} shifts deleted")


# --- Week actions ------------------------------------------------------------

def _week_from_form(week: str, wsw: int) -> date | None:
    d = _parse_date(week)
    return week_start_for(d, wsw) if d else None


@router.post("/publish")
def publish(request: Request, week: str = Form(...), return_to: str = Form("/admin/schedule"),
            _: str = Depends(require_staff)):
    settings = repo.load_settings()
    ws = _week_from_form(week, settings.overtime.week_start_weekday)
    if ws is None:
        return _back(return_to, err="Invalid week.")
    wp = schedule.analyze_week(ws, settings)
    if wp.blocking_count:
        return _back(return_to, err=f"Fix the {wp.blocking_count} conflict(s) marked in red before publishing.")
    schedule.publish(ws)
    audit.log("schedule_published", "admin", week=ws.isoformat(), shifts=len(wp.shifts))
    return _back(return_to, ok=f"Week of {ws:%b} {ws.day} published to the kiosk")


@router.post("/autofill")
def autofill(request: Request, week: str = Form(...), allow_warnings: str = Form(""),
             include_needs: str = Form(""), return_to: str = Form("/admin/schedule"),
             _: str = Depends(require_staff)):
    """Assign the week's open shifts to the best free candidates (a draft)."""
    settings = repo.load_settings()
    ws = _week_from_form(week, settings.overtime.week_start_weekday)
    if ws is None:
        return _back(return_to, err="Invalid week.")
    with _recording("Auto-filled open shifts", return_to, [ws]):
        report = assign.autofill(ws, settings, allow_warnings=bool(allow_warnings),
                                 include_needs=bool(include_needs))
    audit.log("schedule_autofilled", "admin", week=ws.isoformat(),
              allow_warnings=bool(allow_warnings), include_needs=bool(include_needs),
              assigned=len(report.assigned), left_open=len(report.left_open),
              needs_added=report.needs_added)
    return _back(return_to, ok=report.message())


@router.post("/breaks/plan")
def breaks_plan(request: Request, week: str = Form(...), day: str = Form(""),
                keep: str = Form(""), return_to: str = Form("/admin/schedule"),
                _: str = Depends(require_staff)):
    """Plan when each shift's break starts so roles stay at their minimums."""
    settings = repo.load_settings()
    ws = _week_from_form(week, settings.overtime.week_start_weekday)
    if ws is None:
        return _back(return_to, err="Invalid week.")
    on = _parse_date(day)
    with _recording("Planned breaks" + (f" on {on:%a}" if on else ""), return_to, [ws]):
        report = schedule.place_breaks(ws, settings, day=on, replace=not keep)
    audit.log("schedule_breaks_planned", "admin", week=ws.isoformat(), day=day or None,
              placed=report.placed, short=len(report.short))
    return _back(return_to, ok=report.message())


@router.post("/autofill/undo")
def autofill_undo(request: Request, week: str = Form(...), return_to: str = Form("/admin/schedule"),
                  _: str = Depends(require_staff)):
    ws = _week_from_form(week, repo.load_settings().overtime.week_start_weekday)
    if ws is None:
        return _back(return_to, err="Invalid week.")
    with _recording("Undid auto-fill", return_to, [ws]):
        n = assign.undo_autofill(ws)
    audit.log("schedule_autofill_undone", "admin", week=ws.isoformat(), reverted=n)
    return _back(return_to, ok=f"Auto-fill undone: {n} shift(s) are open again")


@router.post("/unpublish")
def unpublish(request: Request, week: str = Form(...), return_to: str = Form("/admin/schedule"),
              _: str = Depends(require_staff)):
    ws = _week_from_form(week, repo.load_settings().overtime.week_start_weekday)
    if ws is None:
        return _back(return_to, err="Invalid week.")
    schedule.unpublish(ws)
    audit.log("schedule_unpublished", "admin", week=ws.isoformat())
    return _back(return_to, ok="Week hidden from the kiosk; the draft is kept")


def _fill_args(count: str, mode: str, limit: int) -> tuple[int, str] | None:
    try:
        n = int(count)
    except ValueError:
        return None
    if not 1 <= n <= limit or mode not in schedule.FILL_MODES:
        return None
    return n, mode


@router.post("/copy")
def copy_forward(
    request: Request,
    week: str = Form(...),
    count: str = Form("1"),
    keep_employees: str = Form(""),
    mode: str = Form("skip"),
    return_to: str = Form("/admin/schedule"),
    _: str = Depends(require_staff),
):
    wsw = repo.load_settings().overtime.week_start_weekday
    ws = _week_from_form(week, wsw)
    args = _fill_args(count, mode, schedule.MAX_FILL_WEEKS)
    if ws is None or args is None:
        return _back(return_to, err="Check the number of weeks.")
    with _recording(f"Copied {schedule_undo.week_label(ws)}", return_to, [ws]) as rec:
        report = schedule.copy_week_forward(ws, args[0], bool(keep_employees), args[1],
                                            repo.load_employees())
        # Named by the weeks it filled, not the number asked for (some may
        # have been left alone).
        rec.label = _week_copy_label(ws, report.weeks)
    audit.log("schedule_copied", "admin", week=ws.isoformat(), weeks=args[0],
              keep_employees=bool(keep_employees), mode=args[1], created=report.created)
    return _back(return_to, ok=report.message(_names()))


@router.post("/copy-week")
def copy_week(
    request: Request,
    source: str = Form(""),
    targets: list[str] = Form([]),
    keep_employees: str = Form(""),
    mode: str = Form("skip"),
    return_to: str = Form("/admin/schedule"),
    _: str = Depends(require_staff),
):
    """Copy a week's draft into the chosen weeks (the month view: drag a week
    onto another, or its "Copy to..."). ``source`` and ``targets`` may be any
    day of their weeks; ``mode`` is copy forward's."""
    wsw = repo.load_settings().overtime.week_start_weekday
    ws = _week_from_form(source, wsw)
    if ws is None:
        return _back(return_to, err="Choose the week to copy.")
    chosen = [_week_from_form(t, wsw) for t in targets]
    if None in chosen:
        return _back(return_to, err="One of the weeks isn't a date.")
    weeks = sorted(set(chosen))
    if not weeks:
        return _back(return_to, err="Choose at least one week to copy it to.")
    if ws in weeks:
        return _back(return_to, err="Choose weeks other than the one you're copying.")
    if len(weeks) > schedule.MAX_FILL_WEEKS:
        return _back(return_to, err=f"Copy into at most {schedule.MAX_FILL_WEEKS} weeks at a time.")
    if mode not in schedule.FILL_MODES:
        return _back(return_to, err="Choose what to do with weeks that already have shifts.")
    if not schedule.load_week(ws).shifts:
        return _back(return_to, err=f"There are no shifts in {schedule_undo.week_label(ws)} to copy.")
    keep = bool(keep_employees)
    with _recording(f"Copied {schedule_undo.week_label(ws)}", return_to, [ws]) as rec:
        report = schedule.copy_week_to(ws, weeks, keep, mode, repo.load_employees())
        rec.label = _week_copy_label(ws, report.weeks)
    audit.log("schedule_week_copied", "admin", week=ws.isoformat(),
              targets=[w.isoformat() for w in weeks], keep_employees=keep, mode=mode,
              created=report.created, opened=report.opened,
              skipped=[w.isoformat() for w in report.skipped_weeks])
    if not report.created:
        spans = ", ".join(_week_span(w) for w in report.skipped_weeks)
        return _back(return_to, err=f"Nothing was copied: every week already had shifts ({spans}).")
    undo = ("Undo puts back what was there." if report.replaced
            else f"Undo takes {schedule_copy.them(report.created)} out again.")
    return _back(return_to, ok=f"{report.message(_names())} {undo}")


def _week_copy_label(ws: date, into: list[date]) -> str:
    """"Copied the week of Nov 8 into next week", "... to the week of Nov
    29", "... into 3 weeks": the weeks the copy filled."""
    what = f"Copied {schedule_undo.week_label(ws)}"
    if into == [ws + timedelta(weeks=1)]:
        return f"{what} into next week"
    if len(into) == 1:
        return f"{what} to {schedule_undo.week_label(into[0])}"
    return f"{what} into {len(into)} weeks"


@router.post("/template/save")
def template_save(
    request: Request,
    week: str = Form(...),
    name: str = Form(...),
    keep_employees: str = Form(""),
    return_to: str = Form("/admin/schedule"),
    _: str = Depends(require_staff),
):
    ws = _week_from_form(week, repo.load_settings().overtime.week_start_weekday)
    name = name.strip()
    if ws is None or not name:
        return _back(return_to, err="Give the template a name.")
    t = schedule.save_template_from_week(name, ws, bool(keep_employees))
    audit.log("schedule_template_saved", "admin", template_id=t.id, name=name,
              week=ws.isoformat(), shifts=len(t.shifts))
    return _back(return_to, ok=f"Saved template \"{name}\" ({len(t.shifts)} shifts)")


@router.post("/template/apply")
def template_apply(
    request: Request,
    template_id: str = Form(...),
    week: str = Form(...),
    count: str = Form("1"),
    every: str = Form("1"),
    keep_employees: str = Form(""),
    mode: str = Form("skip"),
    return_to: str = Form("/admin/schedule"),
    _: str = Depends(require_staff),
):
    wsw = repo.load_settings().overtime.week_start_weekday
    ws = _week_from_form(week, wsw)
    t = schedule.get_template(template_id)
    args = _fill_args(count, mode, schedule.MAX_FILL_WEEKS)
    try:
        step = int(every)
    except ValueError:
        step = 0
    if t is None or ws is None or args is None or not 1 <= step <= 4:
        return _back(return_to, err="Check the template, weeks and repeat options.")
    with _recording(f'Applied template "{t.name}"', return_to, [ws]):
        report = schedule.apply_template(t, ws, args[0], step, bool(keep_employees), args[1],
                                         repo.load_employees())
    audit.log("schedule_template_applied", "admin", template_id=t.id, name=t.name,
              week=ws.isoformat(), weeks=args[0], every=step,
              keep_employees=bool(keep_employees), mode=args[1], created=report.created)
    return _back(return_to, ok=report.message(_names()))


@router.post("/template/delete")
def template_delete(
    request: Request,
    template_id: str = Form(...),
    return_to: str = Form("/admin/schedule"),
    _: str = Depends(require_staff),
):
    t = schedule.get_template(template_id)
    if t is None:
        return _back(return_to, err="That template no longer exists.")
    schedule.delete_template(template_id)
    audit.log("schedule_template_deleted", "admin", template_id=t.id, name=t.name)
    return _back(return_to, ok=f"Deleted template \"{t.name}\"")


# --- Week view: drag, swap, bulk ---------------------------------------------

def _drag_stale(what: str = "That shift was") -> JSONResponse:
    """A drag on a page opened before someone else changed the shift."""
    return JSONResponse({"error": f"{what} changed by someone else after you opened this page, so "
                                  "nothing was changed. Reload the page (F5) to see the latest "
                                  "version, then try again."}, status_code=409)


@router.post("/shift/move-to")
def shift_move_to(request: Request, shift_id: str = Form(...), week: str = Form(...),
                  day: str = Form(...), employee_id: str = Form(""), duplicate: str = Form(""),
                  version: str = Form(""), _: str = Depends(require_staff)):
    """Drag a shift to another day and/or person on the week view (JSON).
    A move (not a copy, which only adds) is refused when the shift was
    changed since the page was opened (``version``)."""
    ws, d = _parse_date(week), _parse_date(day)
    if ws is None or d is None:
        return JSONResponse({"error": "Invalid date."}, status_code=400)
    wsw = repo.load_settings().overtime.week_start_weekday
    before = schedule.find_shift(ws, shift_id)
    if before is not None and not duplicate and versions.stale(version, before):
        return _drag_stale()
    employees = repo.load_employees()
    label = _drag_label(before, d, employee_id or None, bool(duplicate), schedule_undo.Names(employees))
    with schedule_undo.recording(label, shown=[ws]):
        err = schedule_changes.move_shift(ws, shift_id, d, employee_id or None, bool(duplicate),
                                          employees, wsw)
    if err:
        return JSONResponse({"error": err}, status_code=400)
    audit.log("schedule_shift_copied" if duplicate else "schedule_shift_edited", "admin",
              shift_id=shift_id, before=before.model_dump() if before else None,
              day=d.isoformat(), employee_id=employee_id or None)
    return JSONResponse({"ok": True})


@router.post("/shift/swap")
def shift_swap(request: Request, week: str = Form(...), a: str = Form(...), b: str = Form(...),
               version_a: str = Form(""), version_b: str = Form(""),
               _: str = Depends(require_staff)):
    """Drop one shift on another: swap the people on them (JSON). Refused
    when either was changed since the page was opened (``version_a``, ``_b``)."""
    ws = _parse_date(week)
    if ws is None:
        return JSONResponse({"error": "Invalid week."}, status_code=400)
    employees = repo.load_employees()
    sa, sb = schedule.find_shift(ws, a), schedule.find_shift(ws, b)
    if (sa is not None and versions.stale(version_a, sa)) or (sb is not None and versions.stale(version_b, sb)):
        return _drag_stale("One of those shifts was")
    label = "Swapped two shifts"
    if sa and sb:
        names = schedule_undo.Names(employees)
        label = (f"Swapped {names.person(sa.employee_id)} and {names.person(sb.employee_id)}"
                 if sa.employee_id and sb.employee_id
                 else f"Swapped {names.shift(sa)} and {names.shift(sb)}")
    with schedule_undo.recording(label, shown=[ws]):
        err = schedule_changes.swap_shifts(ws, a, b, employees)
    if err:
        return JSONResponse({"error": err}, status_code=400)
    audit.log("schedule_shifts_swapped", "admin", week=ws.isoformat(), shifts=[a, b])
    return JSONResponse({"ok": True})


@router.post("/bulk")
def bulk(request: Request, week: str = Form(...), shift_ids: list[str] = Form([]),
         action: str = Form(...), employee_id: str = Form(""), days: int = Form(0),
         copy_days: int = Form(1), versions_sent: list[str] = Form([], alias="versions"),
         return_to: str = Form("/admin/schedule"), _: str = Depends(require_staff)):
    """One action on the shifts selected on the week view. ``versions``:
    "id:version" for each shift as the page showed it; a change (not a
    duplicate, which only adds) is refused when one of them was changed
    since (see _changed_since)."""
    settings = repo.load_settings()
    ws = _parse_date(week)
    if action in ("earlier", "later"):
        action, days = "shift", (-1 if action == "earlier" else 1)
    elif action == "copy":
        days = copy_days
    if ws is None or not shift_ids or action not in ("open", "assign", "delete", "shift", "copy"):
        return _back(return_to, err="Select some shifts and an action.")
    if action in ("shift", "copy") and days not in (-7, -1, 1, 7):
        return _back(return_to, err="Move or duplicate by a day or a week.")
    if action == "assign" and not employee_id:
        return _back(return_to, err="Choose who to assign them to.")
    if action != "copy" and _changed_since(ws, versions_sent):
        return _back(return_to, err=_changed_message(len(shift_ids)))
    employees = repo.load_employees()
    names = schedule_undo.Names(employees)
    with _recording("Changed shifts", return_to, [ws]) as rec:
        res = schedule_changes.bulk_change(ws, shift_ids, action, employees, employee_id, days,
                                           settings.overtime.week_start_weekday)
        rec.label = _bulk_label(action, res.done, days, employee_id, names)
    audit.log("schedule_bulk_change", "admin", week=ws.isoformat(), bulk_action=action,
              shift_ids=shift_ids, employee_id=employee_id or None, days=days, done=res.done)
    ok, msg = _bulk_message(action, res, days, names.person(employee_id))
    return _back(return_to, ok=msg) if ok else _back(return_to, err=msg)


_COPY_TO = {1: "to the next day", -1: "to the day before", 7: "into next week", -7: "into last week"}


def _was(n: int) -> str:
    return "was" if n == 1 else "were"


def _bulk_message(action: str, res: schedule_changes.BulkResult, days: int,
                  who: str) -> tuple[bool, str]:
    """(ok, message) after a bulk action: what changed and that Undo puts it
    back, then what was left as it was and why ("3 shift(s) made open; 2
    were already open. Undo puts them back."). When nothing changed it says
    so, without a word of Undo: this action left nothing to undo, and Undo
    would take back an earlier change. ok is False when nothing changed
    because shifts were skipped or gone."""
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
        return (not (res.skipped or res.missing),
                "Nothing changed" + (f": {'; '.join(notes)}." if notes else "."))
    msg = "; ".join([f"{res.done} shift(s) {verbs[action]}", *notes])
    if action == "copy":
        return True, f"{msg}. Undo takes the {'copy' if res.done == 1 else 'copies'} out again."
    return True, f"{msg}. Undo puts {schedule_copy.them(res.done)} back."


def _changed_since(ws: date, sent: list[str]) -> bool:
    """Whether one of the shifts a page sent ("id:version", as it showed
    them) was changed since it was opened (on another PC or page). Shifts no
    longer there don't count: the action leaves them out and says so."""
    current = {s.id: s for s in schedule.load_week(ws).shifts}
    for item in sent:
        shift_id, _sep, version = item.partition(":")
        s = current.get(shift_id)
        if s is not None and versions.stale(version, s):
            return True
    return False


def _changed_message(n: int) -> str:
    what = "That shift was" if n == 1 else "Some of those shifts were"
    return (f"{what} changed by someone else after you opened this page, so nothing was "
            "changed. This is the latest version: check it and try again.")


def _bulk_label(action: str, done: int, days: int, employee_id: str,
                names: schedule_undo.Names) -> str:
    """"Deleted 4 shifts", "Assigned 3 shifts to Ben", "Moved 3 shifts a day
    later", "Duplicated 3 shifts into next week"..."""
    n = schedule_undo.plural(done, "shift")
    if action == "open":
        return f"Made {n} open"
    if action == "assign":
        return f"Assigned {n} to {names.person(employee_id)}"
    if action == "delete":
        return f"Deleted {n}"
    if action == "copy":
        return f"Duplicated {n} {_COPY_TO[days]}"
    step = "a week" if abs(days) == 7 else "a day"
    return f"Moved {n} {step} {'later' if days > 0 else 'earlier'}"


# --- Copy, cut and paste; copy a day ------------------------------------------

@router.post("/paste")
def paste(request: Request, items: list[str] = Form([]), mode: str = Form("copy"),
          day: str = Form(""), row: str = Form(""), return_to: str = Form("/admin/schedule"),
          _: str = Depends(require_staff)):
    """Paste shifts copied or cut on the week, day or month view (the
    clipboard is kept in the browser): ``items`` are "WEEK|SHIFT_ID". The
    earliest lands on ``day``; ``row`` "" keeps each one's person, "open"
    makes them open, an employee id gives them to that person. See
    app/schedule_copy.py."""
    wsw = repo.load_settings().overtime.week_start_weekday
    if not items:
        return _back(return_to, err="Copy or cut some shifts first.")
    if len(items) > schedule_copy.MAX_PASTE:
        return _back(return_to, err=f"Paste up to {schedule_copy.MAX_PASTE} shifts at a time.")
    parsed = schedule_copy.parse_items(items, wsw)
    if parsed is None:
        return _back(return_to, err="The copied shifts couldn't be read. Copy them again.")
    d = _parse_date(day)
    if d is None or mode not in ("copy", "cut"):
        return _back(return_to, err="Choose a day to paste on.")
    employees = repo.load_employees()
    if row not in ("", "open"):
        emp = next((e for e in employees if e.id == row), None)
        if emp is None or not emp.active:
            return _back(return_to, err="That employee isn't active.")
    names, cut = schedule_undo.Names(employees), mode == "cut"
    with _recording("Pasted shifts", return_to, [week_start_for(d, wsw)]) as rec:
        report = schedule_copy.paste(parsed, cut, d, row, employees, wsw)
        rec.label = schedule_copy.paste_label(report, cut, d, names)
    if not report.created:
        return _back(return_to, err="Nothing was pasted: the copied shifts are no longer on the "
                                    "schedule (deleted or moved since). Copy them again.")
    audit.log("schedule_pasted", "admin", paste_mode=mode, day=d.isoformat(), row=row or None,
              shift_ids=[i for _, i in parsed], created=report.created, opened=report.opened,
              missing=report.missing, removed=report.removed)
    return _back(return_to, ok=schedule_copy.paste_message(report, cut, d, names))


@router.post("/copy-day")
def copy_day(request: Request, day: str = Form(""), targets: list[str] = Form([]),
             weeks: str = Form("0"), keep_employees: str = Form(""), mode: str = Form("add"),
             department: str = Form(""), return_to: str = Form("/admin/schedule"),
             _: str = Depends(require_staff)):
    """Copy a day's draft shifts (one department's, if given) to the ticked
    days, and to the same days for the next ``weeks`` weeks."""
    wsw = repo.load_settings().overtime.week_start_weekday
    source = _parse_date(day)
    if source is None:
        return _back(return_to, err="Choose the day to copy.")
    chosen = [_parse_date(t) for t in targets]
    if None in chosen:
        return _back(return_to, err="One of the days isn't a date.")
    if source in chosen:
        return _back(return_to, err="Tick days other than the one you're copying.")
    if len(chosen) > schedule_copy.MAX_COPY_DAYS:
        return _back(return_to, err=f"Copy to at most {schedule_copy.MAX_COPY_DAYS} days at a time.")
    try:
        n_weeks = int(weeks or 0)
    except ValueError:
        n_weeks = -1
    if not 0 <= n_weeks <= schedule_copy.MAX_COPY_WEEKS:
        return _back(return_to, err=f"Copy into up to {schedule_copy.MAX_COPY_WEEKS} more weeks.")
    if mode not in schedule_copy.COPY_DAY_MODES:
        return _back(return_to, err="Choose what to do with days that already have shifts.")
    dates = schedule_copy.copy_targets(source, chosen, n_weeks)
    if not dates:
        return _back(return_to, err="Tick at least one day to copy it to, or choose more weeks.")
    department = department.strip()
    if not schedule_copy.day_sources(source, department, wsw):
        what = f"{department} shifts" if department else "shifts"
        return _back(return_to, err=f"There are no {what} on {schedule_undo.day_label(source)} to copy.")
    employees = repo.load_employees()
    keep = bool(keep_employees)
    with _recording("Copied a day", return_to, [week_start_for(source, wsw)]) as rec:
        report = schedule_copy.copy_day(source, dates, keep, mode, department, employees, wsw)
        if report.days:
            rec.label = schedule_copy.copy_day_label(report, source, department)
    if not report.created:
        days = ", ".join(schedule_undo.day_label(x) for x in report.skipped_days)
        return _back(return_to, err=f"Nothing was copied: every day already had shifts ({days}).")
    audit.log("schedule_day_copied", "admin", day=source.isoformat(),
              targets=[x.isoformat() for x in report.days], weeks=n_weeks, keep_employees=keep,
              copy_mode=mode, department=department or None, created=report.created,
              opened=report.opened, replaced=report.replaced,
              skipped=[x.isoformat() for x in report.skipped_days])
    return _back(return_to, ok=schedule_copy.copy_day_message(report, keep, schedule_undo.Names(employees)))


# --- Undo and redo -----------------------------------------------------------

def _undo_or_redo(kind: str, weeks: list[str], entry_id: str, return_to: str):
    wsw = repo.load_settings().overtime.week_start_weekday
    shown = sorted({ws for ws in (_week_from_form(w, wsw) for w in weeks) if ws})
    if not shown or not entry_id:
        return _back(return_to, err=f"There's nothing to {kind}.")
    try:
        if kind == "undo":
            entry = schedule_undo.apply_undo(entry_id, shown)
        else:
            entry = schedule_undo.apply_redo(entry_id, shown)
    except schedule_undo.UndoError as exc:
        return _back(return_to, err=str(exc))
    label = entry.get("label", "")
    audit.log("schedule_undone" if kind == "undo" else "schedule_redone", "admin",
              label=label, weeks=sorted(entry["weeks"]))
    # Someone else's change (another person, or another PC): say whose.
    done = f"{'Undone' if kind == 'undo' else 'Redone'}: {label} {schedule_undo.whose(entry)}"
    return _back(return_to, ok=done.strip())


@router.post("/undo")
def undo(request: Request, weeks: list[str] = Form([]), entry_id: str = Form(""),
         return_to: str = Form("/admin/schedule"), _: str = Depends(require_staff)):
    """Undo the newest change to the weeks the page shows (``weeks``), if it
    is still the one the button offered (``entry_id``)."""
    return _undo_or_redo("undo", weeks, entry_id, return_to)


@router.post("/redo")
def redo(request: Request, weeks: list[str] = Form([]), entry_id: str = Form(""),
         return_to: str = Form("/admin/schedule"), _: str = Depends(require_staff)):
    """Redo the newest undone change to the weeks the page shows."""
    return _undo_or_redo("redo", weeks, entry_id, return_to)


@router.post("/restore")
def restore_retired(request: Request, return_to: str = Form("/admin/schedule"),
                    _: str = Depends(require_staff)):
    """"Restore previous draft" became Undo. A page opened before the update
    may still show the old button: say what to use instead (nothing changes)."""
    return _back(return_to, err="Restore previous draft is now Undo: use the Undo button "
                                "(Ctrl+Z) on the week.")


@router.post("/employee/release")
def employee_release(request: Request, employee_id: str = Form(...),
                     return_to: str = Form("/admin/employees"), _: str = Depends(require_staff)):
    """Make an employee's future shifts that no longer work for them open."""
    emp = repo.get_employee(employee_id)
    dest = "/admin/employees" if return_to == "/admin/employees" else None
    if emp is None:
        msg = "err=" + quote_plus("Unknown employee.")
        return redirect(f"{dest}?{msg}") if dest else _back(return_to, err="Unknown employee.")
    with _recording(f"Made {_names().person(emp.id)}'s shifts open", return_to):
        n = schedule_changes.release_problem_shifts(
            emp, now_local(), repo.load_settings().overtime.week_start_weekday)
    audit.log("schedule_shifts_released", "admin", employee_id=emp.id, count=n)
    text = f"{n} of {emp.name}'s future shift(s) are now open shifts"
    return redirect(f"{dest}?ok={quote_plus(text)}") if dest else _back(return_to, ok=text)


# --- Version history ---------------------------------------------------------

def _shift_line(s: ScheduledShift, names: dict[str, str]) -> str:
    st, en = parse_iso(s.start), parse_iso(s.end)
    who = names.get(s.employee_id, "(unknown)") if s.employee_id else "Open shift"
    return f"{st:%a %b} {st.day} {schedule.short_time(st)}–{schedule.short_time(en)} · {s.role_title} · {who}"


def _diff(old: list[ScheduledShift], new: list[ScheduledShift], names: dict[str, str]) -> dict:
    added, changed, removed = schedule.compare_versions(old, new)
    before = {s.id: s for s in old}
    return {
        "added": [_shift_line(s, names) for s in sorted(new, key=lambda s: s.start) if s.id in added],
        "changed": [(_shift_line(before[s.id], names), _shift_line(s, names))
                    for s in sorted(new, key=lambda s: s.start) if s.id in changed],
        "removed": [_shift_line(s, names) for s in sorted(removed, key=lambda s: s.start)],
    }


@router.get("/history")
def history_page(request: Request, week: str | None = None, _: str = Depends(require_staff)):
    settings = repo.load_settings()
    wsw = settings.overtime.week_start_weekday
    ws = week_start_for(_parse_date(week) or now_local().date(), wsw)
    w = schedule.load_week(ws)
    names = repo.display_names(repo.load_employees())
    versions = [(v["published_at"], [ScheduledShift(**s) for s in v["shifts"]]) for v in w.history]
    if w.published_shifts is not None:
        versions.append((w.published_at, w.published_shifts))
    rows, prev = [], []
    for i, (at, shifts) in enumerate(versions):
        rows.append({"at": parse_iso(at) if at else None, "count": len(shifts),
                     "current": w.published_shifts is not None and i == len(versions) - 1,
                     "diff": _diff(prev, shifts, names) if i else None})
        prev = shifts
    draft_diff = _diff(w.published_shifts, w.shifts, names) if w.published_shifts is not None else None
    return templates.TemplateResponse(request, "admin_schedule_history.html", {
        "week_start": ws, "week_end": ws + timedelta(days=6),
        "versions": list(reversed(rows)), "draft_diff": draft_diff,
        "fmt": lambda dt: f"{dt:%a %b} {dt.day}, {format_ampm(dt)}",
    })


# --- Printable week ----------------------------------------------------------

@router.get("/print")
def print_week(request: Request, week: str | None = None, version: str = "",
               _: str = Depends(require_staff)):
    """One page to post on the wall: the published version (or the draft)."""
    settings = repo.load_settings()
    employees = repo.load_employees()
    wsw = settings.overtime.week_start_weekday
    ws = week_start_for(_parse_date(week) or now_local().date(), wsw)
    w = schedule.load_week(ws)
    use_draft = version == "draft" or w.published_shifts is None
    shifts = w.shifts if use_draft else w.published_shifts
    days = [ws + timedelta(days=i) for i in range(7)]
    by_id = {e.id: e for e in employees}
    rows: dict[str, dict] = {}
    open_by_day: dict[date, list[str]] = {d: [] for d in days}
    for s in sorted(shifts, key=lambda s: s.start):
        st, en = parse_iso(s.start), parse_iso(s.end)
        label = f"{schedule.short_time(st)}–{schedule.short_time(en)}"
        b = schedule.break_window(s)
        if b:
            label += f" (break {schedule.short_time(b[0])})"
        if not s.employee_id:
            open_by_day[st.date()].append(f"{label} {s.role_title}")
            continue
        e = by_id.get(s.employee_id)
        row = rows.setdefault(s.employee_id, {
            "name": e.short_name if e else "(unknown)",
            "department": e.roles[0].department if e and e.roles else s.department,
            "days": {d: [] for d in days}, "hours": 0.0,
            "multi": bool(e and len(e.roles) > 1)})
        row["days"][st.date()].append(label + (f" {s.role_title}" if row["multi"] else ""))
        row["hours"] += max(0.0, elapsed_hours(st, en) - s.break_minutes / 60)
    groups: dict[str, list[dict]] = {}
    for r in sorted(rows.values(), key=lambda r: (r["department"].lower(), r["name"].lower())):
        groups.setdefault(r["department"], []).append(r)
    dh = hours.days_hours(days, settings)
    return templates.TemplateResponse(request, "admin_schedule_print.html", {
        "week_start": ws, "week_end": ws + timedelta(days=6), "days": days,
        "hours": dh, "groups": groups, "open_by_day": open_by_day,
        "is_draft": use_draft, "published": w.published_shifts is not None,
        "printed": now_local(),
    })


# --- Overview ----------------------------------------------------------------

@router.get("/overview")
def overview_page(request: Request, staff: str = Depends(require_staff)):
    """The next weeks at a glance, plus what needs attention now."""
    settings = repo.load_settings()
    employees = repo.load_employees()
    wsw = settings.overtime.week_start_weekday
    today = now_local().date()
    this_week = week_start_for(today, wsw)
    weeks = [schedule.analyze_week(this_week + timedelta(weeks=k), settings, employees)
             for k in range(8)]
    if not can_see_pay(staff):
        for wp in weeks:
            wp.hide_pay()
    names = repo.display_names(employees)
    horizon = (this_week + timedelta(weeks=8)).isoformat()
    pending = [{"t": t, "name": names.get(t.employee_id, "(unknown)"),
                "label": availability.time_off_label(t)}
               for t in availability.load_time_off()
               if t.status == "pending" and today.isoformat() <= t.end and t.start < horizon]
    so_far = [it for it in attendance.week_attendance(this_week, settings, employees)
              if it.status in ("late", "no_show")]
    return templates.TemplateResponse(request, "admin_schedule_overview.html", {
        "weeks": weeks, "this_week": this_week, "pending": pending,
        "conflicts": schedule_changes.published_conflicts(settings, employees),
        "late": sum(1 for it in so_far if it.status == "late"),
        "no_shows": sum(1 for it in so_far if it.status == "no_show"),
        "next_week": weeks[1],
    })


# --- Templates page and rotations --------------------------------------------

@router.get("/templates")
def templates_page(request: Request, id: str = "", ok: str | None = None, err: str | None = None,
                   _: str = Depends(require_staff)):
    settings = repo.load_settings()
    employees = repo.load_employees()
    tlist = schedule.load_templates()
    current = next((t for t in tlist if t.id == id), tlist[0] if tlist else None)
    wsw = settings.overtime.week_start_weekday
    day_names = [(date(2026, 1, 5) + timedelta(days=(wsw + i) % 7)).strftime("%A") for i in range(7)]
    return templates.TemplateResponse(request, "admin_schedule_templates.html", {
        "templates_list": tlist, "current": current, "day_names": day_names,
        "roles": [{"value": f"{d}||{t}", "label": f"{t} — {d}"}
                  for d, t in schedule.role_options(settings, employees)],
        "employees": [{"id": e.id, "name": e.name,
                       "roles": [f"{r.department}||{r.title}" for r in e.roles]}
                      for e in sorted(employees, key=lambda e: e.name.lower()) if e.active],
        "this_week": week_start_for(now_local().date(), wsw),
        "ok": ok, "err": err,
    })


@router.post("/template/update")
def template_update(request: Request, template_id: str = Form(...), name: str = Form(...),
                    shifts_json: str = Form("[]"), version: str = Form(""),
                    _: str = Depends(require_staff)):
    """Save an edited template: its name and every shift."""
    t = schedule.get_template(template_id)
    back = f"/admin/schedule/templates?id={template_id}"
    if t is None:
        return _back("/admin/schedule/templates", err="That template no longer exists.")
    if versions.stale(version, t):
        return _back(back, err=versions.message(f"The template \"{t.name}\""))
    try:
        rows = json.loads(shifts_json)
        shifts = []
        for r in rows:
            department, _sep, title = (r.get("role") or "").partition("||")
            if not department or r.get("start") == r.get("end"):
                raise ValueError
            shifts.append(TemplateShift(
                day=int(r["day"]), start=r["start"], end=r["end"], department=department,
                role_title=title, employee_id=r.get("employee_id") or None,
                break_minutes=max(0, int(r.get("break_minutes") or 0)),
                break_at=r.get("break_at") if r.get("break_minutes") else None,
                note=(r.get("note") or "").strip()[:80]))
    except (ValueError, KeyError, TypeError, ValidationError):
        return _back(back, err="Each shift needs a role and different start and end times.")
    edited = t.model_copy(update={"name": name.strip()[:60] or t.name, "shifts": shifts})
    schedule.save_template(edited)
    audit.log("schedule_template_edited", "admin", template_id=t.id, name=edited.name,
              shifts=len(shifts))
    return _back(back, ok=f"Saved \"{edited.name}\" ({len(shifts)} shifts)")


@router.post("/template/rotation")
def template_rotation(request: Request, template_ids: list[str] = Form([]), week: str = Form(...),
                      count: str = Form("4"), keep_employees: str = Form(""), mode: str = Form("skip"),
                      return_to: str = Form("/admin/schedule/templates"),
                      _: str = Depends(require_staff)):
    """Apply templates in turn, one per week (A, B, A, B...)."""
    wsw = repo.load_settings().overtime.week_start_weekday
    ws = _week_from_form(week, wsw)
    chosen = [schedule.get_template(i) for i in template_ids if i]
    args = _fill_args(count, mode, schedule.MAX_FILL_WEEKS)
    if ws is None or len(chosen) < 2 or None in chosen or args is None:
        return _back(return_to, err="Choose at least two templates, a start week and how many weeks.")
    names = " / ".join(t.name for t in chosen)
    with _recording(f"Applied the {names} rotation", return_to):
        report = schedule.apply_rotation(chosen, ws, args[0], bool(keep_employees), args[1],
                                         repo.load_employees())
    audit.log("schedule_rotation_applied", "admin", templates=[t.name for t in chosen],
              week=ws.isoformat(), weeks=args[0], mode=args[1], created=report.created)
    return _back(return_to, ok=report.message(_names()))
