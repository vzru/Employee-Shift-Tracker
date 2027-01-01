"""
Schedule set-up pages: staffing needs (standard shift slots and hourly
minimums, see app/staffing.py), open hours (regular week, seasons, holidays
and special dates, see app/hours.py), and employees' availability and time
off (see app/availability.py).

What the pages show and what their forms save, with the rules, is in
app/schedule_setup.py: the iPad and Mac app uses it too. The routes only read
the forms (bringing some values into range), check that a record wasn't
changed since its page was opened (app/versions.py), and answer.
"""

from __future__ import annotations

from datetime import date
from typing import Callable
from urllib.parse import quote_plus

from fastapi import APIRouter, Depends, Form, Request

from .. import availability, hours, repo, schedule_setup, staffing, versions
from ..checks import Invalid
from ..deps import redirect, require_admin, require_staff, templates
from ..models import Availability, OpenHoursDay
from ..schedule_setup import DateSetting
from ..timeutil import now_local
from .schedule import _back, _parse_date

router = APIRouter(prefix="/admin/schedule")

WEEKDAYS = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"]


class _Stale(Exception):
    """The record was changed (or removed) after its page was opened."""


def _check_version(form_version: str | None, current, what: str) -> None:
    if versions.stale(form_version, current):
        raise _Stale(versions.message(what))


def _saved(back: Callable, save: Callable[[], str]):
    """Save a form, then back to its page with what came of it."""
    try:
        return back(ok=save())
    except (Invalid, _Stale) as exc:
        return back(err=str(exc))


def _week_order(settings) -> list[int]:
    """Weekday numbers (Monday=0) in the order the schedule's week runs."""
    wsw = settings.overtime.week_start_weekday
    return [(wsw + i) % 7 for i in range(7)]


def _ref_parts(ref: str) -> dict:
    """A staffing time for the edit form."""
    kind, time_, offset = staffing.ref_parts(ref)
    return {"kind": kind, "time": time_, "offset": offset}


def _ref_from_form(kind: str, time_: str, offset: str) -> str:
    try:
        mins = int(offset or 0)
    except ValueError:
        mins = 0
    most = schedule_setup.MAX_OFFSET
    return staffing.make_ref(kind, time_.strip()[:5], max(-most, min(most, mins)))


def _date_form(s: DateSetting) -> dict:
    """A date's setting for the edit dialog. ``normal`` is its hours without
    the setting, which Custom starts from."""
    e = s.now
    return {"day": s.day.isoformat(), "label": f"{s.day:%A, %B} {s.day.day}, {s.day.year}",
            "name": s.name, "holiday": s.holiday or "",
            "mode": e.mode, "open": e.open, "close": e.close,
            "normal_open": s.normal.open, "normal_close": s.normal.close,
            "normal_label": s.normal_label, "hours_label": s.hours_label,
            "staff_like": "" if e.staff_like is None else str(e.staff_like),
            "exists": s.entry is not None, "version": versions.of(s.entry)}


def _days_from_form(form, why: str) -> list[OpenHoursDay]:
    """Seven days (Monday=0) from open_<n>/close_<n> fields."""
    return schedule_setup.open_days(
        [tuple((form.get(f"{edge}_{i}") or "").strip()[:5] for edge in ("open", "close"))
         for i in range(7)], why)


# --- Staffing needs ----------------------------------------------------------

