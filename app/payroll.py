"""
Payroll computation: turn stored shifts into per-employee hours and pay for a
date range, applying the configurable Ontario rules (unpaid break deduction,
weekly overtime, vacation pay accrual), then render a CSV or a condensed
one-page printable summary.

PERIODS: a range is [start, end) between two moments. Plain dates mean whole
days (start 00:00 through the end of the end date); the payroll page sends
exact date+times so a period can run e.g. Saturday 06:00 to Saturday 06:00. A
shift belongs to the period containing its clock-in.

IMPORTANT LIMITATION (documented in the UI and README): overtime is a WEEKLY
calculation over the configured pay week (Settings.pay_week, weekday + time).
When an export range does not align to whole pay weeks, the 44-hour threshold
is applied only to the hours that fall inside the range for each pay week — so
a range that splits a pay week can under-count overtime. For accurate overtime,
choose a range aligned to the pay week start (the payroll page's presets do).

RATES AND ROLES: each shift snapshots the role (title/department/hourly_rate)
that was picked at clock-in, so a later rate change never rewrites the pay of
shifts already worked. Within a work week, a given employee's shifts may carry
different rates (different roles). Regular-vs-overtime hours are allocated
CHRONOLOGICALLY by clock-in time: hours are "regular" until the weekly
threshold is reached, and anything after that is "overtime" — priced at
whichever role's rate was actually being worked when those hours accrued (a
shift that itself straddles the threshold is split between the two). Shifts
recorded before roles existed have no rate snapshot and are priced at $0 —
see the migration note in repo.py.

MONEY: pay is accumulated in Decimal and rounded to cents (half-up) only at
the end, so float drift can never leak into a dollar figure. Hours stay float
(they're durations, and 2-decimal rounding there matches the Shifts page).
"""

from __future__ import annotations

import csv
import io
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
from decimal import Decimal, ROUND_HALF_UP

from . import repo
from .models import Settings
from .timeutil import (
    format_ampm, hours_between, now_local, parse_iso, parse_hhmm, pay_week_start_for,
    week_start_for,
)

# Ontario ESA "three-hour rule": an employee who regularly works more than
# three hours a day but is sent home early must still be paid at least three
# hours. Closed shifts shorter than this are flagged (not auto-adjusted — the
# rule has eligibility conditions only the operator can judge).
SHORT_SHIFT_HOURS = 3.0

_CENT = Decimal("0.01")


def _money(value: Decimal) -> float:
    """Round a Decimal dollar amount to cents (half-up) for display/CSV."""
    return float(value.quantize(_CENT, rounding=ROUND_HALF_UP))


def _dec(value: float) -> Decimal:
    """Float -> Decimal via str() so we get the shortest decimal repr."""
    return Decimal(str(value))


@dataclass
class WeeklyHours:
    week_start: datetime           # start of the pay week (see Settings.pay_week)
    hours: float

    @property
    def label(self) -> str:
        """"2026-09-26" for a midnight start, else "2026-09-26 06:00"."""
        ws = self.week_start
        return ws.date().isoformat() if ws.time() == time(0) else ws.strftime("%Y-%m-%d %H:%M")


def period_bounds(start: date, end: date) -> tuple[datetime, datetime]:
    """
    Normalize a payroll range to [start, end) datetimes. A plain date start
    means its midnight; a plain date end is INCLUSIVE (through the end of that
    day). Datetimes are used as-is, with the end exclusive.
    """
    s = start if isinstance(start, datetime) else datetime.combine(start, time(0))
    e = end if isinstance(end, datetime) else datetime.combine(end + timedelta(days=1), time(0))
    return s, e


def format_period(start: date, end: date) -> str:
    """Human label for a range: "Sep 1, 2026 – Sep 14, 2026" for whole days,
    "Sat Sep 26, 2026 6:00 AM – Sat Oct 3, 2026 6:00 AM" otherwise."""
    s, e = period_bounds(start, end)
    if s.time() == time(0) and e.time() == time(0):
        return f"{_fmt_long_date(s.date())} – {_fmt_long_date((e - timedelta(days=1)).date())}"
    return (f"{s:%a} {_fmt_long_date(s.date())} {format_ampm(s)} – "
            f"{e:%a} {_fmt_long_date(e.date())} {format_ampm(e)}")


