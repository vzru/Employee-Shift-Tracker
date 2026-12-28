"""
Pydantic data models and default settings.

Storage schemas are deliberately minimal and human-readable:

* employees.json : list[Employee]  -> names AND roles live ONLY here
* shifts.json    : list[Shift]      -> id, employee_id, clock_in, clock_out,
  plus a snapshot of which role was worked (role_id/role_title/department/
  hourly_rate, taken at clock-in) and the computed "hours" once clocked out.
  The snapshot means a later change to a role's rate never rewrites the pay
  history of shifts already worked under the old rate.
* adjustments.json (per week, optional) : per-shift break overrides, keyed by
  shift id. Kept OUT of shifts.json so the shift record stays minimal.
* admin.json     : AdminData (password hash + payroll Settings)
"""

from __future__ import annotations

import re
from datetime import date
from typing import Optional
from pydantic import BaseModel, Field, field_validator, model_validator

_HHMM = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")


# --- Core records ------------------------------------------------------------

class Role(BaseModel):
    """
    A job an employee can work, e.g. "Cashier" in the "Bowling" department at
    $17.60/hr. One employee can hold several roles, possibly in different
    departments, each with its own rate. Chosen at clock-in (see Shift).
    """
    id: str
    title: str                    # e.g. "Cashier", "Bartender", "Maintenance"
    department: str               # e.g. "Bowling", "Restaurant", "Maintenance"
    hourly_rate: float = 0.0      # dollars/hour


class FixedHours(BaseModel):
    """
    Hours paid every pay week to someone who doesn't clock in (a salaried
    employee), from the pay week starting on ``start`` until the same
    position's next entry; 0 hours stops them. The position's name and rate
    are a snapshot, like a shift's. See app/salaried.py.
    """
    id: str
    start: str                    # "YYYY-MM-DD", the first day of a pay week
    hours: float                  # a week
    role_id: str
    role_title: str
    department: str
    hourly_rate: float = 0.0

    @field_validator("start")
    @classmethod
    def _check_start(cls, v: str) -> str:
        return date.fromisoformat(v).isoformat()


class Employee(BaseModel):
    id: str                       # stable opaque id (uuid4 hex, short)
    first_name: str                # stored ONLY in employees.json
    last_name: str                 # stored ONLY in employees.json
    # Optional name the employee goes by; when set it replaces the first name
    # on the kiosk (see short_name). The legal first/last are still kept for
    # records/payroll.
    preferred_name: str = ""
    active: bool = True           # inactive employees hide from the kiosk
    roles: list[Role] = Field(default_factory=list)
    # Vacation pay accrual rate, percent of gross wages. Ontario ESA minimum is
    # 4% (6% once the employee reaches 5 years of service — bump it manually).
    # Shown as its own column in the payroll export ("paid as earned" style).
    vacation_pay_percent: float = 4.0
    # Paid at Ontario's student minimum wage: under 18 and working 28 h/week
    # or less during the school year (any hours on school breaks). Untick at
    # 18. Payroll checks the student rate for them and flags weeks over 28 h.
    student: bool = False
    # Employment details (all optional, "YYYY-MM-DD" dates). The hire date
    # drives the 5-years-of-service reminder (6% vacation pay), the birth date
    # the turning-18 reminder for students, and the last day the final-pay
    # reminder and the scheduler's "after their last day" check.
    hire_date: str = ""
    end_date: str = ""
    birth_date: str = ""
    phone: str = ""
    email: str = ""
    emergency_contact: str = ""
    # A signed agreement to work over 48 hours in a work week (ESA excess
    # hours). Without one, weeks over 48 h are flagged.
    excess_hours_agreement: bool = False
    # Salaried: hours paid each pay week without clocking in (app/salaried.py).
    fixed_hours: list[FixedHours] = Field(default_factory=list)

    @field_validator("hire_date", "end_date", "birth_date")
    @classmethod
    def _check_date(cls, v: str) -> str:
        v = (v or "").strip()
        return date.fromisoformat(v).isoformat() if v else ""

    def on_date(self, field_name: str) -> Optional[date]:
        """``hire_date``/``end_date``/``birth_date`` as a date, or None."""
        v = getattr(self, field_name)
        return date.fromisoformat(v) if v else None

    @property
    def name(self) -> str:
        """Full display name, e.g. for payroll rows, the admin panel, audit."""
        return f"{self.first_name} {self.last_name}".strip()

    @property
    def short_name(self) -> str:
        """First name + last initial for the public kiosk, dropping any middle
        names/initials (which live in first_name, e.g. "Nora M" -> "Nora B.").
        A preferred_name, when set, replaces the derived first name
        ("Ranveer" who goes by "Rob" -> "Rob J."). Falls back gracefully
        when a name part is missing."""
        given = self.preferred_name.strip() or (self.first_name.strip().split() or [""])[0]
        last = self.last_name.strip()
        if given and last:
            return f"{given} {last[0].upper()}."
        return given or last


