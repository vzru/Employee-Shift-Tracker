"""
Build a made-up /data folder for trying out the scheduler, holiday hours and
staffing gaps without touching real data.

    .venv\\Scripts\\python.exe tools\\make_demo_data.py            # -> dist\\demo
    .venv\\Scripts\\python.exe tools\\make_demo_data.py D:\\demo --force

Writes <folder>\\data and, when dist\\EmployeeShiftTracker.exe exists and was
built after the code's last change, copies the exe beside it, so
double-clicking <folder>\\EmployeeShiftTracker.exe opens the demo. An older exe
isn't copied (and an older copy already in <folder> is removed): it wouldn't
have the latest changes, and one from before the demo marker would back the
demo up into this PC's own backup folders. So build first (.\\build.ps1, which
empties dist, dist\\demo included), then make the demo. Admin password:
demo1234; manager password (hours only, no pay): manager1234. Dates are
relative to today, so re-running it later gives the same picture around the
new date.

The data folder gets a DEMO.txt, so every page says "Demo" and the app keeps
its daily backups in <folder>\\demo-backups. In this PC's own backup folders,
a demo opened first on a day would take the place of that day's real backup.

What's in it:
  * 22 made-up employees (one inactive, three students), several with more
    than one role, with availability, max hours, time off, hire dates,
    birthdays and a last day (so the employee-record reminders show).
  * Regular open hours, a "Holiday season" season and holiday/special dates:
    Christmas Eve short day, Christmas closed, Boxing Day and New Year's Day
    custom hours, a New Year's Eve party and a "Glow bowl tournament".
  * Staffing needs (shift slots, hourly minimums, department budgets) and two
    week templates.
  * Past weeks, published and worked: clock-ins with lateness, no-shows, a
    sick day, staying late, and a closing-then-opening shift ("clopening")
    with too little rest. The most recent public holiday is in range, with
    one employee marked not eligible for its pay.
  * This week published and worked up to now (anyone mid-shift is clocked in).
  * Next week published, then edited (unpublished changes, history).
  * Break times planned for each week (Plan breaks), except the holiday
    weeks, which are left for you to plan.
  * The week after: a draft with open shifts, unmet minimums, a time-off
    conflict, pending time off, a planned clopening, someone over their
    max hours, someone over 48 hours and shifts after someone's last day.
  * The Christmas and New Year weeks: drafts with open shifts, a shift on the
    closed Christmas Day and time off around the holidays.

Built with the app's own code (staffing needs, auto-fill, publish), so the
schedule looks like one a manager would make.
"""

from __future__ import annotations

import argparse
import random
import shutil
import sys
from datetime import date, datetime, time, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app import (  # noqa: E402
    assign, availability, hours, paths, payroll, repo, schedule, security, staffing, storage,
)
from app.models import (  # noqa: E402
    AdminData, Availability, AvailabilityDay, BusinessHours, Employee, OpenHoursDay, Role,
    ScheduledShift, Season, Settings, SpecialDay, StaffingMinimum, StaffingPlan, StaffingSlot,
    TimeOff,
)
from app.timeutil import now_local, parse_iso, to_iso, week_start_for  # noqa: E402

PASSWORD = "demo1234"
MANAGER_PASSWORD = "manager1234"
DEMO_FILE = paths.demo_file().name     # data\DEMO.txt: see paths.is_demo()
DEMO_TEXT = (
    "Made-up demo data from tools/make_demo_data.py: none of these people,\n"
    "shifts or figures are real. While this file is here, every page says\n"
    "\"Demo\" and the daily backups go to the demo-backups folder beside this\n"
    "data folder, not to this PC's backup folders.\n"
)
WSW = 6                     # weeks start on Sunday
SEED = 2026

ROLE_CATALOG = {
    "Bowling": ["Cashier", "Pin Chaser", "Manager"],
    "Restaurant": ["Server", "Cook"],
    "Maintenance": ["Janitor", "Technician"],
}
RATES = {"Manager": 25.00, "Cashier": 18.25, "Pin Chaser": 17.95, "Server": 17.95,
         "Cook": 20.00, "Janitor": 18.50, "Technician": 26.00}
