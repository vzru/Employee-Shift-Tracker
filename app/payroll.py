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

SALARIED EMPLOYEES (app/salaried.py) are paid fixed hours for each pay week
that starts in the period, without clocking in. They're regular hours, never
overtime themselves, but come first in their week: hours clocked on top of
them count toward the threshold. A public holiday in such a week is covered by
them, so there's no public holiday pay on top.

MONEY: pay is accumulated in Decimal and rounded to cents (half-up) only at
the end, so float drift can never leak into a dollar figure. Hours stay float
(they're durations, and 2-decimal rounding there matches the Shifts page).
"""

from __future__ import annotations

import csv
import io
from dataclasses import dataclass, field, replace
from datetime import date, datetime, time, timedelta
from decimal import Decimal, ROUND_HALF_UP

from . import breaks, repo, salaried
from .models import FixedHours, Settings, Shift
from .timeutil import (
    elapsed, elapsed_hours, format_ampm, hours_between, instant, now_local, parse_iso, parse_hhmm,
    pay_week_start_for, week_start_for,
)

# Ontario ESA "three-hour rule": an employee who regularly works more than
# three hours a day but is sent home early must still be paid at least three
# hours. Closed shifts shorter than this are flagged (not auto-adjusted — the
# rule has eligibility conditions only the operator can judge).
SHORT_SHIFT_HOURS = 3.0

# Ontario ESA hours-of-rest rules, flagged for review (the
# ESA allows written agreements and exceptions only the operator can judge):
#  * 11 consecutive hours off each day — a "day" here is the 24 hours from the
#    pay-week start time (e.g. 6:00 AM to 6:00 AM);
#  * 8 hours off between shifts, unless the two shifts total 13 hours or less;
#  * 24 consecutive hours off each pay week, or 48 in two consecutive weeks.
DAILY_REST_HOURS = 11.0
BETWEEN_SHIFTS_REST_HOURS = 8.0
BETWEEN_SHIFTS_EXEMPT_TOTAL_HOURS = 13.0
WEEKLY_REST_HOURS = 24.0
BIWEEKLY_REST_HOURS = 48.0

# Ontario's student minimum wage only applies to students under 18 working
# 28 h/week or less during the school year (any hours on school breaks).
STUDENT_WEEKLY_HOURS = 28.0

# ESA hours of work: over 48 in a work week needs the employee's written
# agreement (Employee.excess_hours_agreement). Eating periods don't count.
ESA_WEEKLY_HOURS = 48.0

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


def _weekly_hours(hours: dict[datetime, float]) -> list[WeeklyHours]:
    """Hours by pay-week start, as a list sorted by week."""
    return [WeeklyHours(week_start=ws, hours=round(h, 2)) for ws, h in sorted(hours.items())]


def _new_role_acc() -> list:
    return [0.0, 0.0, 0.0, Decimal(0), Decimal(0), Decimal(0), set()]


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
    hours: float                       # all paid hours: the rounded parts below, summed
    pay: float
    regular_hours: float = 0.0
    overtime_hours: float = 0.0
    premium_hours: float = 0.0         # worked on a public holiday
    regular_pay: float = 0.0           # ``pay`` by the same split
    overtime_pay: float = 0.0
    premium_pay: float = 0.0
    rates: list[float] = field(default_factory=list)   # hourly rates worked at, lowest first
    fixed_hours: float = 0.0           # the part of ``regular_hours`` that's salaried
    # Hours of this role's shifts per work-week, sorted by week_start.
    weekly_hours: list[WeeklyHours] = field(default_factory=list)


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
    shift_id: str
    week_key: date                 # the week whose file holds it, whatever its times became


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
    holiday_hours: float = 0.0   # paid hours falling on a public holiday (premium pay)
    # The same for every piece of a shift split for a break (_split_shift_ids).
    part_of: str = ""


@dataclass
class FixedWeek:
    """One pay week of a salaried employee's fixed hours in one position."""
    week_start: datetime
    role_title: str
    department: str
    hours: float
    rate: float
    pay: float

    @property
    def label(self) -> str:
        """e.g. "Dec 13"."""
        return f"{self.week_start:%b} {self.week_start.day}"


@dataclass
class PayrollRow:
    employee_id: str
    name: str
    regular_hours: float = 0.0
    overtime_hours: float = 0.0
    regular_pay: float = 0.0
    overtime_pay: float = 0.0
    premium_hours: float = 0.0         # paid hours worked on a public holiday
    premium_pay: float = 0.0           # those hours at premium pay (e.g. 1.5x)
    holiday_pay: float = 0.0           # public holiday pay for holidays in the range
    # (holiday name, date, amount) behind holiday_pay
    holiday_details: list[tuple[str, date, float]] = field(default_factory=list)
    total_pay: float = 0.0             # all wages: regular + OT + premium + holiday pay (excl. vacation)
    vacation_pay_percent: float = 0.0  # employee's accrual rate (ESA min 4%)
    vacation_pay: float = 0.0          # percent of total wages, accrued this range
    open_shift_count: int = 0          # open shifts in range, excluded from totals
    auto_clocked_out_count: int = 0    # auto-closed shifts in range — times need verifying
    short_shift_count: int = 0         # closed shifts under 3h — ESA 3-hour rule may apply
    below_min_wage: bool = False       # a shift was paid (> $0) below the minimum wage on its date
    below_min_wage_count: int = 0      # ...how many
    rest_period_count: int = 0         # shifts breaking an ESA hours-of-rest rule
    student: bool = False              # paid at the student minimum wage (see Employee.student)
    # Pay weeks (labels, e.g. "Sep 27") a student paid at the student rate
    # worked over 28 h — the general minimum wage applies in the school year.
    student_over_hours_weeks: list[str] = field(default_factory=list)
    # Pay weeks (labels) worked over 48 h with no excess hours agreement.
    excess_hours_weeks: list[str] = field(default_factory=list)
    # Salaried: the fixed hours in the range, by week, then position. They're
    # part of ``regular_hours`` and ``regular_pay``.
    fixed_weeks: list[FixedWeek] = field(default_factory=list)
    # (week label, hours) of shifts in a week that also has fixed hours: extra
    # work, or the same hours counted twice.
    fixed_and_shifts: list[tuple[str, float]] = field(default_factory=list)
    # Total paid hours per work-week, sorted by week_start ascending.
    weekly_hours: list[WeeklyHours] = field(default_factory=list)
    # Hours/pay broken out by role, sorted by (department, role_title).
    role_pay: list[RolePay] = field(default_factory=list)
    # The individual shifts behind the flags above (open / auto-closed / short),
    # so the preview can show details on demand.
    flagged_shifts: list[FlaggedShift] = field(default_factory=list)
    # Every worked/open shift in range, for the itemized CSV timesheet section.
    shift_details: list[ShiftDetail] = field(default_factory=list)
    # pay-week-start -> [(clock_in, non-holiday paid hours, rate, role_title, department), ...]
    _week_shifts: dict[datetime, list[tuple]] = field(default_factory=dict)
    # pay-week-start -> all paid hours (incl. holiday hours), for weekly_hours
    _week_hours: dict[datetime, float] = field(default_factory=dict)
    # (role_title, department) -> the same, for that role's shifts only
    _role_week_hours: dict[tuple[str, str], dict[datetime, float]] = field(default_factory=dict)
    # pay-week starts with a shift paid below the GENERAL minimum wage (a
    # student at the student rate), for the 28 h/week check
    _student_rate_weeks: set[datetime] = field(default_factory=set)
    # pay-week-start -> the fixed hours it's paid (salaried)
    _fixed: dict[datetime, list[FixedHours]] = field(default_factory=dict)
    # [(holiday paid hours, rate, role_title, department), ...]
    _premium_items: list[tuple] = field(default_factory=list)

    @property
    def has_activity(self) -> bool:
        """Worked (or has an open shift) in the range, is salaried, or is owed
        holiday pay."""
        return bool(self.shift_details or self.fixed_weeks or self.holiday_details)

    @property
    def fixed_hours(self) -> float:
        return round(sum(w.hours for w in self.fixed_weeks), 2)

    @property
    def positions(self) -> list[RolePay]:
        """``role_pay``, plus a zero line for a role with only an open shift
        in the range (nothing paid yet), in the same order."""
        paid = {(rp.role_title, rp.department) for rp in self.role_pay}
        open_only = {(d.role_title, d.department) for d in self.shift_details} - paid
        return sorted(self.role_pay + [RolePay(t, dept, 0.0, 0.0) for t, dept in open_only],
                      key=lambda rp: (rp.department.lower(), rp.role_title.lower()))


def _shift_groups(shifts: list[Shift]) -> list[list[Shift]]:
    """
    Recorded shifts put together into the shifts people actually worked, each
    oldest piece first: those of one person no further apart than the longest
    break are one shift. Someone clocked out for a break, or changed roles.
    Voided ones are left out.
    """
    by_emp: dict[str, list[Shift]] = {}
    for s in shifts:
        if not s.voided:
            by_emp.setdefault(s.employee_id, []).append(s)
    groups: list[list[Shift]] = []
    for mine in by_emp.values():
        mine.sort(key=lambda s: instant(parse_iso(s.clock_in)))
        group: list[Shift] = []
        for s in mine:
            # One never clocked out says nothing about the next.
            if not group or group[-1].clock_out is None or elapsed(
                    parse_iso(group[-1].clock_out),
                    parse_iso(s.clock_in)) > timedelta(minutes=breaks.MAX_MINUTES):
                group = []
                groups.append(group)
            group.append(s)
    return groups


def short_shift_ids(shifts: list[Shift]) -> set[str]:
    """Ids of the closed shifts under SHORT_SHIFT_HOURS, the pieces of a split
    one counted together. Unless one of them is still open: how long it will
    be isn't known yet."""
    short: set[str] = set()
    for group in _shift_groups(shifts):
        if any(s.clock_out is None for s in group):
            continue
        worked = sum(hours_between(s.clock_in, s.clock_out) - breaks.taken_minutes(s) / 60
                     for s in group)
        if worked < SHORT_SHIFT_HOURS:
            short.update(s.id for s in group)
    return short


def _split_shift_ids(shifts: list[Shift]) -> dict[str, str]:
    """Shift id -> id of the first piece of the shift it's part of (its own
    when it isn't split). A piece that began before the one ahead of it ended
    stands alone: that's a mistake in the records, its hours counted twice,
    and adding them up would hide it."""
    part_of: dict[str, str] = {}
    for group in _shift_groups(shifts):
        end: datetime | None = None
        for s in group:
            overlaps = end is not None and elapsed(parse_iso(s.clock_in), end) >= timedelta(minutes=1)
            part_of[s.id] = s.id if overlaps else group[0].id
            if s.clock_out:
                out = parse_iso(s.clock_out)
                end = out if end is None or instant(out) > instant(end) else end
    return part_of


def _break_minutes_for_shift(
    duration_hours: float, shift_id: str, overrides: dict[str, dict],
    settings: Settings, taken: int = 0,
) -> int:
    """
    Unpaid break minutes to deduct from a shift. A manual per-shift override (from
    adjustments.json) always wins, then the breaks recorded at the kiosk
    (``taken``, see breaks.taken_minutes); otherwise the automatic rule applies:
    deduct the configured duration only when break rules are on AND the shift
    exceeds the trigger hours.
    """
    if shift_id in overrides:
        return int(overrides[shift_id].get("minutes", 0))
    if taken:
        return taken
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
    """The start date of every storage week with a day in [start, end)."""
    keys: set[date] = set()
    day = start.date()
    while day <= (end - timedelta(microseconds=1)).date():
        # Use noon to avoid any midnight edge ambiguity.
        keys.add(week_start_for(datetime(day.year, day.month, day.day, 12), week_start_weekday))
        day += timedelta(days=1)
    return keys


def _holiday_overlap_hours(ci: datetime, co: datetime, holidays: set[date]) -> float:
    """Hours of [ci, co) falling on any of ``holidays`` (whole calendar days)."""
    total = 0.0
    day = ci.date()
    while day <= co.date():
        if day in holidays:
            day_start = datetime.combine(day, time(0))
            total += max(0.0, elapsed_hours(max(ci, day_start), min(co, day_start + timedelta(days=1))))
        day += timedelta(days=1)
    return total


def holidays_in_period(start: date, end: date, settings: Settings) -> list[tuple[date, str]]:
    """Public holidays whose pay (with the policy on) belongs to this range:
    those whose day, at the pay-week start time, falls in [start, end)."""
    s, e = period_bounds(start, end)
    t = parse_hhmm(settings.pay_week.start_time)
    return [(d, n) for y in range(s.year, e.year + 1) for d, n in ontario_public_holidays(y)
            if s <= datetime.combine(d, t) < e]


# Holiday pay for a holiday depends on wages in the 4 weeks before it, which
# can include an earlier holiday's pay (e.g. Christmas inside New Year's
# window). That recursion runs backwards in time and ends quickly; the cap is
# a safety net (beyond it, the earlier holiday's pay is left out of vacation
# pay — a few cents at most).
_MAX_HOLIDAY_DEPTH = 3


def _longest_off(busy: list[tuple[datetime, datetime]], w0: datetime, w1: datetime) -> float:
    """Longest stretch, in hours, inside [w0, w1) not covered by ``busy``
    (sorted by start)."""
    longest = timedelta(0)
    cursor = w0
    for s, e in busy:
        if e <= w0 or s >= w1:
            continue
        longest = max(longest, elapsed(cursor, max(s, w0)))
        cursor = max(cursor, min(e, w1))
    longest = max(longest, elapsed(cursor, w1))
    return longest.total_seconds() / 3600.0


def _off_gaps(busy: list[tuple[datetime, datetime]]) -> list[tuple[datetime, datetime]]:
    """Stretches off work between ``busy`` (sorted by start), unbounded before
    the first shift and after the last."""
    gaps = []
    cursor = datetime.min
    for s, e in busy:
        if s > cursor:
            gaps.append((cursor, s))
        cursor = max(cursor, e)
    gaps.append((cursor, datetime.max))
    return gaps


def _rest_period_reasons(start: datetime, end: datetime, settings: Settings) -> dict[str, list[str]]:
    """
    shift id -> ESA hours-of-rest flags (see DAILY_REST_HOURS etc.) for
    shifts clocking in within [start, end). Shifts up to two weeks either
    side are loaded too, so a rest gap spanning the range edge still counts.
    Each flag goes on the shift that broke the rule (for a day or week, the
    last shift in it).
    """
    margin = timedelta(days=14)
    by_emp: dict[str, list[tuple[datetime, datetime, str]]] = {}
    wsw = settings.overtime.week_start_weekday
    for shifts in repo.shifts_of_weeks(
            _week_keys_for_range(start - margin, end + margin, wsw), wsw).values():
        for s in shifts:
            if s.voided or s.clock_out is None:
                continue
            ci, co = parse_iso(s.clock_in), parse_iso(s.clock_out)
            if co > ci:
                by_emp.setdefault(s.employee_id, []).append((ci, co, s.id))
    return rest_period_flags(by_emp, start, end, settings, now_local())


def rest_period_flags(
    by_emp: dict[str, list[tuple[datetime, datetime, str]]],
    start: datetime, end: datetime, settings: Settings, now: datetime,
) -> dict[str, list[str]]:
    """
    The hours-of-rest rules over ``by_emp`` (employee -> (start, end, id) of
    each shift, any order), for days and pay weeks touching [start, end).
    Shared by payroll (worked shifts) and the scheduler (planned shifts).
    ``now`` limits the two-week rest check: a later week only counts once
    it's over, so a plan passes ``datetime.max`` to treat it all as decided.
    """
    pw_day, pw_time = settings.pay_week.weekday, parse_hhmm(settings.pay_week.start_time)
    reasons: dict[str, list[str]] = {}

    def flag(shift_id: str, text: str) -> None:
        reasons.setdefault(shift_id, []).append(text)

    def label(d: datetime) -> str:
        return f"{d:%a %b} {d.day}"

    for shifts in by_emp.values():
        shifts = sorted(shifts)
        busy = [(ci, co) for ci, co, _ in shifts]

        # 8 hours off between shifts, unless the two total 13 hours or less.
        for (pci, pco, _), (nci, nco, nid) in zip(shifts, shifts[1:]):
            gap = elapsed_hours(pco, nci)
            total = elapsed_hours(pci, pco) + elapsed_hours(nci, nco)
            if 0 <= gap < BETWEEN_SHIFTS_REST_HOURS and total > BETWEEN_SHIFTS_EXEMPT_TOTAL_HOURS:
                flag(nid, f"Only {gap:.1f}h off since the previous shift (8h required)")

        def last_shift_in(w0: datetime, w1: datetime) -> str | None:
            ids = [sid for ci, co, sid in shifts if ci < w1 and co > w0]
            return ids[-1] if ids else None

        # 11 consecutive hours off in each day (24 h from the pay-week start
        # time). The rest can run on past either end of the day — a 9-to-5
        # day is fine with the evening and night off — so a day passes when
        # any whole off-work stretch of 11 h or more touches it.
        long_rests = [(s, e) for s, e in _off_gaps(busy)
                      if elapsed(s, e) >= timedelta(hours=DAILY_REST_HOURS)]
        day = datetime.combine(start.date() - timedelta(days=1), pw_time)
        while day < end:
            nxt = day + timedelta(days=1)
            sid = last_shift_in(day, nxt)
            if sid and not any(s < nxt and e > day for s, e in long_rests):
                flag(sid, f"No 11h off in a row on {label(day)}")
            day = nxt

        # 24 consecutive hours off each pay week, or 48 over two consecutive
        # weeks (paired with the week before or after). The week after only
        # counts once it's over — its unworked future isn't rest yet.
        week = pay_week_start_for(start, pw_day, pw_time)
        one, two = timedelta(days=7), timedelta(days=14)
        while week < end:
            sid = last_shift_in(week, week + one)
            if (sid and _longest_off(busy, week, week + one) < WEEKLY_REST_HOURS
                    and _longest_off(busy, week - one, week + one) < BIWEEKLY_REST_HOURS
                    and (week + two > now
                         or _longest_off(busy, week, week + two) < BIWEEKLY_REST_HOURS)):
                flag(sid, f"No 24h off in the week of {label(week)} (nor 48h over two weeks)")
            week += one
    return reasons


def compute_payroll(start: date, end: date, _depth: int = 0) -> list[PayrollRow]:
    """
    Compute payroll rows for all employees over a range (see period_bounds:
    dates are whole days, end inclusive; datetimes are [start, end)), by each
    shift's clock-in, whichever week's file holds it (repo.shifts_of_weeks).
    Overtime is bucketed by pay week (Settings.pay_week).

    With the public holiday policy on (Settings.holiday_pay): hours worked on
    a public holiday are paid at premium pay and kept out of the overtime
    count, and every eligible employee gets public holiday pay for each
    holiday whose pay week starts in the range (salaried ones don't: see
    _holiday_in_salary).
    """
    start, end = period_bounds(start, end)
    settings = repo.load_settings()
    pw_day, pw_time = settings.pay_week.weekday, parse_hhmm(settings.pay_week.start_time)
    hp = settings.holiday_pay
    holiday_dates = ({d for y in range(start.year, end.year + 2)
                      for d, _ in ontario_public_holidays(y)} if hp.enabled else set())
    employees = {e.id: e for e in repo.load_employees()}
    labels = repo.display_names(list(employees.values()))
    rows: dict[str, PayrollRow] = {
        e.id: PayrollRow(
            employee_id=e.id,
            name=labels[e.id],
            vacation_pay_percent=e.vacation_pay_percent,
            student=e.student,
        )
        for e in employees.values()
    }
    # Hours-of-rest checks look across neighbouring shifts; skip them in the
    # nested holiday-pay windows, which only need the money.
    rest_reasons = _rest_period_reasons(start, end, settings) if _depth == 0 else {}

    wsw = settings.overtime.week_start_weekday
    weeks = repo.shifts_of_weeks(_week_keys_for_range(start, end, wsw), wsw)
    everything = [s for shifts in weeks.values() for s in shifts] if _depth == 0 else []
    short_ids, part_of = short_shift_ids(everything), _split_shift_ids(everything)
    for week_start, week_shifts in weeks.items():
        overrides = repo.load_adjustments(week_start)
        for shift in week_shifts:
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
                    week_start=shift_week, shift_id=shift.id, week_key=week_start,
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

            deduct = _break_minutes_for_shift(
                duration, shift.id, overrides, settings, breaks.taken_minutes(shift)
            )
            adjusted = max(0.0, duration - deduct / 60.0)

            rate = shift.hourly_rate if shift.hourly_rate is not None else 0.0
            ws = pay_week_start_for(ci, pw_day, pw_time)

            # Flags that need the operator's eye — counted here so the payroll
            # preview and CSV warn even when the Shifts page wasn't visited:
            # an uncorrected auto-clockout (bogus ~24h end time), a shift the
            # ESA three-hour rule may top up, pay below the minimum wage in
            # effect that day, and the ESA hours-of-rest rules.
            reasons: list[str] = []
            if shift.auto_clocked_out:
                row.auto_clocked_out_count += 1
                reasons.append("Auto clock-out")
            if shift.id in short_ids:
                row.short_shift_count += 1
                reasons.append("Under 3h")
            # A $0 rate means "not entered yet", not underpaid — don't flag it.
            if rate > 0:
                minimum = settings.min_wage.rate_on(ci.date(), student=row.student)
                if rate < minimum:
                    row.below_min_wage = True
                    row.below_min_wage_count += 1
                    reasons.append(f"Below min wage (${minimum:.2f})")
                if row.student and rate < settings.min_wage.rate_on(ci.date()):
                    row._student_rate_weeks.add(ws)
            if shift.id in rest_reasons:
                row.rest_period_count += 1
                reasons.extend(rest_reasons[shift.id])
            if reasons:
                row.flagged_shifts.append(FlaggedShift(
                    reasons=reasons,
                    role_title=role_title, department=department,
                    clock_in=shift.clock_in, clock_out=shift.clock_out,
                    hours=round(duration, 2), week_start=shift_week,
                    shift_id=shift.id, week_key=week_start,
                ))

            # Paid hours on a public holiday (the unpaid break is shared out
            # in proportion) go to premium pay, outside the overtime count.
            co = parse_iso(shift.clock_out)
            holiday_paid = 0.0
            if holiday_dates and duration > 0:
                holiday_paid = adjusted * _holiday_overlap_hours(ci, co, holiday_dates) / duration
            regular_paid = adjusted - holiday_paid

            row.shift_details.append(ShiftDetail(
                date=ci.date().isoformat(), clock_in=ci.strftime("%H:%M"),
                clock_out=_clock_out_label(ci, co),
                role_title=role_title, department=department,
                raw_hours=round(duration, 2), break_minutes=deduct,
                paid_hours=round(adjusted, 2), rate=rate,
                flags="; ".join(reasons),
                holiday_hours=round(holiday_paid, 2),
                part_of=part_of.get(shift.id, shift.id),
            ))

            row._week_hours[ws] = row._week_hours.get(ws, 0.0) + adjusted
            role_weeks = row._role_week_hours.setdefault((role_title, department), {})
            role_weeks[ws] = role_weeks.get(ws, 0.0) + adjusted
            row._week_shifts.setdefault(ws, []).append(
                (ci, regular_paid, rate, role_title, department)
            )
            if holiday_paid > 0:
                row._premium_items.append((holiday_paid, rate, role_title, department))

    # Fixed hours of salaried employees, for each pay week starting in the range.
    week = pay_week_start_for(start, pw_day, pw_time)
    if week < start:
        week += timedelta(days=7)
    while week < end:
        for e in employees.values():
            for f in salaried.in_effect(e, week.date()):
                rows[e.id]._fixed.setdefault(week, []).append(f)
                rows[e.id]._week_shifts.setdefault(week, [])
        week += timedelta(days=7)

    # Public holiday pay for each holiday whose pay week starts in the range
    # (same anchor as compute_holiday_pay), for every eligible employee.
    if hp.enabled and _depth < _MAX_HOLIDAY_DEPTH:
        for hday, hname in holidays_in_period(start, end, settings):
            for h in _holiday_pay_due(hday, _depth + 1)[0]:
                if h.holiday_pay <= 0:
                    continue
                row = rows.get(h.employee_id)
                if row is None:
                    row = rows[h.employee_id] = PayrollRow(
                        employee_id=h.employee_id, name=h.name)
                row.holiday_details.append((hname, hday, h.holiday_pay))

    ot = settings.overtime
    ot_multiplier = _dec(ot.multiplier)
    for row in rows.values():
        for ws, fixed in row._fixed.items():     # in week order
            worked = row._week_hours.get(ws, 0.0)
            if worked:
                row.fixed_and_shifts.append((f"{ws:%b} {ws.day}", round(worked, 2)))
            row._week_hours[ws] = worked + sum(f.hours for f in fixed)
        row.weekly_hours = _weekly_hours(row._week_hours)
        # Weeks iterate as an unordered set; sort the timesheet chronologically.
        row.shift_details.sort(key=lambda d: (d.date, d.clock_in))
        row.flagged_shifts.sort(key=lambda fs: fs.clock_in)
        row.student_over_hours_weeks = [
            f"{ws:%b} {ws.day}" for ws in sorted(row._student_rate_weeks)
            if row._week_hours.get(ws, 0.0) > STUDENT_WEEKLY_HOURS
        ]
        emp = employees.get(row.employee_id)
        if not (emp and emp.excess_hours_agreement):
            row.excess_hours_weeks = [f"{ws:%b} {ws.day}" for ws, h in sorted(row._week_hours.items())
                                      if h > ESA_WEEKLY_HOURS + 0.005]

        # Money accumulates in Decimal; only the final row fields are floats.
        reg_pay = Decimal(0)
        ot_pay = Decimal(0)
        # (role_title, department) -> [regular, overtime, holiday hours,
        #                              regular, overtime, holiday pay (Decimal), rates]
        role_acc: dict[tuple[str, str], list] = {}
        fixed_by_role: dict[tuple[str, str], float] = {}

        for ws, items in row._week_shifts.items():
            running = 0.0
            for f in row._fixed.get(ws, []):
                running += f.hours
                key, pay = (f.role_title, f.department), _dec(f.hours) * _dec(f.hourly_rate)
                row.regular_hours += f.hours
                reg_pay += pay
                acc = role_acc.setdefault(key, _new_role_acc())
                acc[0] += f.hours
                acc[3] += pay
                acc[6].add(f.hourly_rate)
                fixed_by_role[key] = fixed_by_role.get(key, 0.0) + f.hours
                row.fixed_weeks.append(FixedWeek(
                    week_start=ws, role_title=f.role_title, department=f.department,
                    hours=f.hours, rate=f.hourly_rate, pay=_money(pay)))
                if 0 < f.hourly_rate < settings.min_wage.rate_on(ws.date(), student=row.student):
                    row.below_min_wage = True
                    row.below_min_wage_count += 1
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

                acc = role_acc.setdefault((role_title, department), _new_role_acc())
                acc[0] += reg_h
                acc[1] += ot_h
                acc[3] += shift_reg_pay
                acc[4] += shift_ot_pay
                acc[6].add(rate)

        row.fixed_weeks.sort(key=lambda w: (w.week_start, w.department.lower(), w.role_title.lower()))

        premium_mult = _dec(hp.premium_multiplier)
        premium_pay = Decimal(0)
        for hrs, rate, role_title, department in row._premium_items:
            pay = _dec(hrs) * _dec(rate) * premium_mult
            row.premium_hours += hrs
            premium_pay += pay
            acc = role_acc.setdefault((role_title, department), _new_role_acc())
            acc[2] += hrs
            acc[5] += pay
        holiday_pay = sum((_dec(a) for _, _, a in row.holiday_details), Decimal(0))

        row.role_pay = sorted(
            (
                # Total from the rounded parts, so every report adds across.
                RolePay(role_title=k[0], department=k[1],
                        hours=round(sum(round(h, 2) for h in v[:3]), 2), pay=_money(v[3] + v[4] + v[5]),
                        regular_hours=round(v[0], 2), overtime_hours=round(v[1], 2),
                        premium_hours=round(v[2], 2),
                        regular_pay=_money(v[3]), overtime_pay=_money(v[4]),
                        premium_pay=_money(v[5]), rates=sorted(v[6]),
                        fixed_hours=round(fixed_by_role.get(k, 0.0), 2),
                        weekly_hours=_weekly_hours(row._role_week_hours.get(k, {})))
                for k, v in role_acc.items()
            ),
            key=lambda rp: (rp.department.lower(), rp.role_title.lower()),
        )

        # Vacation pay is owed on all wages: overtime, premium and holiday pay too.
        total = reg_pay + ot_pay + premium_pay + holiday_pay
        vacation = total * _dec(row.vacation_pay_percent) / Decimal(100)

        row.regular_hours = round(row.regular_hours, 2)
        row.overtime_hours = round(row.overtime_hours, 2)
        row.regular_pay = _money(reg_pay)
        row.overtime_pay = _money(ot_pay)
        row.premium_hours = round(row.premium_hours, 2)
        row.premium_pay = _money(premium_pay)
        row.holiday_pay = _money(holiday_pay)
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
    employee_id: str
    name: str
    regular_wages: float       # regular (non-OT) wages in the 4 prior pay weeks
    overtime_pay: float        # OT pay in the window — not "regular wages", but vacation is paid on it
    vacation_pay: float        # vacation pay payable on ALL wages in the window (incl. overtime)
    holiday_pay: float         # (regular_wages + vacation_pay) / 20
    open_shift_count: int      # open shifts in the window — wages under-counted
    # The same formula in hours, for paying holiday pay as hours at the
    # employee's rate (Holiday pay page, hours view):
    regular_hours: float = 0.0          # regular (non-OT) hours in the window
    overtime_hours: float = 0.0         # OT hours — not counted, like OT pay
    vacation_pay_percent: float = 0.0
    holiday_hours: float = 0.0          # regular_hours / 20
    holiday_hours_with_vacation: float = 0.0  # regular_hours x (1 + vacation %) / 20
    auto_closed_count: int = 0  # auto clock-outs in the window — verify those times
    zero_rate_hours: float = 0.0  # hours recorded at $0/h (missing pay rate) — wages under-counted
    # Earlier public holidays in the window this person worked:
    # (holiday name, date, hours, wages). If those hours were paid at premium
    # pay (1.5x), the ESA excludes them from regular wages.
    worked_holidays: list[tuple[str, date, float, float]] = field(default_factory=list)
    role_pay: list[RolePay] = field(default_factory=list)   # the window's, by position


def compute_holiday_pay(holiday: date, _depth: int = 0) -> tuple[list[HolidayPayRow], datetime, datetime]:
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

    With the holiday policy on, hours worked on an earlier public holiday in
    the window were paid at premium pay, so compute_payroll already keeps them
    (and that holiday's pay) out of regular wages. With it off they're flagged
    instead. Eligibility (the "last and first" rule) isn't computed — the
    operator marks exceptions on the Holiday pay page. Salaried employees
    aren't listed: see holiday_in_salary.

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

    in_salary = _holiday_in_salary(holiday_week_start.date())
    rows = []
    for r in compute_payroll(start, end, _depth):
        if r.employee_id in in_salary or not (r.shift_details or r.fixed_weeks):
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
            employee_id=r.employee_id,
            name=r.name,
            regular_wages=r.regular_pay,
            overtime_pay=r.overtime_pay,
            vacation_pay=r.vacation_pay,
            holiday_pay=_money((reg + vac) / Decimal(20)),
            regular_hours=r.regular_hours,
            overtime_hours=r.overtime_hours,
            vacation_pay_percent=r.vacation_pay_percent,
            holiday_hours=_money(_dec(r.regular_hours) / Decimal(20)),
            holiday_hours_with_vacation=_money(
                _dec(r.regular_hours) * (1 + _dec(r.vacation_pay_percent) / Decimal(100))
                / Decimal(20)),
            open_shift_count=r.open_shift_count,
            auto_closed_count=r.auto_clocked_out_count,
            zero_rate_hours=round(sum(d.paid_hours for d in r.shift_details
                                      if d.paid_hours is not None and d.rate == 0)
                                  + sum(w.hours for w in r.fixed_weeks if w.rate == 0), 2),
            worked_holidays=[(in_window[day], day, round(h, 2), _money(_dec(w)))
                             for day, (h, w) in sorted(worked.items())],
            role_pay=r.role_pay,
        ))
    return rows, start, end