class ShiftBreak(BaseModel):
    """An unpaid break taken during a shift (see app/breaks.py)."""
    id: str
    start: str                    # ISO 8601 local timestamp string
    minutes: int                  # in steps of 15


class Shift(BaseModel):
    id: str
    employee_id: str
    clock_in: str                 # ISO 8601 local timestamp string
    clock_out: Optional[str] = None  # None => still open (not clocked out)
    # Snapshot of the role worked, taken at clock-in (None for shifts recorded
    # before roles existed). Preserved even if the role is later renamed,
    # moved to another department, deleted, or re-rated.
    role_id: Optional[str] = None
    role_title: Optional[str] = None
    department: Optional[str] = None
    hourly_rate: Optional[float] = None
    # Raw duration in hours (clock_out - clock_in), NOT break-adjusted —
    # matches the admin Shifts page's "Hours" column. Filled in on clock-out
    # and recomputed on any admin edit; None while the shift is still open.
    hours: Optional[float] = None
    # True if this shift was closed by the automatic-clock-out safety net
    # (see repo.auto_close_stale_shifts) rather than a real clock-out — the
    # recorded clock_out is when the app happened to notice, not necessarily
    # when the employee actually left. Flagged in the admin Shifts page.
    auto_clocked_out: bool = False
    # True once someone has changed the shift by hand after it was recorded
    # (its times or its break, on the Shifts or Attendance page). Never
    # cleared: the shift's times are no longer exactly what the clock
    # recorded. Flagged in the admin Shifts page; the audit log keeps the
    # times it had before.
    edited: bool = False
    # Soft delete: a voided shift is KEPT on disk for the historical record but
    # treated as if removed everywhere operational — excluded from payroll and
    # the Shifts-page summary, ignored by clock-state/auto-clockout logic. An
    # admin can un-void it. Preferred over hard deletion so nothing is lost.
    voided: bool = False
    # When this shift last BECAME open: created by a kiosk clock-in, re-opened
    # by the clock-safety undo, or set back to "still open" by an admin. The
    # scheduled auto clock-out only applies closing times after this moment,
    # so a backdated clock-in or a re-open never gets closed at a closing time
    # that had already passed. None (older shifts) means the clock-in time.
    opened_at: Optional[str] = None
    # The iPad and Mac app's punches this shift was clocked in and out by (see
    # app/punches.py), so one sent twice is never applied twice. None for a
    # clock-in or clock-out made any other way.
    in_punch_id: Optional[str] = None
    out_punch_id: Optional[str] = None
    # Breaks taken from the kiosk instead of clocking out. A break can run past
    # the clock-out (clocked out during it): only the part inside counts.
    breaks: list[ShiftBreak] = Field(default_factory=list)


# --- Payroll settings (Ontario) ----------------------------------------------

class BreakSettings(BaseModel):
    enabled: bool = True
    # Unpaid meal break length to deduct, in minutes.
    duration_minutes: int = 30
    # Only deduct when a shift exceeds this many consecutive hours. Ontario ESA
    # entitles a 30-min eating period after no more than 5 consecutive hours.
    trigger_hours: float = 5.0


