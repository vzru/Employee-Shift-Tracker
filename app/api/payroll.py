"""
Payroll for a period: the preview, the data behind the printed summary, and
the CSV, which is the admin's. And public holiday pay: what each person is
owed for a holiday, and who isn't eligible. Managers get the hours only.

What's shown and the one rule for saving are app/payroll_pages.py's, and the
sums app/payroll.py's.
"""

from __future__ import annotations

from datetime import date, datetime
from typing import Annotated, Any, Literal, Optional

from fastapi import Depends, Path, Query, Response
from pydantic import Field

from .. import payroll, payroll_pages, repo, security
from ..attendance import AttendanceItem
from ..checks import Invalid
from ..models import Settings
from ..payroll import HoursSplit, PayrollRow, SalariedLine, StatPayLine
from ..payroll_pages import HolidayPage
from ..timeutil import now_local, parse_iso
from . import edits, pay
from .admin import refused, rules
from .auth import Admin, Staff
from .route import api_router
from .schemas import AnyDay, ApiModel, LocalTime

router = api_router(prefix="/admin")


def _pay() -> Any:
    return Field(default=None, json_schema_extra=pay.MARK)


# --- The shapes: payroll --------------------------------------------------------------

class PayPeriod(ApiModel):
    label: str
    start: LocalTime
    # The first moment not included.
    end: LocalTime


class PayPeriods(ApiModel):
    """Whole pay weeks, so overtime is never split."""
    periods: list[PayPeriod]
    # When pay weeks start: "Sunday 6:00 AM"
    pay_week_text: str


class PayrollPosition(ApiModel):
    """Someone's hours in one position. Each can have its own pay rate."""
    role_title: str
    department: str
    regular_hours: float
    # Worked on a public holiday. They don't count toward overtime.
    premium_hours: float
    overtime_hours: float
    # The three above together.
    hours: float
    # The part of ``regular_hours`` that's a salaried employee's fixed hours.
    fixed_hours: float
    regular_pay: Optional[float] = _pay()
    overtime_pay: Optional[float] = _pay()
    premium_pay: Optional[float] = _pay()
    pay: Optional[float] = _pay()
    # The hourly rates they were worked at, lowest first. Empty: none entered.
    rates: Optional[list[float]] = _pay()


class RolePayroll(PayrollPosition):
    employee_id: str
    name: str


class WeekPayroll(ApiModel):
    employee_id: str
    name: str
    # The start of the pay week.
    week_start: LocalTime
    # All of theirs in it, holidays and fixed hours too.
    hours: float


class HolidayOwed(ApiModel):
    """A public holiday in the period that someone gets holiday pay for."""
    name: str
    date: date
    pay: Optional[float] = _pay()


class FlaggedShift(ApiModel):
    """A shift behind one of the counts."""
    shift_id: str
    # The week whose file holds it: the one to open in Recorded shifts.
    week_key: date
    # "Auto clock-out", "Under 3h", "No 11h off in a row on Wed Nov 11"
    reasons: list[str]
    role_title: str
    department: str
    clock_in: LocalTime
    # Null while it's open, like the hours.
    clock_out: Optional[LocalTime]
    # From clock-in to clock-out, breaks included.
    hours: Optional[float]


class EmployeePayroll(ApiModel):
    employee_id: str
    name: str
    # By department, then title. One for a role with only an open shift has 0.
    positions: list[PayrollPosition]
    regular_hours: float
    premium_hours: float
    overtime_hours: float
    # The three above together.
    total_hours: float
    # The part of ``regular_hours`` that's fixed: not 0 for the salaried.
    fixed_hours: float
    # On the published schedule, or the draft, less the planned breaks.
    scheduled_hours: float
    # Worked less scheduled. Fixed hours aren't worked.
    hours_variance: float
    regular_pay: Optional[float] = _pay()
    overtime_pay: Optional[float] = _pay()
    # For the hours worked on a public holiday.
    premium_pay: Optional[float] = _pay()
    # For the holidays themselves, worked or not.
    holiday_pay: Optional[float] = _pay()
    # Those two together.
    holiday_total: Optional[float] = _pay()
    # All wages: regular, overtime and both for holidays. Not vacation pay.
    total_pay: Optional[float] = _pay()
    vacation_pay: Optional[float] = _pay()
    vacation_pay_percent: Optional[float] = _pay()
    holiday_details: list[HolidayOwed]
    # Shifts never clocked out of, which aren't in the hours.
    open_shift_count: int
    # Closed automatically: check their times.
    auto_clocked_out_count: int
    # Under three hours: Ontario's three-hour rule may owe a top-up.
    short_shift_count: int
    # Short on the rest time the ESA asks for.
    rest_period_count: int
    # Shifts in a week that has fixed hours too, maybe counted twice:
    # "8.00 h of shifts in the week of Dec 13 on top of their fixed hours"
    fixed_and_shifts: list[str]
    below_min_wage_count: Optional[int] = _pay()
    # Pay weeks ("Dec 13") over 28 hours at the student minimum wage.
    student_over_hours_weeks: Optional[list[str]] = _pay()
    # Pay weeks over 48 hours with no excess hours agreement.
    excess_hours_weeks: Optional[list[str]] = _pay()
    # How many of all those there are, to sort by.
    flag_count: int
    flagged_shifts: list[FlaggedShift]


