"""
Admin shift scheduling (see app/schedule.py): the week roster, the day
timeline, the month overview, and the actions behind them — add/edit/delete
shifts (optionally repeating weekly), drag on the timeline, copy a week
forward, week templates, and publishing to the kiosk.
"""

from __future__ import annotations

from datetime import date, timedelta
from urllib.parse import quote_plus

from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import JSONResponse

from .. import audit, repo, schedule
from ..deps import redirect, require_admin, templates
from ..models import ScheduledShift
from ..timeutil import now_local, parse_hhmm, parse_iso, to_iso, week_start_for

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
    """What the shift dialog needs: employees with their roles, every role,
    the break rule for the default break, and the week's shifts by id."""
    roles = schedule.role_options(settings, employees)
    b = settings.break_rules
    return {
        "dialog_employees": [
            {"id": e.id, "name": e.name,
             "roles": [f"{r.department}||{r.title}" for r in e.roles]}
            for e in sorted(employees, key=lambda e: e.name.lower()) if e.active and e.roles
        ],
        "dialog_roles": [{"value": f"{d}||{t}", "label": f"{t} — {d}"} for d, t in roles],
        "break_rule": {"enabled": b.enabled, "trigger_hours": b.trigger_hours,
                       "minutes": b.duration_minutes},
        "shift_forms": {p.id: p.to_form() for p in wp.shifts},
        "dept_color": schedule.department_colors(settings, employees, wp.departments),
    }


# --- Pages -------------------------------------------------------------------

@router.get("")
def week_page(request: Request, week: str | None = None, ok: str | None = None,
              err: str | None = None, _: bool = Depends(require_admin)):
    settings = repo.load_settings()
    employees = repo.load_employees()
    wsw = settings.overtime.week_start_weekday
    ws = week_start_for(_parse_date(week) or now_local().date(), wsw)
    wp = schedule.analyze_week(ws, settings, employees)
    max_cov = max([max(d.coverage + d.needed + [0]) for d in wp.days] + [1])
    return templates.TemplateResponse(request, "admin_schedule.html", {
        "wp": wp, "max_cov": max_cov,
        "prev_week": ws - timedelta(weeks=1), "next_week": ws + timedelta(weeks=1),
        "today": now_local().date(),
        "this_week": week_start_for(now_local().date(), wsw),
        "templates_list": schedule.load_templates(),
        "return_to": f"/admin/schedule?week={ws.isoformat()}",
        "ok": ok, "err": err,
        **_editor_context(settings, employees, wp),
    })


@router.get("/day")
def day_page(request: Request, ok: str | None = None, err: str | None = None,
             _: bool = Depends(require_admin)):
    # Read ?date= directly: a parameter named "date" would shadow the import.
    day = _parse_date(request.query_params.get("date")) or now_local().date()
    settings = repo.load_settings()
    employees = repo.load_employees()
    wsw = settings.overtime.week_start_weekday
    wp = schedule.analyze_week(week_start_for(day, wsw), settings, employees)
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
        "window_minutes": int((dp.window_end - dp.window_start).total_seconds() // 60),
        "max_cov": max(dp.coverage + dp.needed + [1]),
        "return_to": f"/admin/schedule/day?date={day.isoformat()}",
        "ok": ok, "err": err,
        **_editor_context(settings, employees, wp),
    })


@router.get("/month")
def month_page(request: Request, month: str | None = None, _: bool = Depends(require_admin)):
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
    weeks = []
    ws = week_start_for(first, wsw)
    while ws < nxt:
        weeks.append(schedule.analyze_week(ws, settings, employees))
        ws += timedelta(weeks=1)
    in_month = [d for wp in weeks for d in wp.days if d.day.month == first.month]
    return templates.TemplateResponse(request, "admin_schedule_month.html", {
        "weeks": weeks, "first": first, "today": today,
        "prev_month": (first - timedelta(days=1)).replace(day=1), "next_month": nxt,
        "weekday_names": [(weeks[0].week_start + timedelta(days=i)).strftime("%a") for i in range(7)],
        "month_hours": sum(d.hours for d in in_month),
        "month_cost": sum(d.cost for d in in_month),
        "month_open": sum(d.open_count for d in in_month),
    })


