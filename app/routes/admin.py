"""
Admin (password-protected) routes: first-run setup, login, employee management,
shift correction, Ontario payroll settings, CSV payroll export, and the
printable one-page payroll summary.
"""

from __future__ import annotations

import json
from datetime import date, datetime, timedelta
from urllib.parse import quote_plus

from fastapi import APIRouter, Depends, File, Form, Query, Request, UploadFile
from fastapi.responses import RedirectResponse, Response

from .. import (
    employees, employment, home, payroll, payroll_pages, repo, review, salaried, schedule_changes,
    security, settings_rules, shift_import, shift_records,
)
from ..checks import Invalid
from ..deps import can_see_pay, redirect, require_admin, require_staff, templates
from .. import storage, versions
from pydantic import ValidationError

from ..models import (
    AutoClockoutSettings, BreakSettings, ClockSafetySettings, Employee,
    MinWageRate, OpenHoursDay, OpenHoursSettings,
    HolidayPaySettings, MinWageSettings, OvertimeSettings, PayWeekSettings, Role, Settings, Shift,
)
from ..timeutil import (
    elapsed, format_ampm, in_repeated_hour, now_local, parse_iso, to_iso,
    week_end_for, week_start_for, TS_FORMAT_MINUTE,
)

router = APIRouter(prefix="/admin")


# --- First-run setup & login -------------------------------------------------

@router.get("/setup")
def setup_form(request: Request, err: str | None = None):
    if security.is_admin_configured():
        return redirect("/admin/login")
    return templates.TemplateResponse(
        request, "admin_setup.html", {"err": err}
    )


@router.post("/setup")
def setup_submit(
    request: Request,
    password: str = Form(...),
    confirm: str = Form(...),
):
    if security.is_admin_configured():
        return redirect("/admin/login")
    if len(password) < 6:
        return redirect("/admin/setup?err=Password+must+be+at+least+6+characters")
    if password != confirm:
        return redirect("/admin/setup?err=Passwords+do+not+match")
    security.set_admin_password(password)
    security.login_session(request.session, security.ADMIN, request.state.device.id)
    return redirect("/admin")


def _safe_next(url: str) -> str:
    """A page in this app to return to after signing in, or "" for the
    admin home. Only local paths, so the login can't send anyone elsewhere."""
    url = (url or "").strip()
    if not url.startswith("/") or url.startswith("//") or "\\" in url or len(url) > 500:
        return ""
    return url


@router.get("/login")
def login_form(request: Request, err: str | None = None, as_: str = Query("", alias="as"),
               next_: str = Query("", alias="next")):
    if not security.is_admin_configured():
        return redirect("/admin/setup")
    return templates.TemplateResponse(
        request, "admin_login.html",
        {"err": err, "login_as": security.MANAGER if as_ == security.MANAGER else security.ADMIN,
         "next_url": _safe_next(next_)},
    )


@router.post("/login")
def login_submit(request: Request, password: str = Form(...), role: str = Form(security.ADMIN),
                 next_: str = Form("", alias="next")):
    if not security.is_admin_configured():
        return redirect("/admin/setup")
    back = _safe_next(next_)
    again = ("&next=" + quote_plus(back)) if back else ""
    as_manager = "as=manager&" if role == security.MANAGER else ""
    role = security.MANAGER if role == security.MANAGER else security.ADMIN
    tried = security.try_password(role, password, request.client.host if request.client else "")
    if tried.wait:
        return redirect(
            f"/admin/login?{as_manager}err={quote_plus(security.wait_message(tried.wait))}" + again)
    if tried.ok:
        security.login_session(request.session, role, request.state.device.id)
        return redirect(back or "/admin")
    return redirect(f"/admin/login?{as_manager}err=Incorrect+password" + again)


@router.get("/logout")
def logout(request: Request):
    security.logout_session(request.session)
    return redirect("/admin/login")


@router.post("/password")
def change_password(
    request: Request,
    current: str = Form(...),
    password: str = Form(...),
    confirm: str = Form(...),
    _: str = Depends(require_admin),
):
    try:
        security.change_admin_password(current, password, confirm)
    except Invalid as exc:
        return redirect("/admin/settings?err=" + quote_plus(str(exc)))
    # Every other admin session is now signed out; this one carries on.
    security.login_session(request.session, security.ADMIN, request.state.device.id)
    return redirect("/admin/settings?ok=Password+changed")


@router.post("/manager-password")
def manager_password(
    request: Request,
    password: str = Form(""),
    confirm: str = Form(""),
    turn_off: str | None = Form(None),
    _: str = Depends(require_admin),
):
    """Set, change or turn off the shared manager password. Either change
    signs every manager out (see security.session_role)."""
    try:
        msg = (security.turn_off_manager() if turn_off is not None
               else security.change_manager_password(password, confirm))
    except Invalid as exc:
        return redirect("/admin/settings?err=" + quote_plus(str(exc)))
    return redirect("/admin/settings?ok=" + quote_plus(msg))


# --- Admin home --------------------------------------------------------------