DEPT = {t: d for d, titles in ROLE_CATALOG.items() for t in titles}

# (first, last, roles, student, active, preferred name, rate bump)
PEOPLE = [
    ("Diane", "Kowalski", ["Manager", "Cashier"], False, True, "", 2.00),
    ("Marcel", "Gagnon", ["Manager", "Technician"], False, True, "", 0.00),
    ("Priya", "Sharma", ["Cashier"], False, True, "", 0.50),
    ("Tyler", "Boucher", ["Cashier", "Pin Chaser"], True, True, "", 0.00),
    ("Hannah", "Lindqvist", ["Cashier", "Server"], False, True, "", 0.25),
    ("Owen", "Mackenzie", ["Pin Chaser", "Janitor"], True, True, "", 0.00),
    ("Jordan", "Lee", ["Pin Chaser", "Cashier"], False, True, "", 0.00),
    ("Sophie", "Dubois", ["Cashier", "Server"], False, True, "Soph", 0.00),
    ("Rosa", "Martinez", ["Cook"], False, True, "", 2.50),
    ("Kevin", "Tran", ["Cook"], False, True, "", 0.50),
    ("Samir", "Haddad", ["Cook", "Janitor"], False, True, "", 0.00),
    ("Mike", "Laurin", ["Cook", "Server"], False, True, "", 0.00),
    ("Chloe", "Bergeron", ["Server"], False, True, "", 0.00),
    ("Emily", "Wright", ["Server", "Cashier"], False, True, "", 0.00),
    ("Lucas", "Fontaine", ["Server"], False, True, "", 0.00),
    ("Ava", "Thompson", ["Server"], True, True, "", 0.00),
    ("Dave", "Ruskin", ["Technician", "Janitor"], False, True, "", 1.00),
    ("Gord", "Belanger", ["Janitor"], False, True, "", 0.00),
    ("Natalie", "Roy", ["Manager", "Cashier"], False, True, "", -1.50),
    ("Ethan", "Morin", ["Pin Chaser", "Janitor"], False, True, "", 0.00),
    ("Grace", "Kim", ["Server", "Cashier"], False, True, "", 0.00),
    ("Brett", "Collins", ["Server"], False, False, "", 0.00),
]

# Regular week, Monday first.
REGULAR = [("11:00", "23:00")] * 4 + [("11:00", "01:00"), ("10:00", "01:00"), ("10:00", "21:00")]
# December/January: an hour later on weeknights.
HOLIDAY_SEASON = [("11:00", "00:00")] * 4 + [("11:00", "01:00"), ("10:00", "01:00"), ("10:00", "22:00")]


def _id(prefix: str, n: int) -> str:
    return f"{prefix}{n:03d}"


# --- Static setup ------------------------------------------------------------

def write_settings() -> None:
    s = Settings()
    s.break_rules.enabled = True
    s.overtime.enabled = True
    s.pay_week.weekday, s.pay_week.start_time = WSW, "06:00"
    s.auto_clockout.threshold_hours = 13.0
    s.open_hours.days = [OpenHoursDay(open=o, close=c) for o, c in REGULAR]
    s.role_catalog = ROLE_CATALOG
    repo.save_admin(AdminData(password_hash=security.hash_password(PASSWORD),
                              manager_password_hash=security.hash_password(MANAGER_PASSWORD),
                              settings=s))


def write_employees() -> dict[str, Employee]:
    emps = []
    for n, (first, last, titles, student, active, preferred, bump) in enumerate(PEOPLE, 1):
        roles = []
        for k, t in enumerate(titles):
            rate = 16.90 if student else RATES[t] + bump
            roles.append(Role(id=f"{_id('e', n)}r{k}", title=t, department=DEPT[t],
                              hourly_rate=round(rate, 2)))
        emps.append(Employee(id=_id("e", n), first_name=first, last_name=last,
                             preferred_name=preferred, active=active, roles=roles,
                             student=student))
    repo.save_employees(emps)
    return {f"{e.first_name} {e.last_name}": e for e in emps}