@router.get("/candidates")
def candidates_json(request: Request, role: str = "", day: str = "", start: str = "",
                    end: str = "", break_minutes: str = "0", shift_id: str = "",
                    _: bool = Depends(require_admin)):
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
    return JSONResponse({"candidates": [
        c.to_json() for c in schedule.candidates(department, title, st, en, brk, shift_id)]})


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
    note: str = Form(""),
    repeat_until: str = Form(""),
    scope: str = Form("one"),
    _: bool = Depends(require_admin),
):
    """Create a shift (optionally repeating weekly) or edit one — or, for a
    repeating shift with scope "following", it and the later repeats."""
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
    length_min = (en - st).total_seconds() / 60
    try:
        brk = int(break_minutes or 0)
    except ValueError:
        return _back(return_to, err="Break must be a whole number of minutes.")
    if brk < 0 or brk >= length_min:
        return _back(return_to, err="The break must be shorter than the shift.")

    emp_id = employee_id or None
    if emp_id:
        emp = repo.get_employee(emp_id)
        if emp is None or not emp.active:
            return _back(return_to, err="That employee isn't active.")
        if schedule.holds_role(emp, department, role_title) is None:
            return _back(return_to, err=f"{emp.name} doesn't hold the {role_title} role.")

    fields = {"employee_id": emp_id, "department": department, "role_title": role_title,
              "break_minutes": brk, "note": note.strip()}

    if not shift_id:
        until = _parse_date(repeat_until)
        if repeat_until and (until is None or until < shift_day):
            return _back(return_to, err="Repeat-until must be on or after the shift's date.")
        count = 1
        if until:
            count = min((until - shift_day).days // 7 + 1, schedule.MAX_REPEAT_WEEKS)
        series = repo.new_id() if count > 1 else None
        new = [ScheduledShift(id=repo.new_id(), series_id=series,
                              start=to_iso(st + timedelta(weeks=k)),
                              end=to_iso(en + timedelta(weeks=k)), **fields)
               for k in range(count)]
        schedule.add_shifts(new, wsw)
        audit.log("schedule_shift_added", "admin", shift_ids=[s.id for s in new],
                  employee_id=emp_id, department=department, role_title=role_title,
                  start=new[0].start, end=new[0].end, repeats=count)
        return _back(return_to, ok="Shift added" if count == 1 else f"{count} weekly shifts added")

    old_week = _parse_date(week)
    old = schedule.find_shift(old_week, shift_id) if old_week else None
    if old is None:
        return _back(return_to, err="That shift no longer exists.")

    if scope == "following" and old.series_id:
        delta = st - parse_iso(old.start)
        length = en - st
        targets = schedule.series_from(old.series_id, parse_iso(old.start), wsw)
        for ws, s in targets:
            new_start = parse_iso(s.start) + delta
            schedule.replace_shift(ws, s.model_copy(update={
                **fields, "start": to_iso(new_start), "end": to_iso(new_start + length)}), wsw)
        audit.log("schedule_shift_edited", "admin", shift_ids=[s.id for _, s in targets],
                  series_id=old.series_id, before=old.model_dump(),
                  after={**fields, "start": to_iso(st), "end": to_iso(en)})
        return _back(return_to, ok=f"{len(targets)} shifts updated")

    updated = old.model_copy(update={**fields, "start": to_iso(st), "end": to_iso(en)})
    schedule.replace_shift(old_week, updated, wsw)
    audit.log("schedule_shift_edited", "admin", shift_id=shift_id,
              before=old.model_dump(), after=updated.model_dump())
    return _back(return_to, ok="Shift updated")


@router.post("/shift/move")
def shift_move(
    request: Request,
    shift_id: str = Form(...),
    week: str = Form(...),
    start: str = Form(...),
    end: str = Form(...),
    _: bool = Depends(require_admin),
):
    """Drag on the day timeline: new start/end for one shift. JSON reply."""
    wsw = repo.load_settings().overtime.week_start_weekday
    old_week = _parse_date(week)
    old = schedule.find_shift(old_week, shift_id) if old_week else None
    if old is None:
        return JSONResponse({"error": "That shift no longer exists."}, status_code=404)
    try:
        st, en = parse_iso(start), parse_iso(end)
    except ValueError:
        return JSONResponse({"error": "Invalid time."}, status_code=400)
    minutes = (en - st).total_seconds() / 60
    if minutes <= old.break_minutes or minutes > schedule.MAX_SHIFT_HOURS * 60:
        return JSONResponse({"error": "That shift length isn't allowed."}, status_code=400)
    updated = old.model_copy(update={"start": to_iso(st), "end": to_iso(en)})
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
    _: bool = Depends(require_admin),
):
    wsw = repo.load_settings().overtime.week_start_weekday
    ws = _parse_date(week)
    old = schedule.find_shift(ws, shift_id) if ws else None
    if old is None:
        return _back(return_to, err="That shift no longer exists.")
    if scope == "following" and old.series_id:
        targets = schedule.series_from(old.series_id, parse_iso(old.start), wsw)
    else:
        targets = [(ws, old)]
    by_week: dict[date, set[str]] = {}
    for w, s in targets:
        by_week.setdefault(w, set()).add(s.id)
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
            _: bool = Depends(require_admin)):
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
             _: bool = Depends(require_admin)):
    """Assign the week's open shifts to the best free candidates (a draft)."""
    settings = repo.load_settings()
    ws = _week_from_form(week, settings.overtime.week_start_weekday)
    if ws is None:
        return _back(return_to, err="Invalid week.")
    report = schedule.autofill(ws, settings, allow_warnings=bool(allow_warnings),
                               include_needs=bool(include_needs))
    audit.log("schedule_autofilled", "admin", week=ws.isoformat(),
              allow_warnings=bool(allow_warnings), include_needs=bool(include_needs),
              assigned=len(report.assigned), left_open=len(report.left_open),
              needs_added=report.needs_added)
    return _back(return_to, ok=report.message())