@router.get("/needs")
def needs_page(request: Request, ok: str | None = None, err: str | None = None,
               _: str = Depends(require_staff)):
    settings = repo.load_settings()
    page = schedule_setup.needs_page(settings, repo.load_employees())

    def rows(items, kind):
        return [{
            "item": n, "kind": kind,
            "time": f"{staffing.ref_label(n.start)} – {staffing.ref_label(n.end)}",
            "form": {
                "kind": kind, "id": n.id, "role": f"{n.department}||{n.role_title}",
                "start": _ref_parts(n.start), "end": _ref_parts(n.end),
                "counts": n.counts, "note": getattr(n, "note", ""),
                "version": versions.of(n),
            },
        } for n in items]

    return templates.TemplateResponse(request, "admin_schedule_needs.html", {
        "slots": rows(page.slots, "slot"), "minimums": rows(page.minimums, "minimum"),
        "order": _week_order(settings), "weekdays": WEEKDAYS,
        "previews": page.previews,
        "employer_cost_percent": page.plan.employer_cost_percent,
        "budgets_version": versions.of(schedule_setup.budgets(page.plan)),
        "budgets": [{"department": d, "amount": page.plan.budgets.get(d)}
                    for d in page.budget_departments],
        "max_needed": max([max(p.needed or [0]) for p in page.previews] + [1]),
        "roles": [{"value": f"{d}||{t}", "label": f"{t} — {d}"} for d, t in page.roles],
        "dept_color": page.colors,
        "ok": ok, "err": err,
    })


def _needs_back(ok: str = "", err: str = ""):
    return redirect("/admin/schedule/needs?" + (f"err={quote_plus(err)}" if err
                                                else f"ok={quote_plus(ok)}"))


@router.post("/needs/save")
async def needs_save(request: Request, _: str = Depends(require_staff)):
    form = await request.form()
    kind = form.get("kind", "slot")
    department, _sep, role_title = (form.get("role") or "").partition("||")
    if not department or not role_title:
        return _needs_back(err="Choose a role.")
    try:
        counts = [max(0, int(form.get(f"count_{i}") or 0)) for i in range(7)]
    except ValueError:
        return _needs_back(err="Counts must be whole numbers.")
    need_id = form.get("id") or ""
    times = [_ref_from_form(form.get(f"{edge}_kind", "time"), form.get(f"{edge}_time", ""),
                            form.get(f"{edge}_offset", "0")) for edge in ("start", "end")]

    def save() -> str:
        item = schedule_setup.need(kind, need_id or repo.new_id(), department, role_title, *times,
                                   counts, (form.get("note") or "").strip()[:80])
        if need_id:
            _check_version(form.get("version"), schedule_setup.find_need(kind, need_id),
                           "This standard shift" if kind == "slot" else "This hourly minimum")
        return schedule_setup.save_need(item)
    return _saved(_needs_back, save)


@router.post("/needs/delete")
def needs_delete(request: Request, kind: str = Form("slot"), id: str = Form(...),
                 _: str = Depends(require_staff)):
    return _saved(_needs_back, lambda: schedule_setup.delete_need(kind, id))


@router.post("/needs/budgets")
async def needs_budgets(request: Request, _: str = Depends(require_admin)):
    """Weekly wage budget per department (blank = none)."""
    form = await request.form()
    try:
        employer = float((form.get("employer_cost_percent") or "0").strip() or 0)
    except ValueError:
        employer = -1

    def save() -> str:
        amounts = {}
        for dept, amount in zip(form.getlist("department"), form.getlist("amount")):
            amount = (amount or "").strip().replace("$", "").replace(",", "")
            if not amount:
                continue
            try:
                value = float(amount)
            except ValueError:
                value = float("nan")
            amounts[dept] = schedule_setup.budget(dept, value)
        schedule_setup.check_employer_costs(employer)
        _check_version(form.get("version"), schedule_setup.budgets(staffing.load()),
                       "The labour budgets")
        return schedule_setup.save_budgets(amounts, employer)
    return _saved(_needs_back, save)


# --- Open hours --------------------------------------------------------------