@router.get("")
def admin_home(request: Request, ok: str | None = None, err: str | None = None,
               role: str = Depends(require_staff)):
    data = home.load(now_local(), can_see_pay(role))
    return templates.TemplateResponse(
        request,
        "admin_home.html",
        {
            "employee_count": data.employee_count,
            "clocked_in_count": data.clocked_in_count,
            "below_min_wage": data.below_min_wage,
            "no_rate": data.no_rate,
            "min_wage": data.min_wage,
            "ok": ok, "err": err,
            "misaligned_weeks": data.misaligned_weeks,
            "long_open_shifts": [{
                "name": o.name, "hours_open": o.hours_open, "role_title": o.shift.role_title or "—",
                "clock_in": o.shift.clock_in.replace("T", " "),
            } for o in data.long_open],
            "long_open_hours": repo.LONG_OPEN_HOURS,
            "review": data.review,
            "overdue": [{
                "name": o.item.name, "role_title": o.item.scheduled.role_title,
                "start": f"{o.item.sched_start:%a} {format_ampm(o.item.sched_start)}",
                "minutes": o.minutes, "no_show": o.no_show,
            } for o in data.overdue],
            "published_conflicts": data.published_conflicts,
            "employment_reminders": data.reminders,
            "coming": data.coming,
        },
    )


@router.post("/review/dismiss")
def review_dismiss(request: Request, item: str = Form(...), _: str = Depends(require_staff)):
    """Take an item off the home page's review list. It changes no shift."""
    if not review.dismiss(item):
        return redirect("/admin?err=" + quote_plus(review.GONE))
    return redirect("/admin?ok=" + quote_plus(review.DISMISSED))


# --- Employees ---------------------------------------------------------------

@router.get("/employees")
def employees_page(
    request: Request, ok: str | None = None, err: str | None = None,
    role: str = Depends(require_staff),
):
    settings = repo.load_settings()
    # Name order, as on the schedule, payroll and kiosk (file order is just
    # the order people were added).
    everyone = sorted(repo.load_employees(), key=lambda e: (e.name.casefold(), not e.active))
    # Taken from the saved records: a manager's copies below have no rates.
    record_versions = {e.id: versions.of(e) for e in everyone}
    if not can_see_pay(role):
        # The roles editor's data goes into the page source: blank the rates
        # (and vacation %) rather than relying on the template to hide them.
        everyone = [e.model_copy(update={
            "vacation_pay_percent": 0.0,
            "roles": [r.model_copy(update={"hourly_rate": 0.0}) for r in e.roles],
            "fixed_hours": [f.model_copy(update={"hourly_rate": 0.0}) for f in e.fixed_hours],
        }) for e in everyone]
    today = now_local().date()
    show_pay = can_see_pay(role)
    return templates.TemplateResponse(
        request,
        "admin_employees.html",
        {
            "employees": everyone,
            "versions": record_versions,
            "service": {e.id: employment.service_label(e, today) for e in everyone},
            "reminders": [r for r in employment.reminders(everyone, today)
                          if show_pay or not r.pay],
            # Each employee's minimum wage today (student rate if flagged).
            "min_wages": {e.id: home.min_wage_today(settings, e, today) for e in everyone},
            "min_wage_today": settings.min_wage.in_effect(today),
            "salaried": _salaried_view(everyone, record_versions, settings),
            "role_catalog": settings.role_catalog,
            # Future scheduled shifts that no longer work for the employee.
            "schedule_problems": schedule_changes.employee_problems(
                everyone, now_local(), settings.overtime.week_start_weekday),
            "ok": ok,
            "err": err,
        },
    )


def _salaried_view(everyone: list[Employee], record_versions: dict[str, str],
                   settings: Settings) -> dict:
    """The Salaried employees section: who's paid fixed weekly hours, and what
    its forms need. ``everyone`` as the page shows them (a manager's have no
    pay rates)."""
    week = salaried.pay_week(settings)
    names = repo.display_names(everyone)

    def day(iso: str) -> str:
        d = date.fromisoformat(iso)
        return f"{d:%b} {d.day}, {d.year}"

    people = []
    for e in everyone:
        if not e.fixed_hours:
            continue
        positions = [{
            "role_id": p.role_id, "title": p.title, "department": p.department,
            "current": p.current,
            "coming": [{"hours": f.hours, "day": day(f.start)} for f in p.coming],
            "since": day(p.current.start) if p.current else "",
            "held": p.held,
            "history": [{"id": f.id, "hours": f.hours, "rate": f.hourly_rate,
                         "day": day(f.start)} for f in p.history],
        } for p in salaried.positions(e, week)]
        people.append({"employee": e, "name": names[e.id], "positions": positions,
                       "paid": any(p["current"] for p in positions)})
    return {
        "people": sorted(people, key=lambda p: not p["paid"]),
        "paid_ids": {p["employee"].id for p in people if p["paid"]},
        "hours": round(sum(p["current"].hours for x in people for p in x["positions"]
                           if p["current"]), 2),
        "default_hours": salaried.DEFAULT_HOURS,
        "week": week.isoformat(),
        "weeks": [{"date": w.isoformat(),
                   "label": f"{w:%a %b} {w.day}" + (" (this week)" if w == week else "")}
                  for w in salaried.week_choices(settings)],
        # For the form: who can be set up, with their positions.
        "choices": [{"id": e.id, "name": names[e.id], "version": record_versions[e.id],
                     "roles": [{"id": r.id, "label": f"{r.title} ({r.department})"} for r in e.roles]}
                    for e in everyone if e.active and e.roles],
    }


def _parse_roles(raw: str) -> list[Role]:
    """
    Parse the roles editor's hidden JSON field into Role models. Entries
    missing a title or department are dropped (defensive against a stray blank
    row left in the client-side list).
    """
    try:
        items = json.loads(raw)
    except (ValueError, TypeError):
        return []
    roles = []
    for item in items if isinstance(items, list) else []:
        title = str(item.get("title", "")).strip()
        department = str(item.get("department", "")).strip()
        if not title or not department:
            continue
        try:
            rate = float(item.get("hourly_rate", 0))
        except (TypeError, ValueError):
            rate = 0.0
        roles.append(Role(
            id=item.get("id") or repo.new_id(),
            title=title, department=department, hourly_rate=rate,
        ))
    return roles