def _holiday_in_salary(week: date) -> dict[str, str]:
    """Employee id -> name of the salaried ones whose fixed hours pay the pay
    week starting on ``week``: they get those hours whether they work a public
    holiday in it or not, so it's paid already."""
    employees = repo.load_employees()
    labels = repo.display_names(employees)
    return {e.id: labels[e.id] for e in employees if salaried.in_effect(e, week)}


def holiday_in_salary(holiday: date) -> list[str]:
    """Names of the salaried employees whose fixed hours cover ``holiday``."""
    pw = repo.load_settings().pay_week
    t = parse_hhmm(pw.start_time)
    week = pay_week_start_for(datetime.combine(holiday, t), pw.weekday, t).date()
    return sorted(_holiday_in_salary(week).values(), key=str.lower)


def _holiday_pay_due(holiday: date, _depth: int) -> tuple[
        list[HolidayPayRow], list[HolidayPayRow], datetime, datetime]:
    """compute_holiday_pay as payroll pays it: (eligible, marked not eligible
    on the Holiday pay page, window start, window end)."""
    found, start, end = compute_holiday_pay(holiday, _depth)
    out = repo.load_holiday_ineligible(holiday)
    return ([h for h in found if h.employee_id not in out],
            [h for h in found if h.employee_id in out], start, end)