class PayrollTotals(ApiModel):
    regular_hours: float
    premium_hours: float
    overtime_hours: float
    total_hours: float
    open_shifts: int
    auto_closed: int
    total_pay: Optional[float] = _pay()
    holiday_total: Optional[float] = _pay()
    vacation_pay: Optional[float] = _pay()


class HolidayInPeriod(ApiModel):
    date: date
    name: str


class PayrollPreview(ApiModel):
    start: LocalTime
    end: LocalTime
    period_label: str
    # When the period splits a pay week, so overtime may come out too low.
    alignment_note: Optional[str]
    pay_week_text: str
    # Paid in this period. None when the holiday policy is off.
    holidays: list[HolidayInPeriod]
    # By name: who worked, is salaried, is owed holiday pay or was scheduled.
    employees: list[EmployeePayroll]
    # The same hours by pay week, and by position.
    by_week: list[WeekPayroll]
    by_role: list[RolePayroll]
    totals: PayrollTotals
    # Whether anyone was scheduled: without, leave the scheduled hours out.
    has_schedule: bool
    scheduled_total: float


# --- The shapes: the printed summary ----------------------------------------------------

class SummarySplit(ApiModel):
    regular_hours: float
    premium_hours: float
    overtime_hours: float
    total_hours: float


class SummaryShift(ApiModel):
    """A shift, with the pieces of one split for a break added up."""
    # After breaks. Null while it's open: not paid.
    hours: Optional[float]
    # The part of them on a public holiday.
    holiday_hours: float


class SummaryWeek(ApiModel):
    # Null on the one line of someone with holiday pay and no shifts.
    week_start: Optional[LocalTime]
    # "Dec 13", or "—"
    label: str
    # A list for each of ``day_labels``. A shift is under the day it started.
    days: list[list[SummaryShift]]
    hours: float


class SummaryPosition(SummarySplit):
    label: str
    # Oldest first, at least one.
    weeks: list[SummaryWeek]


class SummaryEmployee(SummarySplit):
    name: str
    positions: list[SummaryPosition]


class SalariedHours(ApiModel):
    """Fixed hours: an employee's, one of their positions' or the total."""
    name: str
    # For each of ``weeks``.
    hours: list[float]
    total_hours: float


class SalariedEmployee(SalariedHours):
    positions: list[SalariedHours]


class SalariedTable(ApiModel):
    """Fixed weekly hours. They're in none of the hours of the shifts."""
    # The pay weeks: "Dec 13"
    weeks: list[str]
    employees: list[SalariedEmployee]
    total: SalariedHours
    # Maybe counted twice: "Ana Ruiz (8.00 h, week of Dec 13)"
    also_worked: list[str]


class DepartmentHours(ApiModel):
    department: str
    hours: float
    pay: Optional[float] = _pay()


class StatHoliday(ApiModel):
    name: str
    # "Fri Dec 25"
    day: str


class StatHours(ApiModel):
    """Public holiday hours: an employee's, a position's share, or the total."""
    name: str
    # Regular hours worked in each of ``windows``.
    window_hours: list[float]
    # Owed for each of ``holidays``; 0 for none.
    hours: list[float]
    total_hours: float
    # Those with the vacation share on top.
    hours_with_vacation: float
    pay: Optional[float] = _pay()


class StatEmployee(StatHours):
    positions: list[StatHours]


