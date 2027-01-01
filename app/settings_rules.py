"""
What the Settings page saves and the limits on it, the same for the page
(routes/admin.py) and the iPad and Mac app (api/settings.py).

Attendance thresholds and open hours are settings too, but have pages of
their own; what's here leaves them alone.
"""

from __future__ import annotations

import math
from typing import Any

from . import repo
from .checks import Checked
from .models import Settings

BAD_TIME = "Enter times as hours and minutes (e.g. 6:00 AM)"
BAD_MIN_WAGE = ("Minimum wage: each row needs a start date and both rates, with no two rows on "
                "the same date")
NAME_LENGTH = 60

_ELSEWHERE = {"scheduling", "open_hours"}


def page_part(settings: Settings) -> dict:
    """The settings this page saves, and what its version is made from."""
    return settings.model_dump(mode="json", exclude=_ELSEWHERE)


# --- Limits --------------------------------------------------------------------------

# Field -> (lowest, highest or None).
LIMITS: dict[str, tuple[float, float | None]] = {
    "break_rules.duration_minutes": (0, None),
    "break_rules.trigger_hours": (0, None),
    "overtime.multiplier": (1, None),
    "overtime.weekly_threshold": (0, None),
    "overtime.week_start_weekday": (0, 6),
    "pay_week.weekday": (0, 6),
    "holiday_pay.premium_multiplier": (1, None),
    "auto_clockout.threshold_hours": (1, None),
    "auto_clockout.after_close_minutes": (0, 600),
    # Hard-capped at 60: any shift shorter than the buffer is removed on
    # clock-out, so an oversized value would start deleting real short
    # shifts. Keep it to a few minutes (mis-tap correction only).
    "clock_safety.buffer_minutes": (0, 60),
}
# Brought into range when the page is saved. The others are kept in range
# only by the page's own form.
_BROUGHT_IN = ("pay_week.weekday", "holiday_pay.premium_multiplier",
               "auto_clockout.after_close_minutes", "clock_safety.buffer_minutes")


def _range(low: float, high: float | None) -> str:
    return f"Must be at least {low:g}." if high is None else f"Must be from {low:g} to {high:g}."


def in_range(settings: Settings) -> Checked:
    """``settings`` as the page saves them, and every field out of range."""
    wrong = {}
    for path, (low, high) in LIMITS.items():
        group, name = path.split(".")
        part = getattr(settings, group)
        value = getattr(part, name)
        if value >= low and (math.isfinite(value) if high is None else value <= high):
            continue
        wrong[path] = _range(low, high)
        if path in _BROUGHT_IN:
            setattr(part, name, type(value)(low if high is None or not value > high else high))
    for i, row in enumerate(settings.min_wage.rates):
        for name in ("general", "student"):
            if not 0 <= getattr(row, name) < math.inf:
                wrong[f"min_wage.rates.{i}.{name}"] = _range(0, None)
    return Checked(settings, wrong)


def business_name(text: str) -> Checked:
    text = " ".join(text.split())
    if len(text) <= NAME_LENGTH:
        return Checked(text)
    return Checked(text[:NAME_LENGTH], {"business_name": f"At most {NAME_LENGTH} characters."})


def role_catalog(entered: Any) -> Checked:
    """The departments and their role titles, tidied: no blank names, no
    title twice in a department, and no department without titles."""
    catalog: dict[str, list[str]] = {}
    wrong: dict[str, str] = {}
    if not isinstance(entered, dict):
        return Checked(catalog)
    for name, titles in entered.items():
        dept = str(name).strip()
        seen: list[str] = []
        for t in titles if isinstance(titles, list) else []:
            t = str(t).strip()
            if t and t not in seen:
                seen.append(t)
            elif not t:
                wrong[f"role_catalog.{name}"] = "Give each role a title."
        if not dept or not seen:
            wrong[f"role_catalog.{name}"] = ("Give each department a name." if not dept
                                             else "Give each department at least one role.")
            continue
        if dept in catalog:
            wrong[f"role_catalog.{name}"] = "Two departments have the same name."
        catalog[dept] = seen
    return Checked(catalog, wrong)


# --- When weeks start --------------------------------------------------------------------

_DAYS = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")


def week_start_warning(weekday: int) -> tuple[str, int]:
    """(what starting weeks on ``weekday`` does to the weeks already saved,
    how many it hides)"""
    hidden = len(repo.find_misaligned_week_folders(weekday))
    text = f"Weeks will start on {_DAYS[weekday]}, for shifts and the schedule alike. "
    if not hidden:
        return text + "No saved week is affected.", 0
    return (text + f"{hidden} saved week(s) start on another day: Shifts, Payroll and the schedule "
            "won't show them until they're re-filed at the main PC with tools/rebucket_weeks.py, "
            "with the app closed.", hidden)
