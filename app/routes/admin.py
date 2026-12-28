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
    attendance, audit, breaks, coming_up, employment, payroll, repo, review, salaried, schedule_changes,
    schedule_undo, security, shift_import,
)
from ..deps import can_see_pay, redirect, require_admin, require_staff, templates
from .. import storage, versions
from pydantic import ValidationError

from ..models import (
    AutoClockoutSettings, BreakSettings, ClockSafetySettings, Employee,
    MinWageRate, OpenHoursDay, OpenHoursSettings,
    HolidayPaySettings, MinWageSettings, OvertimeSettings, PayWeekSettings, Role, Settings, Shift,
)
from ..timeutil import (
    elapsed, format_ampm, hours_between, in_repeated_hour, now_local, parse_hhmm, parse_iso, to_iso,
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
    if not security.check_admin_password(current):
        return redirect("/admin/settings?err=Current+password+incorrect")
    if len(password) < 6:
        return redirect("/admin/settings?err=New+password+too+short")
    if password != confirm:
        return redirect("/admin/settings?err=New+passwords+do+not+match")
    if security.check_manager_password(password):
        return redirect("/admin/settings?err=Use+a+different+password+from+the+manager+password")
    security.set_admin_password(password)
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
    if turn_off is not None:
        if security.is_manager_configured():
            security.clear_manager_password()
            audit.log("manager_access_turned_off", "admin")
        return redirect("/admin/settings?ok=Manager+access+turned+off")
    if len(password) < 6:
        return redirect("/admin/settings?err=Manager+password+must+be+at+least+6+characters")
    if password != confirm:
        return redirect("/admin/settings?err=Manager+passwords+do+not+match")
    if security.check_admin_password(password):
        return redirect("/admin/settings?err=The+manager+password+must+be+different+from+the+admin+password")
    was_on = security.is_manager_configured()
    security.set_manager_password(password)
    audit.log("manager_password_changed" if was_on else "manager_access_turned_on", "admin")
    msg = "Manager password changed; managers need to sign in again" if was_on else "Manager access turned on"
    return redirect("/admin/settings?ok=" + quote_plus(msg))


# --- Admin home --------------------------------------------------------------

@router.get("")
def admin_home(request: Request, ok: str | None = None, err: str | None = None,
               role: str = Depends(require_staff)):
    settings = repo.load_settings()
    # One pass: auto-close stale shifts and get the current open map.
    _closed, open_map = repo.sweep_and_open_shifts(settings)
    employees = repo.load_employees()
    names = repo.display_names(employees)
    now = now_local()
    today = now.date()
    show_pay = can_see_pay(role)
    below = [
        e for e in employees
        if e.active and any(0 < r.hourly_rate < _min_wage_today(settings, e, today)
                            for r in e.roles)
    ] if show_pay else []
    # Roles with no rate yet: managers add employees and roles without one.
    no_rate = [
        e for e in employees if e.active and any(r.hourly_rate <= 0 for r in e.roles)
    ] if show_pay else []

    # Safety-net alert: shifts open 12h+ (a likely forgotten clock-out),
    # derived from the sweep's open map — no extra file reads.
    # Scheduled in the last day but not clocked in (admin-only, never the kiosk).
    overdue = [{
        "name": it.name, "role_title": it.scheduled.role_title,
        "start": f"{it.sched_start:%a} {format_ampm(it.sched_start)}",
        "minutes": int((now_local() - it.sched_start).total_seconds() // 60),
        "no_show": it.status == "no_show",
    } for it in attendance.overdue_today(settings, employees)]

    long_open = []
    for item in repo.long_open_shifts(open_map, repo.LONG_OPEN_HOURS):
        long_open.append({
            "name": names.get(item["employee_id"], f"(unknown {item['employee_id']})"),
            "hours_open": item["hours_open"],
            "role_title": item["role_title"] or "—",
            "clock_in": item["clock_in"].replace("T", " "),
        })

    return templates.TemplateResponse(
        request,
        "admin_home.html",
        {
            "employee_count": len([e for e in employees if e.active]),
            "clocked_in_count": len(open_map),
            "below_min_wage": below,
            "no_rate": no_rate,
            "min_wage": settings.min_wage.rate_on(today),
            "ok": ok, "err": err,
            # Week folders stored under a different week-start scheme than the
            # current setting — invisible to Shifts/payroll until migrated.
            "misaligned_weeks": repo.find_misaligned_week_folders(),
            "long_open_shifts": long_open,
            "long_open_hours": repo.LONG_OPEN_HOURS,
            # Clock-ins and clock-outs from the iPad and Mac app to look at.
            "review": review.rows(names),
            "overdue": overdue,
            "published_conflicts": schedule_changes.published_conflicts(settings, employees),
            "employment_reminders": [r for r in employment.reminders(employees, today)
                                     if r.due and (show_pay or not r.pay)],
            # Gaps in the next 7 days and whether staff can see those weeks
            # (next week's status included); no pay in it.
            "coming": coming_up.coming_up(now, settings, employees),
        },
    )


@router.post("/review/dismiss")
def review_dismiss(request: Request, item: str = Form(...), _: str = Depends(require_staff)):
    """Take an item off the home page's review list. It changes no shift."""
    if not review.dismiss(item):
        return redirect("/admin?err=" + quote_plus(review.GONE))
    return redirect("/admin?ok=" + quote_plus(review.DISMISSED))


# --- Employees ---------------------------------------------------------------

def _min_wage_today(settings, employee: Employee, today: date) -> float:
    """The minimum wage that applies to ``employee`` today."""
    return settings.min_wage.rate_on(today, student=employee.student)


@router.get("/employees")
def employees_page(
    request: Request, ok: str | None = None, err: str | None = None,
    role: str = Depends(require_staff),
):
    settings = repo.load_settings()
    # Name order, as on the schedule, payroll and kiosk (file order is just
    # the order people were added).
    employees = sorted(repo.load_employees(), key=lambda e: (e.name.casefold(), not e.active))
    # Taken from the saved records: a manager's copies below have no rates.
    record_versions = {e.id: versions.of(e) for e in employees}
    if not can_see_pay(role):
        # The roles editor's data goes into the page source: blank the rates
        # (and vacation %) rather than relying on the template to hide them.
        employees = [e.model_copy(update={
            "vacation_pay_percent": 0.0,
            "roles": [r.model_copy(update={"hourly_rate": 0.0}) for r in e.roles],
            "fixed_hours": [f.model_copy(update={"hourly_rate": 0.0}) for f in e.fixed_hours],
        }) for e in employees]
    today = now_local().date()
    show_pay = can_see_pay(role)
    return templates.TemplateResponse(
        request,
        "admin_employees.html",
        {
            "employees": employees,
            "versions": record_versions,
            "service": {e.id: employment.service_label(e, today) for e in employees},
            "reminders": [r for r in employment.reminders(employees, today)
                          if show_pay or not r.pay],
            # Each employee's minimum wage today (student rate if flagged).
            "min_wages": {e.id: _min_wage_today(settings, e, today) for e in employees},
            "min_wage_today": settings.min_wage.in_effect(today),
            "salaried": _salaried_view(employees, record_versions, settings),
            "role_catalog": settings.role_catalog,
            # Future scheduled shifts that no longer work for the employee.
            "schedule_problems": schedule_changes.employee_problems(
                employees, now_local(), settings.overtime.week_start_weekday),
            "ok": ok,
            "err": err,
        },
    )


def _salaried_view(employees: list[Employee], record_versions: dict[str, str],
                   settings: Settings) -> dict:
    """The Salaried employees section: who's paid fixed weekly hours, and what
    its forms need. ``employees`` as the page shows them (a manager's have no
    pay rates)."""
    week = salaried.pay_week(settings)
    names = repo.display_names(employees)

    def day(iso: str) -> str:
        d = date.fromisoformat(iso)
        return f"{d:%b} {d.day}, {d.year}"

    people = []
    for e in employees:
        if not e.fixed_hours:
            continue
        now = {f.role_id: f for f in salaried.in_effect(e, week)}
        positions = []
        for role_id in dict.fromkeys(f.role_id for f in e.fixed_hours):
            mine = [f for f in e.fixed_hours if f.role_id == role_id]
            current = now.get(role_id)
            positions.append({
                "role_id": role_id,
                "title": mine[-1].role_title, "department": mine[-1].department,
                "current": current,
                "coming": [{"hours": f.hours, "day": day(f.start)}
                           for f in salaried.coming(e, week) if f.role_id == role_id],
                "since": day(current.start) if current else "",
                # Still one of their positions, so its hours can be changed.
                "held": e.active and any(r.id == role_id for r in e.roles),
                "history": [{"id": f.id, "hours": f.hours, "rate": f.hourly_rate,
                             "day": day(f.start)} for f in reversed(mine)],
            })
        people.append({"employee": e, "name": names[e.id], "positions": positions,
                       "paid": bool(now)})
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
                    for e in employees if e.active and e.roles],
    }


