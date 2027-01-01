"""
What Payroll and Holiday pay show, and saving who isn't eligible for a
holiday's pay. For the web pages (routes/admin.py) and the iPad and Mac app
(api/payroll.py) alike; the sums are app/payroll.py's.

``show_pay`` False is a manager looking: hours, but no rates or dollar
amounts. A period or date that isn't allowed raises checks.Invalid, naming it
as the app's requests do.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Any, Iterable, Optional

from . import attendance, audit, payroll, repo, versions
from .attendance import AttendanceItem
from .checks import Invalid
from .employees import YEARS
from .models import Settings
from .payroll import HolidayPayRow, PayrollRow
from .timeutil import now_local

NO_PERIOD = "Choose a valid start and end."
WRONG_ORDER = "The end must be after the start."
# A longer one is a typo too, and would keep the whole program busy.
MAX_YEARS = 10
TOO_LONG = f"Choose a period of {MAX_YEARS} years or less."
NO_HOLIDAY = "Enter a valid holiday date."


# --- The period ---------------------------------------------------------------------

@dataclass
class QuickPick:
    label: str
    start: datetime
    end: datetime


def quick_picks(settings: Settings) -> list[QuickPick]:
    """Periods of whole pay weeks, so overtime is never split."""
    return [QuickPick(label, *payroll.pay_week_preset(settings, back, count))
            for label, back, count in (("This pay week", 0, 1), ("Last pay week", 1, 1),
                                       ("Last 2 pay weeks", 1, 2))]


def check_period(start: datetime, end: datetime) -> tuple[datetime, datetime]:
    """[start, end), if payroll can be worked out for it. A year outside YEARS
    is a typo, and the far ones can't be counted with."""
    wrong = {name: NO_PERIOD for name, at in (("start", start), ("end", end))
             if at.year not in YEARS}
    if wrong:
        raise Invalid(wrong)
    if end <= start:
        raise Invalid({"end": WRONG_ORDER})
    if end - start > timedelta(days=366 * MAX_YEARS):
        raise Invalid({"end": TOO_LONG})
    return start, end


# --- Payroll ------------------------------------------------------------------------

@dataclass
class Preview:
    """Payroll for a period, before it's exported or printed."""
    start: datetime
    end: datetime
    # Everyone, most of them maybe with nothing in the period.
    everyone: list[PayrollRow]
    # Who has something in it: worked, salaried, owed holiday pay, or on the
    # schedule (a no-show still gets a row). Like the CSV but for those last.
    rows: list[PayrollRow]
    # ``rows`` as payroll.row_to_dict gives them, with each one's
    # scheduled_hours and hours_variance.
    shown: list[dict[str, Any]]
    period_label: str
    alignment_note: Optional[str]
    # The public holidays paid in it; none with the holiday policy off.
    holidays: list[tuple[date, str]]
    has_holiday_pay: bool
    totals: dict[str, Any]
    # Whether anyone was scheduled in it.
    has_schedule: bool
    scheduled_total: float


def preview(start: datetime, end: datetime, settings: Settings, show_pay: bool) -> Preview:
    everyone = payroll.compute_payroll(start, end)
    scheduled = attendance.scheduled_hours_by_employee(
        start, end, settings.overtime.week_start_weekday)
    rows = [r for r in everyone if r.has_activity or scheduled.get(r.employee_id)]
    shown = []
    for r in rows:
        planned = round(scheduled.get(r.employee_id, 0.0), 2)
        shown.append({
            **payroll.row_to_dict(r, show_pay), "scheduled_hours": planned,
            # Fixed hours aren't worked, so they don't count against the plan.
            "hours_variance": round(r.regular_hours + r.overtime_hours + r.premium_hours
                                    - r.fixed_hours - planned, 2)})
    return Preview(
        start=start, end=end, everyone=everyone, rows=rows, shown=shown,
        period_label=payroll.format_period(start, end),
        alignment_note=payroll.range_alignment_note(start, end, settings),
        holidays=(payroll.holidays_in_period(start, end, settings)
                  if settings.holiday_pay.enabled else []),
        has_holiday_pay=any(r.premium_pay or r.holiday_pay for r in rows),
        totals=_totals(everyone, show_pay),
        has_schedule=bool(scheduled), scheduled_total=round(sum(scheduled.values()), 2))


def _totals(rows: list[PayrollRow], show_pay: bool) -> dict[str, Any]:
    out = {
        "regular_hours": round(sum(r.regular_hours for r in rows), 2),
        "overtime_hours": round(sum(r.overtime_hours for r in rows), 2),
        "premium_hours": round(sum(r.premium_hours for r in rows), 2),
        "total_hours": round(sum(r.regular_hours + r.overtime_hours + r.premium_hours
                                 for r in rows), 2),
        "open_shifts": sum(r.open_shift_count for r in rows),
        "auto_closed": sum(r.auto_clocked_out_count for r in rows),
    }
    if show_pay:
        out |= {
            "total_pay": round(sum(r.total_pay for r in rows), 2),
            "holiday_total": round(sum(r.premium_pay + r.holiday_pay for r in rows), 2),
            "vacation_pay": round(sum(r.vacation_pay for r in rows), 2),
        }
    return out


