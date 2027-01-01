"""
The schedule's web pages: the overview, week roster, day timeline, month
view, templates, version history and printable week, and their buttons: add,
edit and delete shifts (optionally repeating weekly), drag on the timeline and
the week view, bulk actions, paste copied or cut shifts, copy a day, copy a
week forward or into chosen weeks (dragging weeks on the month view, which can
also copy and paste days), templates and rotations, and publishing. The shift
dialog also asks here who can work a shift (app/assign.py) and for its quick
fill picks (app/quick_fill.py).

What the pages show is in app/schedule_pages.py, and what the buttons do, with
the rules, in app/schedule_actions.py: the iPad and Mac app uses both too. The
routes only read the forms, check that a shift wasn't changed since its page
was opened (app/versions.py), and answer.
"""

from __future__ import annotations

import json
from datetime import date, timedelta
from typing import Callable
from urllib.parse import parse_qs, quote_plus, urlsplit

from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import JSONResponse
from pydantic import ValidationError

from .. import (assign, quick_fill, repo, schedule, schedule_actions, schedule_copy, schedule_pages,
               schedule_undo, versions)
from ..checks import Gone, Invalid
from ..deps import can_see_pay, redirect, require_staff, templates
from ..employees import release_shifts
from ..models import TemplateShift
from ..schedule_actions import Done
from ..timeutil import format_ampm, now_local, parse_hhmm, parse_iso, week_start_for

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


def _done(return_to: str, action: Callable[[], Done | str]):
    """Run a button's action, then back to its page with what it says."""
    try:
        done = action()
    except Invalid as exc:
        return _back(return_to, err=str(exc))
    return _back(return_to, ok=done if isinstance(done, str) else done.message)


# --- Pages -------------------------------------------------------------------