def write_employment(emps: dict[str, Employee], today: date) -> list[str]:
    """Hire dates, birthdays, a last day and contact details, set so the
    Employees page and admin home have reminders to show."""
    rng = random.Random(SEED + 1)

    def years_ago(y: float, days: int = 0) -> str:
        return (today - timedelta(days=int(y * 365.25) + days)).isoformat()

    for e in emps.values():
        e.hire_date = years_ago(rng.uniform(0.3, 4.0))
        e.phone = f"705-555-{rng.randint(100, 9999):04d}"
    emps["Diane Kowalski"].hire_date = years_ago(7.2)              # 5 years passed, still 4%
    emps["Diane Kowalski"].excess_hours_agreement = True
    emps["Marcel Gagnon"].hire_date = years_ago(5, days=-12)        # reaches 5 years soon
    emps["Rosa Martinez"].hire_date = years_ago(6)
    emps["Rosa Martinez"].vacation_pay_percent = 6.0                # already moved up
    emps["Tyler Boucher"].birth_date = years_ago(18, days=-10)      # turns 18 in 10 days
    emps["Owen Mackenzie"].birth_date = years_ago(18, days=25)      # turned 18 last month
    emps["Ava Thompson"].birth_date = years_ago(16.4)
    emps["Brett Collins"].end_date = years_ago(0.3)
    emps["Grace Kim"].email = "grace.kim@example.com"
    emps["Diane Kowalski"].emergency_contact = "Tom Kowalski (husband) 705-555-0142"
    repo.save_employees(list(emps.values()))
    return ["Reminders: Diane past 5 years at 4%, Marcel reaching 5 years, Owen turned 18, "
            "Tyler turning 18"]


def push_over_48(ws: date, emp: Employee) -> None:
    """Long manager days on their free days until the pay week is over 48h."""
    for d in range(7):
        row = next(r for r in schedule.analyze_week(ws).rows if r.employee.id == emp.id)
        if row.hours > 50:
            return
        day = ws + timedelta(days=d)
        if not shifts_of(ws, emp, day):
            add(emp, "Manager", day, "08:00", "18:00", "Inventory")


def write_business_hours(today: date) -> dict[str, date]:
    """Season + holiday/special dates. Returns the dates the scenarios use."""
    xmas = date(today.year, 12, 25)
    if xmas < today:
        xmas = date(today.year + 1, 12, 25)
    y = xmas.year
    glow = week_start_for(today, WSW) + timedelta(weeks=2, days=6)   # Saturday of the week after next
    last_holiday = max(d for yy in (today.year - 1, today.year)
                       for d, _ in payroll.ontario_public_holidays(yy) if d < today)
    bh = BusinessHours(
        seasons=[Season(id="season1", name="Holiday season", start=f"{y}-12-19", end=f"{y + 1}-01-03",
                        days=[OpenHoursDay(open=o, close=c) for o, c in HOLIDAY_SEASON])],
        dates={
            f"{y}-12-24": SpecialDay(name="Christmas Eve", mode="custom", open="10:00", close="16:00",
                                     staff_like=6),
            f"{y}-12-25": SpecialDay(mode="closed"),
            f"{y}-12-26": SpecialDay(mode="custom", open="12:00", close="01:00", staff_like=5),
            f"{y}-12-31": SpecialDay(name="New Year's Eve party", mode="custom", open="11:00",
                                     close="02:00", staff_like=5),
            f"{y + 1}-01-01": SpecialDay(mode="custom", open="12:00", close="20:00", staff_like=6),
            glow.isoformat(): SpecialDay(name="Glow bowl tournament", mode="custom", open="09:00",
                                         close="02:00", staff_like=5),
            last_holiday.isoformat(): SpecialDay(mode="custom", open="12:00", close="20:00",
                                                 staff_like=6),
        },
    )
    hours.save(bh)
    return {"xmas": xmas, "glow": glow, "last_holiday": last_holiday}


