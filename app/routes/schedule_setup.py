"""
Schedule set-up pages: staffing needs (standard shift slots and hourly
minimums, see app/staffing.py), open hours (regular week, seasons, holidays
and special dates, see app/hours.py), and employees' availability and time
off (see app/availability.py).
"""

from __future__ import annotations

from datetime import date, timedelta
from urllib.parse import quote_plus

from fastapi import APIRouter, Depends, Form, Request
from pydantic import ValidationError

from .. import audit, availability, hours, payroll, repo, schedule, staffing, versions
from ..deps import redirect, require_admin, require_staff, templates
from ..models import (
    Availability, AvailabilityDay, OpenHoursDay, OpenHoursSettings, Season, SpecialDay,
    StaffingMinimum, StaffingSlot, TimeOff,
)
from ..timeutil import now_local, to_iso, week_start_for
from .schedule import _back, _parse_date, _recording

router = APIRouter(prefix="/admin/schedule")

WEEKDAYS = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"]


def _week_order(settings) -> list[int]:
    """Weekday numbers (Monday=0) in the order the schedule's week runs."""
    wsw = settings.overtime.week_start_weekday
    return [(wsw + i) % 7 for i in range(7)]


def _ref_parts(ref: str) -> dict:
    """Split a staffing time for the edit form: kind, time, offset."""
    if ref.startswith(("open", "close")):
        kind = "open" if ref.startswith("open") else "close"
        rest = ref[len(kind):]
        return {"kind": kind, "time": "", "offset": int(rest) if rest else 0}
    return {"kind": "time", "time": ref, "offset": 0}


def _ref_from_form(kind: str, time_: str, offset: str) -> str:
    if kind in ("open", "close"):
        try:
            mins = int(offset or 0)
        except ValueError:
            mins = 0
        mins = max(-720, min(720, mins))
        return kind if not mins else f"{kind}{'+' if mins > 0 else ''}{mins}"
    return time_.strip()[:5]


def _date_form(d: date, entry: SpecialDay | None, holiday: str | None,
               normal: OpenHoursDay) -> dict:
    """A date's setting for the edit dialog. ``normal`` is its hours without
    the setting, which Custom starts from."""
    e = entry or SpecialDay()
    return {"day": d.isoformat(), "label": f"{d:%A, %B} {d.day}, {d.year}",
            "name": e.name or (holiday or ""), "holiday": holiday or "",
            "mode": e.mode, "open": e.open, "close": e.close,
            "normal_open": normal.open, "normal_close": normal.close,
            "normal_label": hours.hours_label(d, normal),
            "hours_label": (hours.hours_label(d, OpenHoursDay(open=e.open, close=e.close))
                            if e.mode == "custom" else ""),
            "staff_like": "" if e.staff_like is None else str(e.staff_like),
            "exists": entry is not None, "version": versions.of(entry)}


def _days_from_form(form) -> list[OpenHoursDay]:
    """Seven OpenHoursDay (Monday=0) from open_<n>/close_<n> fields."""
    return [OpenHoursDay(open=(form.get(f"open_{i}") or "").strip()[:5],
                         close=(form.get(f"close_{i}") or "").strip()[:5]) for i in range(7)]


# --- Staffing needs ----------------------------------------------------------

@router.get("/needs")
def needs_page(request: Request, ok: str | None = None, err: str | None = None,
               _: str = Depends(require_staff)):
    settings = repo.load_settings()
    employees = repo.load_employees()
    plan = staffing.load()
    order = _week_order(settings)

    def rows(items, kind):
        out = []
        for n in sorted(items, key=lambda n: (n.department.lower(), n.role_title.lower(), n.start)):
            out.append({
                "item": n, "kind": kind,
                "time": f"{staffing.ref_label(n.start)} – {staffing.ref_label(n.end)}",
                "form": {
                    "kind": kind, "id": n.id, "role": f"{n.department}||{n.role_title}",
                    "start": _ref_parts(n.start), "end": _ref_parts(n.end),
                    "counts": n.counts, "note": getattr(n, "note", ""),
                    "version": versions.of(n),
                },
            })
        return out

    week = week_start_for(now_local().date(), settings.overtime.week_start_weekday)
    previews = staffing.preview(settings, plan, week)
    return templates.TemplateResponse(request, "admin_schedule_needs.html", {
        "slots": rows(plan.slots, "slot"), "minimums": rows(plan.minimums, "minimum"),
        "order": order, "weekdays": WEEKDAYS,
        "previews": previews,
        "employer_cost_percent": plan.employer_cost_percent,
        "budgets_version": versions.of(_budgets(plan)),
        "budgets": [{"department": d, "amount": plan.budgets.get(d)}
                    for d in sorted({d for d, _t in schedule.role_options(settings, employees)}
                                    | set(plan.budgets), key=str.lower)],
        "max_needed": max([max(p.needed or [0]) for p in previews] + [1]),
        "roles": [{"value": f"{d}||{t}", "label": f"{t} — {d}"}
                  for d, t in schedule.role_options(settings, employees)],
        "dept_color": schedule.department_colors(
            settings, employees, [n.department for n in plan.slots + plan.minimums]),
        "ok": ok, "err": err,
    })


