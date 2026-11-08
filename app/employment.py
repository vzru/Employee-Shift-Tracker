"""
Employment details (Employee.hire_date, end_date, birth_date) and what they
drive: length of service, whether someone is employed on a date (the
scheduler won't book anyone after their last day), and reminders on the
admin home and Employees pages:

* 5 years of service: Ontario ESA vacation pay goes from 4% to 6% (and
  vacation from two weeks to three). The rate isn't changed automatically.
* A student turning 18: the student minimum wage no longer applies.
* A last day: deactivate them, and final pay is due within 7 days or on the
  next regular pay day, whichever is later.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, timedelta
from typing import Optional

from .models import Employee

VACATION_STEP_YEARS = 5
VACATION_STEP_PERCENT = 6.0
FINAL_PAY_DAYS = 7
SOON = timedelta(days=30)      # how far ahead "coming up" reminders look


def anniversary(start: date, years: int) -> date:
    """``start`` plus whole years (Feb 29 falls on Feb 28)."""
    try:
        return start.replace(year=start.year + years)
    except ValueError:
        return start.replace(year=start.year + years, day=28)


def service_label(e: Employee, today: date) -> str:
    """"3 yrs 2 mo", "5 mo", "under a month", or "" with no hire date."""
    hire = e.on_date("hire_date")
    if hire is None:
        return ""
    if hire > today:
        return f"starts {hire:%b} {hire.day}, {hire.year}"
    months = (today.year - hire.year) * 12 + today.month - hire.month - (today.day < hire.day)
    years, months = divmod(months, 12)
    parts = ([f"{years} yr{'s' if years != 1 else ''}"] if years else []) + (
        [f"{months} mo"] if months else [])
    return " ".join(parts) or "under a month"


def not_employed_on(e: Employee, day: date) -> Optional[str]:
    """Why ``e`` can't work on ``day`` (after their last day, before their
    start date), or None."""
    end, hire = e.on_date("end_date"), e.on_date("hire_date")
    if end and day > end:
        return f"After their last day ({end:%a %b} {end.day})"
    if hire and day < hire:
        return f"Before their start date ({hire:%a %b} {hire.day})"
    return None


@dataclass
class Reminder:
    employee: Employee
    text: str
    pay: bool = False       # about pay: shown to the admin only
    due: bool = True        # needs doing now (False: coming up)


def reminders(employees: list[Employee], today: date) -> list[Reminder]:
    """What the employment details say needs doing, most urgent first."""
    out: list[Reminder] = []
    for e in employees:
        hire, end, birth = e.on_date("hire_date"), e.on_date("end_date"), e.on_date("birth_date")
        if end and e.active:
            final = end + timedelta(days=FINAL_PAY_DAYS)
            if end < today:
                out.append(Reminder(e, f"Last day was {end:%a %b} {end.day}: deactivate them. Final pay "
                                       f"is due by {final:%b} {final.day} or the next regular pay day, "
                                       "whichever is later."))
            elif end - today <= SOON:
                out.append(Reminder(e, f"Last day is {end:%a %b} {end.day}. Final pay is due within "
                                       f"{FINAL_PAY_DAYS} days after, or on the next regular pay day "
                                       "if later.", due=False))
        if hire and e.active and e.vacation_pay_percent < VACATION_STEP_PERCENT:
            step = anniversary(hire, VACATION_STEP_YEARS)
            if step <= today:
                out.append(Reminder(e, f"{VACATION_STEP_YEARS} years of service on {step:%b} {step.day}, "
                                       f"{step.year}: vacation pay should be at least "
                                       f"{VACATION_STEP_PERCENT:g}% (now {e.vacation_pay_percent:g}%), "
                                       "with three weeks' vacation a year.", pay=True))
            elif step - today <= SOON:
                out.append(Reminder(e, f"Reaches {VACATION_STEP_YEARS} years of service on "
                                       f"{step:%b} {step.day}: vacation pay goes up to "
                                       f"{VACATION_STEP_PERCENT:g}% then.", pay=True, due=False))
        if birth and e.active and e.student:
            adult = anniversary(birth, 18)
            if adult <= today:
                out.append(Reminder(e, f"Turned 18 on {adult:%b} {adult.day}: untick Student, as the "
                                       "general minimum wage applies now.", pay=True))
            elif adult - today <= SOON:
                out.append(Reminder(e, f"Turns 18 on {adult:%b} {adult.day}: the student minimum wage "
                                       "stops then.", pay=True, due=False))
    return sorted(out, key=lambda r: (not r.due, r.employee.name.casefold()))