# Flag reasons that give away pay (a rate below the minimum wage).
_PAY_REASON_PREFIX = "Below min wage"


def position_to_dict(rp: RolePay, show_pay: bool = True) -> dict:
    """One role's line for the interactive preview. ``show_pay`` False (a
    manager) leaves out the rates and dollar amounts."""
    out = {
        "role_title": rp.role_title,
        "department": rp.department,
        "regular_hours": rp.regular_hours,
        "premium_hours": rp.premium_hours,
        "overtime_hours": rp.overtime_hours,
        "hours": rp.hours,
        "fixed_hours": rp.fixed_hours,
    }
    if show_pay:
        out |= {
            "regular_pay": rp.regular_pay, "overtime_pay": rp.overtime_pay,
            "premium_pay": rp.premium_pay, "pay": rp.pay,
            "rates": [x for x in rp.rates if x > 0],   # $0 means "not entered yet"
        }
    return out


def _positions_dict(r: PayrollRow, show_pay: bool) -> dict:
    """The preview's per-position lines for one employee, and what goes with
    them on the employee's own line."""
    positions = r.positions
    return {
        "positions": [position_to_dict(rp, show_pay) for rp in positions],
        "position": ", ".join(rp.role_title for rp in positions),   # for sorting
        "total_hours": round(r.regular_hours + r.overtime_hours + r.premium_hours, 2),
        "fixed_hours": r.fixed_hours,
        "fixed_and_shifts": [f"{h:.2f} h of shifts in the week of {wk} on top of their fixed hours"
                             for wk, h in r.fixed_and_shifts],
    }