@router.post("/needs/save")
async def needs_save(request: Request, _: str = Depends(require_staff)):
    form = await request.form()
    kind = form.get("kind", "slot")
    department, _sep, role_title = (form.get("role") or "").partition("||")
    if not department or not role_title:
        return redirect("/admin/schedule/needs?err=" + quote_plus("Choose a role."))
    try:
        counts = [max(0, int(form.get(f"count_{i}") or 0)) for i in range(7)]
    except ValueError:
        return redirect("/admin/schedule/needs?err=" + quote_plus("Counts must be whole numbers."))
    fields = {
        "id": form.get("id") or repo.new_id(),
        "department": department, "role_title": role_title,
        "start": _ref_from_form(form.get("start_kind", "time"), form.get("start_time", ""),
                                form.get("start_offset", "0")),
        "end": _ref_from_form(form.get("end_kind", "time"), form.get("end_time", ""),
                              form.get("end_offset", "0")),
        "counts": counts,
    }
    try:
        item = (StaffingSlot(note=(form.get("note") or "").strip()[:80], **fields)
                if kind == "slot" else StaffingMinimum(**fields))
    except ValidationError:
        return redirect("/admin/schedule/needs?err=" + quote_plus("Enter a start and an end."))
    if item.start == item.end:
        return redirect("/admin/schedule/needs?err=" + quote_plus("Start and end can't be the same."))
    if not any(item.counts):
        return redirect("/admin/schedule/needs?err=" + quote_plus("Set how many people on at least one day."))

    plan = staffing.load()
    items = plan.slots if kind == "slot" else plan.minimums
    existing = next((i for i, x in enumerate(items) if x.id == item.id), None)
    if form.get("id") and versions.stale(form.get("version"),
                                         items[existing] if existing is not None else None):
        noun = "This standard shift" if kind == "slot" else "This hourly minimum"
        return redirect("/admin/schedule/needs?err=" + quote_plus(versions.message(noun)))
    if existing is None:
        items.append(item)
    else:
        items[existing] = item
    staffing.save(plan)
    audit.log(f"staffing_{kind}_saved", "admin", **item.model_dump())
    noun = "Shift" if kind == "slot" else "Minimum"
    return redirect(f"/admin/schedule/needs?ok={noun}+saved")


@router.post("/needs/delete")
def needs_delete(request: Request, kind: str = Form("slot"), id: str = Form(...),
                 _: str = Depends(require_staff)):
    plan = staffing.load()
    if kind == "slot":
        gone = [s for s in plan.slots if s.id == id]
        plan.slots = [s for s in plan.slots if s.id != id]
    else:
        gone = [m for m in plan.minimums if m.id == id]
        plan.minimums = [m for m in plan.minimums if m.id != id]
    if not gone:
        return redirect("/admin/schedule/needs?err=" + quote_plus("That item no longer exists."))
    staffing.save(plan)
    audit.log(f"staffing_{'slot' if kind == 'slot' else 'minimum'}_deleted", "admin",
              **gone[0].model_dump())
    return redirect("/admin/schedule/needs?ok=Deleted")


def _budgets(plan) -> dict:
    """What the budgets form saves."""
    return {"budgets": plan.budgets, "employer_cost_percent": plan.employer_cost_percent}