def _schedule_note(employee_id: str) -> str:
    """" — N future scheduled shift(s) need someone else" after an edit."""
    settings = repo.load_settings()
    problems = schedule_changes.employee_problems(
        repo.load_employees(), now_local(), settings.overtime.week_start_weekday)
    n = len(problems.get(employee_id, []))
    return f". {n} future scheduled shift(s) now need someone else (see the note above)" if n else ""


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


def _keep_rates(roles: list[Role], old_roles: list[Role]) -> list[Role]:
    """For a manager's edit: each role keeps the rate it already had (matched
    by id within this employee); a new role has none until the admin sets it."""
    old = {r.id: r.hourly_rate for r in old_roles}
    return [r.model_copy(update={"hourly_rate": old.get(r.id, 0.0)}) for r in roles]


def _employment_details(hire_date: str, end_date: str, birth_date: str, phone: str,
                        email: str, emergency_contact: str,
                        excess_hours_agreement: str | None) -> dict:
    """The employment-details fields of the employee forms, checked."""
    out: dict = {"phone": phone.strip()[:40], "email": email.strip()[:120],
                 "emergency_contact": emergency_contact.strip()[:200],
                 "excess_hours_agreement": excess_hours_agreement is not None}
    for key, label, value in (("hire_date", "Hire date", hire_date),
                              ("end_date", "Last day", end_date),
                              ("birth_date", "Date of birth", birth_date)):
        try:
            out[key] = date.fromisoformat(value.strip()).isoformat() if value.strip() else ""
        except ValueError:
            raise ValueError(f"{label} isn't a valid date.") from None
    if out["hire_date"] and out["end_date"] and out["end_date"] < out["hire_date"]:
        raise ValueError("The last day can't be before the hire date.")
    return out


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
    first_name = first_name.strip()
    last_name = last_name.strip()
    if not first_name or not last_name:
        return redirect("/admin/employees?err=First+and+last+name+required")
    roles = _parse_roles(roles_json)
    if not roles:
        return redirect("/admin/employees?err=At+least+one+role+is+required")
    try:
        details = _employment_details(hire_date, end_date, birth_date, phone, email,
                                      emergency_contact, excess_hours_agreement)
    except ValueError as exc:
        return redirect("/admin/employees?err=" + quote_plus(str(exc)))
    if not can_see_pay(role):
        # Pay fields are the admin's: no rates, and the usual defaults.
        roles = _keep_rates(roles, [])
        vacation_pay_percent = Employee.model_fields["vacation_pay_percent"].default
        student = None

    employees = repo.load_employees()
    new_employee = Employee(
        id=repo.new_id(),
        first_name=first_name,
        last_name=last_name,
        preferred_name=preferred_name.strip(),
        active=active is not None,
        roles=roles,
        vacation_pay_percent=max(0.0, vacation_pay_percent),
        student=student is not None,
        **details,
    )
    employees.append(new_employee)
    repo.save_employees(employees)
    audit.log(
        "employee_added", "admin",
        employee_id=new_employee.id, first_name=first_name, last_name=last_name,
        preferred_name=new_employee.preferred_name,
        active=new_employee.active, roles=[r.model_dump() for r in roles],
        vacation_pay_percent=new_employee.vacation_pay_percent,
        student=new_employee.student, **details,
    )
    return redirect("/admin/employees?ok=Employee+added")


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
        return redirect("/admin/employees?err=At+least+one+role+is+required")
    try:
        details = _employment_details(hire_date, end_date, birth_date, phone, email,
                                      emergency_contact, excess_hours_agreement)
    except ValueError as exc:
        return redirect("/admin/employees?err=" + quote_plus(str(exc)))

    employees = repo.load_employees()
    current = next((e for e in employees if e.id == employee_id), None)
    if versions.stale(version, current):
        what = current.name if current else "This employee"
        return redirect("/admin/employees?err=" + quote_plus(versions.message(what)))
    changes: dict[str, list] = {}
    fixed_note = ""
    renamed_roles: list[tuple[tuple[str, str], tuple[str, str]]] = []
    for e in employees:
        if e.id == employee_id:
            if not can_see_pay(role):
                # A manager's form has no pay fields: keep the admin's.
                roles = _keep_rates(roles, e.roles)
                vacation_pay_percent = e.vacation_pay_percent
                student = "on" if e.student else None
            old_fixed = [f.model_dump() for f in e.fixed_hours]
            new_by_id = {r.id: r for r in roles}
            for r in e.roles:
                n = new_by_id.get(r.id)
                if n and (n.department, n.title) != (r.department, r.title):
                    renamed_roles.append(((r.department, r.title), (n.department, n.title)))
            new_first = first_name.strip() or e.first_name
            new_last = last_name.strip() or e.last_name
            new_preferred = preferred_name.strip()
            new_active = active is not None
            new_vacation = max(0.0, vacation_pay_percent)
            new_student = student is not None
            if e.first_name != new_first:
                changes["first_name"] = [e.first_name, new_first]
            if e.last_name != new_last:
                changes["last_name"] = [e.last_name, new_last]
            if e.preferred_name != new_preferred:
                changes["preferred_name"] = [e.preferred_name, new_preferred]
            if e.active != new_active:
                changes["active"] = [e.active, new_active]
            if e.vacation_pay_percent != new_vacation:
                changes["vacation_pay_percent"] = [e.vacation_pay_percent, new_vacation]
            if e.student != new_student:
                changes["student"] = [e.student, new_student]
            old_roles = [r.model_dump() for r in e.roles]
            new_roles = [r.model_dump() for r in roles]
            if old_roles != new_roles:
                changes["roles"] = [old_roles, new_roles]
            for key, value in details.items():
                if getattr(e, key) != value:
                    changes[key] = [getattr(e, key), value]
                    setattr(e, key, value)
            e.first_name = new_first
            e.last_name = new_last
            e.preferred_name = new_preferred
            e.active = new_active
            e.vacation_pay_percent = new_vacation
            e.student = new_student
            e.roles = roles
            week = salaried.pay_week(repo.load_settings())
            salaried.follow_roles(e, week)
            if "active" in changes and not new_active:
                salaried.stop(e, week + timedelta(days=7))
            new_fixed = [f.model_dump() for f in e.fixed_hours]
            if old_fixed != new_fixed:
                changes["fixed_hours"] = [old_fixed, new_fixed]
                fixed_note = _fixed_stopping(e, week)
    repo.save_employees(employees)
    if changes:
        audit.log("employee_modified", "admin", employee_id=employee_id, changes=changes)
    msg = "Employee updated"
    if renamed_roles:
        wsw = repo.load_settings().overtime.week_start_weekday
        who = schedule_undo.Names(employees).person(employee_id)
        with schedule_undo.recording(f"Renamed the role on {who}'s shifts") as rec:
            # Undo of the shifts alone would put them back on a role the
            # person no longer holds: the role is changed back here instead.
            rec.refuse = (f"Can't undo \"{rec.label}\" here: change {who}'s role back "
                          f"on the Employees page, and the shifts follow it.")
            moved = sum(schedule_changes.rename_role(employee_id, old, new, now_local(), wsw)
                        for old, new in renamed_roles)
        if moved:
            msg += f"; {moved} scheduled shift(s) moved to the renamed role"
    return redirect("/admin/employees?ok=" + quote_plus(msg + fixed_note + _schedule_note(employee_id)))


