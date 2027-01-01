"""
Open hours: the regular week, seasons, and the dates with hours of their own
(public holidays and special dates). The rules are app/schedule_setup.py's.

They lay out the schedule and its staffing needs. Clocking and payroll don't
use them.
"""

from __future__ import annotations

from datetime import date
from typing import Annotated, Literal, Optional

from fastapi import Depends, Path, Query, Request
from pydantic import Field, RootModel, SkipValidation

from .. import repo, schedule_setup, versions
from ..checks import Invalid
from ..models import OpenHoursDay, OpenHoursSettings, Season
from ..schedule_setup import DateSetting
from ..timeutil import now_local
from . import edits, idempotency
from .admin import refused, rules
from .auth import Staff
from .errors import ApiError
from .route import api_router
from .schedule_schemas import OpenDay
from .schemas import AnyDay, ApiModel, ClockTime, Month

router = api_router(prefix="/admin/schedule/hours")

MonthAsked = Annotated[Optional[Month], Query(
    description="The month on the calendar; this month unless given.")]
YearAsked = Annotated[Optional[int], Query(
    ge=2000, le=2199, description="The year ``dates`` is for; the month's unless given.")]
TheDate = Annotated[AnyDay, Path(alias="date")]


# --- The shapes ---------------------------------------------------------------------

class WeekdayHours(ApiModel):
    """A day's hours; both null is closed. A close at or before the open is
    the next morning."""
    open: Optional[ClockTime] = None
    close: Optional[ClockTime] = None


class RegularWeekForm(ApiModel):
    # 7, Monday first whatever day weeks start on.
    days: list[WeekdayHours]


class RegularWeek(RegularWeekForm):
    version: str


class RegularWeekChanges(RegularWeek):
    model_config = edits.only_required("version", "days")


class RegularWeekPatch(RootModel):
    # Merged into the record before it's checked (see edits.patched), so only
    # the schema says what's in it.
    root: Annotated[RegularWeekChanges, SkipValidation]


class SeasonForm(ApiModel):
    name: str
    start: date
    # Its last day.
    end: date
    # As in the regular week, which they replace.
    days: list[WeekdayHours]


class SeasonAnswer(SeasonForm):
    id: str
    version: str


class SeasonChanges(SeasonForm):
    """The version, and the fields that change. ``days`` is replaced whole."""
    model_config = edits.only_required("version")
    version: str


class SeasonPatch(RootModel):
    root: Annotated[SeasonChanges, SkipValidation]


class DateHoursForm(ApiModel):
    # A public holiday has its own name; any other date needs one.
    name: str
    # "normal": the hours it would have anyway. "closed": nobody is needed.
    mode: Literal["normal", "closed", "custom"]
    # Only used for "custom"; null otherwise.
    open: Optional[ClockTime]
    close: Optional[ClockTime]
    # The weekday (Monday 0) whose staffing needs it has. Null: its own.
    staff_like: Optional[int] = Field(ge=0, le=6)


class DateHours(DateHoursForm):
    """A date's own hours, as they're edited."""
    date: date
    # Send it to change the hours, whether any are set yet or not.
    version: str
    # False: nothing is set, and it has its normal hours.
    saved: bool
    # The public holiday on it.
    holiday: Optional[str]
    # Custom hours as "10a–4p"; empty otherwise.
    hours_label: str
    # What it has without its own hours: what "custom" starts from.
    normal: WeekdayHours
    normal_label: str


class DateHoursChanges(DateHoursForm):
    """The version, and the fields that change."""
    model_config = edits.only_required("version")
    version: str


class DateHoursPatch(RootModel):
    root: Annotated[DateHoursChanges, SkipValidation]


class CalendarDay(OpenDay):
    # Its own hours, to edit.
    setting: DateHours


class HoursScreen(ApiModel):
    month: Month
    prev: Month
    next: Month
    this_month: Month
    # Whole weeks, so with a few days of the months around it.
    days: list[CalendarDay]
    regular: RegularWeek
    # By their start. Where two overlap, the one that starts later counts.
    seasons: list[SeasonAnswer]
    year: int
    # The year's public holidays and special dates.
    dates: list[DateHours]


class SeasonId(ApiModel):
    id: str


class SeasonDeleted(ApiModel):
    result: SeasonId
    message: str
    view: HoursScreen


class DateCleared(ApiModel):
    date: date


class DateHoursDeleted(ApiModel):
    result: DateCleared
    message: str
    view: HoursScreen


# --- Building them --------------------------------------------------------------------

def _day(d: OpenHoursDay) -> WeekdayHours:
    return WeekdayHours(open=d.open or None, close=d.close or None)


def _regular(week: OpenHoursSettings) -> RegularWeek:
    return RegularWeek(version=versions.of(week), days=[_day(d) for d in week.days])


def _season_form(s: Season) -> dict:
    return dict(name=s.name, start=s.start, end=s.end, days=[_day(d) for d in s.days])


def _season(s: Season) -> SeasonAnswer:
    return SeasonAnswer(id=s.id, version=versions.of(s), **_season_form(s))


def _form(s: DateSetting) -> dict:
    e = s.now
    return dict(name=s.name, mode=e.mode, open=e.open or None, close=e.close or None,
                staff_like=e.staff_like)


def _date(s: DateSetting) -> DateHours:
    return DateHours(**_form(s), date=s.day, version=versions.of(s.entry),
                     saved=s.entry is not None, holiday=s.holiday, hours_label=s.hours_label,
                     normal=_day(s.normal), normal_label=s.normal_label)


