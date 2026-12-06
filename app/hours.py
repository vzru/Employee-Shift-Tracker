"""
The business's open hours for any date: the regular week (Settings.open_hours),
replaced by a season covering the date (business_hours.json), replaced in turn
by that date's own setting — a public holiday or a special date of the
business's own (Dec 24, an event), each "normal", "closed" or "custom" hours.

Open hours lay out the schedule and decide staffing needs (app/staffing.py).
They never affect clocking in or out, or payroll.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Optional

from . import paths, payroll, storage
from .models import BusinessHours, OpenHoursDay, Season, Settings, SpecialDay


def load() -> BusinessHours:
    return BusinessHours(**storage.read_json(paths.business_hours_file(), default={}))


def save(bh: BusinessHours) -> None:
    storage.write_json(paths.business_hours_file(), bh.model_dump())


def _short(dt: datetime) -> str:
    h = dt.hour % 12 or 12
    m = f":{dt.minute:02d}" if dt.minute else ""
    return f"{h}{m}{'a' if dt.hour < 12 else 'p'}"


@dataclass
class DayHours:
    day: date
    open: Optional[datetime]        # None = closed
    close: Optional[datetime]       # after open; may be the next morning
    kind: str                       # "regular", "season", "holiday" or "special"
    source: str                     # "Regular hours", the season's name, or the day's name
    holiday: Optional[str]          # the public holiday on this date, if any
    closed_by_date: bool            # this date is set to Closed: no staffing at all
    staff_like: int                 # weekday (Monday=0) whose staffing needs apply
    # No hours because none were ever entered (blank regular week, no season or
    # date setting), not because the business is closed.
    unset: bool = False

    @property
    def is_open(self) -> bool:
        return self.open is not None

    @property
    def label(self) -> str:
        if self.open:
            return f"{_short(self.open)}–{_short(self.close)}"
        return "Hours not set" if self.unset else "Closed"


def _times(day: date, od: OpenHoursDay) -> tuple[Optional[datetime], Optional[datetime]]:
    if not od.is_open:
        return None, None
    o = datetime.combine(day, datetime.strptime(od.open, "%H:%M").time())
    c = datetime.combine(day, datetime.strptime(od.close, "%H:%M").time())
    if c <= o:
        c += timedelta(days=1)
    return o, c


def hours_label(day: date, od: OpenHoursDay) -> str:
    """"10a–5p" for a day's open/close, or "Closed"."""
    o, c = _times(day, od)
    return f"{_short(o)}–{_short(c)}" if o else "Closed"


def season_for(day: date, bh: BusinessHours) -> Optional[Season]:
    """The season covering ``day``; where seasons overlap, the latest-starting."""
    iso = day.isoformat()
    covering = [s for s in bh.seasons if s.start <= iso <= s.end]
    return max(covering, key=lambda s: s.start) if covering else None


def normal_day(day: date, settings: Settings, bh: BusinessHours) -> OpenHoursDay:
    """A date's hours before any holiday or special-date setting: its
    season's, else the regular week's."""
    season = season_for(day, bh)
    return season.days[day.weekday()] if season else settings.open_hours.days[day.weekday()]


def day_hours(day: date, settings: Settings, bh: Optional[BusinessHours] = None,
              holidays: Optional[dict[date, str]] = None) -> DayHours:
    """Resolve one date's open hours. Pass ``bh``/``holidays`` when resolving
    many days to avoid re-reading files."""
    bh = bh if bh is not None else load()
    if holidays is None:
        holidays = dict(payroll.ontario_public_holidays(day.year))
    holiday = holidays.get(day)
    season = season_for(day, bh)
    base = normal_day(day, settings, bh)
    kind, source = ("season", season.name) if season else ("regular", "Regular hours")
    o, c = _times(day, base)

    entry = bh.dates.get(day.isoformat())
    if holiday:
        kind, source = "holiday", holiday
    staff_like = day.weekday()
    closed_by_date = False
    if entry is not None:
        if entry.name:
            source = entry.name
        if not holiday:
            kind = "special"
        if entry.mode == "closed":
            o = c = None
            closed_by_date = True
        elif entry.mode == "custom":
            o, c = _times(day, OpenHoursDay(open=entry.open, close=entry.close))
        if entry.staff_like is not None:
            staff_like = entry.staff_like
    unset = (o is None and season is None and not closed_by_date
             and not regular_week_set(settings))
    return DayHours(day=day, open=o, close=c, kind=kind, source=source, holiday=holiday,
                    closed_by_date=closed_by_date, staff_like=staff_like, unset=unset)


def regular_week_set(settings: Settings) -> bool:
    """True once any day of the regular week has open hours. Before that,
    days with no hours read "Hours not set" rather than "Closed"."""
    return any(d.is_open for d in settings.open_hours.days)


def days_hours(days: list[date], settings: Settings) -> dict[date, DayHours]:
    """Resolve several dates with one read of business_hours.json."""
    bh = load()
    years = {d.year for d in days}
    holidays = {d: n for y in years for d, n in payroll.ontario_public_holidays(y)}
    return {d: day_hours(d, settings, bh, holidays) for d in days}


@dataclass
class DateRow:
    """A row in the Holidays & special dates list."""
    day: date
    name: str
    holiday: bool                   # an Ontario public holiday (can't be removed)
    entry: SpecialDay               # its setting (mode "normal" if never set)


def date_rows(year: int, bh: BusinessHours) -> list[DateRow]:
    """The year's public holidays plus the business's own special dates."""
    rows = []
    for d, name in payroll.ontario_public_holidays(year):
        entry = bh.dates.get(d.isoformat()) or SpecialDay()
        rows.append(DateRow(day=d, name=entry.name or name, holiday=True, entry=entry))
    holiday_days = {r.day for r in rows}
    for iso, entry in bh.dates.items():
        d = date.fromisoformat(iso)
        if d.year == year and d not in holiday_days:
            rows.append(DateRow(day=d, name=entry.name or "Special date", holiday=False, entry=entry))
    return sorted(rows, key=lambda r: r.day)