def _fixed_stopping(e: Employee, week: date) -> str:
    """What to say when an edit ends fixed weekly hours after ``week``."""
    after = {f.role_id for f in salaried.in_effect(e, week + timedelta(days=7))}
    ending = [f.role_title for f in salaried.in_effect(e, week) if f.role_id not in after]
    return (f". Fixed weekly hours as {', '.join(ending)} stop after this pay week"
            if ending else "")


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
    want_active = active == "true"
    employees = repo.load_employees()
    target = next((e for e in employees if e.id == employee_id), None)
    if target is None:
        return redirect("/admin/employees?err=Unknown+employee")
    fixed_note = ""
    if target.active != want_active:
        target.active = want_active
        if not want_active:
            week = salaried.pay_week(repo.load_settings())
            salaried.stop(target, week + timedelta(days=7))
            fixed_note = _fixed_stopping(target, week)
        repo.save_employees(employees)
        audit.log(
            "employee_activated" if want_active else "employee_deactivated",
            "admin", employee_id=employee_id,
            first_name=target.first_name, last_name=target.last_name,
        )
    verb = "reactivated" if want_active else "deactivated"
    return redirect("/admin/employees?ok=" + quote_plus(
        f"Employee {verb}" + fixed_note + _schedule_note(employee_id)))