def _employment_details(hire_date: str, end_date: str, birth_date: str, phone: str,
                        email: str, emergency_contact: str,
                        excess_hours_agreement: str | None) -> dict:
    """The employment-details fields of the employee forms, checked."""
    out = employees.details({
        "hire_date": hire_date, "end_date": end_date, "birth_date": birth_date, "phone": phone,
        "email": email, "emergency_contact": emergency_contact}).values
    employees.check_dates(out["hire_date"], out["end_date"])
    return {**out, "excess_hours_agreement": excess_hours_agreement is not None}


@router.post("/employees/add")
def employee_add(
    request: Request,
    first_name: str = Form(...),
    last_name: str = Form(...),
    preferred_name: str = Form(""),
    roles_json: str = Form("[]"),
    active: str | None = Form(None),
    vacation_pay_percent: float = Form(4.0),
    student: str | None = Form(None),
    hire_date: str = Form(""),
    end_date: str = Form(""),
    birth_date: str = Form(""),
    phone: str = Form(""),
    email: str = Form(""),
    emergency_contact: str = Form(""),
    excess_hours_agreement: str | None = Form(None),
    role: str = Depends(require_staff),
):
    first_name, last_name = first_name.strip(), last_name.strip()
    if not first_name or not last_name:
        return _employees_page(err=employees.NAMES_REQUIRED)
    roles = _parse_roles(roles_json)
    if not roles:
        return _employees_page(err=employees.ROLE_REQUIRED)
    try:
        details = _employment_details(hire_date, end_date, birth_date, phone, email,
                                      emergency_contact, excess_hours_agreement)
    except Invalid as exc:
        return _employees_page(err=str(exc))
    values = {"first_name": first_name, "last_name": last_name,
              "preferred_name": preferred_name.strip(), "active": active is not None,
              "roles": roles, **details}
    if can_see_pay(role):
        values |= {"vacation_pay_percent": employees.vacation_percent(vacation_pay_percent).values,
                   "student": student is not None}
    else:
        # Pay fields are the admin's: no rates, and the usual defaults.
        values["roles"] = employees.keep_rates(roles, [])
    employees.add(values)
    return _employees_page(ok="Employee added")


@router.post("/employees/{employee_id}/edit")
def employee_edit(
    request: Request,
    employee_id: str,
    first_name: str = Form(...),
    last_name: str = Form(...),
    preferred_name: str = Form(""),
    roles_json: str = Form("[]"),
    active: str | None = Form(None),
    vacation_pay_percent: float = Form(4.0),
    student: str | None = Form(None),
    hire_date: str = Form(""),
    end_date: str = Form(""),
    birth_date: str = Form(""),
    phone: str = Form(""),
    email: str = Form(""),
    emergency_contact: str = Form(""),
    excess_hours_agreement: str | None = Form(None),
    version: str = Form(""),
    role: str = Depends(require_staff),
):
    roles = _parse_roles(roles_json)
    if not roles:
        return _employees_page(err=employees.ROLE_REQUIRED)
    try:
        details = _employment_details(hire_date, end_date, birth_date, phone, email,
                                      emergency_contact, excess_hours_agreement)
    except Invalid as exc:
        return _employees_page(err=str(exc))

    everyone = repo.load_employees()
    current = next((e for e in everyone if e.id == employee_id), None)
    if versions.stale(version, current):
        return _employees_page(err=versions.message(current.name if current else "This employee"))
    if current is None:
        return _employees_page(ok="Employee updated")
    values = {"first_name": first_name.strip() or current.first_name,
              "last_name": last_name.strip() or current.last_name,
              "preferred_name": preferred_name.strip(), "active": active is not None,
              "roles": roles, **details}
    if can_see_pay(role):
        values |= {"vacation_pay_percent": employees.vacation_percent(vacation_pay_percent).values,
                   "student": student is not None}
    else:
        # A manager's form has no pay fields: keep the admin's.
        values["roles"] = employees.keep_rates(roles, current.roles)
    saved = employees.edit(everyone, current, values, repo.load_settings(), now_local())
    return _employees_page(ok=saved.message)


@router.post("/employees/{employee_id}/set-active")
def employee_set_active(
    request: Request,
    employee_id: str,
    active: str = Form(...),  # "true" | "false"
    _: str = Depends(require_staff),
):
    """
    Soft delete / restore: flip an employee's active flag instead of removing
    them. Inactive employees are hidden from the kiosk but kept in the admin
    list, and all their shift history is preserved. (Employees are never hard
    deleted — historical shifts must always resolve to a name.)
    """
    everyone = repo.load_employees()
    target = next((e for e in everyone if e.id == employee_id), None)
    if target is None:
        return _employees_page(err=employees.UNKNOWN)
    saved = employees.set_active(everyone, target, active == "true", repo.load_settings(),
                                 now_local())
    return _employees_page(ok=saved.message)


def _employees_page(**msg: str) -> RedirectResponse:
    """Back to the Employees page, with what to say there (ok= or err=)."""
    return redirect("/admin/employees?" + "&".join(f"{k}={quote_plus(v)}" for k, v in msg.items()))


# --- Salaried employees (fixed weekly hours, app/salaried.py) ----------------

