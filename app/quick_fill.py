"""
Quick fill for the shift dialog (GET /admin/schedule/quick-shifts): one click
fills in a shift's role, start, end and break, so adding one is: click the
day, click a quick pick, save. Two kinds of pick, both read-only:

- slots: the date's standard shifts from Staffing needs (app/staffing.py),
  counted against the draft as the week and day pages count them
  (schedule.slot_needs), those still short first, then by start time. For
  a person, only roles they hold; for an open shift, every role.
- recent: the person's own earlier draft shifts: "Same as last Fri" (the
  same weekday a week before) and "Last shift" (their latest in the 4 weeks
  before the date), skipping roles they no longer hold and the shift being
  edited.

Times are "HH:MM" on the shift's date, with an end at or before the start
meaning the next morning, as the dialog reads them. A slot that starts after
midnight (closing up at 1a) carries the date it starts on in ``day``. No pay
in any of it: managers use it too.
"""

from __future__ import annotations

from datetime import date, datetime, time, timedelta
from typing import Optional

from . import repo, schedule
from .models import Employee, ScheduledShift, Settings
from .schedule import short_time
from .schedule_undo import day_label
from .timeutil import parse_iso, week_start_for

# How far back "Last shift" looks.
RECENT_DAYS = 28


def _role_values(settings: Settings, employees: list[Employee]) -> dict[tuple[str, str], str]:
    """(department, title) folded -> the dialog's role value "Department||Title"
    (the role list's own spelling)."""
    return {(d.casefold(), t.casefold()): f"{d}||{t}"
            for d, t in schedule.role_options(settings, employees)}


def _pick(value: str, start: datetime, end: datetime, prefix: str) -> dict:
    """A quick pick, labelled ``prefix`` + "Server 4p–11p"."""
    department, _sep, title = value.partition("||")
    return {"value": value, "department": department, "role_title": title,
            "start": start.strftime("%H:%M"), "end": end.strftime("%H:%M"),
            "label": f"{prefix}{title} {short_time(start)}–{short_time(end)}"}


def _fits_dialog(start: datetime, end: datetime) -> bool:
    """Whether the dialog's start and end ("HH:MM") can say it: more than
    nothing and less than a whole day."""
    return timedelta(0) < end - start < timedelta(days=1)


def slots(day: date, employee: Optional[Employee], settings: Settings,
          employees: list[Employee]) -> list[dict]:
    """The date's staffing slots as quick picks: {value, department,
    role_title, day, start, end, label ("Server 4p–11p"), count, missing,
    open}. ``missing`` already leaves out ``open``, the open shifts planned
    for the slot (better assigned on the roster than added again)."""
    values = _role_values(settings, employees)
    needs = []
    for n in schedule.slot_needs(day, settings, employees):
        dept, title = n.slot.department, n.slot.role_title
        value = values.get((dept.casefold(), title.casefold()))
        if value is None or not _fits_dialog(n.start, n.end):
            continue                    # not a role or a length the dialog can offer
        if employee is not None and schedule.holds_role(employee, dept, title) is None:
            continue
        needs.append((n, value))
    needs.sort(key=lambda x: (x[0].missing == 0, x[0].start, x[1].lower()))
    out = []
    for n, value in needs:
        item = _pick(value, n.start, n.end, "")
        if n.start.date() != day:
            item["label"] += " (after midnight)"
        item.update(day=n.start.date().isoformat(), count=n.count, missing=n.missing,
                    open=len(n.open))
        out.append(item)
    return out


def recent(day: date, employee: Employee, shift_id: str, settings: Settings,
           employees: list[Employee]) -> list[dict]:
    """Up to two of the person's earlier draft shifts as quick picks:
    {value, department, role_title, start, end, break_minutes, label}."""
    values = _role_values(settings, employees)
    wsw = settings.overtime.week_start_weekday
    first = day - timedelta(days=RECENT_DAYS)
    lo, hi = datetime.combine(first, time(0)), datetime.combine(day, time(0))
    mine: list[tuple[datetime, datetime, str, ScheduledShift]] = []
    ws = week_start_for(first, wsw)
    while ws < day:
        for s in schedule.load_week(ws).shifts:
            if s.employee_id != employee.id or s.id == shift_id:
                continue
            st, en = parse_iso(s.start), parse_iso(s.end)
            if not (lo <= st < hi) or not _fits_dialog(st, en):
                continue
            role = schedule.holds_role(employee, s.department, s.role_title)
            value = role and values.get((role.department.casefold(), role.title.casefold()))
            if value:                   # skip roles they no longer hold
                mine.append((st, en, value, s))
        ws += timedelta(weeks=1)

    def item(st: datetime, en: datetime, value: str, s: ScheduledShift, prefix: str) -> dict:
        return {**_pick(value, st, en, f"{prefix}: "), "break_minutes": s.break_minutes}

    picks = []
    week_ago = day - timedelta(days=7)
    same = min((m for m in mine if m[0].date() == week_ago), key=lambda m: m[0], default=None)
    if same:
        picks.append(item(*same, f"Same as last {week_ago:%a}"))
    last = max(mine, key=lambda m: m[0], default=None)
    if last:
        pick = item(*last, f"Last shift ({day_label(last[0].date())})")
        key = ("value", "start", "end")
        if not picks or [pick[k] for k in key] != [picks[0][k] for k in key]:
            picks.append(pick)
    return picks


def quick_shifts(day: date, employee_id: str = "", shift_id: str = "",
                 settings: Optional[Settings] = None,
                 employees: Optional[list[Employee]] = None) -> dict:
    """{"slots": [...], "recent": [...]} for the shift dialog on ``day``,
    for a person (``employee_id``) or an open shift (""). ``shift_id`` is the
    shift being edited. An unknown or inactive person gets nothing."""
    settings = settings or repo.load_settings()
    employees = employees if employees is not None else repo.load_employees()
    employee = None
    if employee_id:
        employee = next((e for e in employees if e.id == employee_id and e.active), None)
        if employee is None:
            return {"slots": [], "recent": []}
    return {"slots": slots(day, employee, settings, employees),
            "recent": recent(day, employee, shift_id, settings, employees) if employee else []}