def write_staffing() -> None:
    def slot(n, title, start, end, counts, note=""):
        return StaffingSlot(id=_id("slot", n), department=DEPT[title], role_title=title,
                            start=start, end=end, counts=counts, note=note)

    def minimum(n, title, start, end, counts):
        return StaffingMinimum(id=_id("min", n), department=DEPT[title], role_title=title,
                               start=start, end=end, counts=counts)

    staffing.save(StaffingPlan(
        slots=[
            slot(1, "Manager", "open-30", "17:00", [1] * 7, "Opening manager"),
            slot(2, "Manager", "17:00", "close+30", [1] * 7, "Closing manager"),
            slot(3, "Cashier", "open", "17:00", [1] * 7),
            slot(4, "Cashier", "17:00", "close", [1, 1, 1, 1, 2, 2, 1]),
            slot(5, "Pin Chaser", "17:00", "close", [1, 1, 1, 1, 2, 2, 1]),
            slot(6, "Pin Chaser", "open", "17:00", [0, 0, 0, 0, 0, 1, 1]),
            slot(7, "Cook", "open-60", "17:00", [1] * 7, "Prep"),
            slot(8, "Cook", "17:00", "close-60", [1, 1, 1, 1, 2, 2, 1]),
            slot(9, "Server", "open", "17:00", [1, 1, 1, 1, 1, 2, 2]),
            slot(10, "Server", "17:00", "close", [1, 1, 1, 2, 3, 3, 1]),
            slot(11, "Janitor", "close-120", "close+90", [1] * 7, "Close and clean"),
            slot(12, "Technician", "08:00", "14:00", [1, 0, 1, 0, 1, 1, 0], "Pinsetter maintenance"),
        ],
        minimums=[
            minimum(1, "Cashier", "open", "close", [1] * 7),
            minimum(2, "Cook", "open", "close-60", [1] * 7),
            minimum(3, "Server", "18:00", "22:00", [0, 0, 0, 0, 2, 2, 0]),
        ],
        budgets={"Bowling": 4200.0, "Restaurant": 4800.0, "Maintenance": 1400.0},
        employer_cost_percent=10.0,
    ))


def write_availability(emps: dict[str, Employee]) -> None:
    any_, off = AvailabilityDay(), AvailabilityDay(mode="off")

    def between(a, b):
        return AvailabilityDay(mode="between", start=a, end=b)

    school = [between("16:00", "23:30")] * 4 + [between("16:00", "02:00"), any_, any_]
    plans = {
        "Tyler Boucher": Availability(days=school, max_hours=20, note="High school"),
        "Owen Mackenzie": Availability(days=school, max_hours=24, note="High school"),
        "Ava Thompson": Availability(days=school, max_hours=20, note="High school"),
        "Chloe Bergeron": Availability(days=[any_] * 6 + [off], note="Never Sundays"),
        "Gord Belanger": Availability(max_hours=30),
        "Priya Sharma": Availability(days=[any_] * 5 + [off, any_], min_hours=30),
        "Jordan Lee": Availability(days=[between("15:00", "02:00")] * 7, max_hours=32,
                                   note="College days"),
        "Kevin Tran": Availability(min_hours=32),
        "Emily Wright": Availability(days=[off] + [any_] * 6, max_hours=28),
        "Diane Kowalski": Availability(min_hours=36),
        "Marcel Gagnon": Availability(min_hours=36),
    }
    for name, a in plans.items():
        availability.save_availability(emps[name].id, a)