def _fixed_hours_change(employee_id: str, version: str, change) -> RedirectResponse:
    """Load the employee and let ``change(everyone, employee, settings)`` edit
    their fixed hours (it returns the message to show, or raises Invalid with
    why not)."""
    everyone = repo.load_employees()
    target = next((e for e in everyone if e.id == employee_id), None)
    if target is None:
        return _employees_page(err=employees.UNKNOWN)
    if versions.stale(version, target):
        return _employees_page(err=versions.message(target.name))
    try:
        return _employees_page(ok=change(everyone, target, repo.load_settings()))
    except Invalid as exc:
        return _employees_page(err=str(exc))


def _chosen_day(value: str) -> date | None:
    """The pay week picked in a form (None: it isn't a date)."""
    try:
        return date.fromisoformat(value.strip())
    except ValueError:
        return None


@router.post("/employees/fixed-hours")
def fixed_hours_save(
    request: Request,
    employee_id: str = Form(...),
    role_id: str = Form(""),
    hours: str = Form(""),
    week: str = Form(""),
    version: str = Form(""),
    _: str = Depends(require_staff),
):
    """Pay someone fixed hours every pay week, from the chosen one on."""
    try:
        amount = float(hours)
    except ValueError:
        amount = 0.0
    return _fixed_hours_change(employee_id, version, lambda everyone, e, settings:
                               employees.set_fixed_hours(everyone, e, role_id, amount,
                                                         _chosen_day(week), settings))


@router.post("/employees/fixed-hours/stop")
def fixed_hours_stop(
    request: Request,
    employee_id: str = Form(...),
    role_id: str = Form(...),
    week: str = Form(""),
    version: str = Form(""),
    _: str = Depends(require_staff),
):
    """No more fixed hours in a position from the chosen pay week on."""
    return _fixed_hours_change(employee_id, version, lambda everyone, e, settings:
                               employees.stop_fixed_hours(everyone, e, role_id, _chosen_day(week),
                                                          settings))


@router.post("/employees/fixed-hours/remove")
def fixed_hours_remove(
    request: Request,
    employee_id: str = Form(...),
    entry_id: str = Form(...),
    version: str = Form(""),
    _: str = Depends(require_staff),
):
    """Take back one entry, as if it had never been made. Unlike stopping, that
    changes the payroll of the weeks it covered."""
    def change(everyone: list[Employee], e: Employee, _settings: Settings) -> str:
        done = employees.remove_fixed_hours(everyone, e, entry_id)
        if done is None:
            raise Invalid({"entry_id": employees.ENTRY_GONE})
        return done
    return _fixed_hours_change(employee_id, version, change)


# --- Shifts ------------------------------------------------------------------

@router.get("/shifts")
def shifts_page(
    request: Request,
    week_start: str | None = None,
    ok: str | None = None,
    err: str | None = None,
    _: str = Depends(require_staff),
):
    settings = repo.load_settings()
    repo.auto_close_stale_shifts(settings)
    wsw = settings.overtime.week_start_weekday
    # Resolve whatever date was passed (any day, not necessarily a week start)
    # to the week containing it; default to today if missing/unparseable.
    try:
        ref = date.fromisoformat(week_start) if week_start else now_local()
    except ValueError:
        ref = now_local()
    ws = week_start_for(ref, wsw)
    we = week_end_for(ws)

    all_employees = repo.load_employees()
    names = repo.display_names(all_employees)
    # Active employees + their roles, for the "Add shift" form dropdowns.
    add_employees = [
        {
            "id": e.id,
            "name": names[e.id],
            "roles": [
                {"id": r.id, "title": r.title, "department": r.department}
                for r in e.roles
            ],
        }
        for e in all_employees if e.active
    ]
    now = now_local()
    week = shift_records.week(ws, settings, all_employees, now)
    return templates.TemplateResponse(
        request,
        "admin_shifts.html",
        {
            "week_start": ws, "week_end": we,
            "prev_week_start": ws - timedelta(days=7),
            "next_week_start": ws + timedelta(days=7),
            "shifts": [_shift_view(r) for r in week.rows],
            "add_employees": add_employees,
            # "Add shift" defaults to the week on screen: today if it's in
            # that week, else the week's first day.
            "add_date": (now.date() if ws <= now.date() <= we else ws).isoformat(),
            "summary": week.summary,
            "open_count": week.open_count,
            "working_count": week.working_count,
            "ok": ok, "err": err,
        },
    )


def _shift_view(r: shift_records.Row) -> dict:
    """A shift as the page shows it: duration text for closed ones, a flag
    for open ones."""
    s, ci, co = r.shift, r.clock_in, r.clock_out
    return {
        "id": s.id, "employee_id": s.employee_id, "name": r.name,
        "clock_in": s.clock_in, "clock_out": s.clock_out, "open": r.open, "working": r.working,
        "clock_in_label": _shift_time_label(ci),
        "clock_out_label": (_shift_time_label(co) if co.date() != ci.date()
                            else _clock(co)) if co else "",
        "duration": r.hours, "paid": r.paid_hours, "short": r.short,
        "clock_in_input": _to_input(s.clock_in),
        "clock_out_input": _to_input(s.clock_out) if s.clock_out else "",
        "break_override": r.break_override, "break_taken": r.break_taken,
        "break_times": ", ".join(b.label for b in r.breaks),
        "role_title": s.role_title or "—", "department": s.department or "—",
        "auto_clocked_out": s.auto_clocked_out, "edited": s.edited, "voided": s.voided,
        "version": r.version,
    }