@router.get("/hours")
def hours_page(request: Request, year: int | None = None, month: str | None = None,
               ok: str | None = None, err: str | None = None, _: str = Depends(require_staff)):
    settings = repo.load_settings()
    today = now_local().date()
    try:
        y, m = (int(x) for x in month.split("-")) if month else (today.year, today.month)
        first = date(y, m, 1)
    except ValueError:
        first = today.replace(day=1)
    page = schedule_setup.hours_page(first, year or first.year, settings)

    def days_json(days):
        return [{"open": x.open, "close": x.close} for x in days]

    cal = page.calendar
    return templates.TemplateResponse(request, "admin_schedule_hours.html", {
        "order": _week_order(settings), "weekdays": WEEKDAYS,
        "regular": days_json(page.regular.days),
        "regular_version": versions.of(page.regular),
        "seasons": [{"s": s, "days": days_json(s.days)} for s in page.seasons],
        "blank_days": days_json([OpenHoursDay() for _ in range(7)]),
        "year": page.year,
        "date_rows": [{"row": r, "form": _date_form(s)} for r, s in page.dates],
        "cal_forms": {s.day.isoformat(): _date_form(s) for _dh, s in cal},
        "first": first, "today": today,
        "prev_month": page.prev, "next_month": page.next,
        "calendar": [[dh for dh, _s in cal[i:i + 7]] for i in range(0, len(cal), 7)],
        "ok": ok, "err": err,
    })


def _hours_back(ok: str = "", err: str = "", year: str = "", month: str = ""):
    q = "&".join(x for x in (f"year={year}" if year else "", f"month={month}" if month else "") if x)
    return _back("/admin/schedule/hours" + (f"?{q}" if q else ""), ok=ok, err=err)


def _year_back(d: date) -> Callable:
    return lambda ok="", err="": _hours_back(ok=ok, err=err, year=str(d.year))


@router.post("/hours/regular")
async def hours_regular(request: Request, _: str = Depends(require_staff)):
    form = await request.form()

    def save() -> str:
        days = _days_from_form(form, schedule_setup.REGULAR_DAYS)
        _check_version(form.get("version"), repo.load_settings().open_hours, "The regular week")
        return schedule_setup.save_regular(days)
    return _saved(_hours_back, save)


@router.post("/hours/season/save")
async def season_save(request: Request, _: str = Depends(require_staff)):
    form = await request.form()
    season_id = form.get("id") or ""

    def save() -> str:
        season = schedule_setup.season(
            season_id or repo.new_id(), (form.get("name") or "").strip()[:40],
            form.get("start") or "", form.get("end") or "",
            _days_from_form(form, schedule_setup.SEASON_DATES))
        if season_id:
            _check_version(form.get("version"), schedule_setup.find_season(season_id),
                           f"The season \"{season.name}\"")
        return schedule_setup.save_season(season)
    return _saved(_hours_back, save)


@router.post("/hours/season/delete")
def season_delete(request: Request, id: str = Form(...), _: str = Depends(require_staff)):
    return _saved(_hours_back, lambda: schedule_setup.delete_season(id))


@router.post("/hours/date/save")
def date_save(
    request: Request,
    day: str = Form(...),
    name: str = Form(""),
    mode: str = Form("normal"),
    open: str = Form(""),
    close: str = Form(""),
    staff_like: str = Form(""),
    version: str = Form(""),
    _: str = Depends(require_staff),
):
    d = _parse_date(day)
    if d is None:
        return _hours_back(err="Choose a date.")

    def save() -> str:
        _check_version(version, hours.load().dates.get(d.isoformat()), f"{d:%b} {d.day}")
        try:
            like = int(staff_like) if staff_like != "" else None
        except ValueError:
            raise Invalid({"staff_like": schedule_setup.CUSTOM_HOURS}) from None
        return schedule_setup.save_date(d, schedule_setup.special_day(
            d, name.strip()[:40], mode, open.strip()[:5], close.strip()[:5], like))
    return _saved(_year_back(d), save)


@router.post("/hours/date/delete")
def date_delete(request: Request, day: str = Form(...), _: str = Depends(require_staff)):
    d = _parse_date(day)
    try:
        return _hours_back(ok=schedule_setup.clear_date(d), year=str(d.year) if d else "")
    except Invalid as exc:
        return _hours_back(err=str(exc))