def flagged_shifts(r: PayrollRow, show_pay: bool = True) -> list[FlaggedShift]:
    """The shifts behind a row's flags. ``show_pay`` False (a manager) leaves
    out the minimum-wage ones, which give away a rate."""
    if show_pay:
        return r.flagged_shifts
    shown = []
    for fs in r.flagged_shifts:
        reasons = [x for x in fs.reasons if not x.startswith(_PAY_REASON_PREFIX)]
        if reasons:
            shown.append(replace(fs, reasons=reasons))
    return shown


def _flagged_to_dict(fs: FlaggedShift) -> dict:
    return {
        "reasons": fs.reasons,
        "role_title": fs.role_title,
        "department": fs.department,
        "clock_in": fs.clock_in,
        "clock_out": fs.clock_out,
        "hours": fs.hours,
        "week_start": fs.week_key.isoformat(),     # where "Open week" finds it
    }


def row_to_dict(r: PayrollRow, show_pay: bool = True) -> dict:
    """Plain JSON-able view of a payroll row for the interactive preview
    (client-side sorting + the flagged-shift detail popup). ``show_pay``
    False (a manager) leaves out every dollar amount, the vacation %, and the
    minimum-wage flags, which give away a rate."""
    flagged = [_flagged_to_dict(fs) for fs in flagged_shifts(r, show_pay)]
    if not show_pay:
        return {
            "employee_id": r.employee_id,
            "name": r.name,
            **_positions_dict(r, show_pay),
            "regular_hours": r.regular_hours,
            "overtime_hours": r.overtime_hours,
            "premium_hours": r.premium_hours,
            "holiday_details": [n for n, _, _ in r.holiday_details],
            "open_shift_count": r.open_shift_count,
            "auto_clocked_out_count": r.auto_clocked_out_count,
            "short_shift_count": r.short_shift_count,
            "rest_period_count": r.rest_period_count,
            "flag_count": (r.open_shift_count + r.auto_clocked_out_count
                           + r.short_shift_count + r.rest_period_count
                           + len(r.fixed_and_shifts)),
            "flagged_shifts": flagged,
        }
    return {
        "employee_id": r.employee_id,
        "name": r.name,
        **_positions_dict(r, show_pay),
        "regular_hours": r.regular_hours,
        "overtime_hours": r.overtime_hours,
        "regular_pay": r.regular_pay,
        "overtime_pay": r.overtime_pay,
        "premium_hours": r.premium_hours,
        "premium_pay": r.premium_pay,
        "holiday_pay": r.holiday_pay,
        "holiday_total": round(r.premium_pay + r.holiday_pay, 2),
        "holiday_details": [f"{n} ${a:.2f}" for n, _, a in r.holiday_details],
        "total_pay": r.total_pay,
        "vacation_pay": r.vacation_pay,
        "vacation_pay_percent": r.vacation_pay_percent,
        "open_shift_count": r.open_shift_count,
        "auto_clocked_out_count": r.auto_clocked_out_count,
        "short_shift_count": r.short_shift_count,
        "below_min_wage": r.below_min_wage,
        "below_min_wage_count": r.below_min_wage_count,
        "rest_period_count": r.rest_period_count,
        "student": r.student,
        "student_over_hours_weeks": r.student_over_hours_weeks,
        "excess_hours_weeks": r.excess_hours_weeks,
        # Total issues, for sorting the Flags column.
        "flag_count": (r.open_shift_count + r.auto_clocked_out_count
                       + r.short_shift_count + r.below_min_wage_count
                       + r.rest_period_count + len(r.fixed_and_shifts)
                       + len(r.student_over_hours_weeks) + len(r.excess_hours_weeks)),
        "flagged_shifts": flagged,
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
    if r.below_min_wage_count:
        flags.append(f"{r.below_min_wage_count} SHIFT(S) PAID BELOW MIN WAGE")
    if r.rest_period_count:
        flags.append(f"{r.rest_period_count} SHIFT(S) SHORT ON ESA REST TIME")
    for wk in r.student_over_hours_weeks:
        flags.append(f"STUDENT OVER {STUDENT_WEEKLY_HOURS:g}H IN WEEK OF {wk.upper()} - "
                     "GENERAL MIN WAGE APPLIES IN THE SCHOOL YEAR")
    for wk in r.excess_hours_weeks:
        flags.append(f"OVER {ESA_WEEKLY_HOURS:g}H IN WEEK OF {wk.upper()} - "
                     "NEEDS A WRITTEN EXCESS HOURS AGREEMENT")
    for wk, hours in r.fixed_and_shifts:
        flags.append(f"{hours:.2f}H OF SHIFTS IN WEEK OF {wk.upper()} ON TOP OF FIXED HOURS - "
                     "CHECK THEY AREN'T COUNTED TWICE")
    for name, _, amount in r.holiday_details:
        flags.append(f"INCLUDES {name.upper()} HOLIDAY PAY ${amount:.2f}")
    return "; ".join(flags)


_WEEKDAY_NAMES = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday",
                  "Saturday", "Sunday"]


