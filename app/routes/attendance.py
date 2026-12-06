"""
Admin attendance page (Schedule > Attendance): the week's scheduled shifts
beside the shifts actually worked (see app/attendance.py), with two fixes the
admin can choose — add a no-show as worked (a forgotten clock-in) and use the
scheduled end on an auto-closed shift — and the late / no-show thresholds.
"""

from __future__ import annotations

from datetime import timedelta

from fastapi import APIRouter, Depends, Form, Request

from .. import attendance, audit, repo, schedule, versions
from ..deps import require_staff, templates
from ..timeutil import now_local, parse_iso, to_iso, week_start_for
from .schedule import _back, _parse_date

router = APIRouter(prefix="/admin/schedule")


@router.get("/attendance")
def attendance_page(request: Request, week: str | None = None, ok: str | None = None,
                    err: str | None = None, _: str = Depends(require_staff)):
    settings = repo.load_settings()
    repo.auto_close_stale_shifts(settings)
    employees = repo.load_employees()
    wsw = settings.overtime.week_start_weekday
    ws = week_start_for(_parse_date(week) or now_local().date(), wsw)
    items = attendance.week_attendance(ws, settings, employees)
    days = [ws + timedelta(days=i) for i in range(7)]
    return templates.TemplateResponse(request, "admin_schedule_attendance.html", {
        "week_start": ws, "week_end": ws + timedelta(days=6),
        "prev_week": ws - timedelta(weeks=1), "next_week": ws + timedelta(weeks=1),
        "this_week": week_start_for(now_local().date(), wsw),
        "by_day": [(d, [it for it in items if it.day == d]) for d in days],
        "summary": attendance.summarize(items),
        "published": schedule.load_week(ws).published_shifts is not None,
        "thresholds": settings.scheduling,
        "t": schedule.short_time,
        "return_to": f"/admin/schedule/attendance?week={ws.isoformat()}",
        "ok": ok, "err": err,
    })


@router.post("/attendance/add-worked")
def add_worked(request: Request, week: str = Form(...), shift_id: str = Form(...),
               return_to: str = Form("/admin/schedule/attendance"),
               _: str = Depends(require_staff)):
    """Record a scheduled shift as worked, at its scheduled times — for
    someone who worked but forgot to clock in."""
    ws = _parse_date(week)
    planned = next((s for s in schedule.effective_shifts(schedule.load_week(ws))
                    if s.id == shift_id), None) if ws else None
    if planned is None or not planned.employee_id:
        return _back(return_to, err="That scheduled shift no longer exists.")
    emp = repo.get_employee(planned.employee_id)
    role = schedule.holds_role(emp, planned.department, planned.role_title) if emp else None
    if role is None:
        return _back(return_to, err="The employee no longer holds that role; add the shift on the Shifts page.")
    try:
        shift = repo.add_shift(emp.id, planned.start, planned.end, role.id, employee=emp)
    except ValueError as exc:
        return _back(return_to, err=str(exc))
    audit.log("shift_added", "admin", shift_id=shift.id, employee_id=emp.id, role_id=role.id,
              role_title=shift.role_title, department=shift.department,
              clock_in=shift.clock_in, clock_out=shift.clock_out, source="schedule",
              scheduled_shift_id=planned.id)
    return _back(return_to, ok=f"Added {emp.name}'s shift as worked. Adjust the times on the Shifts page if needed.")


@router.post("/attendance/use-scheduled-end")
def use_scheduled_end(request: Request, week: str = Form(...), shift_id: str = Form(...),
                      end: str = Form(...), return_to: str = Form("/admin/schedule/attendance"),
                      _: str = Depends(require_staff)):
    """Set an auto-closed shift's clock-out to its scheduled end."""
    ws = _parse_date(week)
    sh = next((s for s in repo.load_week_shifts(ws) if s.id == shift_id), None) if ws else None
    try:
        new_end = to_iso(parse_iso(end))
    except ValueError:
        new_end = ""
    if sh is None or not sh.auto_clocked_out or not new_end:
        return _back(return_to, err="That shift can't be changed here; correct it on the Shifts page.")
    try:
        repo.update_shift(ws, sh.id, sh.clock_in, new_end, edited=new_end != sh.clock_out)
    except ValueError as exc:
        return _back(return_to, err=str(exc))
    audit.log("shift_edited", "admin", shift_id=sh.id, employee_id=sh.employee_id,
              changes={"clock_out": [sh.clock_out, new_end]}, source="scheduled_end")
    return _back(return_to, ok="Clock-out set to the scheduled end")


@router.post("/attendance/absence")
def absence(request: Request, week: str = Form(...), shift_id: str = Form(...),
            reason: str = Form(""), note: str = Form(""),
            return_to: str = Form("/admin/schedule/attendance"), _: str = Depends(require_staff)):
    """Mark why a scheduled shift wasn't worked (sick / excused), or clear it."""
    ws = _parse_date(week)
    if ws is None or reason not in ("", *attendance.ABSENCE_REASONS):
        return _back(return_to, err="Choose sick or excused.")
    attendance.set_absence(ws, shift_id, reason, note.strip()[:80])
    audit.log("attendance_absence_set", "admin", week=ws.isoformat(), shift_id=shift_id,
              reason=reason or None, note=note.strip()[:80])
    return _back(return_to, ok=f"Marked {reason}" if reason else "Cleared; it counts as a no-show again")


@router.post("/attendance/settings")
def attendance_settings(request: Request, late_grace_minutes: int = Form(5),
                        no_show_minutes: int = Form(30), stayed_late_minutes: int = Form(30),
                        return_to: str = Form("/admin/schedule/attendance"),
                        version: str = Form(""), _: str = Depends(require_staff)):
    if versions.stale(version, repo.load_settings().scheduling):
        return _back(return_to, err=versions.message("The late and no-show thresholds"))
    if not (0 <= late_grace_minutes <= 120 and late_grace_minutes < no_show_minutes <= 480
            and 0 <= stayed_late_minutes <= 480):
        return _back(return_to, err="Late must be under the no-show time, and all within 0–480 minutes.")
    settings = repo.load_settings()
    settings.scheduling.late_grace_minutes = late_grace_minutes
    settings.scheduling.no_show_minutes = no_show_minutes
    settings.scheduling.stayed_late_minutes = stayed_late_minutes
    repo.save_settings(settings)
    audit.log("attendance_settings_saved", "admin", **settings.scheduling.model_dump())
    return _back(return_to, ok="Attendance settings saved")