@router.post("/needs/budgets")
async def needs_budgets(request: Request, _: str = Depends(require_admin)):
    """Weekly wage budget per department (blank = none)."""
    form = await request.form()
    budgets = {}
    for dept, amount in zip(form.getlist("department"), form.getlist("amount")):
        amount = (amount or "").strip().replace("$", "").replace(",", "")
        if not amount:
            continue
        try:
            value = float(amount)
        except ValueError:
            return redirect("/admin/schedule/needs?err=" + quote_plus(f"{dept}: enter the budget as a number."))
        if value < 0:
            return redirect("/admin/schedule/needs?err=" + quote_plus(f"{dept}: a budget can't be negative."))
        budgets[dept] = round(value, 2)
    try:
        employer = float((form.get("employer_cost_percent") or "0").strip() or 0)
    except ValueError:
        employer = -1
    if not 0 <= employer <= 50:
        return redirect("/admin/schedule/needs?err=" + quote_plus("Employer costs must be between 0 and 50%."))
    plan = staffing.load()
    if versions.stale(form.get("version"), _budgets(plan)):
        return redirect("/admin/schedule/needs?err="
                        + quote_plus(versions.message("The labour budgets")))
    plan.budgets = budgets
    plan.employer_cost_percent = round(employer, 2)
    staffing.save(plan)
    audit.log("staffing_budgets_saved", "admin", budgets=budgets, employer_cost_percent=employer)
    return redirect("/admin/schedule/needs?ok=Budgets+saved")


@router.post("/needs/fill")
def needs_fill(request: Request, week: str = Form(...), day: str = Form(""),
               return_to: str = Form("/admin/schedule"), _: str = Depends(require_staff)):
    """Create open shifts for the unfilled places in a week's (or a day's)
    staffing needs, to assign afterwards."""
    settings = repo.load_settings()
    ws = _parse_date(week)
    if ws is None:
        return _back(return_to, err="Invalid week.")
    ws = week_start_for(ws, settings.overtime.week_start_weekday)
    wp = schedule.analyze_week(ws, settings)
    on = _parse_date(day)
    with _recording("Added open shifts for staffing needs" + (f" on {on:%a}" if on else ""),
                    return_to, [ws]):
        added = schedule.fill_needs(wp, settings, on)
    if added:
        audit.log("schedule_needs_filled", "admin", week=ws.isoformat(), day=day or None, added=added)
        return _back(return_to, ok=f"Added {added} open shift(s) for the unfilled needs. Assign them by clicking each one.")
    return _back(return_to, ok="Every staffing need already has a shift.")


# --- Open hours --------------------------------------------------------------

@router.get("/hours")
def hours_page(request: Request, year: int | None = None, month: str | None = None,
               ok: str | None = None, err: str | None = None, _: str = Depends(require_staff)):
    settings = repo.load_settings()
    bh = hours.load()
    today = now_local().date()
    try:
        y, m = (int(x) for x in month.split("-")) if month else (today.year, today.month)
        first = date(y, m, 1)
    except ValueError:
        first = today.replace(day=1)
    year = year or first.year
    nxt = (first + timedelta(days=32)).replace(day=1)
    wsw = settings.overtime.week_start_weekday
    cal_days = []
    d = week_start_for(first, wsw)
    while d < nxt or len(cal_days) % 7:
        cal_days.append(d)
        d += timedelta(days=1)
    resolved = hours.days_hours(cal_days, settings)
    order = _week_order(settings)
    holiday_names = {d: n for y in {x.year for x in cal_days} | {year}
                     for d, n in payroll.ontario_public_holidays(y)}
    date_rows = hours.date_rows(year, bh)

    def days_json(days):
        return [{"open": x.open, "close": x.close} for x in days]

    return templates.TemplateResponse(request, "admin_schedule_hours.html", {
        "order": order, "weekdays": WEEKDAYS,
        "regular": days_json(settings.open_hours.days),
        "regular_version": versions.of(settings.open_hours),
        "seasons": [{"s": s, "days": days_json(s.days)} for s in sorted(bh.seasons, key=lambda s: s.start)],
        "blank_days": days_json([OpenHoursDay() for _ in range(7)]),
        "year": year,
        "date_rows": [{"row": r, "form": _date_form(r.day, bh.dates.get(r.day.isoformat()),
                                                   holiday_names.get(r.day),
                                                   hours.normal_day(r.day, settings, bh))}
                      for r in date_rows],
        "cal_forms": {x.isoformat(): _date_form(x, bh.dates.get(x.isoformat()), holiday_names.get(x),
                                                hours.normal_day(x, settings, bh))
                      for x in cal_days},
        "first": first, "today": today,
        "prev_month": (first - timedelta(days=1)).replace(day=1), "next_month": nxt,
        "calendar": [[resolved[x] for x in cal_days[i:i + 7]] for i in range(0, len(cal_days), 7)],
        "ok": ok, "err": err,
    })


def _hours_back(ok: str = "", err: str = "", year: str = "", month: str = ""):
    q = "&".join(x for x in (f"year={year}" if year else "", f"month={month}" if month else "") if x)
    return _back("/admin/schedule/hours" + (f"?{q}" if q else ""), ok=ok, err=err)