# --- Salaried employees (fixed weekly hours, app/salaried.py) ----------------

def _fixed_hours_change(employee_id: str, version: str, change) -> RedirectResponse:
    """Load the employee, let ``change(employee, settings)`` edit their fixed
    hours (it returns the message to show, or raises ValueError with why not),
    then save and log it."""
    employees = repo.load_employees()
    target = next((e for e in employees if e.id == employee_id), None)
    if target is None:
        return redirect("/admin/employees?err=Unknown+employee")
    if versions.stale(version, target):
        return redirect("/admin/employees?err=" + quote_plus(versions.message(target.name)))
    before = [f.model_dump() for f in target.fixed_hours]
    try:
        message = change(target, repo.load_settings())
    except ValueError as exc:
        return redirect("/admin/employees?err=" + quote_plus(str(exc)))
    after = [f.model_dump() for f in target.fixed_hours]
    if after != before:
        repo.save_employees(employees)
        audit.log("fixed_hours_changed", "admin", employee_id=target.id, old=before, new=after)
    return redirect("/admin/employees?ok=" + quote_plus(message))


def _chosen_week(value: str, settings: Settings) -> date:
    """The pay week picked in a form, as its first day."""
    try:
        day = date.fromisoformat(value.strip())
    except ValueError:
        raise ValueError("Choose the pay week to start from.") from None
    return salaried.pay_week(settings, datetime.combine(day, parse_hhmm(settings.pay_week.start_time)))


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
    def change(e: Employee, settings: Settings) -> str:
        role = next((r for r in e.roles if r.id == role_id), None)
        if role is None:
            raise ValueError(f"Choose one of {e.name}'s positions.")
        if not e.active:
            raise ValueError(f"{e.name} is inactive: activate them first.")
        try:
            amount = round(float(hours), 2)
        except ValueError:
            amount = 0.0
        if not 0 < amount <= salaried.MAX_HOURS:      # (also refuses "nan")
            raise ValueError(f"Hours a week must be more than 0 and at most {salaried.MAX_HOURS:g}.")
        start = _chosen_week(week, settings)
        salaried.set_hours(e, role, start, amount)
        return (f"{e.name} is paid {amount:g} hours a week as {role.title}, "
                f"from the pay week of {start:%b} {start.day}")
    return _fixed_hours_change(employee_id, version, change)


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
    def change(e: Employee, settings: Settings) -> str:
        start = _chosen_week(week, settings)
        if not salaried.stop(e, start, role_id):
            raise ValueError(f"{e.name} has no fixed weekly hours to stop from the pay week of "
                             f"{start:%b} {start.day}.")
        return f"{e.name}'s fixed weekly hours stop from the pay week of {start:%b} {start.day}"
    return _fixed_hours_change(employee_id, version, change)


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
    def change(e: Employee, settings: Settings) -> str:
        if not any(f.id == entry_id for f in e.fixed_hours):
            raise ValueError("That entry was already removed.")
        e.fixed_hours = [f for f in e.fixed_hours if f.id != entry_id]
        return f"Removed that entry from {e.name}'s fixed weekly hours"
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
    overrides = repo.load_adjustments(ws)
    shifts = repo.load_week_shifts(ws)
    now = now_local()
    # The weeks around it too: a shift split for a break can cross into them.
    short_ids = payroll.short_shift_ids(
        repo.load_week_shifts(ws - timedelta(days=7)) + shifts
        + repo.load_week_shifts(ws + timedelta(days=7)))

    view = []
    for s in shifts:
        # Duration text for closed shifts; open shifts are flagged.
        duration = round(hours_between(s.clock_in, s.clock_out), 2) if s.clock_out else None
        ci = parse_iso(s.clock_in)
        co = parse_iso(s.clock_out) if s.clock_out else None
        taken = breaks.taken_minutes(s)
        # What payroll takes off (nothing is known yet for an open shift).
        deducted = payroll._break_minutes_for_shift(
            duration, s.id, overrides, settings, taken) if s.clock_out else 0
        view.append({
            "id": s.id,
            "employee_id": s.employee_id,
            "name": names.get(s.employee_id, f"(unknown {s.employee_id})"),
            "clock_in": s.clock_in,
            "clock_out": s.clock_out,
            "open": s.clock_out is None,
            # Open for less than LONG_OPEN_HOURS: they're on shift right now,
            # not a forgotten clock-out (same cut-off as the admin home page).
            "working": (s.clock_out is None and not s.voided
                        and timedelta(0) <= elapsed(ci, now) < timedelta(hours=repo.LONG_OPEN_HOURS)),
            "clock_in_label": _shift_time_label(ci),
            "clock_out_label": (_shift_time_label(co) if co.date() != ci.date()
                                else _clock(co)) if co else "",
            "duration": duration,
            # Hours less the unpaid break, None when there's none to take off.
            "paid": round(max(0.0, duration - deducted / 60), 2) if deducted else None,
            # Ontario ESA three-hour rule: closed shifts under 3h may owe a
            # top-up (badge in the details popup; also flagged in payroll).
            "short": s.id in short_ids,
            "clock_in_input": _to_input(s.clock_in),
            "clock_out_input": _to_input(s.clock_out) if s.clock_out else "",
            "break_override": overrides.get(s.id, {}).get("minutes"),
            # Breaks taken at the kiosk, and when.
            "break_taken": taken,
            "break_times": ", ".join(b.label for b in breaks.taken(s)),
            "role_title": s.role_title or "—",
            "department": s.department or "—",
            "auto_clocked_out": s.auto_clocked_out,
            "edited": s.edited,
            "voided": s.voided,
            "version": versions.of(_shift_record(s, overrides.get(s.id, {}).get("minutes"))),
        })

    return templates.TemplateResponse(
        request,
        "admin_shifts.html",
        {
            "week_start": ws, "week_end": we,
            "prev_week_start": ws - timedelta(days=7),
            "next_week_start": ws + timedelta(days=7),
            "shifts": view,
            "add_employees": add_employees,
            # "Add shift" defaults to the week on screen: today if it's in
            # that week, else the week's first day.
            "add_date": (now.date() if ws <= now.date() <= we else ws).isoformat(),
            "summary": _employee_summary(view),
            # Open shifts that need fixing (voided ones are operationally
            # "removed"; people on shift right now are counted separately).
            "open_count": sum(1 for v in view if v["open"] and not v["voided"] and not v["working"]),
            "working_count": sum(1 for v in view if v["working"]),
            "ok": ok, "err": err,
        },
    )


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