def pay_week_preset(settings: Settings, weeks_back: int = 0, count: int = 1) -> tuple[datetime, datetime]:
    """[start, end) of ``count`` whole pay weeks, ending ``weeks_back`` weeks
    before the end of the current pay week (0 = this week)."""
    pw = settings.pay_week
    this_start = pay_week_start_for(now_local(), pw.weekday, parse_hhmm(pw.start_time))
    end = this_start + timedelta(days=7 * (1 - weeks_back))
    return end - timedelta(days=7 * count), end


@dataclass
class RolePay:
    role_title: str
    department: str
    hours: float
    pay: float


@dataclass
class FlaggedShift:
    """A shift behind a payroll flag, so the preview can list the specifics
    (like the Shifts page) instead of only a count."""
    reasons: list[str]              # e.g. ["Open — no clock-out"], ["Auto clock-out", "Under 3h"]
    role_title: str
    department: str
    clock_in: str                  # ISO string
    clock_out: str | None          # ISO string, or None if still open
    hours: float | None            # raw duration, or None if open
    week_start: str                # ISO date of the work week (to find it on the Shifts page)


@dataclass
class ShiftDetail:
    """One worked (or open) shift, for the itemized timesheet section of the
    export — lets the operator verify the totals shift by shift."""
    date: str                    # YYYY-MM-DD of the clock-in
    clock_in: str                # HH:MM
    clock_out: str               # HH:MM (+ " (+1 day)" etc. past midnight), or "" if open
    role_title: str
    department: str
    raw_hours: float | None      # duration before the break deduction (None if open)
    break_minutes: int           # unpaid break deducted
    paid_hours: float | None     # hours after the break deduction (None if open)
    rate: float                  # snapshotted hourly rate
    flags: str                   # "; ".join of any per-shift flags


@dataclass
class PayrollRow:
    employee_id: str
    name: str
    regular_hours: float = 0.0
    overtime_hours: float = 0.0
    regular_pay: float = 0.0
    overtime_pay: float = 0.0
    total_pay: float = 0.0             # regular + overtime wages (excl. vacation)
    vacation_pay_percent: float = 0.0  # employee's accrual rate (ESA min 4%)
    vacation_pay: float = 0.0          # percent of total wages, accrued this range
    open_shift_count: int = 0          # open shifts in range, excluded from totals
    auto_clocked_out_count: int = 0    # auto-closed shifts in range — times need verifying
    short_shift_count: int = 0         # closed shifts under 3h — ESA 3-hour rule may apply
    below_min_wage: bool = False       # any current role paid below minimum wage
    # Total worked hours per work-week, sorted by week_start ascending.
    weekly_hours: list[WeeklyHours] = field(default_factory=list)
    # Hours/pay broken out by role, sorted by (department, role_title).
    role_pay: list[RolePay] = field(default_factory=list)
    # The individual shifts behind the flags above (open / auto-closed / short),
    # so the preview can show details on demand.
    flagged_shifts: list[FlaggedShift] = field(default_factory=list)
    # Every worked/open shift in range, for the itemized CSV timesheet section.
    shift_details: list[ShiftDetail] = field(default_factory=list)
    # pay-week-start -> [(clock_in, adjusted_hours, rate, role_title, department), ...]
    _week_shifts: dict[datetime, list[tuple]] = field(default_factory=dict)


def _break_minutes_for_shift(
    duration_hours: float, shift_id: str, overrides: dict[str, dict],
    settings: Settings,
) -> int:
    """
    Unpaid break minutes to deduct from a shift. A manual per-shift override (from
    adjustments.json) always wins; otherwise the automatic rule applies: deduct
    the configured duration only when break rules are on AND the shift exceeds the
    trigger hours.
    """
    if shift_id in overrides:
        return int(overrides[shift_id].get("minutes", 0))
    b = settings.break_rules
    if b.enabled and duration_hours > b.trigger_hours:
        return int(b.duration_minutes)
    return 0


