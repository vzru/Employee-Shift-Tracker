"""
What every approved device may read without a sign-in: the main PC's clock,
and the names and settings the app's screens are built from. No pay.
"""

from __future__ import annotations

from datetime import date
from typing import Optional

from fastapi import Request

from .. import cash, hours, repo, schedule, security
from ..timeutil import now_local, time_zone_name, utc_offset
from .route import open_router
from .schemas import ApiModel, LocalTime

router = open_router()


class Time(ApiModel):
    now: LocalTime
    utc_offset_minutes: int
    time_zone: Optional[str]
    today: date
    cash_business_date: date


class PayWeek(ApiModel):
    weekday: int
    start_time: str


class BreakRule(ApiModel):
    enabled: bool
    trigger_hours: float
    minutes: int


class RoleOption(ApiModel):
    department: str
    role_title: str


class Reference(ApiModel):
    business_name: str
    week_start_weekday: int
    pay_week: PayWeek
    break_rule: BreakRule
    role_options: list[RoleOption]
    department_colors: dict[str, int]
    open_hours_set: bool
    admin_configured: bool
    manager_enabled: bool
    # Only for a device with the cash permission; the key is missing otherwise.
    cash_day_cutoff: str = ""


@router.get("/time", operation_id="time")
def time() -> Time:
    """The main PC's clock, for the app to correct its own by."""
    now = now_local()
    return Time(now=now, utc_offset_minutes=int(utc_offset(now).total_seconds() // 60),
                time_zone=time_zone_name(), today=now.date(),
                cash_business_date=cash.business_today(now=now))


@router.get("/reference", operation_id="reference", response_model_exclude_unset=True)
def reference(request: Request) -> Reference:
    settings = repo.load_settings()
    employees = repo.load_employees()
    rule = settings.break_rules
    out = Reference(
        business_name=settings.business_name.strip(),
        week_start_weekday=settings.overtime.week_start_weekday,
        pay_week=PayWeek(weekday=settings.pay_week.weekday,
                         start_time=settings.pay_week.start_time),
        break_rule=BreakRule(enabled=rule.enabled, trigger_hours=rule.trigger_hours,
                             minutes=rule.duration_minutes),
        role_options=[RoleOption(department=d, role_title=t)
                      for d, t in schedule.role_options(settings, employees)],
        department_colors=schedule.department_colors(settings, employees),
        open_hours_set=hours.regular_week_set(settings),
        admin_configured=security.is_admin_configured(),
        manager_enabled=security.is_manager_configured(),
    )
    if request.state.device.permissions.cash:
        out.cash_day_cutoff = cash.load_settings().day_cutoff
    return out