def _screen(month: Optional[date], year: Optional[int]) -> HoursScreen:
    this_month = now_local().date().replace(day=1)
    first = month or this_month
    page = schedule_setup.hours_page(first, year or first.year, repo.load_settings())
    return HoursScreen(
        month=page.first, prev=page.prev, next=page.next, this_month=this_month,
        days=[CalendarDay(
            date=dh.day, open_label=dh.label, open=dh.open, close=dh.close, hours_kind=dh.kind,
            hours_source=dh.source, staffed_like=dh.staff_like, holiday=dh.holiday,
            setting=_date(s)) for dh, s in page.calendar],
        regular=_regular(page.regular), seasons=[_season(s) for s in page.seasons],
        year=page.year, dates=[_date(s) for _row, s in page.dates])


@router.get("", operation_id="admin_hours", responses=refused())
def read(role: Staff, month: MonthAsked = None, year: YearAsked = None) -> HoursScreen:
    return _screen(month, year)


# --- The regular week and seasons ------------------------------------------------------

def _days(days: list[WeekdayHours], why: str) -> list[OpenHoursDay]:
    if len(days) != 7:
        raise Invalid({"days": "Send 7 days, Monday first."})
    return schedule_setup.open_days([(d.open or "", d.close or "") for d in days], why)


@router.patch("/regular", operation_id="admin_hours_regular_update",
              responses=refused("fields", "stale", "version"))
def change_regular(body: RegularWeekPatch, role: Staff) -> RegularWeek:
    """Change the regular week's hours."""
    sent, version = edits.raw(body)
    now = _regular(repo.load_settings().open_hours)
    edits.check_version(version, now.version, "The regular week",
                        lambda: now.model_dump(mode="json"))
    form = edits.patched(RegularWeekForm, RegularWeekForm(days=now.days), sent)
    with rules():
        schedule_setup.save_regular(_days(form.days, schedule_setup.REGULAR_DAYS))
    return _regular(repo.load_settings().open_hours)


def _find(season_id: str) -> Season:
    found = schedule_setup.find_season(season_id)
    if found is None:
        raise ApiError(404, "not_found", schedule_setup.SEASON_GONE)
    return found


def _check(version: Optional[str], s: Season) -> None:
    edits.check_version(version, versions.of(s), f'The season "{s.name}"',
                        lambda: _season(s).model_dump(mode="json"))


def _save_season(season_id: str, form: SeasonForm) -> SeasonAnswer:
    with rules():
        made = schedule_setup.season(season_id, form.name, form.start.isoformat(),
                                     form.end.isoformat(),
                                     _days(form.days, schedule_setup.SEASON_DATES))
        schedule_setup.save_season(made)
    return _season(made)


@router.post("/seasons", operation_id="admin_hours_seasons_add", status_code=201,
             dependencies=[Depends(idempotency.once)], responses=refused("validation"))
def add_season(body: SeasonForm, role: Staff) -> SeasonAnswer:
    """Add a season: hours instead of the regular week's between two dates."""
    return _save_season(repo.new_id(), body)


@router.patch("/seasons/{season_id}", operation_id="admin_hours_seasons_update",
              responses=refused("fields", "not_found", "stale", "version"))
def change_season(season_id: str, body: SeasonPatch, role: Staff) -> SeasonAnswer:
    sent, version = edits.raw(body)
    before = _find(season_id)
    _check(version, before)
    return _save_season(season_id, edits.patched(
        SeasonForm, SeasonForm(**_season_form(before)), sent))


@router.delete("/seasons/{season_id}", operation_id="admin_hours_seasons_delete",
               responses=refused("not_found", "stale", "if_match"))
def delete_season(season_id: str, request: Request, role: Staff, month: MonthAsked = None,
                  year: YearAsked = None) -> SeasonDeleted:
    """Delete a season. Its dates go back to the regular week."""
    _check(edits.if_match(request), _find(season_id))
    message = schedule_setup.delete_season(season_id)
    return SeasonDeleted(result=SeasonId(id=season_id), message=message, view=_screen(month, year))


# --- Holidays and special dates --------------------------------------------------------

def _check_date(version: Optional[str], s: DateSetting) -> None:
    edits.check_version(version, versions.of(s.entry), f"{s.day:%b} {s.day.day}",
                        lambda: _date(s).model_dump(mode="json"))


@router.patch("/dates/{date}", operation_id="admin_hours_dates_update",
              responses=refused("fields", "stale", "version"))
def change_date(on: TheDate, body: DateHoursPatch, role: Staff) -> DateHours:
    """Give a date hours of its own, or change them."""
    sent, version = edits.raw(body)
    before = schedule_setup.date_setting(on)
    _check_date(version, before)
    form = edits.patched(DateHoursForm, DateHoursForm(**_form(before)), sent)
    with rules():
        schedule_setup.save_date(on, schedule_setup.special_day(
            on, form.name, form.mode, form.open or "", form.close or "", form.staff_like))
    return _date(schedule_setup.date_setting(on))


@router.delete("/dates/{date}", operation_id="admin_hours_dates_delete",
               responses=refused("not_found", "stale", "if_match"))
def delete_date(on: TheDate, request: Request, role: Staff, month: MonthAsked = None,
                year: YearAsked = None) -> DateHoursDeleted:
    """Put a date back to its normal hours."""
    before = schedule_setup.date_setting(on)
    if before.entry is None:
        raise ApiError(404, "not_found", schedule_setup.DATE_GONE)
    _check_date(edits.if_match(request), before)
    message = schedule_setup.clear_date(on)
    return DateHoursDeleted(result=DateCleared(date=on), message=message,
                            view=_screen(month, year))