def _shift_time_label(dt: datetime) -> str:
    """ "Mon Sep 14, 4:30 PM" for the shift details table."""
    return f"{dt:%a %b} {dt.day}, {_clock(dt)}"


def _clock(dt: datetime) -> str:
    """ "1:30 AM", saying which one in the hour the clocks repeat."""
    if in_repeated_hour(dt):
        return format_ampm(dt) + (" (after clocks went back)" if dt.fold else " (before clocks went back)")
    return format_ampm(dt)


def _to_input(iso: str) -> str:
    """Convert a stored timestamp to a datetime-local input value."""
    return parse_iso(iso).strftime(TS_FORMAT_MINUTE)


def _entered_times(clock_in: str, clock_out: str | None,
                   stored: Shift | None) -> tuple[str, str | None]:
    """The clock-in/out to store from the shift form (minute precision).
    A time left as it was keeps the stored value, seconds and all, so a time
    in the hour that repeats when the clocks go back stays the one it was.
    A new clock-out in that hour that would fall before the clock-in means
    the second time round."""
    def keep(value: str, old: str | None) -> datetime:
        dt = parse_iso(value)
        if old and parse_iso(old).replace(second=0) == dt:
            return parse_iso(old)
        return dt

    ci = keep(clock_in, stored.clock_in if stored else None)
    co = keep(clock_out, stored.clock_out if stored else None) if clock_out else None
    if co is not None and in_repeated_hour(co) and elapsed(ci, co) < timedelta(0):
        co = co.replace(fold=1)
    return to_iso(ci), to_iso(co) if co else None


@router.post("/shifts/edit")
def shift_edit(
    request: Request,
    week_start: str = Form(...),
    shift_id: str = Form(...),
    clock_in: str = Form(...),
    clock_out: str | None = Form(None),
    break_override: str | None = Form(None),
    version: str = Form(""),
    _: str = Depends(require_staff),
):
    try:
        ws = date.fromisoformat(week_start)
    except ValueError:
        return redirect("/admin/shifts?err=Invalid+week")
    # Held to the end: a clock-out at the kiosk or an automatic one can't
    # land between the check below and this save.
    with storage.locked():
        before, override = shift_records.find(ws, shift_id)
        if versions.stale(version, shift_records.record(before, override) if before else None):
            return _shifts_page(week_start, err=versions.message("This shift"))
        # Break override: empty => clear (auto rule); otherwise fixed minutes.
        # Parsed BEFORE the shift is updated so a bad value changes nothing at all.
        ov = break_override.strip() if break_override else ""
        try:
            new_override = int(ov) if ov else None
        except ValueError:
            return _shifts_page(week_start,
                                err="Break override must be a whole number of minutes")
        try:
            shift_records.check_break(new_override)
            ci, co = _entered_times(clock_in, clock_out or None, before)
            shift_records.edit(ws, shift_id, ci, co, new_override)
        except ValueError as exc:
            return _shifts_page(week_start, err=str(exc))
    return _shifts_page(week_start, ok="Shift updated")


# What a version on the shift edit form covers.
_shift_record = shift_records.record


def _shifts_page(week_start: str, **msg: str) -> RedirectResponse:
    """Back to a week on the Shifts page, with what to say there (ok= or err=)."""
    return redirect(f"/admin/shifts?week_start={week_start}&"
                    + "&".join(f"{k}={quote_plus(v)}" for k, v in msg.items()))


@router.post("/shifts/add")
def shift_add(
    request: Request,
    week_start: str = Form(...),   # the week currently being viewed (for redirect)
    employee_id: str = Form(...),
    role_id: str = Form(...),
    clock_in: str = Form(...),
    clock_out: str = Form(...),
    _: str = Depends(require_staff),
):
    """Admin manual entry of a completed historical shift. No past-date bound
    (the admin is correcting the record); files into the week of the clock-in
    and redirects there so the new shift is visible."""
    settings = repo.load_settings()
    try:
        ci, co = _entered_times(clock_in, clock_out, None)
    except (ValueError, TypeError):
        return _shifts_page(week_start, err="Invalid time")
    try:
        shift_records.add(employee_id, role_id, ci, co, settings)
    except ValueError as exc:
        return _shifts_page(week_start, err=str(exc))
    # Land on the week the shift was filed in (may differ from the viewed week).
    landed = week_start_for(parse_iso(ci), settings.overtime.week_start_weekday).isoformat()
    return _shifts_page(landed, ok="Shift added")


@router.post("/shifts/void")
def shift_void(
    request: Request,
    week_start: str = Form(...),
    shift_id: str = Form(...),
    voided: str = Form(...),  # "true" | "false"
    _: str = Depends(require_staff),
):
    """Soft delete / restore a shift (see shift_records.set_voided)."""
    try:
        ws = date.fromisoformat(week_start)
    except ValueError:
        return redirect("/admin/shifts?err=Invalid+week")
    return _shifts_page(week_start, ok=shift_records.set_voided(ws, shift_id, voided == "true"))


@router.post("/shifts/import")
def shift_import_preview(
    request: Request,
    week_start: str = Form(""),    # the week being viewed (to return to)
    file: UploadFile = File(...),
    _: str = Depends(require_admin),
):
    """Step 1 of a CSV import: read the uploaded payroll CSV and show what
    would be added / skipped. Nothing is saved here."""
    try:
        pending = shift_import.read_upload(
            file.filename, file.file.read(shift_import.MAX_UPLOAD_BYTES + 1))
    except ValueError as exc:
        return _shifts_page(week_start, err=str(exc))
    return _import_preview(request, pending, week_start)