# --- Availability and time off -----------------------------------------------

@router.get("/availability")
def availability_page(request: Request, all: str = "", ok: str | None = None,
                      err: str | None = None, _: str = Depends(require_staff)):
    people = schedule_setup.scheduled_people()
    rows = []
    for e, saved in people:
        a = saved or Availability()
        rows.append({
            "employee": e, "a": a,
            "labels": {wd: availability.day_label(a, wd) for wd in range(7)},
            "form": {"employee_id": e.id, "name": e.name,
                     "days": [d.model_dump() for d in a.days],
                     "max_hours": "" if a.max_hours is None else a.max_hours,
                     "min_hours": "" if a.min_hours is None else a.min_hours, "note": a.note,
                     "version": versions.of(saved)},
        })
    return templates.TemplateResponse(request, "admin_schedule_availability.html", {
        "rows": rows, "order": _week_order(repo.load_settings()), "weekdays": WEEKDAYS,
        "time_off": [{"t": r.time_off, "name": r.name, "label": r.label,
                      "form": {**r.time_off.model_dump(), "version": versions.of(r.time_off)}}
                     for r in schedule_setup.time_off_rows(bool(all))],
        "show_all": bool(all),
        "employees": [{"id": e.id, "name": e.name} for e, _a in people],
        "ok": ok, "err": err,
    })


def _avail_back(ok: str = "", err: str = ""):
    return _back("/admin/schedule/availability", ok=ok, err=err)


@router.post("/availability/save")
async def availability_save(request: Request, _: str = Depends(require_staff)):
    form = await request.form()

    def save() -> str:
        emp = schedule_setup.person(form.get("employee_id") or "")
        try:
            most, target = (float(form.get(name) or "") if form.get(name) else None
                            for name in ("max_hours", "min_hours"))
        except ValueError:
            raise Invalid({"max_hours": schedule_setup.BETWEEN_DAYS}) from None
        a = schedule_setup.usual(
            [(form.get(f"mode_{i}") or "any", (form.get(f"start_{i}") or "")[:5],
              (form.get(f"end_{i}") or "")[:5]) for i in range(7)],
            target, most, (form.get("note") or "").strip()[:120])
        _check_version(form.get("version"), availability.load_availability().get(emp.id),
                       f"{emp.name}'s availability")
        return schedule_setup.save_usual(emp, a)
    return _saved(_avail_back, save)


@router.post("/time-off/save")
def time_off_save(
    request: Request,
    id: str = Form(""),
    employee_id: str = Form(...),
    start: str = Form(...),
    end: str = Form(""),
    start_time: str = Form(""),
    end_time: str = Form(""),
    reason: str = Form(""),
    status: str = Form("approved"),
    version: str = Form(""),
    _: str = Depends(require_staff),
):
    def save() -> str:
        emp = schedule_setup.person(employee_id)
        old = schedule_setup.find_time_off(id)
        if id:
            _check_version(version, old, "This time off")
        return schedule_setup.save_time_off(emp, schedule_setup.time_off(
            id or repo.new_id(), emp, start, end or start, start_time[:5], end_time[:5],
            reason.strip()[:80], status, old))
    return _saved(_avail_back, save)


@router.post("/time-off/status")
def time_off_status(request: Request, id: str = Form(...), status: str = Form(...),
                    _: str = Depends(require_staff)):
    if status not in ("approved", "pending", "denied"):
        return _avail_back(err=schedule_setup.TIME_OFF_GONE)
    return _saved(_avail_back, lambda: schedule_setup.set_time_off_status(id, status))


@router.post("/time-off/delete")
def time_off_delete(request: Request, id: str = Form(...), _: str = Depends(require_staff)):
    return _saved(_avail_back, lambda: schedule_setup.delete_time_off(id))