class OvertimeSettings(BaseModel):
    enabled: bool = True
    multiplier: float = 1.5       # 1.5x regular rate
    weekly_threshold: float = 44.0  # ESA: hours over 44 in a work week
    # Work-week start day, Python weekday convention Monday=0 .. Sunday=6.
    # This is the SINGLE source of truth for "week" everywhere in the app: it
    # drives overtime bucketing, the /data shift storage layout, and the admin
    # Shifts page's week navigation. Default Sunday, matching how this business
    # schedules its work week.
    week_start_weekday: int = 6


class PayWeekSettings(BaseModel):
    """
    The pay week: payroll periods, the weekly overtime threshold, holiday-pay
    windows and the kiosk's "this week" all run from this weekday + time to the
    same moment seven days later (e.g. Saturday 06:00 -> next Saturday 06:00,
    so a Friday-night shift that runs past midnight stays in Friday's week).
    A shift belongs to the pay week of its clock-in.

    Deliberately separate from OvertimeSettings.week_start_weekday, which also
    decides how shift files are bucketed on disk (and so can't change without
    migrating data). Defaults to that weekday at midnight, i.e. identical to the
    behaviour before this setting existed.
    """
    weekday: int = 6               # Monday=0 .. Sunday=6
    start_time: str = "00:00"      # "HH:MM", 24h

    @field_validator("start_time")
    @classmethod
    def _check_time(cls, v: str) -> str:
        if not _HHMM.match(v):
            raise ValueError("start_time must be HH:MM (24h)")
        return v


class HolidayPaySettings(BaseModel):
    """
    Public holiday policy (Ontario ESA "option 2"): every eligible employee
    gets public holiday pay for each holiday in a payroll period, and any hour
    worked on the holiday (its calendar date) is paid at premium pay —
    ``premium_multiplier`` x the shift's rate. Premium-paid hours don't count
    toward the weekly overtime threshold. Eligibility exceptions ("last and
    first" rule) are set per holiday on the Holiday pay page.
    """
    enabled: bool = True
    premium_multiplier: float = 1.5


class MinWageRate(BaseModel):
    """Minimum wages in effect from ``effective`` (YYYY-MM-DD) until the next
    entry's date."""
    effective: str
    general: float
    student: float      # under 18, <= 28 h/week in the school year

    @field_validator("effective")
    @classmethod
    def _check_date(cls, v: str) -> str:
        return date.fromisoformat(v.strip()).isoformat()


# Ontario's published rates; the operator adds new ones in Settings as they're
# announced (each October 1).
ONTARIO_MIN_WAGES = [
    {"effective": "2025-10-01", "general": 17.60, "student": 16.60},
    {"effective": "2026-10-01", "general": 17.95, "student": 16.90},
]


class MinWageSettings(BaseModel):
    """
    Minimum wage history, oldest first. A shift is checked against the rate in
    effect on its date, so a rate increase never re-flags earlier shifts. The
    earliest entry also covers dates before it.
    """
    rates: list[MinWageRate] = Field(
        default_factory=lambda: [MinWageRate(**r) for r in ONTARIO_MIN_WAGES])

    @model_validator(mode="before")
    @classmethod
    def _from_single_rate(cls, data):
        # Settings saved before the history existed held one general "rate".
        # Keep it as the base (student = $1 less, Ontario's usual gap) and add
        # the Oct 1, 2026 increase if that rate predates it.
        if isinstance(data, dict) and "rates" not in data and "rate" in data:
            rate = float(data["rate"])
            rates = [{"effective": "2025-10-01", "general": rate,
                      "student": round(max(0.0, rate - 1.0), 2)}]
            latest = ONTARIO_MIN_WAGES[-1]
            if rate < latest["general"]:
                rates.append(dict(latest))
            data = {"rates": rates}
        return data

    @field_validator("rates")
    @classmethod
    def _sorted_unique(cls, v: list[MinWageRate]) -> list[MinWageRate]:
        if not v:
            raise ValueError("at least one minimum wage rate is required")
        v = sorted(v, key=lambda r: r.effective)
        dates = [r.effective for r in v]
        if len(set(dates)) != len(dates):
            raise ValueError("two minimum wage rates have the same start date")
        return v

    def in_effect(self, on: date) -> MinWageRate:
        """The rates in effect on ``on`` (the earliest entry for older dates)."""
        current = self.rates[0]
        for r in self.rates:
            if r.effective <= on.isoformat():
                current = r
        return current

    def rate_on(self, on: date, student: bool = False) -> float:
        r = self.in_effect(on)
        return r.student if student else r.general