def _import_preview(request, pending, week_start, ok=None):
    """Render the import preview, keeping the file under a fresh token for
    the confirm / add-missing steps."""
    return templates.TemplateResponse(
        request,
        "admin_shifts_import.html",
        {
            "plan": pending.plan,
            "filename": pending.filename,
            "token": pending.stash(),
            "week_start": week_start,
            "ok": ok,
        },
    )


@router.post("/shifts/import/add-missing")
def shift_import_add_missing(
    request: Request,
    token: str = Form(...),
    week_start: str = Form(""),
    emp_key: list[str] = Form([]),     # every offered name, in form order...
    emp_first: list[str] = Form([]),   # ...with its (editable) first name...
    emp_last: list[str] = Form([]),    # ...and last name
    emp_add: list[str] = Form([]),     # keys of the names ticked for adding
    role_add: list[str] = Form([]),    # missing-role keys ticked for adding
    _: str = Depends(require_admin),
):
    """From the import preview: create the ticked employees (with the roles
    and rates the file shows for them) and add ticked roles to existing
    employees, then re-plan the same file so their rows become importable."""
    chosen = set(emp_add)
    names = [(k, f, l) for k, f, l in zip(emp_key, emp_first, emp_last) if k in chosen]
    try:
        pending = shift_import.take(token)
        done = shift_import.add_chosen(pending, names, role_add)
    except ValueError as exc:
        return _shifts_page(week_start, err=str(exc))
    return _import_preview(request, pending, week_start, ok=done.message)


@router.post("/shifts/import/confirm")
def shift_import_confirm(
    request: Request,
    token: str = Form(...),
    week_start: str = Form(""),
    _: str = Depends(require_admin),
):
    """Step 2: re-plan the stashed upload against the data as it is NOW (so
    anything recorded since the preview is still caught as a duplicate) and
    save only the new shifts."""
    try:
        done = shift_import.confirm(shift_import.take(token))
    except ValueError as exc:
        return _shifts_page(week_start, err=str(exc))
    return _shifts_page(done.week.isoformat() if done.week else week_start, ok=done.message)


# --- Settings ----------------------------------------------------------------

@router.get("/settings")
def settings_page(
    request: Request, ok: str | None = None, err: str | None = None,
    _: str = Depends(require_admin),
):
    settings = repo.load_settings()
    return templates.TemplateResponse(
        request,
        "admin_settings.html",
        {"s": settings, "version": versions.of(_settings_page_part(settings)),
         "today": now_local().date().isoformat(),
         "manager_enabled": security.is_manager_configured(),
         "ok": ok, "err": err},
    )


_settings_page_part = settings_rules.page_part


def _parse_role_catalog(raw: str) -> dict[str, list[str]]:
    """
    Parse the Settings roles/departments editor's hidden JSON field
    ({"Department": ["Title", ...]}) into a clean catalog.
    """
    try:
        items = json.loads(raw)
    except (ValueError, TypeError):
        return {}
    return settings_rules.role_catalog(items).values


@router.post("/settings")
def settings_save(
    request: Request,
    business_name: str = Form(""),
    # break
    break_enabled: str | None = Form(None),
    break_duration_minutes: int = Form(30),
    break_trigger_hours: float = Form(5.0),
    # overtime
    ot_enabled: str | None = Form(None),
    ot_multiplier: float = Form(1.5),
    ot_weekly_threshold: float = Form(44.0),
    ot_week_start_weekday: int = Form(6),
    # pay week (payroll periods, overtime week, kiosk "this week")
    pay_week_weekday: int = Form(6),
    pay_week_start_time: str = Form("00:00"),
    # minimum wage history: parallel lists, one entry per row
    min_wage_effective: list[str] = Form([]),
    min_wage_general: list[str] = Form([]),
    min_wage_student: list[str] = Form([]),
    # roles & departments catalog
    role_catalog_json: str = Form("{}"),
    # automatic clock-out
    auto_clockout_enabled: str | None = Form(None),
    auto_clockout_threshold_hours: float = Form(24.0),
    auto_schedule_enabled: str | None = Form(None),
    auto_schedule: list[str] = Form([]),   # 7 "HH:MM" or "", Monday..Sunday
    auto_follow_open_hours: str | None = Form(None),
    auto_after_close_minutes: int = Form(60),
    # business open hours, 7 of each, Monday..Sunday (optional; see above)
    open_hours_open: list[str] = Form([]),
    open_hours_close: list[str] = Form([]),
    # public holiday policy
    holiday_enabled: str | None = Form(None),
    holiday_premium_multiplier: float = Form(1.5),
    # clock safety buffer (undo mis-taps)
    clock_safety_enabled: str | None = Form(None),
    clock_buffer_minutes: int = Form(15),
    version: str = Form(""),
    _: str = Depends(require_admin),
):
    if versions.stale(version, _settings_page_part(repo.load_settings())):
        return redirect("/admin/settings?err=" + quote_plus(versions.message("The settings")))
    try:
        # Open hours are edited on Schedule > Open hours; keep the saved ones
        # unless this form posted them.
        open_hours = OpenHoursSettings(days=[
            OpenHoursDay(open=o.strip()[:5], close=c.strip()[:5])
            for o, c in zip(open_hours_open, open_hours_close)
        ]) if open_hours_open else repo.load_settings().open_hours
    except ValidationError:
        return redirect("/admin/settings?err=Open+hours:+give+each+open+day+both+an+open+and+a+"
                        "close+time+(different+times),+or+leave+both+blank+if+closed")
    try:
        rows = [(d, g, s) for d, g, s in zip(min_wage_effective, min_wage_general, min_wage_student)
                if d.strip() or g.strip() or s.strip()]   # skip a blank added row
        # No rows posted at all (a stale or partial form): keep the saved history.
        min_wage = (MinWageSettings(rates=[
            MinWageRate(effective=d, general=float(g), student=float(s)) for d, g, s in rows
        ]) if rows else repo.load_settings().min_wage)
    except (ValidationError, ValueError):
        return redirect("/admin/settings?err=" + quote_plus(settings_rules.BAD_MIN_WAGE))
    try:
        settings = _settings_from_form(
            break_enabled=break_enabled, break_duration_minutes=break_duration_minutes,
            break_trigger_hours=break_trigger_hours, ot_enabled=ot_enabled,
            ot_multiplier=ot_multiplier, ot_weekly_threshold=ot_weekly_threshold,
            ot_week_start_weekday=ot_week_start_weekday, pay_week_weekday=pay_week_weekday,
            pay_week_start_time=pay_week_start_time, min_wage=min_wage,
            role_catalog_json=role_catalog_json, auto_clockout_enabled=auto_clockout_enabled,
            auto_clockout_threshold_hours=auto_clockout_threshold_hours,
            auto_schedule_enabled=auto_schedule_enabled, auto_schedule=auto_schedule,
            auto_follow_open_hours=auto_follow_open_hours,
            auto_after_close_minutes=auto_after_close_minutes,
            open_hours=open_hours,
            clock_safety_enabled=clock_safety_enabled, clock_buffer_minutes=clock_buffer_minutes,
            holiday_enabled=holiday_enabled, holiday_premium_multiplier=holiday_premium_multiplier,
        )
    except ValidationError:
        return redirect("/admin/settings?err=" + quote_plus(settings_rules.BAD_TIME))
    # Edited on Schedule > Attendance, not on this form.
    settings.scheduling = repo.load_settings().scheduling
    settings.business_name = settings_rules.business_name(business_name).values
    repo.save_settings(settings_rules.in_range(settings).values)
    return redirect("/admin/settings?ok=Settings+saved")