def _clock_out_label(ci: datetime, co: datetime) -> str:
    """HH:MM of the clock-out, marked with the day offset when the shift ran
    past midnight — otherwise an overnight out-time looks earlier than its
    in-time on the itemized timesheet."""
    days = (co.date() - ci.date()).days
    if days <= 0:
        return co.strftime("%H:%M")
    return f"{co:%H:%M} (+{days} day{'s' if days > 1 else ''})"


def _week_keys_for_range(start: datetime, end: datetime, week_start_weekday: int) -> set[date]:
    """Every storage-week start date whose file might hold a shift clocked in
    [start, end)."""
    keys: set[date] = set()
    day = start.date()
    while day <= (end - timedelta(microseconds=1)).date():
        # Use noon to avoid any midnight edge ambiguity.
        keys.add(week_start_for(datetime(day.year, day.month, day.day, 12), week_start_weekday))
        day += timedelta(days=1)
    return keys


def compute_payroll(start: date, end: date) -> list[PayrollRow]:
    """
    Compute payroll rows for all employees over a range (see period_bounds:
    dates are whole days, end inclusive; datetimes are [start, end)), by each
    shift's clock-in. Overtime is bucketed by pay week (Settings.pay_week).
    """
    start, end = period_bounds(start, end)
    settings = repo.load_settings()
    pw_day, pw_time = settings.pay_week.weekday, parse_hhmm(settings.pay_week.start_time)
    employees = {e.id: e for e in repo.load_employees()}
    rows: dict[str, PayrollRow] = {
        e.id: PayrollRow(
            employee_id=e.id,
            name=e.name,
            vacation_pay_percent=e.vacation_pay_percent,
            below_min_wage=any(r.hourly_rate < settings.min_wage.rate for r in e.roles),
        )
        for e in employees.values()
    }

    wsw = settings.overtime.week_start_weekday
    for week_start in _week_keys_for_range(start, end, wsw):
        overrides = repo.load_adjustments(week_start)
        for shift in repo.load_week_shifts(week_start):
            if shift.voided:
                continue  # soft-deleted: kept on disk, excluded from payroll
            ci = parse_iso(shift.clock_in)
            if not (start <= ci < end):
                continue  # shift's clock-in is outside the export range
            row = rows.get(shift.employee_id)
            if row is None:
                # Shift references an employee no longer in employees.json.
                row = PayrollRow(
                    employee_id=shift.employee_id,
                    name=f"(unknown id {shift.employee_id})",
                )
                rows[shift.employee_id] = row

            shift_week = week_start_for(ci, wsw).isoformat()

            role_title = shift.role_title or "(no role)"
            department = shift.department or "(no department)"

            if shift.clock_out is None:
                row.open_shift_count += 1  # flagged, never counted as hours
                row.flagged_shifts.append(FlaggedShift(
                    reasons=["Open — no clock-out"],
                    role_title=role_title, department=department,
                    clock_in=shift.clock_in, clock_out=None, hours=None,
                    week_start=shift_week,
                ))
                row.shift_details.append(ShiftDetail(
                    date=ci.date().isoformat(), clock_in=ci.strftime("%H:%M"),
                    clock_out="", role_title=role_title, department=department,
                    raw_hours=None, break_minutes=0, paid_hours=None,
                    rate=shift.hourly_rate if shift.hourly_rate is not None else 0.0,
                    flags="Open — no clock-out",
                ))
                continue

            duration = hours_between(shift.clock_in, shift.clock_out)

            # Flags that need the operator's eye — counted here so the payroll
            # preview and CSV warn even when the Shifts page wasn't visited:
            # an uncorrected auto-clockout (bogus ~24h end time) or a shift the
            # ESA three-hour rule may top up.
            reasons: list[str] = []
            if shift.auto_clocked_out:
                row.auto_clocked_out_count += 1
                reasons.append("Auto clock-out")
            if duration < SHORT_SHIFT_HOURS:
                row.short_shift_count += 1
                reasons.append("Under 3h")
            if reasons:
                row.flagged_shifts.append(FlaggedShift(
                    reasons=reasons,
                    role_title=role_title, department=department,
                    clock_in=shift.clock_in, clock_out=shift.clock_out,
                    hours=round(duration, 2), week_start=shift_week,
                ))

            deduct = _break_minutes_for_shift(
                duration, shift.id, overrides, settings
            )
            adjusted = max(0.0, duration - deduct / 60.0)

            rate = shift.hourly_rate if shift.hourly_rate is not None else 0.0

            row.shift_details.append(ShiftDetail(
                date=ci.date().isoformat(), clock_in=ci.strftime("%H:%M"),
                clock_out=_clock_out_label(ci, parse_iso(shift.clock_out)),
                role_title=role_title, department=department,
                raw_hours=round(duration, 2), break_minutes=deduct,
                paid_hours=round(adjusted, 2), rate=rate,
                flags="; ".join(reasons),
            ))

            ws = pay_week_start_for(ci, pw_day, pw_time)
            row._week_shifts.setdefault(ws, []).append(
                (ci, adjusted, rate, role_title, department)
            )

    ot = settings.overtime
    ot_multiplier = _dec(ot.multiplier)
    for row in rows.values():
        row.weekly_hours = sorted(
            (
                WeeklyHours(week_start=ws, hours=round(sum(item[1] for item in items), 2))
                for ws, items in row._week_shifts.items()
            ),
            key=lambda wh: wh.week_start,
        )
        # Weeks iterate as an unordered set; sort the timesheet chronologically.
        row.shift_details.sort(key=lambda d: (d.date, d.clock_in))

        # Money accumulates in Decimal; only the final row fields are floats.
        reg_pay = Decimal(0)
        ot_pay = Decimal(0)
        # (role_title, department) -> [hours_float, pay_Decimal]
        role_acc: dict[tuple[str, str], list] = {}

        for items in row._week_shifts.values():
            running = 0.0
            # Chronological allocation: hours accrue regular-then-overtime in
            # the order they were actually worked, each priced at that
            # shift's own rate.
            for _ci, hrs, rate, role_title, department in sorted(items, key=lambda t: t[0]):
                if ot.enabled:
                    regular_capacity = max(0.0, ot.weekly_threshold - running)
                    reg_h = min(hrs, regular_capacity)
                else:
                    reg_h = hrs
                ot_h = hrs - reg_h
                running += hrs

                shift_reg_pay = _dec(reg_h) * _dec(rate)
                shift_ot_pay = _dec(ot_h) * _dec(rate) * ot_multiplier
                row.regular_hours += reg_h
                row.overtime_hours += ot_h
                reg_pay += shift_reg_pay
                ot_pay += shift_ot_pay

                acc = role_acc.setdefault((role_title, department), [0.0, Decimal(0)])
                acc[0] += hrs
                acc[1] += shift_reg_pay + shift_ot_pay

        row.role_pay = sorted(
            (
                RolePay(role_title=k[0], department=k[1],
                        hours=round(v[0], 2), pay=_money(v[1]))
                for k, v in role_acc.items()
            ),
            key=lambda rp: (rp.department.lower(), rp.role_title.lower()),
        )

        total = reg_pay + ot_pay
        vacation = total * _dec(row.vacation_pay_percent) / Decimal(100)

        row.regular_hours = round(row.regular_hours, 2)
        row.overtime_hours = round(row.overtime_hours, 2)
        row.regular_pay = _money(reg_pay)
        row.overtime_pay = _money(ot_pay)
        row.total_pay = _money(total)
        row.vacation_pay = _money(vacation)

    # Stable, human-friendly ordering by name.
    return sorted(rows.values(), key=lambda r: r.name.lower())