class StatTable(ApiModel):
    """Public holiday (stat) pay, on a page of its own. It's for everyone
    eligible, whether they worked that day or not."""
    holidays: list[StatHoliday]
    # The four weeks counted: "Nov 22 – Dec 19"
    windows: list[str]
    employees: list[StatEmployee]
    total: StatHours
    # "Ana Ruiz (Christmas Day)"
    not_eligible: list[str]
    # Names: fixed hours cover the holiday already.
    in_salary: list[str]
    # Names with a shift in those weeks not clocked out of: counted too low.
    open_shifts: list[str]
    # Names with hours in those weeks at no pay rate: paid too little.
    no_rate: Optional[list[str]] = _pay()


class PayrollSheet(ApiModel):
    """What the printed summary shows, for the app to lay out."""
    start: LocalTime
    end: LocalTime
    period_label: str
    day_count: int
    printed_at: LocalTime
    alignment_note: Optional[str]
    # "New Year's Day Fri Jan 1"
    holidays: list[str]
    employee_count: int
    shift_count: int
    # Everything: the shifts, and the fixed hours.
    total_hours: float
    # Of the shifts only.
    regular_hours: float
    premium_hours: float
    overtime_hours: float
    salaried_hours: float
    regular_pay: Optional[float] = _pay()
    overtime_pay: Optional[float] = _pay()
    premium_pay: Optional[float] = _pay()
    holiday_pay: Optional[float] = _pay()
    total_wages: Optional[float] = _pay()
    vacation_pay: Optional[float] = _pay()
    # Wages and vacation pay.
    total_payable: Optional[float] = _pay()
    # The seven days' headings, from the pay week's first: "Sun Dec 13", or
    # only "Sun" when there's more than one week.
    day_labels: list[str]
    multi_week: bool
    employees: list[SummaryEmployee]
    salaried: Optional[SalariedTable]
    departments: list[DepartmentHours]
    # Can differ from ``total_wages`` by a few cents: each is rounded apart.
    department_pay_total: Optional[float] = _pay()
    # Items to review, as sentences.
    attention: list[str]
    # The pay rules in effect, as a sentence without its full stop.
    rules: str
    stat_pay: Optional[StatTable]


# --- The shapes: holiday pay --------------------------------------------------------------

class HolidayOption(ApiModel):
    date: date
    name: str
    # "Christmas Day Dec 25, 2026"
    label: str
    past: bool


class HolidayOptions(ApiModel):
    # Past ones first, the latest at the top, and then the ones to come.
    holidays: list[HolidayOption]


class ShiftNearHoliday(ApiModel):
    date: date
    department: str
    role_title: str
    start: LocalTime
    end: LocalTime
    worked: bool
    status: Literal["on_time", "late", "upcoming", "due", "not_in", "no_show", "sick", "excused"]
    absence_note: str


class AroundHoliday(ApiModel):
    """What Ontario's "last and first" rule asks about: whoever missed either
    without a good reason isn't eligible."""
    # Their last scheduled shift before the holiday, within four weeks.
    last_before: Optional[ShiftNearHoliday]
    first_after: Optional[ShiftNearHoliday]


class WorkedHoliday(ApiModel):
    name: str
    date: date
    hours: float
    wages: Optional[float] = _pay()


class HolidayRow(ApiModel):
    """What someone is owed for the holiday, eligible or not."""
    employee_id: str
    name: str
    eligible: bool
    # In the four pay weeks before the one with the holiday.
    regular_hours: float
    # Not counted.
    overtime_hours: float
    # ``regular_hours`` / 20, and that with the vacation share on top.
    holiday_hours: float
    holiday_hours_with_vacation: float
    regular_wages: Optional[float] = _pay()
    overtime_pay: Optional[float] = _pay()
    # On all wages in those weeks.
    vacation_pay: Optional[float] = _pay()
    vacation_pay_percent: Optional[float] = _pay()
    # (``regular_wages`` + ``vacation_pay``) / 20
    holiday_pay: Optional[float] = _pay()
    # Hours recorded at no pay rate, so the wages are too low.
    zero_rate_hours: Optional[float] = _pay()
    # In those weeks: never clocked out of (not counted), and closed
    # automatically (check their times).
    open_shift_count: int
    auto_closed_count: int
    # Earlier public holidays in those weeks that they worked. Left out of the
    # above while the policy is on, and to take off by hand while it's off.
    worked_holidays: list[WorkedHoliday]
    around: AroundHoliday