def pay_week_text(settings: Settings) -> str:
    """e.g. "Saturday 6:00 AM"."""
    pw = settings.pay_week
    return f"{_WEEKDAY_NAMES[pw.weekday]} {format_ampm(parse_hhmm(pw.start_time))}"


def _rules_text(settings: Settings, on: date, min_wage: bool = True) -> str:
    """One-line statement of the pay rules in effect, for report headers.
    ``on``: the date whose minimum wage to quote (the range's last day),
    unless ``min_wage`` is False."""
    ot = settings.overtime
    br = settings.break_rules
    mw = settings.min_wage.in_effect(on)
    return (
        f"pay week starts {pay_week_text(settings)}; overtime "
        + (f"{ot.multiplier:g}x after {ot.weekly_threshold:g} h/week"
           if ot.enabled else "off")
        + "; unpaid breaks as recorded"
        + (f", otherwise {br.duration_minutes:g} min over {br.trigger_hours:g} h"
           if br.enabled else "")
        + (f"; minimum wage ${mw.general:.2f} (student ${mw.student:.2f})" if min_wage else "")
        + (f"; public holidays: holiday pay to eligible staff + "
           f"{settings.holiday_pay.premium_multiplier:g}x for hours worked on the day"
           if settings.holiday_pay.enabled else "; public holiday policy off")
    )