# --- Public holiday pay (Ontario ESA) -----------------------------------------

def _easter(year: int) -> date:
    """Easter Sunday (Gregorian; anonymous/Meeus algorithm)."""
    a, b, c = year % 19, year // 100, year % 100
    d, e = b // 4, b % 4
    f = (b + 8) // 25
    g = (b - f + 1) // 3
    h = (19 * a + b - d - g + 15) % 30
    i, k = c // 4, c % 4
    l = (32 + 2 * e + 2 * i - h - k) % 7
    m = (a + 11 * h + 22 * l) // 451
    month = (h + l - 7 * m + 114) // 31
    day = (h + l - 7 * m + 114) % 31 + 1
    return date(year, month, day)


def _nth_monday(year: int, month: int, n: int) -> date:
    first = date(year, month, 1)
    return first + timedelta(days=(7 - first.weekday()) % 7 + 7 * (n - 1))


def ontario_public_holidays(year: int) -> list[tuple[date, str]]:
    """Ontario's 9 ESA public holidays for ``year``, in date order (the actual
    dates — no substitute days for ones falling on a weekend)."""
    may24 = date(year, 5, 24)
    return [
        (date(year, 1, 1), "New Year's Day"),
        (_nth_monday(year, 2, 3), "Family Day"),
        (_easter(year) - timedelta(days=2), "Good Friday"),
        (may24 - timedelta(days=may24.weekday()), "Victoria Day"),   # Monday on/before May 24
        (date(year, 7, 1), "Canada Day"),
        (_nth_monday(year, 9, 1), "Labour Day"),
        (_nth_monday(year, 10, 2), "Thanksgiving"),
        (date(year, 12, 25), "Christmas Day"),
        (date(year, 12, 26), "Boxing Day"),
    ]