@router.post("/autofill/undo")
def autofill_undo(request: Request, week: str = Form(...), return_to: str = Form("/admin/schedule"),
                  _: bool = Depends(require_admin)):
    ws = _week_from_form(week, repo.load_settings().overtime.week_start_weekday)
    if ws is None:
        return _back(return_to, err="Invalid week.")
    n = schedule.undo_autofill(ws)
    audit.log("schedule_autofill_undone", "admin", week=ws.isoformat(), reverted=n)
    return _back(return_to, ok=f"Auto-fill undone: {n} shift(s) are open again")


@router.post("/unpublish")
def unpublish(request: Request, week: str = Form(...), return_to: str = Form("/admin/schedule"),
              _: bool = Depends(require_admin)):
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
    _: bool = Depends(require_admin),
):
    wsw = repo.load_settings().overtime.week_start_weekday
    ws = _week_from_form(week, wsw)
    args = _fill_args(count, mode, schedule.MAX_FILL_WEEKS)
    if ws is None or args is None:
        return _back(return_to, err="Check the number of weeks.")
    report = schedule.copy_week_forward(ws, args[0], bool(keep_employees), args[1],
                                        repo.load_employees())
    audit.log("schedule_copied", "admin", week=ws.isoformat(), weeks=args[0],
              keep_employees=bool(keep_employees), mode=args[1], created=report.created)
    return _back(return_to, ok=report.message())


@router.post("/template/save")
def template_save(
    request: Request,
    week: str = Form(...),
    name: str = Form(...),
    keep_employees: str = Form(""),
    return_to: str = Form("/admin/schedule"),
    _: bool = Depends(require_admin),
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
    _: bool = Depends(require_admin),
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
    report = schedule.apply_template(t, ws, args[0], step, bool(keep_employees), args[1],
                                     repo.load_employees())
    audit.log("schedule_template_applied", "admin", template_id=t.id, name=t.name,
              week=ws.isoformat(), weeks=args[0], every=step,
              keep_employees=bool(keep_employees), mode=args[1], created=report.created)
    return _back(return_to, ok=report.message())


@router.post("/template/delete")
def template_delete(
    request: Request,
    template_id: str = Form(...),
    return_to: str = Form("/admin/schedule"),
    _: bool = Depends(require_admin),
):
    t = schedule.get_template(template_id)
    if t is None:
        return _back(return_to, err="That template no longer exists.")
    schedule.delete_template(template_id)
    audit.log("schedule_template_deleted", "admin", template_id=t.id, name=t.name)
    return _back(return_to, ok=f"Deleted template \"{t.name}\"")