def _last_day(start: date, end: date) -> date:
    """The last calendar day a range covers (its end is exclusive)."""
    return (period_bounds(start, end)[1] - timedelta(microseconds=1)).date()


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
class DayShift:
    """One shift in a summary day cell, its pieces (clocked out for a break)
    added up."""
    hours: float | None               # paid hours; None if still open
    holiday_hours: float = 0.0        # the part of them on a public holiday
    part_of: str = ""                 # see ShiftDetail


@dataclass
class WeekGrid:
    """One pay week of one position on the summary: shifts under the pay-week
    day of their clock-in (an overnight shift stays on the day it started)."""
    week_start: datetime | None       # None for a holiday-pay-only row (no shifts)
    days: list[list[DayShift]]        # 7 cells, day 0 = the pay week's first day
    hours: float                      # paid hours in this position that week

    @property
    def label(self) -> str:
        """e.g. "Jun 28"; "—" for a row with no shifts."""
        if self.week_start is None:
            return "—"
        return f"{self.week_start:%b} {self.week_start.day}"


@dataclass
class HoursSplit:
    """Paid hours over the whole range, by how they're paid."""
    regular_hours: float = 0.0
    premium_hours: float = 0.0        # worked on a public holiday
    overtime_hours: float = 0.0

    @property
    def total_hours(self) -> float:
        # From the rounded parts, so the printed columns add across.
        return round(self.regular_hours + self.premium_hours + self.overtime_hours, 2)


@dataclass
class PositionGrid(HoursSplit):
    """One position (role) an employee worked in the range."""
    label: str = "—"                  # "—" for a holiday-pay-only row (no shifts)
    weeks: list[WeekGrid] = field(default_factory=list)   # chronological; at least one


@dataclass
class EmployeeGrid(HoursSplit):
    """One employee on the summary. The split is the employee's own (same
    figures as the CSV), rounded apart from the positions' splits, so it can
    differ from their sum by 0.01."""
    name: str = ""
    positions: list[PositionGrid] = field(default_factory=list)   # by department, title; at least one

    @property
    def line_count(self) -> int:
        """Table rows this employee takes: one per position and week, plus an
        "All positions" line for someone with several."""
        return sum(len(p.weeks) for p in self.positions) + (len(self.positions) > 1)


def _position_grids(row: PayrollRow, pw_day: int, pw_time: time,
                    shared_titles: set[str]) -> list[PositionGrid]:
    """``shared_titles``: position titles used in more than one department,
    which are labelled with theirs to tell them apart."""
    by_role: dict[tuple[str, str], dict[datetime, list[list[DayShift]]]] = {}
    for d in row.shift_details:   # already chronological
        ci = datetime.fromisoformat(f"{d.date}T{d.clock_in}")
        ws = pay_week_start_for(ci, pw_day, pw_time)
        days = by_role.setdefault((d.role_title, d.department), {}).setdefault(
            ws, [[] for _ in range(7)])
        cell = days[(ci - ws).days]
        same = next((sh for sh in cell if d.part_of and sh.part_of == d.part_of
                     and sh.hours is not None), None)
        if same and d.paid_hours is not None:
            same.hours = round(same.hours + d.paid_hours, 2)
            same.holiday_hours = round(same.holiday_hours + d.holiday_hours, 2)
        else:
            cell.append(DayShift(hours=d.paid_hours, holiday_hours=d.holiday_hours,
                                 part_of=d.part_of))
    if not by_role:
        return [PositionGrid(weeks=[WeekGrid(week_start=None, days=[[] for _ in range(7)], hours=0.0)])]

    out = []
    for rp in row.positions:
        title, dept = rp.role_title, rp.department
        if (title, dept) not in by_role:
            continue                      # only fixed hours: see SalariedLine
        weeks = by_role[(title, dept)]
        week_hours = {wh.week_start: wh.hours for wh in rp.weekly_hours}
        out.append(PositionGrid(
            label=f"{title} ({dept})" if title in shared_titles else title,
            weeks=[WeekGrid(week_start=ws, days=days, hours=week_hours.get(ws, 0.0))
                   for ws, days in sorted(weeks.items())],
            regular_hours=round(rp.regular_hours - rp.fixed_hours, 2),
            premium_hours=rp.premium_hours, overtime_hours=rp.overtime_hours,
        ))
    return out


@dataclass
class SalariedLine:
    """A salaried employee's fixed hours on the summary, or one position's."""
    name: str                         # the employee, or the position
    hours: list[float]                # for each of Salaried.weeks
    positions: list["SalariedLine"] = field(default_factory=list)

    @property
    def total_hours(self) -> float:
        return round(sum(self.hours), 2)


@dataclass
class Salaried:
    """The summary's table of fixed weekly hours. Its hours aren't in the
    table of shifts above it."""
    weeks: list[str]                  # the pay weeks in the range: "Dec 13"
    lines: list[SalariedLine]         # by name; at least one
    also_worked: list[str]            # "Jane Doe (8.00 h, week of Dec 13)"

    @property
    def total(self) -> SalariedLine:
        return SalariedLine("Total", [round(sum(c), 2) for c in zip(*(ln.hours for ln in self.lines))])


def _salaried(rows: list[PayrollRow]) -> Salaried | None:
    """None when nobody has fixed hours in the range."""
    weeks = sorted({w.week_start: w.label for r in rows for w in r.fixed_weeks}.items())
    if not weeks:
        return None
    column = {ws: i for i, (ws, _label) in enumerate(weeks)}
    title_depts: dict[str, set[str]] = {}
    for r in rows:
        for w in r.fixed_weeks:
            title_depts.setdefault(w.role_title, set()).add(w.department)
    lines = []
    for r in rows:
        by_role: dict[tuple[str, str], SalariedLine] = {}
        for w in r.fixed_weeks:
            title, dept = w.role_title, w.department
            line = by_role.setdefault((dept.lower(), title.lower()), SalariedLine(
                name=f"{title} ({dept})" if len(title_depts[title]) > 1 else title,
                hours=[0.0] * len(weeks)))
            line.hours[column[w.week_start]] += w.hours
        if by_role:
            positions = [by_role[k] for k in sorted(by_role)]
            lines.append(SalariedLine(
                name=r.name, positions=positions,
                hours=[round(sum(c), 2) for c in zip(*(p.hours for p in positions))]))
    return Salaried(
        weeks=[label for _ws, label in weeks], lines=lines,
        also_worked=[f"{r.name} ({hours:.2f} h, week of {wk})"
                     for r in rows for wk, hours in r.fixed_and_shifts])


@dataclass
class StatPayLine:
    """Public holiday (stat) pay in the range: an employee's, or one of their
    positions' share of it."""
    name: str                         # the employee, or the position
    window_hours: list[float]         # regular hours in each of StatPay.windows
    hours: list[float]                # stat hours for each of StatPay.holidays; 0 = none
    hours_with_vacation: float        # all the holidays' (see HolidayPayRow)
    pay: float
    # For an employee: by position, adding up to the figures above exactly.
    positions: list["StatPayLine"] = field(default_factory=list)

    @property
    def total_hours(self) -> float:
        return round(sum(self.hours), 2)