def export_file(start: datetime, end: datetime) -> tuple[str, bytes]:
    """The payroll CSV: its file name, and what's in it."""
    text = payroll.to_csv(payroll.compute_payroll(start, end), start, end)
    if start.time() == end.time() == datetime.min.time():
        # Whole days: name it by the first and last (inclusive) dates.
        name = f"payroll_{start:%Y-%m-%d}_to_{end - timedelta(days=1):%Y-%m-%d}.csv"
    else:
        name = f"payroll_{start:%Y-%m-%d_%H%M}_to_{end:%Y-%m-%d_%H%M}.csv"
    # Encode with a UTF-8 BOM (utf-8-sig) so Excel — including French-locale
    # Windows — reads accented employee names correctly instead of as mojibake.
    return name, text.encode("utf-8-sig")


# --- Holiday pay --------------------------------------------------------------------

@dataclass
class Holiday:
    date: date
    name: str
    past: bool

    @property
    def label(self) -> str:
        """"Christmas Day Dec 25, 2026"."""
        return f"{self.name} {self.date:%b} {self.date.day}, {self.date.year}"


def holiday_choices(today: date) -> list[Holiday]:
    """Last year's, this year's and next year's holidays, the ones you'd
    usually want first: past holidays most recent first, then upcoming ones
    soonest first."""
    found = sorted((Holiday(d, name, d < today)
                    for y in (today.year - 1, today.year, today.year + 1)
                    for d, name in payroll.ontario_public_holidays(y)), key=lambda h: h.date)
    return [h for h in reversed(found) if h.past] + [h for h in found if not h.past]


def check_holiday(day: date) -> date:
    """``day``, if holiday pay can be worked out for it (see check_period)."""
    if day.year not in YEARS:
        raise Invalid({"holiday": NO_HOLIDAY})
    return day


@dataclass
class HolidayPage:
    """Holiday pay for one date: everyone who worked in the four pay weeks
    before its week, and whether they're eligible."""
    date: date
    # None when it isn't one of Ontario's public holidays: worked out anyway.
    name: Optional[str]
    window_start: datetime
    window_end: datetime
    window_label: str
    rows: list[HolidayPayRow]
    # Everyone marked not eligible, also anyone not in ``rows``.
    ineligible: set[str]
    # Employee id -> their last scheduled shift before it, and first after.
    around: dict[str, tuple[Optional[AttendanceItem], Optional[AttendanceItem]]]
    # Of those who are eligible. None with no ``rows``.
    totals: Optional[dict[str, float]]
    # Names of the salaried employees it's covered for already, so not listed.
    in_salary: list[str]

    @property
    def version(self) -> str:
        """Of ``ineligible``, which is all that can be changed here."""
        return versions.of(self.ineligible)


# The totals under a holiday's table. The ones in dollars are pay.
_HOLIDAY_HOURS = ("regular_hours", "holiday_hours", "holiday_hours_with_vacation")
_HOLIDAY_PAY = ("regular_wages", "vacation_pay", "holiday_pay")


def holiday_page(day: date, settings: Settings, show_pay: bool) -> HolidayPage:
    """
    Ontario ESA public-holiday pay estimate for a chosen holiday date:
    (regular wages in the 4 pay weeks before the week with the holiday, plus
    vacation pay on all wages in those weeks) / 20 — see
    payroll.compute_holiday_pay. Payroll pays it to everyone not marked as not
    eligible when the holiday policy is on.
    """
    rows, start, end = payroll.compute_holiday_pay(day)
    ineligible = repo.load_holiday_ineligible(day)
    eligible = [r for r in rows if r.employee_id not in ineligible]
    return HolidayPage(
        date=day, name=payroll.holiday_name(day), window_start=start, window_end=end,
        window_label=payroll.format_period(start, end), rows=rows, ineligible=ineligible,
        around=attendance.around_holiday(day, settings) if rows else {},
        totals={name: round(sum(getattr(r, name) for r in eligible), 2)
                for name in (*_HOLIDAY_HOURS, *(_HOLIDAY_PAY if show_pay else ()))} if rows else None,
        in_salary=payroll.holiday_in_salary(day))


def save_ineligible(day: date, listed: Iterable[str], ineligible: Iterable[str]) -> str:
    """Save who is NOT eligible for this holiday's pay (failed the "last and
    first" rule). Payroll pays it to everyone else. ``listed`` is everyone who
    was shown: whoever was marked before and isn't among them stays marked."""
    before = repo.load_holiday_ineligible(day)
    now = (before - set(listed)) | set(ineligible)
    repo.set_holiday_ineligible(day, now)
    if now != before:
        audit.log("holiday_eligibility_set", "admin", holiday=day.isoformat(),
                  ineligible=sorted(now))
    return "Eligibility saved"