class AutoClockoutSettings(BaseModel):
    enabled: bool = True
    # Safety net for a forgotten clock-out: a shift still open past this many
    # hours gets closed automatically. Checked every minute (app/autoclose.py)
    # and whenever the kiosk or admin panel is loaded (see
    # repo.sweep_and_open_shifts). The recorded clock-out is when the app
    # noticed: within about a minute of the threshold, or later if the app
    # wasn't running then.
    threshold_hours: float = 24.0
    # Scheduled clock-out: per weekday (Monday=0 .. Sunday=6) the time any
    # still-open shift is closed, as "HH:MM" (24h) or "" for none. A time
    # before noon means that night, i.e. the next calendar morning (Friday
    # "01:00" closes at 1 AM Saturday). The recorded clock-out is the
    # scheduled time itself, not when the app noticed. Works alongside the
    # threshold above, which stays as a backstop.
    schedule_enabled: bool = False
    schedule: list[str] = Field(default_factory=lambda: [""] * 7)
    # Instead of the fixed times above, close at each day's closing time from
    # Schedule > Open hours (seasons, holidays and special dates included)
    # plus ``after_close_minutes``. Days with no open hours fall back to the
    # fixed times.
    follow_open_hours: bool = False
    after_close_minutes: int = 60

    @field_validator("schedule")
    @classmethod
    def _check_schedule(cls, v: list[str]) -> list[str]:
        v = (list(v) + [""] * 7)[:7]
        for t in v:
            if t and not _HHMM.match(t):
                raise ValueError("schedule times must be HH:MM (24h) or blank")
        return v


class OpenHoursDay(BaseModel):
    """One weekday's business hours as "HH:MM" (24h). Both blank = closed. A
    close at or before the open time means after midnight (open "11:00",
    close "01:00" closes at 1 AM the next morning)."""
    open: str = ""
    close: str = ""

    @field_validator("open", "close")
    @classmethod
    def _check_time(cls, v: str) -> str:
        v = v.strip()
        if v and not _HHMM.match(v):
            raise ValueError("open hours must be HH:MM (24h) or blank")
        return v

    @model_validator(mode="after")
    def _check_pair(self) -> "OpenHoursDay":
        if bool(self.open) != bool(self.close):
            raise ValueError("give both an open and a close time, or neither (closed)")
        if self.open and self.open == self.close:
            raise ValueError("open and close times can't be the same")
        return self

    @property
    def is_open(self) -> bool:
        return bool(self.open)


class OpenHoursSettings(BaseModel):
    """
    The business's open hours per weekday (Monday=0 .. Sunday=6). The schedule
    pages use them to lay out each day (app/schedule.py); they don't affect
    clocking or payroll. Deliberately separate from AutoClockoutSettings.schedule (when
    still-open shifts are closed), which runs later than closing so closing
    and cleaning staff aren't cut off.
    """
    days: list[OpenHoursDay] = Field(default_factory=lambda: [OpenHoursDay() for _ in range(7)])

    @field_validator("days")
    @classmethod
    def _seven_days(cls, v: list[OpenHoursDay]) -> list[OpenHoursDay]:
        return (list(v) + [OpenHoursDay() for _ in range(7)])[:7]


class ClockSafetySettings(BaseModel):
    """Grace window for correcting kiosk mis-taps. Within ``buffer_minutes`` of
    the relevant event:
      * clocking an employee back IN re-opens the shift they just clocked out
        of (same role) instead of starting a new one — undoes an accidental
        clock-out and continues the original shift.
      * clocking OUT right after clocking in removes the just-opened shift
        entirely — undoes an accidental clock-in so no stray shift is recorded.
    """
    enabled: bool = True
    buffer_minutes: int = 15


class SchedulingSettings(BaseModel):
    """Attendance thresholds (admin only): late after ``late_grace_minutes``,
    a no-show once ``no_show_minutes`` pass with no clock-in, and "stayed
    late" past ``stayed_late_minutes`` after the scheduled end."""
    late_grace_minutes: int = 5
    no_show_minutes: int = 30
    stayed_late_minutes: int = 30