@router.get("")
def week_page(request: Request, week: str | None = None, ok: str | None = None,
              err: str | None = None, staff: str = Depends(require_staff)):
    settings = repo.load_settings()
    employees = repo.load_employees()
    wsw = settings.overtime.week_start_weekday
    ws = week_start_for(_parse_date(week) or now_local().date(), wsw)
    wp = schedule_pages.week(ws, settings, employees, can_see_pay(staff))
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
    wp, dp, shifts = schedule_pages.day(day, settings, employees, can_see_pay(staff))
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
    data = schedule_pages.month(first, settings, employees, can_see_pay(staff))
    weeks, shown = data.weeks, data.shown
    # For copying from the grid: the draft shifts starting on each day shown
    # (what a day's Copy puts on the clipboard).
    day_shifts: dict[str, list[dict]] = {}
    for wp in weeks:
        for p in wp.shifts:
            day_shifts.setdefault(p.start.date().isoformat(), []).append(
                {"id": p.id, "week": wp.week_start.isoformat()})
    copy_weeks = [{"iso": ws.isoformat(), "label": schedule_undo.week_span(ws),
                   "short": f"{ws:%b} {ws.day}", "count": n, "page": ws in shown}
                  for ws, n in data.copy_weeks]
    this_month = today.replace(day=1)
    return templates.TemplateResponse(request, "admin_schedule_month.html", {
        "weeks": weeks, "first": first, "today": today,
        "prev_month": data.prev, "next_month": data.next,
        "weekday_names": [(weeks[0].week_start + timedelta(days=i)).strftime("%a") for i in range(7)],
        "month_hours": data.hours, "month_cost": data.cost, "month_open": data.open_count,
        "day_shifts": day_shifts, "copy_weeks": copy_weeks, "copy_ahead": schedule_pages.MONTH_COPY_AHEAD,
        "week_start_weekday": wsw,
        "month_urls": {
            "prev": f"/admin/schedule/month?month={data.prev:%Y-%m}",
            "next": f"/admin/schedule/month?month={data.next:%Y-%m}",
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
    """Who can work a shift, best first (the shift dialog's list)."""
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
    return JSONResponse({"candidates": schedule_pages.candidates(
        department, title, st, en, brk, shift_id, can_see_pay(staff))})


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
    department, _sep, role_title = role.partition("||")
    if not department or not role_title:
        return _back(return_to, err="Choose a role.")
    shift_day = _parse_date(day)
    if shift_day is None:
        return _back(return_to, err="Choose a date.")
    try:
        begins, ends = schedule_actions.times(shift_day, start, end)
        brk = int(break_minutes or 0)
        schedule_actions.check_break(begins, ends, brk)
        break_at = schedule_actions.typed_break_at(begins, ends, brk, break_time)
        schedule_actions.check_person(employee_id, department, role_title)
    except Invalid as exc:
        return _back(return_to, err=str(exc))
    except ValueError:
        return _back(return_to, err="Break must be a whole number of minutes.")
    fields = {"employee_id": employee_id or None, "department": department,
              "role_title": role_title, "break_minutes": brk, "break_at": break_at,
              "note": note.strip()}

    if not shift_id:
        until = _parse_date(repeat_until)
        if repeat_until and until is None:
            return _back(return_to, err="Repeat-until must be on or after the shift's date.")
        extra = [_parse_date(value) for value in also]
        if None in extra:
            return _back(return_to, err="One of the extra days isn't a date.")
        return _done(return_to, lambda: schedule_actions.add(
            fields, [shift_day, *extra], start, end, until, _page_weeks(return_to)))

    old_week = _parse_date(week)
    try:
        old = schedule_actions.find(old_week, shift_id)
    except Gone as exc:
        return _back(return_to, err=str(exc))
    if versions.stale(version, old):
        return _back(return_to, err=versions.message("This shift"))
    following = scope == "following"
    edited = schedule_actions.edits(old_week, old, fields, (begins, ends), following)
    return _done(return_to, lambda: schedule_actions.save_edits(old, edited, following,
                                                                _page_weeks(return_to)))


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
    old_week = _parse_date(week)
    try:
        old = schedule_actions.find(old_week, shift_id)
    except Gone as exc:
        return JSONResponse({"error": str(exc)}, status_code=404)
    if versions.stale(version, old):
        return _drag_stale()
    try:
        begins, ends = parse_iso(start), parse_iso(end)
    except ValueError:
        return JSONResponse({"error": "Invalid time."}, status_code=400)
    return _dragged(lambda: schedule_actions.move(old_week, old, begins, ends))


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
    ws = _parse_date(week)
    try:
        old = schedule_actions.find(ws, shift_id)
    except Gone as exc:
        return _back(return_to, err=str(exc))
    if versions.stale(version, old):
        return _back(return_to, err="This shift was changed by someone else after you opened this "
                                    "page, so it wasn't deleted. This is the latest version: check "
                                    "it and try again.")
    return _done(return_to, lambda: schedule_actions.delete(ws, old, scope == "following",
                                                            _page_weeks(return_to)))


# --- Week actions ------------------------------------------------------------

def _week_from_form(week: str) -> date | None:
    d = _parse_date(week)
    return week_start_for(d, repo.load_settings().overtime.week_start_weekday) if d else None


def _week_action(week: str, return_to: str, action: Callable[[date], Done]):
    ws = _week_from_form(week)
    if ws is None:
        return _back(return_to, err="Invalid week.")
    return _done(return_to, lambda: action(ws))


@router.post("/publish")
def publish(request: Request, week: str = Form(...), return_to: str = Form("/admin/schedule"),
            _: str = Depends(require_staff)):
    return _week_action(week, return_to, schedule_actions.publish)


@router.post("/autofill")
def autofill(request: Request, week: str = Form(...), allow_warnings: str = Form(""),
             include_needs: str = Form(""), return_to: str = Form("/admin/schedule"),
             staff: str = Depends(require_staff)):
    """Assign the week's open shifts to the best free candidates (a draft)."""
    return _week_action(week, return_to, lambda ws: schedule_actions.autofill(
        ws, bool(allow_warnings), bool(include_needs), can_see_pay(staff), _page_weeks(return_to)))


@router.post("/breaks/plan")
def breaks_plan(request: Request, week: str = Form(...), day: str = Form(""),
                keep: str = Form(""), return_to: str = Form("/admin/schedule"),
                _: str = Depends(require_staff)):
    """Plan when each shift's break starts so roles stay at their minimums."""
    return _week_action(week, return_to, lambda ws: schedule_actions.plan_breaks(
        ws, _parse_date(day), bool(keep), _page_weeks(return_to)))


@router.post("/autofill/undo")
def autofill_undo(request: Request, week: str = Form(...), return_to: str = Form("/admin/schedule"),
                  _: str = Depends(require_staff)):
    return _week_action(week, return_to, lambda ws: schedule_actions.undo_autofill(
        ws, _page_weeks(return_to)))


@router.post("/unpublish")
def unpublish(request: Request, week: str = Form(...), return_to: str = Form("/admin/schedule"),
              _: str = Depends(require_staff)):
    return _week_action(week, return_to, schedule_actions.unpublish)


@router.post("/needs/fill")
def needs_fill(request: Request, week: str = Form(...), day: str = Form(""),
               return_to: str = Form("/admin/schedule"), _: str = Depends(require_staff)):
    """Create open shifts for the unfilled places in a week's (or a day's)
    staffing needs, to assign afterwards."""
    return _week_action(week, return_to, lambda ws: schedule_actions.fill_needs(
        ws, _parse_date(day), _page_weeks(return_to)))


def _count(text: str) -> int:
    """A number typed or picked on a form; -1, which nothing allows, when it
    isn't one."""
    try:
        return int(text or 0)
    except ValueError:
        return -1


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
    ws = _week_from_form(week)
    if ws is None:
        return _back(return_to, err="Check the number of weeks.")
    return _done(return_to, lambda: schedule_actions.copy_forward(
        ws, _count(count), bool(keep_employees), mode, _page_weeks(return_to)))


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
    ws = _week_from_form(source)
    if ws is None:
        return _back(return_to, err="Choose the week to copy.")
    chosen = [_week_from_form(t) for t in targets]
    if None in chosen:
        return _back(return_to, err="One of the weeks isn't a date.")
    return _done(return_to, lambda: schedule_actions.copy_week(
        ws, chosen, bool(keep_employees), mode, _page_weeks(return_to)))


# --- Templates ---------------------------------------------------------------

@router.post("/template/save")
def template_save(
    request: Request,
    week: str = Form(...),
    name: str = Form(...),
    keep_employees: str = Form(""),
    return_to: str = Form("/admin/schedule"),
    _: str = Depends(require_staff),
):
    ws = _week_from_form(week)
    if ws is None:
        return _back(return_to, err="Give the template a name.")
    return _done(return_to, lambda: schedule_actions.save_template(name, ws, bool(keep_employees))[1])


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
    ws, t = _week_from_form(week), schedule.get_template(template_id)
    if t is None or ws is None:
        return _back(return_to, err="Check the template, weeks and repeat options.")
    return _done(return_to, lambda: schedule_actions.apply_template(
        t, ws, _count(count), _count(every), bool(keep_employees), mode, _page_weeks(return_to)))


@router.post("/template/delete")
def template_delete(
    request: Request,
    template_id: str = Form(...),
    return_to: str = Form("/admin/schedule"),
    _: str = Depends(require_staff),
):
    return _done(return_to, lambda: schedule_actions.delete_template(
        schedule_actions.template(template_id)))


# --- Week view: drag, swap, bulk ---------------------------------------------

def _drag_stale(what: str = "That shift was") -> JSONResponse:
    """A drag on a page opened before someone else changed the shift."""
    return JSONResponse({"error": f"{what} changed by someone else after you opened this page, so "
                                  "nothing was changed. Reload the page (F5) to see the latest "
                                  "version, then try again."}, status_code=409)


def _dragged(action: Callable[[], Done]) -> JSONResponse:
    """Run a drag's action: {"ok": true}, or the refusal."""
    try:
        action()
    except Invalid as exc:
        return JSONResponse({"error": str(exc)}, status_code=400)
    return JSONResponse({"ok": True})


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
    before = schedule.find_shift(ws, shift_id)
    if before is not None and not duplicate and versions.stale(version, before):
        return _drag_stale()
    return _dragged(lambda: schedule_actions.move_to(ws, shift_id, d, employee_id or None,
                                                     bool(duplicate)))


@router.post("/shift/swap")
def shift_swap(request: Request, week: str = Form(...), a: str = Form(...), b: str = Form(...),
               version_a: str = Form(""), version_b: str = Form(""),
               _: str = Depends(require_staff)):
    """Drop one shift on another: swap the people on them (JSON). Refused
    when either was changed since the page was opened (``version_a``, ``_b``)."""
    ws = _parse_date(week)
    if ws is None:
        return JSONResponse({"error": "Invalid week."}, status_code=400)
    sa, sb = schedule.find_shift(ws, a), schedule.find_shift(ws, b)
    if (sa is not None and versions.stale(version_a, sa)) or (sb is not None and versions.stale(version_b, sb)):
        return _drag_stale("One of those shifts was")
    return _dragged(lambda: schedule_actions.swap(ws, a, b))


@router.post("/bulk")
def bulk(request: Request, week: str = Form(...), shift_ids: list[str] = Form([]),
         action: str = Form(...), employee_id: str = Form(""), days: int = Form(0),
         copy_days: int = Form(1), versions_sent: list[str] = Form([], alias="versions"),
         return_to: str = Form("/admin/schedule"), _: str = Depends(require_staff)):
    """One action on the shifts selected on the week view. ``versions``:
    "id:version" for each shift as the page showed it; a change (not a
    duplicate, which only adds) is refused when one of them was changed
    since (see _changed_since)."""
    ws = _parse_date(week)
    if action in ("earlier", "later"):
        action, days = "shift", (-1 if action == "earlier" else 1)
    elif action == "copy":
        days = copy_days
    try:
        schedule_actions.check_bulk(shift_ids if ws else [], action, employee_id, days)
    except Invalid as exc:
        return _back(return_to, err=str(exc))
    if action != "copy" and _changed_since(ws, versions_sent):
        return _back(return_to, err=_changed_message(len(shift_ids)))
    done = schedule_actions.bulk(ws, shift_ids, action, employee_id, days, _page_weeks(return_to))
    # Nothing changed because shifts were skipped or gone: said as a refusal.
    res = done.report
    if not res.done and (res.skipped or res.missing):
        return _back(return_to, err=done.message)
    return _back(return_to, ok=done.message)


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
    try:
        schedule_actions.check_paste(items)
    except Invalid as exc:
        return _back(return_to, err=str(exc))
    parsed = schedule_copy.parse_items(items, repo.load_settings().overtime.week_start_weekday)
    if parsed is None:
        return _back(return_to, err="The copied shifts couldn't be read. Copy them again.")
    d = _parse_date(day)
    if d is None or mode not in ("copy", "cut"):
        return _back(return_to, err="Choose a day to paste on.")
    return _done(return_to, lambda: schedule_actions.paste(parsed, mode == "cut", d, row,
                                                           _page_weeks(return_to)))


@router.post("/copy-day")
def copy_day(request: Request, day: str = Form(""), targets: list[str] = Form([]),
             weeks: str = Form("0"), keep_employees: str = Form(""), mode: str = Form("add"),
             department: str = Form(""), return_to: str = Form("/admin/schedule"),
             _: str = Depends(require_staff)):
    """Copy a day's draft shifts (one department's, if given) to the ticked
    days, and to the same days for the next ``weeks`` weeks."""
    source = _parse_date(day)
    if source is None:
        return _back(return_to, err="Choose the day to copy.")
    chosen = [_parse_date(t) for t in targets]
    if None in chosen:
        return _back(return_to, err="One of the days isn't a date.")
    return _done(return_to, lambda: schedule_actions.copy_day(
        source, chosen, _count(weeks), bool(keep_employees), mode, department,
        _page_weeks(return_to)))


# --- Undo and redo -----------------------------------------------------------

def _undo_or_redo(kind: str, weeks: list[str], entry_id: str, return_to: str):
    shown = [ws for ws in map(_week_from_form, weeks) if ws]
    try:
        return _done(return_to, lambda: schedule_actions.undo_or_redo(kind, entry_id, shown))
    except schedule_undo.UndoError as exc:
        return _back(return_to, err=str(exc))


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
    text = release_shifts(emp, repo.load_settings(), now_local(), _page_weeks(return_to)).message
    return redirect(f"{dest}?ok={quote_plus(text)}") if dest else _back(return_to, ok=text)


# --- Version history ---------------------------------------------------------

@router.get("/history")
def history_page(request: Request, week: str | None = None, _: str = Depends(require_staff)):
    settings = repo.load_settings()
    wsw = settings.overtime.week_start_weekday
    ws = week_start_for(_parse_date(week) or now_local().date(), wsw)
    published, draft_diff = schedule_pages.history(ws)
    return templates.TemplateResponse(request, "admin_schedule_history.html", {
        "week_start": ws, "week_end": ws + timedelta(days=6),
        "versions": published, "draft_diff": draft_diff,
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
    page = schedule_pages.printed(ws, version == "draft", settings, employees)
    return templates.TemplateResponse(request, "admin_schedule_print.html", {
        "week_start": ws, "week_end": ws + timedelta(days=6), "days": page.days,
        "hours": page.open_hours, "groups": page.groups, "open_by_day": page.open_by_day,
        "is_draft": page.is_draft, "published": page.published, "printed": now_local(),
    })


# --- Overview ----------------------------------------------------------------

@router.get("/overview")
def overview_page(request: Request, staff: str = Depends(require_staff)):
    """The next weeks at a glance, plus what needs attention now."""
    page = schedule_pages.overview(can_see_pay(staff))
    return templates.TemplateResponse(request, "admin_schedule_overview.html", {
        "weeks": page.weeks, "this_week": page.this_week, "pending": page.pending,
        "conflicts": page.conflicts, "late": page.late, "no_shows": page.no_shows,
        "next_week": page.weeks[1],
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
    except (ValueError, KeyError, TypeError, AttributeError, ValidationError):
        return _back(back, err="Each shift needs a role and different start and end times.")
    return _done(back, lambda: schedule_actions.edit_template(t, name, shifts)[1])


@router.post("/template/rotation")
def template_rotation(request: Request, template_ids: list[str] = Form([]), week: str = Form(...),
                      count: str = Form("4"), keep_employees: str = Form(""), mode: str = Form("skip"),
                      return_to: str = Form("/admin/schedule/templates"),
                      _: str = Depends(require_staff)):
    """Apply templates in turn, one per week (A, B, A, B...)."""
    ws = _week_from_form(week)
    chosen = [schedule.get_template(i) for i in template_ids if i]
    if ws is None or None in chosen:
        return _back(return_to, err="Choose at least two templates, a start week and how many weeks.")
    return _done(return_to, lambda: schedule_actions.apply_rotation(
        chosen, ws, _count(count), bool(keep_employees), mode, _page_weeks(return_to)))