@dataclass
class StatPay:
    """The summary's last page: public holiday pay for people who are owed it,
    worked that day or not. In hours as well as dollars, so it still says
    something where no pay rates are entered, and by position, since those can
    have different rates."""
    holidays: list[tuple[str, str]]   # ("Christmas Day", "Fri Dec 25")
    windows: list[str]                # the 4 weeks counted: "Nov 22 – Dec 19"
    lines: list[StatPayLine]          # by name; at least one
    not_eligible: list[str]           # "Jane Doe (Christmas Day)"
    in_salary: list[str]              # names whose fixed weekly hours cover it
    no_rate: list[str]                # names with hours in the 4 weeks at $0/h
    open_shifts: list[str]            # names with a shift there not clocked out

    @property
    def total(self) -> StatPayLine:
        return _stat_sum("Total", self.lines)

    @property
    def line_count(self) -> int:
        return sum(len(ln.positions) + (len(ln.positions) > 1) for ln in self.lines)


def _stat_sum(name: str, lines: list[StatPayLine]) -> StatPayLine:
    def sums(columns) -> list[float]:
        return [round(sum(c), 2) for c in zip(*columns)]
    return StatPayLine(
        name=name, window_hours=sums(ln.window_hours for ln in lines),
        hours=sums(ln.hours for ln in lines),
        hours_with_vacation=round(sum(ln.hours_with_vacation for ln in lines), 2),
        pay=_money(sum((_dec(ln.pay) for ln in lines), Decimal(0))))


def _shares(total: float, weights: list[float]) -> list[float]:
    """``total`` split in proportion to ``weights``, to the cent (or 0.01 h),
    the parts adding up to it exactly."""
    whole = sum(weights)
    if not whole:
        return [total] + [0.0] * (len(weights) - 1)
    out, running, given = [], 0.0, 0.0
    for w in weights:
        running += w
        upto = round(total * running / whole, 2)
        out.append(round(upto - given, 2))
        given = upto
    return out


def _stat_pay(start: date, end: date, settings: Settings) -> StatPay | None:
    """None when the holiday policy is off or nobody is owed any. The amounts
    are the ones compute_payroll adds."""
    if not settings.holiday_pay.enabled:
        return None
    holidays, windows, not_eligible, entries = [], [], [], []
    in_salary: set[str] = set()
    for hday, hname in holidays_in_period(start, end, settings):
        due, marked_out, w_start, w_end = _holiday_pay_due(hday, 1)
        not_eligible += [f"{h.name} ({hname})" for h in marked_out]
        in_salary |= set(holiday_in_salary(hday))
        due = [h for h in due if h.holiday_hours_with_vacation or h.holiday_pay]
        if not due:
            continue
        last = w_end - timedelta(days=1)
        window = f"{w_start:%b} {w_start.day} – {last:%b} {last.day}"
        if window not in windows:
            windows.append(window)
        holidays.append((hname, f"{hday:%a %b} {hday.day}"))
        entries += [(len(holidays) - 1, windows.index(window), h) for h in due]
    if not entries:
        return None

    title_depts: dict[str, set[str]] = {}
    for _i, _w, h in entries:
        for rp in h.role_pay:
            title_depts.setdefault(rp.role_title, set()).add(rp.department)

    # employee id -> (name, {(department, position): that position's line})
    people: dict[str, tuple[str, dict[tuple[str, str], StatPayLine]]] = {}
    for i, w, h in entries:
        _name, lines = people.setdefault(h.employee_id, (h.name, {}))
        vacation = h.vacation_pay_percent / 100
        # Only what counts toward it: not a position with just overtime, say.
        roles = [rp for rp in h.role_pay if rp.regular_hours] or h.role_pay[:1]
        by_hours = [rp.regular_hours for rp in roles]
        worked, hours, with_vacation = (_shares(v, by_hours) for v in (
            h.regular_hours, h.holiday_hours, h.holiday_hours_with_vacation))
        pay = _shares(h.holiday_pay, [rp.regular_pay + rp.pay * vacation for rp in roles])
        for k, rp in enumerate(roles):
            title, dept = rp.role_title, rp.department
            line = lines.setdefault((dept.lower(), title.lower()), StatPayLine(
                name=f"{title} ({dept})" if len(title_depts[title]) > 1 else title,
                window_hours=[0.0] * len(windows), hours=[0.0] * len(holidays),
                hours_with_vacation=0.0, pay=0.0))
            line.window_hours[w] = worked[k]    # the same for each holiday with that window
            line.hours[i] = hours[k]
            line.hours_with_vacation = round(line.hours_with_vacation + with_vacation[k], 2)
            line.pay = _money(_dec(line.pay) + _dec(pay[k]))
    out = []
    for name, lines in people.values():
        positions = [lines[key] for key in sorted(lines)]
        line = _stat_sum(name, positions)
        line.positions = positions
        out.append(line)

    def names(pred) -> list[str]:
        return sorted({h.name for _i, _w, h in entries if pred(h)}, key=str.lower)

    return StatPay(
        holidays=holidays, windows=windows, lines=sorted(out, key=lambda ln: ln.name.lower()),
        not_eligible=not_eligible, in_salary=sorted(in_salary, key=str.lower),
        no_rate=names(lambda h: h.zero_rate_hours),
        open_shifts=names(lambda h: h.open_shift_count))


@dataclass
class PayrollSummary:
    """Everything the one-page printable summary shows, pre-totalled so the
    template only formats. Money totals are summed in Decimal from the
    per-employee cent amounts, so they match the CSV's TOTAL row exactly."""
    period_label: str                 # see format_period
    day_count: int                    # length of the range in days (rounded)
    generated: str                    # "YYYY-MM-DD HH:MM"
    rules: str
    rules_without_pay: str            # the same, not quoting the minimum wage
    alignment_note: str | None
    rows: list[PayrollRow]            # employees with anything to pay in range
    grid: list[EmployeeGrid]          # their shifts, by position and pay-week day
    salaried: Salaried | None         # fixed weekly hours; None if there aren't any
    salaried_hours: float
    day_labels: list[str]             # 7 column headers, from the pay week's first day
    multi_week: bool                  # shifts span more than one pay week
    shift_count: int                  # closed (paid) shifts
    regular_hours: float              # of the shifts: not ``salaried_hours``
    overtime_hours: float
    regular_pay: float
    overtime_pay: float
    premium_hours: float              # hours worked on public holidays
    premium_pay: float                # ...paid at the premium rate
    holiday_pay: float                # public holiday pay
    holidays: list[str]               # e.g. ["Thanksgiving Mon Oct 12"]
    total_wages: float
    vacation_pay: float
    total_payable: float
    departments: list[DepartmentTotal]
    department_pay_total: float       # can differ from total_wages by cents (per-role rounding)
    attention: list[str]              # human-readable review items, with names
    stat_pay: StatPay | None          # its own page; None if there isn't any

    @property
    def total_hours(self) -> float:
        return round(self.regular_hours + self.premium_hours + self.overtime_hours
                     + self.salaried_hours, 2)