class HolidayTotals(ApiModel):
    """Of those who are eligible."""
    regular_hours: float
    holiday_hours: float
    holiday_hours_with_vacation: float
    regular_wages: Optional[float] = _pay()
    vacation_pay: Optional[float] = _pay()
    holiday_pay: Optional[float] = _pay()


class HolidayEligibility(ApiModel):
    holiday: date
    # Everyone marked not eligible, also anyone who isn't listed.
    ineligible: list[str]
    version: str


class HolidayScreen(HolidayEligibility):
    # Null when it isn't one of Ontario's public holidays: worked out anyway.
    holiday_name: Optional[str]
    # Off: payroll doesn't add holiday pay, so eligibility changes nothing.
    policy_enabled: bool
    # What hours worked on the holiday are paid at: 1.5
    premium_multiplier: float
    # The four pay weeks counted.
    window_start: LocalTime
    window_end: LocalTime
    window_label: str
    # Everyone who worked in them, by name.
    rows: list[HolidayRow]
    # Null when nobody did.
    totals: Optional[HolidayTotals]
    # Names of the salaried who aren't listed: fixed hours cover it already.
    in_salary: list[str]


class EligibilityForm(ApiModel):
    holiday: AnyDay
    # Everyone listed who isn't eligible. Everyone else listed is.
    ineligible: list[str]
    version: Optional[str] = None


class EligibilityAction(ApiModel):
    result: HolidayEligibility
    message: str
    view: HolidayScreen


# --- Building them: payroll --------------------------------------------------------------

def _employee(r: PayrollRow, shown: dict, show_pay: bool) -> EmployeePayroll:
    return EmployeePayroll(**{
        **shown,
        "holiday_details": [HolidayOwed(name=name, date=on, pay=amount if show_pay else None)
                            for name, on, amount in r.holiday_details],
        "flagged_shifts": [
            FlaggedShift(shift_id=f.shift_id, week_key=f.week_key, reasons=f.reasons,
                         role_title=f.role_title, department=f.department,
                         clock_in=parse_iso(f.clock_in),
                         clock_out=parse_iso(f.clock_out) if f.clock_out else None, hours=f.hours)
            for f in payroll.flagged_shifts(r, show_pay)]})


def _preview(start: datetime, end: datetime, settings: Settings, show_pay: bool) -> PayrollPreview:
    page = payroll_pages.preview(start, end, settings, show_pay)
    return PayrollPreview(
        start=start, end=end, period_label=page.period_label, alignment_note=page.alignment_note,
        pay_week_text=payroll.pay_week_text(settings),
        holidays=[HolidayInPeriod(date=d, name=n) for d, n in page.holidays],
        employees=[_employee(r, shown, show_pay) for r, shown in zip(page.rows, page.shown)],
        by_week=[WeekPayroll(employee_id=r.employee_id, name=r.name, week_start=w.week_start,
                             hours=w.hours) for r in page.rows for w in r.weekly_hours],
        by_role=[RolePayroll(employee_id=r.employee_id, name=r.name,
                             **payroll.position_to_dict(p, show_pay))
                 for r in page.rows for p in r.role_pay],
        totals=PayrollTotals(**page.totals), has_schedule=page.has_schedule,
        scheduled_total=page.scheduled_total)


# --- Building them: the printed summary ---------------------------------------------------

def _split(h: HoursSplit) -> dict:
    return {"regular_hours": h.regular_hours, "premium_hours": h.premium_hours,
            "overtime_hours": h.overtime_hours, "total_hours": h.total_hours}


def _salaried_hours(line: SalariedLine) -> dict:
    return {"name": line.name, "hours": line.hours, "total_hours": line.total_hours}


def _salaried(table: payroll.Salaried) -> SalariedTable:
    return SalariedTable(
        weeks=table.weeks, also_worked=table.also_worked, total=_salaried_hours(table.total),
        employees=[SalariedEmployee(**_salaried_hours(line),
                                    positions=[_salaried_hours(p) for p in line.positions])
                   for line in table.lines])


def _stat_hours(line: StatPayLine, show_pay: bool) -> dict:
    return {"name": line.name, "window_hours": line.window_hours, "hours": line.hours,
            "total_hours": line.total_hours, "hours_with_vacation": line.hours_with_vacation,
            "pay": line.pay if show_pay else None}


