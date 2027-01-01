"""
Admin attendance page (Schedule > Attendance): the week's scheduled shifts
beside the shifts actually worked (see app/attendance.py), with two fixes the
admin can choose — add a no-show as worked (a forgotten clock-in) and use the
scheduled end on an auto-closed shift — and the late / no-show thresholds.

What the buttons do is in app/attendance_actions.py: the iPad and Mac app uses
it too.
"""

from __future__ import annotations

from datetime import timedelta
from typing import Callable

from fastapi import APIRouter, Depends, Form, Request

from .. import attendance, attendance_actions, repo, schedule, versions
from ..checks import Invalid
from ..deps import require_staff, templates
from ..models import SchedulingSettings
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


def _done(return_to: str, action: Callable[[], str]):
    """Run a button's action, then back to its page with what it says."""
    try:
        return _back(return_to, ok=action())
    except Invalid as exc:
        return _back(return_to, err=str(exc))


@router.post("/attendance/add-worked")
def add_worked(request: Request, week: str = Form(...), shift_id: str = Form(...),
               return_to: str = Form("/admin/schedule/attendance"),
               _: str = Depends(require_staff)):
    """Record a no-show as worked, at its scheduled times — for someone who
    worked but forgot to clock in."""
    return _done(return_to, lambda: attendance_actions.add_worked(_parse_date(week), shift_id)[1])


@router.post("/attendance/use-scheduled-end")
def use_scheduled_end(request: Request, week: str = Form(...), shift_id: str = Form(...),
                      end: str = Form(...), return_to: str = Form("/admin/schedule/attendance"),
                      _: str = Depends(require_staff)):
    """Set an auto-closed shift's clock-out to its scheduled end."""
    try:
        new_end = to_iso(parse_iso(end))
    except ValueError:
        return _back(return_to, err=attendance_actions.NOT_HERE)
    return _done(return_to, lambda: attendance_actions.use_scheduled_end(
        _parse_date(week), shift_id, new_end))


@router.post("/attendance/absence")
def absence(request: Request, week: str = Form(...), shift_id: str = Form(...),
            reason: str = Form(""), note: str = Form(""),
            return_to: str = Form("/admin/schedule/attendance"), _: str = Depends(require_staff)):
    """Mark why a scheduled shift wasn't worked (sick / excused), or clear it."""
    ws = _parse_date(week)
    if ws is None or reason not in ("", *attendance.ABSENCE_REASONS):
        return _back(return_to, err="Choose sick or excused.")
    return _done(return_to, lambda: attendance_actions.set_absence(
        ws, shift_id, reason, note.strip()[:80]))


@router.post("/attendance/settings")
def attendance_settings(request: Request, late_grace_minutes: int = Form(5),
                        no_show_minutes: int = Form(30), stayed_late_minutes: int = Form(30),
                        return_to: str = Form("/admin/schedule/attendance"),
                        version: str = Form(""), _: str = Depends(require_staff)):
    if versions.stale(version, repo.load_settings().scheduling):
        return _back(return_to, err=versions.message("The late and no-show thresholds"))
    return _done(return_to, lambda: attendance_actions.save_thresholds(SchedulingSettings(
        late_grace_minutes=late_grace_minutes, no_show_minutes=no_show_minutes,
        stayed_late_minutes=stayed_late_minutes)))