def holiday_name(day: date) -> str | None:
    return next((n for d, n in ontario_public_holidays(day.year) if d == day), None)


@dataclass
class HolidayPayRow:
    name: str
    regular_wages: float       # regular (non-OT) wages in the 4 prior pay weeks
    overtime_pay: float        # OT pay in the window — not "regular wages", but vacation is paid on it
    vacation_pay: float        # vacation pay payable on ALL wages in the window (incl. overtime)
    holiday_pay: float         # (regular_wages + vacation_pay) / 20
    open_shift_count: int      # open shifts in the window — wages under-counted
    auto_closed_count: int = 0  # auto clock-outs in the window — verify those times
    zero_rate_hours: float = 0.0  # hours recorded at $0/h (missing pay rate) — wages under-counted
    # Earlier public holidays in the window this person worked:
    # (holiday name, date, hours, wages). If those hours were paid at premium
    # pay (1.5x), the ESA excludes them from regular wages.
    worked_holidays: list[tuple[str, date, float, float]] = field(default_factory=list)


def compute_holiday_pay(holiday: date) -> tuple[list[HolidayPayRow], datetime, datetime]:
    """
    Ontario ESA public-holiday pay estimate (O. Reg. / ESA s. 24):

        (regular wages earned in the four work weeks before the work week with
         the holiday + vacation pay payable with respect to those four weeks) / 20

    "Work week" is the configured pay week (Settings.pay_week). "Regular wages"
    excludes overtime pay (and premium/public-holiday pay). Vacation pay is
    paid with every cheque here, so the vacation pay payable for the window is
    the employee's percentage of ALL wages earned in it — overtime included
    (the ministry guide: "at least four per cent of all of the employee's
    wages earned during the four work week period").

    Not modelled, so flagged instead: hours worked on an earlier public holiday
    inside the window (if paid at premium pay they don't count as regular
    wages), and eligibility (the "last and first" rule) — the operator decides.

    Returns (rows, window_start, window_end) — a [start, end) range — so the
    UI can show the window.
    """
    pw = repo.load_settings().pay_week
    pw_time = parse_hhmm(pw.start_time)
    # The holiday's business day starts at the pay-week time on that date.
    holiday_week_start = pay_week_start_for(
        datetime.combine(holiday, pw_time), pw.weekday, pw_time)
    start = holiday_week_start - timedelta(days=28)
    end = holiday_week_start

    # Earlier public holidays falling inside the window (by calendar date).
    in_window = {
        d: n for y in {start.year, (end - timedelta(days=1)).year}
        for d, n in ontario_public_holidays(y)
        if start.date() <= d < end.date() and d != holiday
    }

    rows = []
    for r in compute_payroll(start, end):
        if not r.shift_details:
            continue  # didn't work in the window (listed even at $0, so a missing rate shows)
        reg = _dec(r.regular_pay)
        # Vacation pay on all wages (regular + overtime), as compute_payroll
        # already accrues it.
        vac = _dec(r.vacation_pay)
        worked: dict[date, list[float]] = {}
        for d in r.shift_details:
            day = date.fromisoformat(d.date)
            if day in in_window and d.paid_hours is not None:
                acc = worked.setdefault(day, [0.0, 0.0])
                acc[0] += d.paid_hours
                acc[1] += d.paid_hours * d.rate
        rows.append(HolidayPayRow(
            name=r.name,
            regular_wages=r.regular_pay,
            overtime_pay=r.overtime_pay,
            vacation_pay=r.vacation_pay,
            holiday_pay=_money((reg + vac) / Decimal(20)),
            open_shift_count=r.open_shift_count,
            auto_closed_count=r.auto_clocked_out_count,
            zero_rate_hours=round(sum(d.paid_hours for d in r.shift_details
                                      if d.paid_hours is not None and d.rate == 0), 2),
            worked_holidays=[(in_window[day], day, round(h, 2), _money(_dec(w)))
                             for day, (h, w) in sorted(worked.items())],
        ))
    return rows, start, end


