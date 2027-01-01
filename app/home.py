"""
What the admin home shows: counts, warnings, reminders, the next 7 days of
the schedule and the review list. For the web page (routes/admin.py) and the
iPad and Mac app (api/home.py) alike.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime
from typing import Any

from . import attendance, coming_up, employment, repo, review, schedule_changes
from .models import Employee, Settings, Shift


@dataclass
class LongOpen:
    """A shift open 12 hours or more: a likely forgotten clock-out."""
    week: date
    shift: Shift
    hours_open: float
    name: str


@dataclass
class Overdue:
    """Scheduled in the last day, but not clocked in."""
    item: attendance.AttendanceItem
    minutes: int

    @property
    def no_show(self) -> bool:
        return self.item.status == "no_show"


@dataclass
class Home:
    employee_count: int
    clocked_in_count: int
    # These three are about pay: empty, and 0, unless the admin is asking.
    below_min_wage: list[Employee]
    no_rate: list[Employee]
    min_wage: float
    # Week folders stored under a different week-start scheme than the
    # current setting: invisible to Shifts and payroll until migrated.
    misaligned_weeks: list[str]
    long_open: list[LongOpen]
    overdue: list[Overdue]
    # Clock-ins and clock-outs from the iPad and Mac app to look at.
    review: list[dict[str, Any]]
    published_conflicts: list[dict]
    reminders: list[employment.Reminder]
    # Gaps in the next 7 days and whether staff can see those weeks; no pay.
    coming: coming_up.ComingUp


def min_wage_today(settings: Settings, employee: Employee, today: date) -> float:
    """The minimum wage that applies to ``employee`` today."""
    return settings.min_wage.rate_on(today, student=employee.student)


def load(now: datetime, show_pay: bool) -> Home:
    settings = repo.load_settings()
    # One pass: auto-close stale shifts and get the current open ones.
    _closed, open_map = repo.sweep(settings)
    employees = repo.load_employees()
    names = repo.display_names(employees)
    today = now.date()
    active = [e for e in employees if e.active]
    long_open = repo.long_open_shifts({emp_id: shift for emp_id, (_week, shift) in open_map.items()})
    return Home(
        employee_count=len(active), clocked_in_count=len(open_map),
        below_min_wage=[e for e in active
                        if any(0 < r.hourly_rate < min_wage_today(settings, e, today) for r in e.roles)
                        ] if show_pay else [],
        # Roles with no rate yet: managers add employees and roles without one.
        no_rate=[e for e in active if any(r.hourly_rate <= 0 for r in e.roles)] if show_pay else [],
        min_wage=settings.min_wage.rate_on(today) if show_pay else 0.0,
        misaligned_weeks=repo.find_misaligned_week_folders(),
        long_open=[LongOpen(*open_map[o["employee_id"]], o["hours_open"],
                            names.get(o["employee_id"], f"(unknown {o['employee_id']})"))
                   for o in long_open],
        overdue=[Overdue(it, int((now - it.sched_start).total_seconds() // 60))
                 for it in attendance.overdue_today(settings, employees)],
        review=review.rows(names),
        published_conflicts=schedule_changes.published_conflicts(settings, employees),
        reminders=[r for r in employment.reminders(employees, today)
                   if r.due and (show_pay or not r.pay)],
        coming=coming_up.coming_up(now, settings, employees))