def _stat(table: payroll.StatPay, show_pay: bool) -> StatTable:
    return StatTable(
        holidays=[StatHoliday(name=name, day=day) for name, day in table.holidays],
        windows=table.windows, total=_stat_hours(table.total, show_pay),
        employees=[StatEmployee(**_stat_hours(line, show_pay),
                                positions=[_stat_hours(p, show_pay) for p in line.positions])
                   for line in table.lines],
        not_eligible=table.not_eligible, in_salary=table.in_salary, open_shifts=table.open_shifts,
        no_rate=table.no_rate if show_pay else None)


_SHEET_PAY = ("regular_pay", "overtime_pay", "premium_pay", "holiday_pay", "total_wages",
              "vacation_pay", "total_payable", "department_pay_total")


def _sheet(start: datetime, end: datetime, show_pay: bool) -> PayrollSheet:
    s = payroll.build_summary(payroll.compute_payroll(start, end), start, end, show_pay=show_pay)
    return PayrollSheet(
        start=start, end=end, period_label=s.period_label, day_count=s.day_count,
        printed_at=now_local(), alignment_note=s.alignment_note, holidays=s.holidays,
        employee_count=len(s.rows), shift_count=s.shift_count, total_hours=s.total_hours,
        regular_hours=s.regular_hours, premium_hours=s.premium_hours,
        overtime_hours=s.overtime_hours, salaried_hours=s.salaried_hours,
        **{name: getattr(s, name) for name in (_SHEET_PAY if show_pay else ())},
        day_labels=s.day_labels, multi_week=s.multi_week,
        employees=[SummaryEmployee(name=g.name, **_split(g), positions=[
            SummaryPosition(label=p.label, **_split(p), weeks=[
                SummaryWeek(week_start=w.week_start, label=w.label, hours=w.hours, days=[
                    [SummaryShift(hours=sh.hours, holiday_hours=sh.holiday_hours) for sh in day]
                    for day in w.days])
                for w in p.weeks])
            for p in g.positions]) for g in s.grid],
        salaried=s.salaried and _salaried(s.salaried),
        departments=[DepartmentHours(department=d.department, hours=d.hours,
                                     pay=d.pay if show_pay else None) for d in s.departments],
        attention=s.attention, rules=s.rules if show_pay else s.rules_without_pay,
        stat_pay=s.stat_pay and _stat(s.stat_pay, show_pay))


# --- Building them: holiday pay -----------------------------------------------------------

def _near(it: Optional[AttendanceItem]) -> Optional[ShiftNearHoliday]:
    return it and ShiftNearHoliday(
        date=it.day, department=it.scheduled.department, role_title=it.scheduled.role_title,
        start=it.sched_start, end=it.sched_end, worked=it.worked is not None, status=it.status,
        absence_note=it.absence_note)


_ROW_PAY = ("regular_wages", "overtime_pay", "vacation_pay", "vacation_pay_percent", "holiday_pay",
            "zero_rate_hours")


def _eligibility(page: HolidayPage) -> dict:
    return {"holiday": page.date, "ineligible": sorted(page.ineligible), "version": page.version}


def _holiday(page: HolidayPage, settings: Settings, show_pay: bool) -> HolidayScreen:
    rows = []
    for r in page.rows:
        before, after = page.around.get(r.employee_id, (None, None))
        rows.append(HolidayRow(
            employee_id=r.employee_id, name=r.name, eligible=r.employee_id not in page.ineligible,
            regular_hours=r.regular_hours, overtime_hours=r.overtime_hours,
            holiday_hours=r.holiday_hours,
            holiday_hours_with_vacation=r.holiday_hours_with_vacation,
            **{name: getattr(r, name) for name in (_ROW_PAY if show_pay else ())},
            open_shift_count=r.open_shift_count, auto_closed_count=r.auto_closed_count,
            worked_holidays=[WorkedHoliday(name=name, date=on, hours=hours,
                                           wages=wages if show_pay else None)
                             for name, on, hours, wages in r.worked_holidays],
            around=AroundHoliday(last_before=_near(before), first_after=_near(after))))
    return HolidayScreen(
        **_eligibility(page), holiday_name=page.name, policy_enabled=settings.holiday_pay.enabled,
        premium_multiplier=settings.holiday_pay.premium_multiplier, window_start=page.window_start,
        window_end=page.window_end, window_label=page.window_label, rows=rows,
        totals=page.totals and HolidayTotals(**page.totals), in_salary=page.in_salary)