def _employee_summary(view: list[dict]) -> list[dict]:
    """Per-employee totals for the week: raw hours (unadjusted for breaks,
    matching the per-shift "Hours" column), those hours less unpaid breaks
    (None when there are none), shift count, and the counts behind
    the Flags column (open, auto clock-out, edited). Voided shifts don't count
    toward any total but are tallied separately so the employee still shows
    up (and their details popup stays reachable to un-void from)."""
    by_employee: dict[str, dict] = {}
    for v in view:
        agg = by_employee.setdefault(v["employee_id"], {
            "employee_id": v["employee_id"],
            "name": v["name"],
            "total_hours": 0.0,
            "paid_hours": 0.0,
            "shift_count": 0,
            "open_count": 0,
            "working_count": 0,
            "auto_count": 0,
            "edited_count": 0,
            "voided_count": 0,
        })
        if v["voided"]:
            agg["voided_count"] += 1
            continue
        agg["shift_count"] += 1
        agg["auto_count"] += bool(v["auto_clocked_out"] and not v["open"])
        agg["edited_count"] += bool(v["edited"])
        if v["working"]:
            agg["working_count"] += 1
        elif v["open"]:
            agg["open_count"] += 1
        elif v["duration"] is not None:
            agg["total_hours"] += v["duration"]
            agg["paid_hours"] += v["duration"] if v["paid"] is None else v["paid"]

    summary = sorted(by_employee.values(), key=lambda a: a["name"].lower())
    for agg in summary:
        agg["total_hours"] = round(agg["total_hours"], 2)
        paid = round(agg["paid_hours"], 2)
        agg["paid_hours"] = paid if paid != agg["total_hours"] else None
    return summary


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
        return _shift_edit(ws, week_start, shift_id, clock_in, clock_out, break_override, version)


def _shift_record(shift, override):
    """What the shift edit form changes: the shift and its break override."""
    return {"shift": shift, "break": override}


def _shift_edit(ws, week_start, shift_id, clock_in, clock_out, break_override, version):
    # Snapshot the pre-edit state for the audit log.
    before = next(
        (s for s in repo.load_week_shifts(ws) if s.id == shift_id), None
    )
    before_override = repo.load_adjustments(ws).get(shift_id, {}).get("minutes")
    if versions.stale(version, _shift_record(before, before_override) if before else None):
        return redirect(f"/admin/shifts?week_start={week_start}&err="
                        + quote_plus(versions.message("This shift")))

    # Break override: empty => clear (auto rule); otherwise fixed minutes.
    # Parsed BEFORE the shift is updated so a bad value changes nothing at all.
    ov = break_override.strip() if break_override else ""
    try:
        new_override = int(ov) if ov else None
    except ValueError:
        return redirect(
            f"/admin/shifts?week_start={week_start}&err=Break+override+must+be+a+whole+number+of+minutes"
        )
    if new_override is not None and new_override < 0:
        return redirect(
            f"/admin/shifts?week_start={week_start}&err=Break+override+cannot+be+negative"
        )

    changes: dict[str, list] = {}
    try:
        ci, co = _entered_times(clock_in, clock_out or None, before)
        if before is not None:
            if before.clock_in != ci:
                changes["clock_in"] = [before.clock_in, ci]
            if before.clock_out != co:
                changes["clock_out"] = [before.clock_out, co]
            if before_override != new_override:
                changes["break_override"] = [before_override, new_override]
        # Anything changed marks the shift edited (flagged on this page).
        repo.update_shift(ws, shift_id, ci, co, edited=bool(changes))
    except ValueError as exc:
        return redirect(f"/admin/shifts?week_start={week_start}&err={str(exc).replace(' ', '+')}")

    repo.set_break_override(ws, shift_id, new_override)

    if changes:
        audit.log(
            "shift_edited", "admin", shift_id=shift_id,
            employee_id=before.employee_id, changes=changes,
        )

    return redirect(f"/admin/shifts?week_start={week_start}&ok=Shift+updated")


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
    wsw = repo.load_settings().overtime.week_start_weekday
    try:
        ci, co = _entered_times(clock_in, clock_out, None)
    except (ValueError, TypeError):
        return redirect(f"/admin/shifts?week_start={week_start}&err=Invalid+time")

    try:
        shift = repo.add_shift(employee_id, ci, co, role_id, wsw=wsw)
    except ValueError as exc:
        return redirect(
            f"/admin/shifts?week_start={week_start}&err={str(exc).replace(' ', '+')}"
        )

    audit.log(
        "shift_added", "admin", shift_id=shift.id, employee_id=employee_id,
        role_id=role_id, role_title=shift.role_title, department=shift.department,
        clock_in=ci, clock_out=co,
    )
    # Land on the week the shift was filed in (may differ from the viewed week).
    landed = week_start_for(parse_iso(ci), wsw).isoformat()
    return redirect(f"/admin/shifts?week_start={landed}&ok=Shift+added")