@router.post("/hours/regular")
async def hours_regular(request: Request, _: str = Depends(require_staff)):
    form = await request.form()
    try:
        days = _days_from_form(form)
    except ValidationError:
        return _hours_back(err="Give each open day both an opening and a closing time (different times), or leave both blank if closed.")
    settings = repo.load_settings()
    if versions.stale(form.get("version"), settings.open_hours):
        return _hours_back(err=versions.message("The regular week"))
    before = settings.open_hours.model_dump()
    settings.open_hours = OpenHoursSettings(days=days)
    repo.save_settings(settings)
    audit.log("open_hours_saved", "admin", before=before, after=settings.open_hours.model_dump())
    return _hours_back(ok="Regular hours saved")


@router.post("/hours/season/save")
async def season_save(request: Request, _: str = Depends(require_staff)):
    form = await request.form()
    try:
        season = Season(id=form.get("id") or repo.new_id(), name=(form.get("name") or "").strip()[:40],
                        start=form.get("start") or "", end=form.get("end") or "",
                        days=_days_from_form(form))
    except (ValidationError, ValueError):
        return _hours_back(err="Check the season's dates (end on or after start) and that each open day has both times.")
    if not season.name:
        return _hours_back(err="Give the season a name.")
    bh = hours.load()
    if form.get("id") and versions.stale(form.get("version"),
                                         next((s for s in bh.seasons if s.id == season.id), None)):
        return _hours_back(err=versions.message(f"The season \"{season.name}\""))
    bh.seasons = [s for s in bh.seasons if s.id != season.id] + [season]
    hours.save(bh)
    audit.log("hours_season_saved", "admin", **season.model_dump())
    return _hours_back(ok=f"Saved {season.name}")


@router.post("/hours/season/delete")
def season_delete(request: Request, id: str = Form(...), _: str = Depends(require_staff)):
    bh = hours.load()
    gone = [s for s in bh.seasons if s.id == id]
    if not gone:
        return _hours_back(err="That season no longer exists.")
    bh.seasons = [s for s in bh.seasons if s.id != id]
    hours.save(bh)
    audit.log("hours_season_deleted", "admin", **gone[0].model_dump())
    return _hours_back(ok=f"Deleted {gone[0].name}")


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
    if versions.stale(version, hours.load().dates.get(d.isoformat())):
        return _hours_back(err=versions.message(f"{d:%b} {d.day}"), year=str(d.year))
    try:
        entry = SpecialDay(name=name.strip()[:40], mode=mode, open=open.strip()[:5],
                           close=close.strip()[:5],
                           staff_like=int(staff_like) if staff_like != "" else None)
    except (ValidationError, ValueError):
        return _hours_back(err="Custom hours need an opening and a closing time (different times).",
                           year=str(d.year))
    holiday = dict(payroll.ontario_public_holidays(d.year)).get(d)
    if holiday and entry.name == holiday:
        entry.name = ""
    if not holiday and not entry.name:
        return _hours_back(err="Give the special date a name, e.g. Christmas Eve.", year=str(d.year))
    bh = hours.load()
    if holiday and entry == SpecialDay():
        bh.dates.pop(d.isoformat(), None)   # back to normal: nothing to store
    else:
        bh.dates[d.isoformat()] = entry
    hours.save(bh)
    audit.log("hours_date_saved", "admin", day=d.isoformat(), **entry.model_dump())
    return _hours_back(ok=f"Saved {entry.name or holiday} ({d:%b} {d.day})", year=str(d.year))


@router.post("/hours/date/delete")
def date_delete(request: Request, day: str = Form(...), _: str = Depends(require_staff)):
    d = _parse_date(day)
    bh = hours.load()
    gone = bh.dates.pop(d.isoformat(), None) if d else None
    if gone is None:
        return _hours_back(err="That date has nothing set.")
    hours.save(bh)
    audit.log("hours_date_deleted", "admin", day=d.isoformat(), **gone.model_dump())
    return _hours_back(ok="Removed", year=str(d.year))


# --- Availability and time off -----------------------------------------------