class Settings(BaseModel):
    # Shown in the page header, printouts and the tab title. Lives in the
    # local data only, so the code itself names no business.
    business_name: str = ""
    break_rules: BreakSettings = Field(default_factory=BreakSettings)
    overtime: OvertimeSettings = Field(default_factory=OvertimeSettings)
    min_wage: MinWageSettings = Field(default_factory=MinWageSettings)
    auto_clockout: AutoClockoutSettings = Field(default_factory=AutoClockoutSettings)
    open_hours: OpenHoursSettings = Field(default_factory=OpenHoursSettings)
    clock_safety: ClockSafetySettings = Field(default_factory=ClockSafetySettings)
    pay_week: PayWeekSettings = Field(default_factory=PayWeekSettings)
    holiday_pay: HolidayPaySettings = Field(default_factory=HolidayPaySettings)
    scheduling: SchedulingSettings = Field(default_factory=SchedulingSettings)
    # Master list of departments -> valid role titles within them, maintained
    # in Admin > Settings. Populates the department/title dropdowns when
    # assigning roles to an employee (app/templates/admin_employees.html), so
    # naming stays consistent instead of free text (which would silently
    # create a new/duplicate kiosk department section on any typo).
    role_catalog: dict[str, list[str]] = Field(
        default_factory=lambda: {"General": ["General"]}
    )


    @model_validator(mode="before")
    @classmethod
    def _default_pay_week(cls, data):
        # Settings saved before pay_week existed: start the pay week on the
        # (storage) work-week weekday at midnight, exactly as payroll did then.
        if isinstance(data, dict) and "pay_week" not in data:
            ot = data.get("overtime") or {}
            wsw = ot.get("week_start_weekday", 6) if isinstance(ot, dict) else ot.week_start_weekday
            data = {**data, "pay_week": {"weekday": wsw, "start_time": "00:00"}}
        return data


class AdminData(BaseModel):
    # bcrypt hash of the admin password. None => not configured yet (first run).
    password_hash: Optional[str] = None
    # bcrypt hash of the shared manager password (hours only, no pay). None =>
    # manager access is off. Set by the admin in Settings.
    manager_password_hash: Optional[str] = None
    settings: Settings = Field(default_factory=Settings)


# --- Shift scheduling ---------------------------------------------------------

class ScheduledShift(BaseModel):
    """
    A planned shift (see app/schedule.py) — never pay, only a plan; worked
    shifts in shifts.json stay the record payroll uses. The role is named by
    department + title (as in Settings.role_catalog) rather than an
    employee's role id, so the same slot can be open or move between
    employees who hold that role.
    """
    id: str
    employee_id: Optional[str] = None   # None => open shift (no one assigned)
    department: str
    role_title: str
    start: str                          # ISO 8601 local, like Shift.clock_in
    end: str                            # after start; may be the next morning
    break_minutes: int = 0              # planned unpaid break
    # When the break starts, in minutes after the shift's start (None = not
    # planned yet; see schedule.place_breaks). Relative, so it moves with the
    # shift when it's dragged, copied forward or laid from a template.
    break_at: Optional[int] = None
    note: str = ""
    # Shared by the copies a "repeat weekly" created, so they can be edited or
    # deleted together ("this and following").
    series_id: Optional[str] = None


class ScheduleWeek(BaseModel):
    """One work week's schedule.json: the draft being edited and, once
    published, the frozen copy the kiosk shows (None = never published or
    unpublished). Undo and redo are kept apart (app/schedule_undo.py); the
    "previous_draft" and "previous_label" of older files are ignored, and
    dropped at the week's next save."""
    published_at: Optional[str] = None
    shifts: list[ScheduledShift] = Field(default_factory=list)
    published_shifts: Optional[list[ScheduledShift]] = None
    # The last auto-fill's assignments ({shift_id, employee_id}), so it can
    # be undone.
    last_autofill: list[dict] = Field(default_factory=list)
    # Earlier published versions, newest last (at most PUBLISH_HISTORY).
    history: list[dict] = Field(default_factory=list)   # {published_at, shifts}
    # Why a scheduled shift wasn't worked: shift id -> {reason, note}, reason
    # "sick" or "excused" (see app/attendance.py).
    absences: dict[str, dict] = Field(default_factory=dict)