@router.post("/shifts/void")
def shift_void(
    request: Request,
    week_start: str = Form(...),
    shift_id: str = Form(...),
    voided: str = Form(...),  # "true" | "false"
    _: str = Depends(require_staff),
):
    """
    Soft delete / restore a shift. Voided shifts stay on disk (kept for the
    record) but are excluded from payroll, the summary, and clock-state logic.
    Break overrides are left intact so un-voiding restores the shift exactly.
    """
    try:
        ws = date.fromisoformat(week_start)
    except ValueError:
        return redirect("/admin/shifts?err=Invalid+week")
    want_voided = voided == "true"
    before = next(
        (s for s in repo.load_week_shifts(ws) if s.id == shift_id), None
    )
    repo.set_shift_voided(ws, shift_id, want_voided)
    if before is not None and before.voided != want_voided:
        audit.log(
            "shift_voided" if want_voided else "shift_unvoided", "admin",
            shift_id=shift_id, employee_id=before.employee_id,
            clock_in=before.clock_in, clock_out=before.clock_out,
        )
    verb = "voided" if want_voided else "restored"
    return redirect(f"/admin/shifts?week_start={week_start}&ok=Shift+{verb}")


@router.post("/shifts/import")
def shift_import_preview(
    request: Request,
    week_start: str = Form(""),    # the week being viewed (to return to)
    file: UploadFile = File(...),
    _: str = Depends(require_admin),
):
    """Step 1 of a CSV import: read the uploaded payroll CSV and show what
    would be added / skipped. Nothing is saved here."""
    back = f"/admin/shifts?week_start={week_start}"
    data = file.file.read(shift_import.MAX_UPLOAD_BYTES + 1)
    if not data:
        return redirect(f"{back}&err=Choose+a+CSV+file+to+import")
    if len(data) > shift_import.MAX_UPLOAD_BYTES:
        return redirect(f"{back}&err=That+file+is+too+large+(5+MB+max)")
    text = shift_import.decode_upload(data)
    try:
        plan = shift_import.plan_import(text)
    except ValueError as exc:
        return redirect(f"{back}&err={quote_plus(str(exc))}")
    return _import_preview(request, plan, file.filename or "upload.csv", text, week_start)