def row_to_dict(r: PayrollRow) -> dict:
    """Plain JSON-able view of a payroll row for the interactive preview
    (client-side sorting + the flagged-shift detail popup)."""
    return {
        "employee_id": r.employee_id,
        "name": r.name,
        "regular_hours": r.regular_hours,
        "overtime_hours": r.overtime_hours,
        "regular_pay": r.regular_pay,
        "overtime_pay": r.overtime_pay,
        "total_pay": r.total_pay,
        "vacation_pay": r.vacation_pay,
        "vacation_pay_percent": r.vacation_pay_percent,
        "open_shift_count": r.open_shift_count,
        "auto_clocked_out_count": r.auto_clocked_out_count,
        "short_shift_count": r.short_shift_count,
        "below_min_wage": r.below_min_wage,
        # Total issues, for sorting the Flags column.
        "flag_count": (r.open_shift_count + r.auto_clocked_out_count
                       + r.short_shift_count + (1 if r.below_min_wage else 0)),
        "flagged_shifts": [
            {
                "reasons": fs.reasons,
                "role_title": fs.role_title,
                "department": fs.department,
                "clock_in": fs.clock_in,
                "clock_out": fs.clock_out,
                "hours": fs.hours,
                "week_start": fs.week_start,
            }
            for fs in r.flagged_shifts
        ],
    }


def _row_flags(r: PayrollRow) -> str:
    """Human-readable flag summary for one employee's main-table row."""
    flags = []
    if r.open_shift_count:
        flags.append(f"{r.open_shift_count} OPEN SHIFT(S) EXCLUDED")
    if r.auto_clocked_out_count:
        flags.append(f"{r.auto_clocked_out_count} AUTO-CLOSED SHIFT(S) - VERIFY TIMES")
    if r.short_shift_count:
        flags.append(
            f"{r.short_shift_count} SHIFT(S) UNDER {SHORT_SHIFT_HOURS:g}H - 3-HOUR RULE MAY APPLY"
        )
    if r.below_min_wage:
        flags.append("A ROLE IS RATED BELOW MIN WAGE")
    return "; ".join(flags)


_WEEKDAY_NAMES = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday",
                  "Saturday", "Sunday"]


def pay_week_text(settings: Settings) -> str:
    """e.g. "Saturday 6:00 AM"."""
    pw = settings.pay_week
    return f"{_WEEKDAY_NAMES[pw.weekday]} {format_ampm(parse_hhmm(pw.start_time))}"


def _rules_text(settings: Settings) -> str:
    """One-line statement of the pay rules in effect, for report headers."""
    ot = settings.overtime
    br = settings.break_rules
    return (
        f"pay week starts {pay_week_text(settings)}; overtime "
        + (f"{ot.multiplier:g}x after {ot.weekly_threshold:g} h/week"
           if ot.enabled else "off")
        + "; unpaid break "
        + (f"{br.duration_minutes:g} min over {br.trigger_hours:g} h"
           if br.enabled else "off")
        + f"; minimum wage ${settings.min_wage.rate:.2f}"
    )


def range_alignment_note(start: date, end: date, settings: Settings) -> str | None:
    """Warning when the range splits a pay week — overtime is weekly, so a
    partial week can under-count it (see the module docstring). None if the
    range covers whole pay weeks only."""
    s, e = period_bounds(start, end)
    pw = settings.pay_week
    t = parse_hhmm(pw.start_time)
    if pay_week_start_for(s, pw.weekday, t) == s and pay_week_start_for(e, pw.weekday, t) == e:
        return None
    return (f"Range splits a pay week (weeks start {pay_week_text(settings)}) — "
            "overtime may be under-counted.")