def _settings_from_form(
    *, break_enabled, break_duration_minutes, break_trigger_hours,
    ot_enabled, ot_multiplier, ot_weekly_threshold, ot_week_start_weekday,
    pay_week_weekday, pay_week_start_time, min_wage, role_catalog_json,
    auto_clockout_enabled, auto_clockout_threshold_hours,
    auto_schedule_enabled, auto_schedule, open_hours,
    auto_follow_open_hours=None, auto_after_close_minutes=60,
    clock_safety_enabled, clock_buffer_minutes,
    holiday_enabled, holiday_premium_multiplier,
) -> Settings:
    """Build Settings from the settings form (raises ValidationError on a
    malformed time), not yet brought into range."""
    return Settings(
        break_rules=BreakSettings(
            enabled=break_enabled is not None,
            duration_minutes=break_duration_minutes,
            trigger_hours=break_trigger_hours,
        ),
        overtime=OvertimeSettings(
            enabled=ot_enabled is not None,
            multiplier=ot_multiplier,
            weekly_threshold=ot_weekly_threshold,
            week_start_weekday=ot_week_start_weekday,
        ),
        pay_week=PayWeekSettings(
            weekday=pay_week_weekday,
            start_time=pay_week_start_time.strip()[:5] or "00:00",
        ),
        min_wage=min_wage,
        role_catalog=_parse_role_catalog(role_catalog_json),
        auto_clockout=AutoClockoutSettings(
            enabled=auto_clockout_enabled is not None,
            threshold_hours=auto_clockout_threshold_hours,
            schedule_enabled=auto_schedule_enabled is not None,
            schedule=[t.strip()[:5] for t in auto_schedule],
            follow_open_hours=auto_follow_open_hours is not None,
            after_close_minutes=auto_after_close_minutes,
        ),
        open_hours=open_hours,
        clock_safety=ClockSafetySettings(
            enabled=clock_safety_enabled is not None,
            buffer_minutes=clock_buffer_minutes,
        ),
        holiday_pay=HolidayPaySettings(
            enabled=holiday_enabled is not None,
            premium_multiplier=holiday_premium_multiplier,
        ),
    )


# --- Payroll -----------------------------------------------------------------

def _parse_period(start: str, end: str) -> tuple[datetime, datetime]:
    """
    Payroll range from query params -> [start, end) datetimes. Accepts
    "YYYY-MM-DDTHH:MM" (exact moments, end exclusive — what the payroll page
    sends) or plain "YYYY-MM-DD" (whole days, end inclusive — older links).
    Raises ValueError with a user-facing message.
    """
    def one(value: str):
        value = (value or "").strip()
        if "T" in value:
            return parse_iso(value)
        return date.fromisoformat(value)

    try:
        s, e = payroll.period_bounds(one(start), one(end))
    except (ValueError, TypeError, OverflowError):
        raise ValueError(payroll_pages.NO_PERIOD)
    return payroll_pages.check_period(s, e)


def _period_param(dt: datetime) -> str:
    return dt.strftime(TS_FORMAT_MINUTE)