def write_time_off(emps: dict[str, Employee], cur_ws: date, xmas: date) -> None:
    w2 = cur_ws + timedelta(weeks=2)
    past = cur_ws - timedelta(weeks=2)

    def off(n, name, start, end, reason, status="approved", st="", et=""):
        return TimeOff(id=_id("to", n), employee_id=emps[name].id, start=start.isoformat(),
                       end=end.isoformat(), start_time=st, end_time=et, reason=reason,
                       status=status, created_at=to_iso(now_local() - timedelta(days=10)))

    availability.save_time_off([
        off(1, "Hannah Lindqvist", past + timedelta(days=2), past + timedelta(days=3), "Dentist"),
        off(2, "Rosa Martinez", w2 + timedelta(days=3), w2 + timedelta(days=5), "Family trip"),
        off(3, "Lucas Fontaine", w2 + timedelta(days=6), w2 + timedelta(days=6), "Wedding", "pending"),
        off(4, "Priya Sharma", w2 + timedelta(days=1), w2 + timedelta(days=1), "Appointment",
            st="09:00", et="14:00"),
        off(5, "Kevin Tran", xmas - timedelta(days=1), xmas + timedelta(days=1), "Christmas with family"),
        off(6, "Chloe Bergeron", xmas - timedelta(days=3), xmas + timedelta(days=4), "Visiting home"),
        off(7, "Mike Laurin", date(xmas.year, 12, 31), date(xmas.year, 12, 31), "NYE plans", "pending"),
        off(8, "Emily Wright", xmas + timedelta(days=1), xmas + timedelta(days=1), "Boxing Day sales",
            "denied"),
    ])


# --- Schedules -----------------------------------------------------------------

def build_week(ws: date, settings: Settings) -> None:
    """Open shifts from the staffing needs, then auto-fill them."""
    assign.autofill(ws, settings)
    schedule._update_week(ws, lambda w: setattr(w, "last_autofill", []))


def drop_open_shifts(ws: date) -> None:
    schedule._update_week(ws, lambda w: setattr(
        w, "shifts", [s for s in w.shifts if s.employee_id]))


def shifts_of(ws: date, emp: Employee, day: date | None = None) -> list[ScheduledShift]:
    return [s for s in schedule.load_week(ws).shifts if s.employee_id == emp.id
            and (day is None or parse_iso(s.start).date() == day)]


def add(emp: Employee | None, title: str, day: date, start: str, end: str, note: str = "") -> ScheduledShift:
    st, en = schedule.build_times(day, start, end)
    s = ScheduledShift(id=repo.new_id(), employee_id=emp.id if emp else None,
                       department=DEPT[title], role_title=title, start=to_iso(st), end=to_iso(en),
                       break_minutes=schedule.default_break_minutes((en - st).total_seconds() / 3600,
                                                                    repo.load_settings()),
                       note=note)
    schedule.add_shifts([s], WSW)
    return s


def clopening(ws: date, emp: Employee, close_title: str, open_title: str, note: str) -> None:
    """Friday night close, then Saturday morning open: 5.5h of rest where the
    ESA wants 8 (the two shifts total over 13h, so no exemption)."""
    fri, sat = ws + timedelta(days=5), ws + timedelta(days=6)
    schedule.remove_shifts(ws, {s.id for d in (fri, sat) for s in shifts_of(ws, emp, d)})
    add(emp, close_title, fri, "21:00", "02:30", note)
    add(emp, open_title, sat, "08:00", "16:00", note)


def unassign(ws: date, count: int, rng: random.Random) -> None:
    """Make some assigned shifts open again (nobody picked yet)."""
    w = schedule.load_week(ws)
    picks = rng.sample([s for s in w.shifts if s.employee_id], count)
    for s in picks:
        schedule.replace_shift(ws, s.model_copy(update={"employee_id": None}), WSW)


def remove_where(ws: date, title: str, day: date, after: time | None = None,
                 keep_one: bool = False) -> None:
    """Delete a role's shifts on a day (starting at or after ``after``), e.g.
    to break a minimum."""
    hits = [s for s in schedule.load_week(ws).shifts
            if s.role_title == title and parse_iso(s.start).date() == day
            and (after is None or parse_iso(s.start).time() >= after)]
    if keep_one:
        hits = hits[1:]
    schedule.remove_shifts(ws, {s.id for s in hits})