@router.get("/availability")
def availability_page(request: Request, all: str = "", ok: str | None = None,
                      err: str | None = None, _: str = Depends(require_staff)):
    settings = repo.load_settings()
    employees = sorted((e for e in repo.load_employees() if e.active and e.roles),
                       key=lambda e: e.name.lower())
    avail = availability.load_availability()
    order = _week_order(settings)
    rows = []
    for e in employees:
        a = avail.get(e.id) or Availability()
        rows.append({
            "employee": e, "a": a,
            "labels": {wd: availability.day_label(a, wd) for wd in range(7)},
            "form": {"employee_id": e.id, "name": e.name,
                     "days": [d.model_dump() for d in a.days],
                     "max_hours": "" if a.max_hours is None else a.max_hours,
                     "min_hours": "" if a.min_hours is None else a.min_hours, "note": a.note,
                     "version": versions.of(avail.get(e.id))},
        })
    names = repo.display_names(repo.load_employees())
    cutoff = (now_local().date() - timedelta(days=30)).isoformat()
    items = [t for t in availability.load_time_off() if all or t.end >= cutoff]
    return templates.TemplateResponse(request, "admin_schedule_availability.html", {
        "rows": rows, "order": order, "weekdays": WEEKDAYS,
        "time_off": [{"t": t, "name": names.get(t.employee_id, "(unknown)"),
                      "label": availability.time_off_label(t),
                      "form": {**t.model_dump(), "version": versions.of(t)}} for t in items],
        "show_all": bool(all),
        "employees": [{"id": e.id, "name": e.name} for e in employees],
        "ok": ok, "err": err,
    })


def _avail_back(ok: str = "", err: str = ""):
    return _back("/admin/schedule/availability", ok=ok, err=err)


@router.post("/availability/save")
async def availability_save(request: Request, _: str = Depends(require_staff)):
    form = await request.form()
    emp = repo.get_employee(form.get("employee_id") or "")
    if emp is None:
        return _avail_back(err="Choose an employee.")
    try:
        max_hours = form.get("max_hours") or ""
        min_hours = form.get("min_hours") or ""
        a = Availability(
            days=[AvailabilityDay(mode=form.get(f"mode_{i}") or "any",
                                  start=(form.get(f"start_{i}") or "")[:5],
                                  end=(form.get(f"end_{i}") or "")[:5]) for i in range(7)],
            max_hours=float(max_hours) if max_hours else None,
            min_hours=float(min_hours) if min_hours else None,
            note=(form.get("note") or "").strip()[:120],
        )
    except (ValidationError, ValueError):
        return _avail_back(err="Give each \"between\" day a start and an end time, and max hours as a number.")
    if a.max_hours is not None and not 0 < a.max_hours <= 100:
        return _avail_back(err="Max hours must be between 1 and 100.")
    if a.min_hours is not None and not 0 < a.min_hours <= (a.max_hours or 100):
        return _avail_back(err="Target hours must be above 0 and no more than their max.")
    if versions.stale(form.get("version"), availability.load_availability().get(emp.id)):
        return _avail_back(err=versions.message(f"{emp.name}'s availability"))
    availability.save_availability(emp.id, a)
    audit.log("availability_saved", "admin", employee_id=emp.id, **a.model_dump())
    return _avail_back(ok=f"Saved {emp.name}'s availability")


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
    emp = repo.get_employee(employee_id)
    if emp is None:
        return _avail_back(err="Choose an employee.")
    items = availability.load_time_off()
    old = next((t for t in items if t.id == id), None)
    if id and versions.stale(version, old):
        return _avail_back(err=versions.message("This time off"))
    try:
        t = TimeOff(id=id or repo.new_id(), employee_id=emp.id, start=start, end=end or start,
                    start_time=start_time[:5], end_time=end_time[:5], reason=reason.strip()[:80],
                    status=status, created_at=old.created_at if old else to_iso(now_local()))
    except (ValidationError, ValueError):
        return _avail_back(err="Time off needs a start date, and must end after it starts.")
    items = [x for x in items if x.id != t.id] + [t]
    availability.save_time_off(items)
    audit.log("time_off_saved", "admin", **t.model_dump())
    return _avail_back(ok=f"Saved time off for {emp.name}")


@router.post("/time-off/status")
def time_off_status(request: Request, id: str = Form(...), status: str = Form(...),
                    _: str = Depends(require_staff)):
    items = availability.load_time_off()
    t = next((x for x in items if x.id == id), None)
    if t is None or status not in ("approved", "pending", "denied"):
        return _avail_back(err="That time off no longer exists.")
    t.status = status
    availability.save_time_off(items)
    audit.log("time_off_status", "admin", id=id, employee_id=t.employee_id, status=status)
    return _avail_back(ok=f"Time off {status}")


@router.post("/time-off/delete")
def time_off_delete(request: Request, id: str = Form(...), _: str = Depends(require_staff)):
    items = availability.load_time_off()
    gone = [x for x in items if x.id == id]
    if not gone:
        return _avail_back(err="That time off no longer exists.")
    availability.save_time_off([x for x in items if x.id != id])
    audit.log("time_off_deleted", "admin", **gone[0].model_dump())
    return _avail_back(ok="Time off removed")
