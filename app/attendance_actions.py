"""
The fixes the attendance page offers (app/attendance.py), for the web page
(routes/attendance.py) and the iPad and Mac app (api/attendance.py) alike:
add a no-show as worked, use the scheduled end on a shift that was closed
automatically, say why someone wasn't there, and the thresholds.

A value that isn't allowed raises checks.Invalid, and a shift that isn't
there checks.Gone. ``week`` is the first day of the week whose file holds the
shift; any other date, or None, has no shifts.
"""

from __future__ import annotations

from datetime import date
from typing import Optional

from . import attendance, audit, repo, schedule, shift_records, storage
from .checks import Gone, Invalid
from .models import ScheduledShift, SchedulingSettings, Shift

# The most minutes each threshold takes.
MAX_LATE = 120
MAX_MINUTES = 480
# Longest note on an absence.
NOTE = 80

SHIFT_GONE = "That scheduled shift no longer exists."
NOT_A_NO_SHOW = "That shift isn't a no-show (any more), so it can't be added as worked."
NOT_HERE = "That shift can't be changed here; correct it on the Shifts page."
THRESHOLDS = "Late must be under the no-show time, and all within 0–480 minutes."


def scheduled(week: Optional[date], shift_id: str) -> ScheduledShift:
    """Someone's shift as attendance counts it: the published one, or the
    draft's if the week was never published."""
    found = next((s for s in schedule.effective_shifts(schedule.load_week(week))
                  if s.id == shift_id), None) if week else None
    if found is None or not found.employee_id:
        raise Gone(SHIFT_GONE)
    return found


def add_worked(week: Optional[date], shift_id: str) -> tuple[Shift, str]:
    """Record a no-show as worked, at its scheduled times: they were there but
    forgot to clock in. Gives the recorded shift and what to say. Only while
    it is a no-show, so that doing it twice can't pay them twice."""
    planned = scheduled(week, shift_id)
    who = repo.get_employee(planned.employee_id)
    role = schedule.holds_role(who, planned.department, planned.role_title) if who else None
    if role is None:
        raise Invalid({"employee_id": "The employee no longer holds that role; add the shift on "
                                      "the Shifts page."})
    if not any(it.can_add_worked for it in attendance.week_attendance(week)
               if it.scheduled and it.scheduled.id == shift_id):
        raise Invalid({"scheduled_shift_id": NOT_A_NO_SHOW})
    shift = repo.add_shift(who.id, planned.start, planned.end, role.id, employee=who)
    audit.log("shift_added", "admin", shift_id=shift.id, employee_id=who.id, role_id=role.id,
              role_title=shift.role_title, department=shift.department,
              clock_in=shift.clock_in, clock_out=shift.clock_out, source="schedule",
              scheduled_shift_id=planned.id)
    return shift, (f"Added {who.name}'s shift as worked. Adjust the times on the Shifts page if "
                   "needed.")


def use_scheduled_end(week: Optional[date], shift_id: str, end: str) -> str:
    """Set the clock-out of a recorded shift that was closed automatically to
    its scheduled end (``end``, as it's stored)."""
    # Held to the end: an automatic clock-out can't land in between.
    with storage.locked():
        shift = shift_records.find(week, shift_id)[0] if week else None
        if shift is None or not shift.auto_clocked_out:
            raise Invalid({"shift_id": NOT_HERE})
        repo.update_shift(week, shift.id, shift.clock_in, end, edited=end != shift.clock_out)
        audit.log("shift_edited", "admin", shift_id=shift.id, employee_id=shift.employee_id,
                  changes={"clock_out": [shift.clock_out, end]}, source="scheduled_end")
    return "Clock-out set to the scheduled end"


def set_absence(week: Optional[date], shift_id: str, reason: str, note: str) -> str:
    """Say why someone wasn't there (one of attendance.ABSENCE_REASONS), or
    "" to count it as a no-show again."""
    scheduled(week, shift_id)
    note = note.strip()
    if len(note) > NOTE:
        raise Invalid({"note": f"At most {NOTE} characters."})
    attendance.set_absence(week, shift_id, reason, note)
    audit.log("attendance_absence_set", "admin", week=week.isoformat(), shift_id=shift_id,
              reason=reason or None, note=note)
    return f"Marked {reason}" if reason else "Cleared; it counts as a no-show again"


def save_thresholds(new: SchedulingSettings) -> str:
    """When someone counts as late, a no-show, or staying late."""
    checks = {"late_grace_minutes": 0 <= new.late_grace_minutes <= MAX_LATE,
              "no_show_minutes": new.late_grace_minutes < new.no_show_minutes <= MAX_MINUTES,
              "stayed_late_minutes": 0 <= new.stayed_late_minutes <= MAX_MINUTES}
    wrong = {name: THRESHOLDS for name, ok in checks.items() if not ok}
    if wrong:
        raise Invalid(wrong)
    settings = repo.load_settings()
    settings.scheduling = new
    repo.save_settings(settings)
    audit.log("attendance_settings_saved", "admin", **new.model_dump())
    return "Attendance settings saved"