def _fmt_long_date(d: date) -> str:
    """e.g. "Sep 1, 2026" (portable: no %-d, which Windows strftime lacks)."""
    return f"{d:%b} {d.day}, {d.year}"


@dataclass
class DepartmentTotal:
    department: str
    hours: float
    pay: float


@dataclass
class PayrollSummary:
    """Everything the one-page printable summary shows, pre-totalled so the
    template only formats. Money totals are summed in Decimal from the
    per-employee cent amounts, so they match the CSV's TOTAL row exactly."""
    period_label: str                 # see format_period
    day_count: int                    # length of the range in days (rounded)
    generated: str                    # "YYYY-MM-DD HH:MM"
    rules: str
    alignment_note: str | None
    rows: list[PayrollRow]            # employees with any shift in range
    shift_count: int                  # closed (paid) shifts
    regular_hours: float
    overtime_hours: float
    regular_pay: float
    overtime_pay: float
    total_wages: float
    vacation_pay: float
    total_payable: float
    departments: list[DepartmentTotal]
    department_pay_total: float       # can differ from total_wages by cents (per-role rounding)
    attention: list[str]              # human-readable review items, with names


def build_summary(rows: list[PayrollRow], start: date, end: date) -> PayrollSummary:
    """Condense computed payroll rows into the one-page summary."""
    settings = repo.load_settings()
    active = [r for r in rows if r.shift_details]

    def dsum(values) -> Decimal:
        return sum((_dec(v) for v in values), Decimal(0))

    wages = dsum(r.total_pay for r in active)
    vacation = dsum(r.vacation_pay for r in active)

    dept_acc: dict[str, list] = {}   # department -> [hours, pay Decimal]
    for r in active:
        for rp in r.role_pay:
            acc = dept_acc.setdefault(rp.department, [0.0, Decimal(0)])
            acc[0] += rp.hours
            acc[1] += _dec(rp.pay)
    departments = sorted(
        (DepartmentTotal(department=k, hours=round(v[0], 2), pay=_money(v[1]))
         for k, v in dept_acc.items()),
        key=lambda d: d.department.lower(),
    )

    def names(pred) -> list[str]:
        return [r.name for r in active if pred(r)]

    attention: list[str] = []
    for label, who in (
        ("Open shift(s) excluded from pay", names(lambda r: r.open_shift_count)),
        ("Auto-closed shift(s) — verify times", names(lambda r: r.auto_clocked_out_count)),
        (f"Shift(s) under {SHORT_SHIFT_HOURS:g}h — 3-hour rule may apply",
         names(lambda r: r.short_shift_count)),
        ("A role rated below minimum wage", names(lambda r: r.below_min_wage)),
    ):
        if who:
            attention.append(f"{label}: {', '.join(who)}")

    return PayrollSummary(
        period_label=format_period(start, end),
        day_count=round((period_bounds(start, end)[1] - period_bounds(start, end)[0])
                        / timedelta(days=1)),
        generated=now_local().strftime("%Y-%m-%d %H:%M"),
        rules=_rules_text(settings),
        alignment_note=range_alignment_note(start, end, settings),
        rows=active,
        shift_count=sum(1 for r in active for d in r.shift_details
                        if d.paid_hours is not None),
        regular_hours=round(sum(r.regular_hours for r in active), 2),
        overtime_hours=round(sum(r.overtime_hours for r in active), 2),
        regular_pay=_money(dsum(r.regular_pay for r in active)),
        overtime_pay=_money(dsum(r.overtime_pay for r in active)),
        total_wages=_money(wages),
        vacation_pay=_money(vacation),
        total_payable=_money(wages + vacation),
        departments=departments,
        department_pay_total=_money(dsum(d.pay for d in departments)),
        attention=attention,
    )