def _import_preview(request, plan, filename, text, week_start, ok=None):
    """Render the import preview, stashing the file text under a fresh token
    for the confirm / add-missing steps."""
    return templates.TemplateResponse(
        request,
        "admin_shifts_import.html",
        {
            "plan": plan,
            "filename": filename,
            "token": shift_import.stash_upload(filename, text),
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
    back = f"/admin/shifts?week_start={week_start}"
    pending = shift_import.take_upload(token)
    if pending is None:
        return redirect(f"{back}&err=Import+expired+—+please+upload+the+file+again")
    filename, text = pending
    try:
        plan = shift_import.plan_import(text)
    except ValueError as exc:
        return redirect(f"{back}&err={quote_plus(str(exc))}")

    chosen = set(emp_add)
    names = [(k, f, l) for k, f, l in zip(emp_key, emp_first, emp_last) if k in chosen]
    created, added = shift_import.add_missing(plan, names, role_add)
    for e in created:
        audit.log(
            "employee_added", "admin", employee_id=e.id, first_name=e.first_name,
            last_name=e.last_name, active=e.active,
            roles=[r.model_dump() for r in e.roles],
            vacation_pay_percent=e.vacation_pay_percent, source="csv_import",
        )
    for e, role in added:
        audit.log(
            "employee_role_added", "admin", employee_id=e.id,
            role=role.model_dump(), source="csv_import",
        )

    parts = []
    if created:
        parts.append(f"Added {len(created)} employee(s)")
    if added:
        parts.append(f"added {len(added)} role(s)")
    skipped = len(names) - len(created)
    msg = (", ".join(parts) or "Nothing added") + " — preview updated."
    if skipped:
        msg += f" {skipped} name(s) skipped: first and last name are both required."
    return _import_preview(request, shift_import.plan_import(text), filename, text,
                           week_start, ok=msg[0].upper() + msg[1:])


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
    back = f"/admin/shifts?week_start={week_start}"
    pending = shift_import.take_upload(token)
    if pending is None:
        return redirect(f"{back}&err=Import+expired+—+please+upload+the+file+again")
    filename, text = pending
    try:
        plan = shift_import.plan_import(text)
    except ValueError as exc:
        return redirect(f"{back}&err={quote_plus(str(exc))}")

    added = shift_import.apply_import(plan)
    skipped = len(plan.rows) - len(added)
    if added:
        audit.log(
            "shifts_imported", "admin", filename=filename, count=len(added),
            skipped=skipped, shift_ids=[s.id for s in added],
            first_clock_in=min(s.clock_in for s in added),
            last_clock_in=max(s.clock_in for s in added),
        )
        wsw = repo.load_settings().overtime.week_start_weekday
        first = min(parse_iso(s.clock_in) for s in added)
        back = f"/admin/shifts?week_start={week_start_for(first, wsw).isoformat()}"
    msg = f"Imported {len(added)} shift(s)" + (f", skipped {skipped}" if skipped else "")
    return redirect(f"{back}&ok={quote_plus(msg)}")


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


def _settings_page_part(settings) -> dict:
    """The settings this page saves (attendance thresholds and open hours
    have their own pages)."""
    return settings.model_dump(mode="json", exclude={"scheduling", "open_hours"})


def _parse_role_catalog(raw: str) -> dict[str, list[str]]:
    """
    Parse the Settings roles/departments editor's hidden JSON field
    ({"Department": ["Title", ...]}) into a clean catalog: blank department
    names are dropped, titles are stripped/deduped, empty departments dropped.
    """
    try:
        items = json.loads(raw)
    except (ValueError, TypeError):
        return {}
    catalog: dict[str, list[str]] = {}
    if not isinstance(items, dict):
        return catalog
    for dept, titles in items.items():
        dept = str(dept).strip()
        if not dept or not isinstance(titles, list):
            continue
        seen: list[str] = []
        for t in titles:
            t = str(t).strip()
            if t and t not in seen:
                seen.append(t)
        if seen:
            catalog[dept] = seen
    return catalog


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
        return redirect("/admin/settings?err=Minimum+wage:+each+row+needs+a+start+date+and+both+"
                        "rates,+with+no+two+rows+on+the+same+date")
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
        return redirect("/admin/settings?err=Enter+times+as+hours+and+minutes+(e.g.+6:00+AM)")
    # Edited on Schedule > Attendance, not on this form.
    settings.scheduling = repo.load_settings().scheduling
    settings.business_name = " ".join(business_name.split())[:60]
    repo.save_settings(settings)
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
    malformed time)."""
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
            weekday=max(0, min(6, pay_week_weekday)),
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
            after_close_minutes=max(0, min(600, auto_after_close_minutes)),
        ),
        open_hours=open_hours,
        clock_safety=ClockSafetySettings(
            enabled=clock_safety_enabled is not None,
            # Hard-capped at 60: any shift shorter than the buffer is removed on
            # clock-out, so an oversized value would start deleting real short
            # shifts. Keep it to a few minutes (mis-tap correction only).
            buffer_minutes=max(0, min(60, clock_buffer_minutes)),
        ),
        holiday_pay=HolidayPaySettings(
            enabled=holiday_enabled is not None,
            premium_multiplier=max(1.0, holiday_premium_multiplier),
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
    except (ValueError, TypeError):
        raise ValueError("Choose a valid start and end.")
    if e <= s:
        raise ValueError("The end must be after the start.")
    return s, e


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
    rows = None
    period = None
    err = None
    if start and end:
        try:
            period = _parse_period(start, end)
            rows = payroll.compute_payroll(*period)
        except ValueError as exc:
            err = str(exc)

    # Quick picks, aligned to the pay week so overtime is never split.
    presets = []
    for label, back, count in (("This pay week", 0, 1), ("Last pay week", 1, 1),
                               ("Last 2 pay weeks", 1, 2)):
        ps, pe = payroll.pay_week_preset(settings, back, count)
        presets.append({"label": label, "start": _period_param(ps), "end": _period_param(pe)})
    # Form fields: the chosen period, else last pay week as a starting point.
    form_start, form_end = (
        (_period_param(period[0]), _period_param(period[1])) if period
        else (presets[1]["start"], presets[1]["end"])
    )

    # JSON views of all three preview tables for client-side column sorting
    # (+ the flagged-shift detail popup on the main table).
    scheduled = (attendance.scheduled_hours_by_employee(
        *payroll.period_bounds(*period), settings.overtime.week_start_weekday) if period else {})
    # Like the CSV, leave out people with nothing in the period: no shifts, no
    # holiday pay and nothing scheduled (a no-show still gets a row).
    rlist = [r for r in rows or [] if r.has_activity or scheduled.get(r.employee_id)]
    show_pay = can_see_pay(role)
    main = [payroll.row_to_dict(r, show_pay) for r in rlist]
    for d, r in zip(main, rlist):
        d["scheduled_hours"] = round(scheduled.get(r.employee_id, 0.0), 2)
        d["hours_variance"] = round(
            r.regular_hours + r.overtime_hours + r.premium_hours - r.fixed_hours
            - d["scheduled_hours"], 2)
    payroll_data = {
        "main": main,
        "weekly": [
            {"name": r.name, "week_start": wh.label, "hours": wh.hours}
            for r in rlist for wh in r.weekly_hours
        ],
        "role": [
            {"name": r.name, **payroll.position_to_dict(rp, show_pay)}
            for r in rlist for rp in r.role_pay
        ],
    }

    return templates.TemplateResponse(
        request,
        "admin_payroll.html",
        {
            "rows": rows,
            "payroll_data": payroll_data,
            # Normalized params for the export / summary links.
            "start": _period_param(period[0]) if period else "",
            "end": _period_param(period[1]) if period else "",
            "form_start": form_start,
            "form_end": form_end,
            "presets": presets,
            "period_label": payroll.format_period(*period) if period else "",
            "alignment_note": payroll.range_alignment_note(*period, settings) if period else None,
            "has_holiday": any(r.premium_pay or r.holiday_pay for r in rlist),
            "holidays": [
                {"date": d.isoformat(), "label": f"{n}, {d:%a %b} {d.day}"}
                for d, n in payroll.holidays_in_period(*period, settings)
            ] if period and settings.holiday_pay.enabled else [],
            "pay_week_text": payroll.pay_week_text(settings),
            "totals": _totals(rows) if rows else None,
            "has_schedule": bool(scheduled),
            "scheduled_total": round(sum(scheduled.values()), 2),
            "err": err,
        },
    )


def _totals(rows):
    return {
        "regular_hours": round(sum(r.regular_hours for r in rows), 2),
        "overtime_hours": round(sum(r.overtime_hours for r in rows), 2),
        "premium_hours": round(sum(r.premium_hours for r in rows), 2),
        "total_hours": round(sum(r.regular_hours + r.overtime_hours + r.premium_hours for r in rows), 2),
        "total_pay": round(sum(r.total_pay for r in rows), 2),
        "holiday_total": round(sum(r.premium_pay + r.holiday_pay for r in rows), 2),
        "vacation_pay": round(sum(r.vacation_pay for r in rows), 2),
        "open_shifts": sum(r.open_shift_count for r in rows),
        "auto_closed": sum(r.auto_clocked_out_count for r in rows),
    }


@router.get("/holiday")
def holiday_page(
    request: Request,
    holiday: str | None = None,
    holiday_other: str | None = None,   # free date, used instead of the list
    ok: str | None = None,
    err: str | None = None,
    _: str = Depends(require_staff),
):
    """
    Ontario ESA public-holiday pay estimate for a chosen holiday date:
    (regular wages in the 4 pay weeks before the week with the holiday, plus
    vacation pay on all wages in those weeks) / 20 — see
    payroll.compute_holiday_pay. Eligibility exceptions ("last and first"
    rule) are ticked here and saved by holiday_eligibility; payroll pays
    holiday pay to everyone else when the holiday policy is on.
    """
    rows = window_start = window_end = None
    parsed = None
    holiday = (holiday_other or "").strip() or holiday
    if holiday:
        try:
            parsed = date.fromisoformat(holiday)
            rows, window_start, window_end = payroll.compute_holiday_pay(parsed)
        except ValueError:
            err = "Enter a valid holiday date."

    settings = repo.load_settings()
    ineligible = repo.load_holiday_ineligible(parsed) if rows is not None else set()
    around = attendance.around_holiday(parsed, settings) if rows else {}
    eligible_rows = [r for r in rows or [] if r.employee_id not in ineligible]

    # Quick picks: last year's, this year's and next year's holidays, the
    # ones you'd usually want first: past holidays most recent first, then
    # upcoming ones soonest first.
    today = now_local().date()
    picks = sorted((
        {"date": d.isoformat(), "label": f"{name} {d:%b} {d.day}, {d.year}",
         "past": d < today}
        for y in (today.year - 1, today.year, today.year + 1)
        for d, name in payroll.ontario_public_holidays(y)
    ), key=lambda p: p["date"])
    picks = [p for p in reversed(picks) if p["past"]] + [p for p in picks if not p["past"]]

    return templates.TemplateResponse(
        request,
        "admin_holiday.html",
        {
            "holiday": holiday or "",
            "holiday_name": payroll.holiday_name(parsed) if parsed else None,
            "picks": picks,
            "policy": settings.holiday_pay,
            "ok": ok,
            "ineligible": ineligible,
            "version": versions.of(ineligible) if rows is not None else "",
            "around": around,
            "totals": {
                "regular_wages": round(sum(r.regular_wages for r in eligible_rows), 2),
                "vacation_pay": round(sum(r.vacation_pay for r in eligible_rows), 2),
                "holiday_pay": round(sum(r.holiday_pay for r in eligible_rows), 2),
                "regular_hours": round(sum(r.regular_hours for r in eligible_rows), 2),
                "holiday_hours": round(sum(r.holiday_hours for r in eligible_rows), 2),
                "holiday_hours_with_vacation": round(
                    sum(r.holiday_hours_with_vacation for r in eligible_rows), 2),
            } if rows else None,
            "rows": rows,
            "in_salary": payroll.holiday_in_salary(parsed) if rows is not None else [],
            "window_label": (payroll.format_period(window_start, window_end)
                             if window_start else ""),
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
    """Save who is NOT eligible for this holiday's pay (failed the "last and
    first" rule). Payroll pays holiday pay to everyone else."""
    try:
        day = date.fromisoformat(holiday)
    except ValueError:
        return redirect("/admin/holiday?err=Enter+a+valid+holiday+date.")
    before = repo.load_holiday_ineligible(day)
    if versions.stale(version, before):
        return redirect(f"/admin/holiday?holiday={day.isoformat()}&err="
                        + quote_plus(versions.message("Holiday pay eligibility")))
    listed = set(employee_ids)
    # Keep exceptions for people not on this page (e.g. listed under other data).
    ineligible = (before - listed) | (listed - set(eligible))
    repo.set_holiday_ineligible(day, ineligible)
    if ineligible != before:
        audit.log("holiday_eligibility_set", "admin", holiday=day.isoformat(),
                  ineligible=sorted(ineligible))
    return redirect(f"/admin/holiday?holiday={day.isoformat()}&ok=Eligibility+saved")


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
    rows = payroll.compute_payroll(ps, pe)
    csv_text = payroll.to_csv(rows, ps, pe)
    if ps.time() == pe.time() == datetime.min.time():
        # Whole days: name it by the first and last (inclusive) dates.
        filename = f"payroll_{ps:%Y-%m-%d}_to_{pe - timedelta(days=1):%Y-%m-%d}.csv"
    else:
        filename = f"payroll_{ps:%Y-%m-%d_%H%M}_to_{pe:%Y-%m-%d_%H%M}.csv"
    # Encode with a UTF-8 BOM (utf-8-sig) so Excel — including French-locale
    # Windows — reads accented employee names correctly instead of as mojibake.
    return Response(
        content=csv_text.encode("utf-8-sig"),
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