# --- Worked shifts -------------------------------------------------------------

def work_week(ws: date, emps_by_id: dict[str, Employee], now: datetime, rng: random.Random,
              no_show: set[str]) -> None:
    """Clock records for the week's published shifts that have started."""
    week = schedule.load_week(ws)
    absences: dict[str, dict] = {}
    by_week: dict[date, list[dict]] = {}
    for s in week.published_shifts or []:
        st, en = parse_iso(s.start), parse_iso(s.end)
        if not s.employee_id or st > now:
            continue
        roll = rng.random()
        if s.id in no_show or roll < 0.02:
            if s.id in no_show or rng.random() < 0.5:
                absences[s.id] = {"reason": "sick", "note": "Called in sick"}
            continue
        ci = st + timedelta(minutes=rng.randint(-12, 3))
        co = en + timedelta(minutes=rng.randint(-4, 12))
        if roll < 0.10:
            ci = st + timedelta(minutes=rng.randint(8, 27))            # late
        elif roll > 0.94:
            co = en + timedelta(minutes=rng.randint(35, 70))           # stayed late
        emp = emps_by_id[s.employee_id]
        role = schedule.holds_role(emp, s.department, s.role_title)
        clock_out = None if co > now else to_iso(co)
        by_week.setdefault(week_start_for(ci, WSW), []).append({
            "id": repo.new_id(), "employee_id": emp.id,
            "clock_in": to_iso(ci), "clock_out": clock_out,
            "role_id": role.id, "role_title": role.title, "department": role.department,
            "hourly_rate": role.hourly_rate,
            "hours": round((co - ci).total_seconds() / 3600, 2) if clock_out else None,
            "auto_clocked_out": False, "voided": False,
            "opened_at": to_iso(ci) if clock_out is None else None,
        })
    for wk, items in by_week.items():
        f = paths.shifts_file(wk)
        storage.write_json(f, storage.read_json(f, default=[]) + items)
    if absences:
        schedule._update_week(ws, lambda w: w.absences.update(absences))


# --- Main ------------------------------------------------------------------------