def to_csv(rows: list[PayrollRow], start: date, end: date) -> str:
    """Render payroll rows to a CSV string. Written with a UTF-8 BOM by the
    caller so Excel opens accented names correctly."""
    settings = repo.load_settings()
    buf = io.StringIO()
    writer = csv.writer(buf)

    # --- Report header: what/when/assumptions, for the record ----------------
    writer.writerow([f"Payroll export {format_period(start, end)}"])
    writer.writerow([f"Generated {now_local().strftime('%Y-%m-%d %H:%M')}"])
    writer.writerow(["Rules: " + _rules_text(settings)])
    note = range_alignment_note(start, end, settings)
    if note:
        writer.writerow([f"WARNING: {note}"])
    writer.writerow([])

    # Only employees who worked (or have an open shift) in the range — an
    # all-zero row per inactive employee is just noise. Matches the printable
    # summary.
    rows = [r for r in rows if r.shift_details]

    # --- Main per-employee summary -------------------------------------------
    writer.writerow([
        "Employee", "Regular Hours", "Overtime Hours", "Total Hours",
        "Regular Pay", "Overtime Pay", "Total Wages",
        "Vacation Pay %", "Vacation Pay", "Total Payable", "Shifts", "Flags",
    ])
    tot_reg_h = tot_ot_h = tot_reg_p = tot_ot_p = tot_wages = tot_vac = tot_shifts = 0.0
    for r in rows:
        total_hours = r.regular_hours + r.overtime_hours
        total_payable = r.total_pay + r.vacation_pay
        n_shifts = sum(1 for d in r.shift_details if d.paid_hours is not None)
        tot_reg_h += r.regular_hours
        tot_ot_h += r.overtime_hours
        tot_reg_p += r.regular_pay
        tot_ot_p += r.overtime_pay
        tot_wages += r.total_pay
        tot_vac += r.vacation_pay
        tot_shifts += n_shifts
        writer.writerow([
            r.name,
            f"{r.regular_hours:.2f}",
            f"{r.overtime_hours:.2f}",
            f"{total_hours:.2f}",
            f"{r.regular_pay:.2f}",
            f"{r.overtime_pay:.2f}",
            f"{r.total_pay:.2f}",
            f"{r.vacation_pay_percent:g}",
            f"{r.vacation_pay:.2f}",
            f"{total_payable:.2f}",
            n_shifts,
            _row_flags(r),
        ])
    # Grand totals across everyone, for reconciliation.
    writer.writerow([
        "TOTAL",
        f"{tot_reg_h:.2f}", f"{tot_ot_h:.2f}", f"{tot_reg_h + tot_ot_h:.2f}",
        f"{tot_reg_p:.2f}", f"{tot_ot_p:.2f}", f"{tot_wages:.2f}",
        "", f"{tot_vac:.2f}", f"{tot_wages + tot_vac:.2f}", f"{tot_shifts:g}", "",
    ])

    writer.writerow([])
    writer.writerow(["Weekly hours by employee"])
    writer.writerow(["Employee", "Pay week starting", "Hours"])
    for r in rows:
        for wh in r.weekly_hours:
            writer.writerow([r.name, wh.label, f"{wh.hours:.2f}"])

    writer.writerow([])
    writer.writerow(["Pay by role"])
    writer.writerow(["Employee", "Department", "Role", "Hours", "Pay"])
    for r in rows:
        for rp in r.role_pay:
            writer.writerow([r.name, rp.department, rp.role_title, f"{rp.hours:.2f}", f"{rp.pay:.2f}"])

    # --- Itemized timesheet: every shift, to verify the totals ---------------
    writer.writerow([])
    writer.writerow(["Itemized shifts"])
    writer.writerow([
        "Employee", "Date", "Clock in", "Clock out", "Department", "Role",
        "Raw Hours", "Break (min)", "Paid Hours", "Rate", "Flags",
    ])
    for r in rows:
        for d in r.shift_details:
            writer.writerow([
                r.name, d.date, d.clock_in, d.clock_out or "—",
                d.department, d.role_title,
                f"{d.raw_hours:.2f}" if d.raw_hours is not None else "—",
                d.break_minutes,
                f"{d.paid_hours:.2f}" if d.paid_hours is not None else "—",
                f"{d.rate:.2f}",
                d.flags,
            ])

    writer.writerow([])
    writer.writerow([
        "These are configurable estimates, not legal or payroll advice. "
        "Verify against the current Ontario Employment Standards Act."
    ])
    return buf.getvalue()