def build_summary(rows: list[PayrollRow], start: date, end: date,
                  show_pay: bool = True) -> PayrollSummary:
    """Condense computed payroll rows into the one-page summary. ``show_pay``
    False (a manager's hours-only copy) leaves out the review items and the
    department line that only make sense with pay; the template leaves out
    the dollar figures."""
    settings = repo.load_settings()
    active = [r for r in rows if r.has_activity]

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
    holiday_total = dsum(r.holiday_pay for r in active)
    if holiday_total and show_pay:
        # Not tied to a role, so its own line keeps departments summing to wages.
        departments.append(DepartmentTotal(
            department="Public holiday pay", hours=0.0, pay=_money(holiday_total)))

    def names(pred) -> list[str]:
        return [r.name for r in active if pred(r)]

    attention: list[str] = []
    for label, who in (
        ("Open shift(s) excluded from pay", names(lambda r: r.open_shift_count)),
        ("Auto-closed shift(s) — verify times", names(lambda r: r.auto_clocked_out_count)),
        (f"Shift(s) under {SHORT_SHIFT_HOURS:g}h — 3-hour rule may apply",
         names(lambda r: r.short_shift_count)),
        ("Shift(s) paid below the minimum wage",
         names(lambda r: r.below_min_wage) if show_pay else []),
        ("Short on ESA rest time (11h a day / 8h between shifts / 24h a week)",
         names(lambda r: r.rest_period_count)),
    ):
        if who:
            attention.append(f"{label}: {', '.join(who)}")
    for r in active:
        if r.excess_hours_weeks:
            attention.append(
                f"{r.name} worked over {ESA_WEEKLY_HOURS:g}h in the week of "
                f"{', '.join(r.excess_hours_weeks)} with no excess hours agreement on file")
    for r in active if show_pay else []:
        if r.student_over_hours_weeks:
            attention.append(
                f"{r.name} (student) worked over {STUDENT_WEEKLY_HOURS:g}h in the week of "
                f"{', '.join(r.student_over_hours_weeks)} — the general minimum wage applies "
                "during the school year")

    pw_day, pw_time = settings.pay_week.weekday, parse_hhmm(settings.pay_week.start_time)
    title_depts: dict[str, set[str]] = {}
    for r in active:
        for d in r.shift_details:
            title_depts.setdefault(d.role_title, set()).add(d.department)
    shared_titles = {t for t, depts in title_depts.items() if len(depts) > 1}
    grid = [
        EmployeeGrid(name=r.name, positions=_position_grids(r, pw_day, pw_time, shared_titles),
                     regular_hours=round(r.regular_hours - r.fixed_hours, 2),
                     premium_hours=r.premium_hours, overtime_hours=r.overtime_hours)
        for r in active if r.shift_details or r.holiday_details
    ]
    fixed = _salaried(active)
    salaried_hours = fixed.total.total_hours if fixed else 0.0
    week_starts = sorted({w.week_start for g in grid for p in g.positions
                          for w in p.weeks if w.week_start})
    weekday_names = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]
    if len(week_starts) == 1:
        # One week: date the headers ("Sun Jun 28") so no Week column is needed.
        day_labels = [f"{d:%a} {d:%b} {d.day}"
                      for d in (week_starts[0] + timedelta(days=i) for i in range(7))]
    else:
        day_labels = [weekday_names[(pw_day + i) % 7] for i in range(7)]

    return PayrollSummary(
        period_label=format_period(start, end),
        day_count=round((period_bounds(start, end)[1] - period_bounds(start, end)[0])
                        / timedelta(days=1)),
        generated=now_local().strftime("%Y-%m-%d %H:%M"),
        rules=_rules_text(settings, _last_day(start, end)),
        rules_without_pay=_rules_text(settings, _last_day(start, end), min_wage=False),
        alignment_note=range_alignment_note(start, end, settings),
        rows=active,
        grid=grid,
        salaried=fixed,
        salaried_hours=salaried_hours,
        day_labels=day_labels,
        multi_week=len(week_starts) > 1,
        shift_count=sum(1 for r in active for d in r.shift_details
                        if d.paid_hours is not None),
        regular_hours=round(sum(r.regular_hours for r in active) - salaried_hours, 2),
        overtime_hours=round(sum(r.overtime_hours for r in active), 2),
        regular_pay=_money(dsum(r.regular_pay for r in active)),
        overtime_pay=_money(dsum(r.overtime_pay for r in active)),
        premium_hours=round(sum(r.premium_hours for r in active), 2),
        premium_pay=_money(dsum(r.premium_pay for r in active)),
        holiday_pay=_money(holiday_total),
        holidays=[f"{n} {d:%a %b} {d.day}" for d, n in holidays_in_period(start, end, settings)]
                 if settings.holiday_pay.enabled else [],
        total_wages=_money(wages),
        vacation_pay=_money(vacation),
        total_payable=_money(wages + vacation),
        departments=departments,
        department_pay_total=_money(dsum(d.pay for d in departments)),
        attention=attention,
        stat_pay=_stat_pay(start, end, settings),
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
    writer.writerow(["Rules: " + _rules_text(settings, _last_day(start, end))])
    note = range_alignment_note(start, end, settings)
    if note:
        writer.writerow([f"WARNING: {note}"])
    if settings.holiday_pay.enabled:
        for hday, hname in holidays_in_period(start, end, settings):
            writer.writerow([
                f"Public holiday: {hname} {hday:%a %b} {hday.day} — holiday pay to eligible "
                f"staff; hours worked that day at {settings.holiday_pay.premium_multiplier:g}x"])
    writer.writerow([])

    # Only employees who worked (or have an open shift) in the range, or are
    # owed holiday pay — an all-zero row per inactive employee is just noise.
    # Matches the printable summary.
    rows = [r for r in rows if r.has_activity]

    # --- Main per-employee summary -------------------------------------------
    writer.writerow([
        "Employee", "Regular Hours", "Overtime Hours", "Holiday Hours", "Total Hours",
        "Regular Pay", "Overtime Pay", "Holiday Premium Pay", "Public Holiday Pay", "Total Wages",
        "Vacation Pay %", "Vacation Pay", "Total Payable", "Shifts", "Flags",
    ])
    tot_reg_h = tot_ot_h = tot_hol_h = tot_reg_p = tot_ot_p = tot_prem = tot_hol = 0.0
    tot_wages = tot_vac = tot_shifts = 0.0
    for r in rows:
        total_hours = r.regular_hours + r.overtime_hours + r.premium_hours
        total_payable = r.total_pay + r.vacation_pay
        n_shifts = sum(1 for d in r.shift_details if d.paid_hours is not None)
        tot_reg_h += r.regular_hours
        tot_ot_h += r.overtime_hours
        tot_hol_h += r.premium_hours
        tot_reg_p += r.regular_pay
        tot_ot_p += r.overtime_pay
        tot_prem += r.premium_pay
        tot_hol += r.holiday_pay
        tot_wages += r.total_pay
        tot_vac += r.vacation_pay
        tot_shifts += n_shifts
        writer.writerow([
            r.name,
            f"{r.regular_hours:.2f}",
            f"{r.overtime_hours:.2f}",
            f"{r.premium_hours:.2f}",
            f"{total_hours:.2f}",
            f"{r.regular_pay:.2f}",
            f"{r.overtime_pay:.2f}",
            f"{r.premium_pay:.2f}",
            f"{r.holiday_pay:.2f}",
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
        f"{tot_reg_h:.2f}", f"{tot_ot_h:.2f}", f"{tot_hol_h:.2f}",
        f"{tot_reg_h + tot_ot_h + tot_hol_h:.2f}",
        f"{tot_reg_p:.2f}", f"{tot_ot_p:.2f}", f"{tot_prem:.2f}", f"{tot_hol:.2f}",
        f"{tot_wages:.2f}",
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
    writer.writerow(["Employee", "Department", "Role", "Regular Hours", "Overtime Hours",
                     "Holiday Hours", "Total Hours", "Pay"])
    for r in rows:
        for rp in r.role_pay:
            writer.writerow([
                r.name, rp.department, rp.role_title,
                f"{rp.regular_hours:.2f}", f"{rp.overtime_hours:.2f}",
                f"{rp.premium_hours:.2f}", f"{rp.hours:.2f}", f"{rp.pay:.2f}",
            ])

    if any(r.fixed_weeks for r in rows):
        writer.writerow([])
        writer.writerow(["Salaried employees (fixed weekly hours, included in the regular hours above)"])
        writer.writerow(["Employee", "Department", "Role", "Pay week starting", "Hours", "Rate", "Pay"])
        for r in rows:
            for w in r.fixed_weeks:
                writer.writerow([
                    r.name, w.department, w.role_title,
                    WeeklyHours(w.week_start, w.hours).label, f"{w.hours:.2f}",
                    f"{w.rate:.2f}", f"{w.pay:.2f}",
                ])

    # --- Itemized timesheet: every shift, to verify the totals ---------------
    writer.writerow([])
    writer.writerow(["Itemized shifts"])
    writer.writerow([
        "Employee", "Date", "Clock in", "Clock out", "Department", "Role",
        "Raw Hours", "Break (min)", "Paid Hours", "Holiday Hours", "Rate", "Flags",
    ])
    for r in rows:
        for d in r.shift_details:
            writer.writerow([
                r.name, d.date, d.clock_in, d.clock_out or "—",
                d.department, d.role_title,
                f"{d.raw_hours:.2f}" if d.raw_hours is not None else "—",
                d.break_minutes,
                f"{d.paid_hours:.2f}" if d.paid_hours is not None else "—",
                f"{d.holiday_hours:.2f}",
                f"{d.rate:.2f}",
                d.flags,
            ])

    writer.writerow([])
    writer.writerow([
        "These are configurable estimates, not legal or payroll advice. "
        "Verify against the current Ontario Employment Standards Act."
    ])
    return buf.getvalue()