class TemplateShift(BaseModel):
    """A shift in a week template, by day of the week rather than date."""
    day: int                            # 0 = the week's first day .. 6
    start: str                          # "HH:MM"
    end: str                            # "HH:MM"; at or before start = next day
    department: str
    role_title: str
    employee_id: Optional[str] = None
    break_minutes: int = 0
    break_at: Optional[int] = None      # as ScheduledShift.break_at
    note: str = ""

    @field_validator("start", "end")
    @classmethod
    def _check_time(cls, v: str) -> str:
        if not _HHMM.match(v):
            raise ValueError("template times must be HH:MM (24h)")
        return v


class ScheduleTemplate(BaseModel):
    id: str
    name: str
    shifts: list[TemplateShift] = Field(default_factory=list)


# --- Open hours beyond the regular week (see app/hours.py) --------------------

class Season(BaseModel):
    """Hours that replace the regular week between two dates, inclusive
    (e.g. "Summer", Jun 15 – Sep 7). ``days`` is Monday=0 .. Sunday=6."""
    id: str
    name: str
    start: str                      # YYYY-MM-DD
    end: str                        # YYYY-MM-DD, on or after start
    days: list[OpenHoursDay] = Field(default_factory=lambda: [OpenHoursDay() for _ in range(7)])

    @field_validator("start", "end")
    @classmethod
    def _check_date(cls, v: str) -> str:
        return date.fromisoformat(v.strip()).isoformat()

    @field_validator("days")
    @classmethod
    def _seven_days(cls, v: list[OpenHoursDay]) -> list[OpenHoursDay]:
        return (list(v) + [OpenHoursDay() for _ in range(7)])[:7]

    @model_validator(mode="after")
    def _check_range(self) -> "Season":
        if self.end < self.start:
            raise ValueError("a season can't end before it starts")
        return self


class SpecialDay(BaseModel):
    """One date's hours: a public holiday's setting or a special date of the
    business's own (Dec 24, an event). "normal" keeps the day's usual hours,
    "closed" means nobody is needed, "custom" uses open/close. ``staff_like``
    (Monday=0 .. Sunday=6, None = its own weekday) picks which weekday's
    staffing needs apply."""
    name: str = ""
    mode: str = "normal"
    open: str = ""
    close: str = ""
    staff_like: Optional[int] = None

    @model_validator(mode="after")
    def _check(self) -> "SpecialDay":
        if self.mode not in ("normal", "closed", "custom"):
            raise ValueError("mode must be normal, closed or custom")
        if self.mode == "custom":
            OpenHoursDay(open=self.open, close=self.close)   # same rules as a weekday
            if not self.open:
                raise ValueError("custom hours need an open and a close time")
        else:
            self.open = self.close = ""
        if self.staff_like is not None and not 0 <= self.staff_like <= 6:
            raise ValueError("staff_like must be a weekday 0..6")
        return self


class BusinessHours(BaseModel):
    """business_hours.json: seasons and per-date settings. The regular week
    stays in Settings.open_hours."""
    seasons: list[Season] = Field(default_factory=list)
    dates: dict[str, SpecialDay] = Field(default_factory=dict)   # "YYYY-MM-DD" -> day


# --- Staffing needs (see app/staffing.py) --------------------------------------

# A staffing time: "HH:MM", or "open"/"close" with an optional minute offset
# ("open-30", "close+15"), so a slot follows that day's opening or closing.
_TIME_REF = re.compile(r"^(?:(?:[01]\d|2[0-3]):[0-5]\d|(?:open|close)(?:[+-]\d{1,3})?)$")