@router.get("/payroll")
def payroll_page(
    request: Request,
    start: str | None = None,
    end: str | None = None,
    role: str = Depends(require_staff),
):
    settings = repo.load_settings()
    show_pay = can_see_pay(role)
    page = None
    err = None
    if start and end:
        try:
            page = payroll_pages.preview(*_parse_period(start, end), settings, show_pay)
        except ValueError as exc:
            err = str(exc)

    presets = [{"label": p.label, "start": _period_param(p.start), "end": _period_param(p.end)}
               for p in payroll_pages.quick_picks(settings)]
    # Form fields: the chosen period, else last pay week as a starting point.
    form_start, form_end = (
        (_period_param(page.start), _period_param(page.end)) if page
        else (presets[1]["start"], presets[1]["end"])
    )

    # JSON views of all three preview tables for client-side column sorting
    # (+ the flagged-shift detail popup on the main table).
    rows = page.rows if page else []
    payroll_data = {
        "main": page.shown if page else [],
        "weekly": [
            {"name": r.name, "week_start": wh.label, "hours": wh.hours}
            for r in rows for wh in r.weekly_hours
        ],
        "role": [
            {"name": r.name, **payroll.position_to_dict(rp, show_pay)}
            for r in rows for rp in r.role_pay
        ],
    }

    return templates.TemplateResponse(
        request,
        "admin_payroll.html",
        {
            "rows": page.everyone if page else None,
            "payroll_data": payroll_data,
            # Normalized params for the export / summary links.
            "start": form_start if page else "",
            "end": form_end if page else "",
            "form_start": form_start,
            "form_end": form_end,
            "presets": presets,
            "period_label": page.period_label if page else "",
            "alignment_note": page.alignment_note if page else None,
            "has_holiday": bool(page and page.has_holiday_pay),
            "holidays": [
                {"date": d.isoformat(), "label": f"{n}, {d:%a %b} {d.day}"}
                for d, n in (page.holidays if page else [])
            ],
            "pay_week_text": payroll.pay_week_text(settings),
            "totals": page.totals if page and page.everyone else None,
            "has_schedule": bool(page and page.has_schedule),
            "scheduled_total": page.scheduled_total if page else 0,
            "err": err,
        },
    )


@router.get("/holiday")
def holiday_page(
    request: Request,
    holiday: str | None = None,
    holiday_other: str | None = None,   # free date, used instead of the list
    ok: str | None = None,
    err: str | None = None,
    role: str = Depends(require_staff),
):
    """Holiday pay for a chosen date. Eligibility exceptions ("last and first"
    rule) are ticked here and saved by holiday_eligibility."""
    settings = repo.load_settings()
    page = None
    holiday = (holiday_other or "").strip() or holiday
    if holiday:
        try:
            page = payroll_pages.holiday_page(
                payroll_pages.check_holiday(date.fromisoformat(holiday)), settings,
                can_see_pay(role))
        except ValueError:
            err = payroll_pages.NO_HOLIDAY

    return templates.TemplateResponse(
        request,
        "admin_holiday.html",
        {
            "holiday": holiday or "",
            "holiday_name": page.name if page else None,
            "picks": [{"date": h.date.isoformat(), "label": h.label, "past": h.past}
                      for h in payroll_pages.holiday_choices(now_local().date())],
            "policy": settings.holiday_pay,
            "ok": ok,
            "ineligible": page.ineligible if page else set(),
            "version": page.version if page else "",
            "around": page.around if page else {},
            "totals": page.totals if page else None,
            "rows": page.rows if page else None,
            "in_salary": page.in_salary if page else [],
            "window_label": page.window_label if page else "",
            "err": err,
        },
    )


@router.post("/holiday/eligibility")
def holiday_eligibility(
    request: Request,
    holiday: str = Form(...),
    employee_ids: list[str] = Form([]),   # everyone listed on the page
    eligible: list[str] = Form([]),       # the ones left ticked
    version: str = Form(""),
    _: str = Depends(require_staff),
):
    """Save who is NOT eligible for this holiday's pay: everyone listed who
    isn't ticked."""
    try:
        day = payroll_pages.check_holiday(date.fromisoformat(holiday))
    except ValueError:
        return redirect("/admin/holiday?err=" + quote_plus(payroll_pages.NO_HOLIDAY))
    if versions.stale(version, repo.load_holiday_ineligible(day)):
        return redirect(f"/admin/holiday?holiday={day.isoformat()}&err="
                        + quote_plus(versions.message("Holiday pay eligibility")))
    message = payroll_pages.save_ineligible(day, employee_ids, set(employee_ids) - set(eligible))
    return redirect(f"/admin/holiday?holiday={day.isoformat()}&ok=" + quote_plus(message))


@router.get("/payroll/export")
def payroll_export(
    request: Request,
    start: str = "",
    end: str = "",
    _: str = Depends(require_admin),
):
    try:
        ps, pe = _parse_period(start, end)
    except ValueError:
        return redirect("/admin/payroll?err=Choose+a+valid+date+range+first")
    filename, content = payroll_pages.export_file(ps, pe)
    return Response(
        content=content,
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@router.get("/payroll/summary")
def payroll_summary(
    request: Request,
    start: str = "",
    end: str = "",
    role: str = Depends(require_staff),
):
    """One-page printable payroll summary for the records (same numbers as the
    CSV export, condensed; printed from the browser)."""
    try:
        ps, pe = _parse_period(start, end)
    except ValueError:
        return redirect("/admin/payroll?err=Choose+a+valid+date+range+first")
    rows = payroll.compute_payroll(ps, pe)
    return templates.TemplateResponse(
        request,
        "admin_payroll_summary.html",
        {"s": payroll.build_summary(rows, ps, pe, show_pay=can_see_pay(role)),
         "start": _period_param(ps), "end": _period_param(pe)},
    )