# --- Payroll ------------------------------------------------------------------------------

def _period(start: Annotated[LocalTime, Query()],
            end: Annotated[LocalTime, Query(description="The first moment not included.")],
            ) -> tuple[datetime, datetime]:
    with rules():
        return payroll_pages.check_period(start, end)


Period = Annotated[tuple, Depends(_period)]


@router.get("/payroll/periods", operation_id="admin_payroll_periods", responses=refused())
def periods(role: Staff) -> PayPeriods:
    """The periods usually asked for: this pay week, the last one, and the
    last two. The web starts with the last one."""
    settings = repo.load_settings()
    return PayPeriods(
        periods=[PayPeriod(label=p.label, start=p.start, end=p.end)
                 for p in payroll_pages.quick_picks(settings)],
        pay_week_text=payroll.pay_week_text(settings))


@router.get("/payroll", operation_id="admin_payroll", responses=refused("validation"))
def read(role: Staff, period: Period) -> PayrollPreview:
    """Everyone's hours and pay for a period. A shift counts in the one it
    was clocked in to in."""
    return _preview(*period, repo.load_settings(), role == security.ADMIN)


@router.get("/payroll/summary", operation_id="admin_payroll_summary",
            responses=refused("validation"))
def summary(role: Staff, period: Period) -> PayrollSheet:
    """What goes on the printed summary."""
    return _sheet(*period, role == security.ADMIN)


_CSV = "text/csv"


@router.get("/payroll/export.csv", operation_id="admin_payroll_export", response_model=None, responses={
    200: {"description": "The CSV file the web page exports.",
          "content": {_CSV: {"schema": {"type": "string", "format": "binary"}},
                      "application/json": {"schema": {"not": {}, "description": "Never sent."}}}},
    **refused("admin_only", "validation")})
def export(role: Admin, period: Period) -> Response:
    """Payroll as a CSV file for a spreadsheet."""
    name, content = payroll_pages.export_file(*period)
    return Response(content, media_type=f"{_CSV}; charset=utf-8",
                    headers={"Content-Disposition": f'attachment; filename="{name}"'})


# --- Holiday pay --------------------------------------------------------------------------

@router.get("/holiday", operation_id="admin_holiday_options", responses=refused())
def holidays(role: Staff) -> HolidayOptions:
    """Last year's, this year's and next year's public holidays."""
    return HolidayOptions(holidays=[
        HolidayOption(date=h.date, name=h.name, label=h.label, past=h.past)
        for h in payroll_pages.holiday_choices(now_local().date())])


@router.get("/holiday/{date}", operation_id="admin_holiday", responses=refused())
def read_holiday(role: Staff, on: Annotated[AnyDay, Path(alias="date")]) -> HolidayScreen:
    """What everyone is owed for a public holiday, and who isn't eligible.
    Any other date is worked out the same way."""
    settings, show_pay = repo.load_settings(), role == security.ADMIN
    return _holiday(payroll_pages.holiday_page(on, settings, show_pay), settings, show_pay)


@router.post("/holiday/eligibility", operation_id="admin_holiday_eligibility",
             responses=refused("validation", "stale", "version"))
def save_eligibility(body: EligibilityForm, role: Staff) -> EligibilityAction:
    """Save who isn't eligible for a holiday's pay. Payroll pays it to
    everyone else. Someone marked before who isn't listed (any more) stays
    marked."""
    settings, show_pay = repo.load_settings(), role == security.ADMIN
    before = payroll_pages.holiday_page(body.holiday, settings, show_pay)
    edits.check_version(body.version, before.version, "Holiday pay eligibility",
                        lambda: HolidayEligibility(**_eligibility(before)).model_dump(mode="json"))
    listed = {r.employee_id for r in before.rows}
    with rules():
        known = listed | before.ineligible | {e.id for e in repo.load_employees()}
        if not set(body.ineligible) <= known:
            raise Invalid({"ineligible": "There's no employee with one of those ids."})
        message = payroll_pages.save_ineligible(body.holiday, listed, body.ineligible)
    after = payroll_pages.holiday_page(body.holiday, settings, show_pay)
    return EligibilityAction(result=HolidayEligibility(**_eligibility(after)), message=message,
                             view=_holiday(after, settings, show_pay))