class _Need(BaseModel):
    id: str
    department: str
    role_title: str
    start: str
    end: str
    counts: list[int] = Field(default_factory=lambda: [0] * 7)   # Monday=0 .. Sunday=6

    @field_validator("start", "end")
    @classmethod
    def _check_ref(cls, v: str) -> str:
        v = v.strip()
        if not _TIME_REF.match(v):
            raise ValueError('times must be HH:MM, "open" or "close" (optionally +/- minutes)')
        return v

    @field_validator("counts")
    @classmethod
    def _check_counts(cls, v: list[int]) -> list[int]:
        v = (list(v) + [0] * 7)[:7]
        if any(c < 0 or c > 50 for c in v):
            raise ValueError("counts must be between 0 and 50")
        return v


class StaffingSlot(_Need):
    """A standard shift and how many people work it on each weekday, e.g.
    Server 6p–close: 2 on Fri and Sat."""
    note: str = ""


class StaffingMinimum(_Need):
    """At least ``counts[weekday]`` people in this role on shift for the
    whole time range. A check only; it never creates shifts."""


class StaffingPlan(BaseModel):
    slots: list[StaffingSlot] = Field(default_factory=list)
    minimums: list[StaffingMinimum] = Field(default_factory=list)
    # Weekly labour budget per department, compared with the estimated full
    # cost: wages + vacation pay + employer_cost_percent.
    budgets: dict[str, float] = Field(default_factory=dict)
    # Employer costs on top of wages and vacation pay (CPP, EI, EHT...), %.
    employer_cost_percent: float = 0.0


# --- Availability and time off (see app/availability.py) ----------------------

class AvailabilityDay(BaseModel):
    """When an employee can work on one weekday: "any" time, "off" (not
    available), or "between" start and end ("HH:MM"; an end at or before the
    start means after midnight)."""
    mode: str = "any"
    start: str = ""
    end: str = ""

    @model_validator(mode="after")
    def _check(self) -> "AvailabilityDay":
        if self.mode not in ("any", "off", "between"):
            raise ValueError("mode must be any, off or between")
        if self.mode == "between":
            if not (_HHMM.match(self.start) and _HHMM.match(self.end)) or self.start == self.end:
                raise ValueError("give a start and an end time (different times)")
        else:
            self.start = self.end = ""
        return self


class Availability(BaseModel):
    """An employee's usual availability, Monday=0 .. Sunday=6."""
    days: list[AvailabilityDay] = Field(default_factory=lambda: [AvailabilityDay() for _ in range(7)])
    max_hours: Optional[float] = None   # most hours they want in a week
    min_hours: Optional[float] = None   # hours they'd like at least (a target)
    note: str = ""

    @field_validator("days")
    @classmethod
    def _seven_days(cls, v: list[AvailabilityDay]) -> list[AvailabilityDay]:
        return (list(v) + [AvailabilityDay() for _ in range(7)])[:7]


class TimeOff(BaseModel):
    """Time off from ``start`` to ``end`` (dates, inclusive). Optional times
    narrow the first and last day (e.g. leaving at 2 PM)."""
    id: str
    employee_id: str
    start: str                      # YYYY-MM-DD
    end: str                        # YYYY-MM-DD
    start_time: str = ""            # "HH:MM" on the first day, or "" = all day
    end_time: str = ""              # "HH:MM" on the last day, or "" = all day
    reason: str = ""
    status: str = "approved"        # approved | pending | denied
    created_at: str = ""

    @field_validator("start", "end")
    @classmethod
    def _check_date(cls, v: str) -> str:
        return date.fromisoformat(v.strip()).isoformat()

    @model_validator(mode="after")
    def _check(self) -> "TimeOff":
        if self.status not in ("approved", "pending", "denied"):
            raise ValueError("status must be approved, pending or denied")
        for t in (self.start_time, self.end_time):
            if t and not _HHMM.match(t):
                raise ValueError("times must be HH:MM")
        if (self.end, self.end_time or "24:00") <= (self.start, self.start_time or "00:00"):
            raise ValueError("time off must end after it starts")
        return self


# --- Per-shift break override -------------------------------------------------

class BreakOverride(BaseModel):
    """
    Optional manual override for a single shift's unpaid break, stored in the
    week's adjustments.json keyed by shift id. ``minutes`` is the unpaid break to
    deduct for that shift regardless of the automatic trigger rule (0 = the
    employee did not take a break, so deduct nothing).
    """
    minutes: int = 0