def generate(out: Path) -> list[str]:
    paths.app_base_dir = lambda: out          # every app module now reads/writes the demo folder
    rng = random.Random(SEED)
    now = now_local().replace(second=0, microsecond=0)
    today = now.date()
    cur_ws = week_start_for(today, WSW)
    notes: list[str] = []

    write_settings()
    emps = write_employees()
    by_id = {e.id: e for e in emps.values()}
    key = write_business_hours(today)
    write_staffing()
    write_availability(emps)
    write_time_off(emps, cur_ws, key["xmas"])
    settings = repo.load_settings()

    # Past weeks back to the most recent public holiday: at least 4 weeks, and
    # up to 11 (Thanksgiving to Christmas, or Canada Day to Labour Day, is
    # about 10), so the week of that holiday is always built.
    hol_ws = week_start_for(key["last_holiday"], WSW)
    weeks_back = min(12, max(4, (cur_ws - hol_ws).days // 7))
    past = [cur_ws - timedelta(weeks=k) for k in range(weeks_back, 0, -1)]
    w1, w2 = cur_ws + timedelta(weeks=1), cur_ws + timedelta(weeks=2)
    xmas_ws = week_start_for(key["xmas"], WSW)
    holiday_weeks = [w for w in (xmas_ws, xmas_ws + timedelta(weeks=1)) if w > w2]

    notes += write_employment(emps, today)

    for ws in past + [cur_ws, w1, w2] + holiday_weeks:
        build_week(ws, settings)
        if ws <= w1:
            drop_open_shifts(ws)

    # Past: a clopening last week, then publish and clock everything.
    samir = emps["Samir Haddad"]
    clopening(past[-1], samir, "Janitor", "Cook", "")
    notes.append(f"Clopening worked: Samir Haddad, week of {past[-1]:%b %d} (Fri close, Sat open)")
    # The day after the public holiday: one no-show, so not eligible for its pay.
    after = key["last_holiday"] + timedelta(days=1)
    first_after = sorted((s for s in schedule.load_week(week_start_for(after, WSW)).shifts
                          if s.employee_id and parse_iso(s.start).date() == after),
                         key=lambda s: s.start)[0]
    repo.set_holiday_ineligible(key["last_holiday"], {first_after.employee_id})
    notes.append(f"{by_id[first_after.employee_id].name} skipped {after:%a %b %d}, so is not "
                 f"eligible for {key['last_holiday']:%b %d} holiday pay")
    # Break times planned for every week but the holiday ones (left for
    # "Plan breaks" to do). Not recorded for Undo.
    for ws in past + [cur_ws, w1, w2]:
        schedule.place_breaks(ws, settings)
    for ws in past + [cur_ws, w1]:
        schedule.publish(ws)
    for ws in past + [cur_ws]:
        work_week(ws, by_id, now, rng, {first_after.id})

    # Next week: published, then changed (a time moved, a person swapped, one added).
    first, second = sorted((s for s in schedule.load_week(w1).shifts), key=lambda s: s.start)[:2]
    st = parse_iso(first.start) + timedelta(minutes=30)
    schedule.replace_shift(w1, first.model_copy(update={"start": to_iso(st)}), WSW)
    schedule.publish(w1)
    others = [c for c in assign.candidates(second.department, second.role_title,
                                           parse_iso(second.start), parse_iso(second.end),
                                           exclude_id=second.id)
              if not c.blockers and c.employee.id != second.employee_id]
    if others:
        schedule.replace_shift(w1, second.model_copy(update={"employee_id": others[0].employee.id}), WSW)
    party = schedule.build_times(w1 + timedelta(days=6), "13:00", "17:00")
    free = next((c.employee for c in assign.candidates("Bowling", "Pin Chaser", *party)
                 if not c.blockers), None)
    add(free, "Pin Chaser", w1 + timedelta(days=6), "13:00", "17:00", "Birthday party lanes")

    # Week after: a draft with gaps and conflicts.
    unassign(w2, 5, rng)
    remove_where(w2, "Server", w2 + timedelta(days=5), after=time(17, 0), keep_one=True)
    remove_where(w2, "Cook", w2 + timedelta(days=2))
    add(emps["Rosa Martinez"], "Cook", w2 + timedelta(days=4), "10:00", "17:00")       # approved time off
    add(emps["Lucas Fontaine"], "Server", w2 + timedelta(days=6), "17:00", "01:00")    # pending time off
    clopening(w2, emps["Dave Ruskin"], "Janitor", "Technician", "")
    for d in (1, 3):                                                                   # over max 30h
        day = w2 + timedelta(days=d)
        if not shifts_of(w2, emps["Gord Belanger"], day):
            add(emps["Gord Belanger"], "Janitor", day, "08:00", "16:00", "Deep clean")
    add(None, "Server", w2 + timedelta(days=4), "17:00", "23:00", "Extra for the tournament")
    push_over_48(w2, emps["Marcel Gagnon"])
    # Grace gave notice after the draft was made: her shifts past her last day are conflicts.
    grace = emps["Grace Kim"]
    grace.end_date = (w2 + timedelta(days=3)).isoformat()
    repo.save_employees(list(emps.values()))
    notes.append(f"Grace Kim's last day is {grace.end_date}; her shifts after it are conflicts")
    notes.append(f"Draft week of {w2:%b %d}: open shifts, unmet Server/Cook minimums, "
                 "Rosa on approved time off, Lucas on pending time off, Dave clopening, Gord over max, "
                 "Marcel over 48h with no agreement, a few breaks not planned yet")

    # Holiday weeks: drafts with open shifts and a shift on closed Christmas Day.
    for ws in holiday_weeks:
        unassign(ws, 6, rng)
    if holiday_weeks:
        add(emps["Dave Ruskin"], "Technician", key["xmas"], "08:00", "12:00", "Pinsetter repair")
        notes.append(f"Holiday weeks {', '.join(f'{w:%b %d}' for w in holiday_weeks)}: "
                     "drafts with open shifts; a shift on closed Christmas Day")

    # Templates from next week's plan.
    schedule.save_template_from_week("Regular week", w1, keep_employees=True)
    schedule.save_template_from_week("Regular week (no names)", w1, keep_employees=False)
    return notes


# What build.ps1 builds the exe from: an exe older than the newest of these
# was built before the code's last change.
EXE_NAME = "EmployeeShiftTracker.exe"
EXE_SOURCES = ("app", "main.py", "EmployeeShiftTracker.spec", "requirements.txt")


def newest_source(root: Path = ROOT) -> tuple[float, Path | None]:
    """When the newest file the exe is built from last changed, and which
    file that is (0 and None when there are none)."""
    best, which = 0.0, None
    for name in EXE_SOURCES:
        p = root / name
        files = (p.rglob("*") if p.is_dir() else [p] if p.is_file() else [])
        for f in files:
            if f.is_file() and "__pycache__" not in f.parts:
                t = f.stat().st_mtime
                if t > best:
                    best, which = t, f
    return best, which


def _when(t: float) -> str:
    return datetime.fromtimestamp(t).strftime("%Y-%m-%d %H:%M")


def place_exe(out: Path, root: Path = ROOT) -> tuple[Path | None, list[str]]:
    """Copy dist's exe beside the demo when it was built from the code as it
    is now. Returns the exe to run in ``out`` (None when there's none to
    run) and anything to say about it."""
    exe, copy = root / "dist" / EXE_NAME, out / EXE_NAME
    newest, which = newest_source(root)
    notes: list[str] = []
    changed = (f"the code last changed {_when(newest)}"
               + (f" ({which.relative_to(root)})" if which else ""))
    if exe.exists() and exe.stat().st_mtime >= newest:
        shutil.copy2(exe, copy)
        return copy, notes
    if exe.exists():
        notes.append(f"{exe} was NOT copied: it was built {_when(exe.stat().st_mtime)}, but "
                     f"{changed}, so it doesn't have the latest changes, and an exe that "
                     "predates the demo marker would back this demo up into this PC's own backup "
                     "folders. Build it again with .\\build.ps1 (which empties dist, dist\\demo "
                     "included), then run this script again.")
    if copy.exists() and copy.stat().st_mtime < newest:
        built = _when(copy.stat().st_mtime)
        copy.unlink()
        notes.append(f"Removed the out-of-date {copy} (built {built}): don't run an old copy "
                     "on this demo.")
    return (copy if copy.exists() else None), notes


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("folder", nargs="?", default=str(ROOT / "dist" / "demo"),
                    help="where to put the demo (default: dist\\demo)")
    ap.add_argument("--force", action="store_true", help="replace an existing demo data folder")
    args = ap.parse_args()
    out = Path(args.folder).resolve()
    data = out / "data"
    if out == ROOT or data == (ROOT / "dist" / "data"):
        sys.exit("Refusing to write over the app's real data folder.")
    if data.exists():
        if not args.force:
            sys.exit(f"{data} already exists. Use --force to replace it.")
        shutil.rmtree(data)
    data.mkdir(parents=True)
    (data / DEMO_FILE).write_text(DEMO_TEXT, encoding="utf-8")

    notes = generate(out)
    run, exe_notes = place_exe(out)
    print(f"Demo data written to {data}")
    for n in notes:
        print(f"  - {n}")
    print(f"Admin password: {PASSWORD}")
    print(f"Manager password: {MANAGER_PASSWORD} (choose Manager on the login page)")
    for n in exe_notes:
        print(f"WARNING: {n}")
    if run:
        print(f"Run: {run}")


if __name__ == "__main__":
    main()
