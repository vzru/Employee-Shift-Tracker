"""The "Coming up: next 7 days" card on the admin home page (app/coming_up.py):
open shifts, conflicts, unfilled staffing needs and hourly minimums not met in
the draft for today and the 6 days after (break-only dips in one line, a gap
already told as a need or open shift not again), what ended earlier today left
out, and whether staff can see this week and next week. The clock is fixed at
Tue Nov 10 2026, 5 PM, so the 7 days (Nov 10-16) run into the next week."""

from __future__ import annotations

import html
import re
from datetime import date, datetime

import pytest

from app import availability, coming_up, hours, repo, schedule, schedule_changes, staffing
from app.models import (
    BusinessHours, OpenHoursDay, ScheduledShift, SpecialDay, StaffingMinimum, StaffingPlan,
    StaffingSlot, TimeOff,
)
from app.routes import admin as admin_routes
from tests.conftest import ADMIN_PASSWORD, new_client
from tests.test_manager import MANAGER_PASSWORD, _login, _write_admin

NOW = datetime(2026, 11, 10, 17, 0)     # a Tuesday
WEEK = date(2026, 11, 8)                # Sunday weeks: Nov 8-14 ...
NEXT = date(2026, 11, 15)               # ... and Nov 15-21
MONEY = re.compile(r"\$\s?\d")


@pytest.fixture
def setup(data_dir, make_employee, monkeypatch):
    """Lakeside Lanes: open 4p-11p, Fri and Sat 4p-1a. Ana Ruiz is a Server,
    Ben Ode a Server and a Cook, Cleo Park a Cook."""
    _write_admin(data_dir)
    s = repo.load_settings()
    s.role_catalog = {"Restaurant": ["Server"], "Kitchen": ["Cook"]}
    for wd in range(7):
        s.open_hours.days[wd] = OpenHoursDay(open="16:00", close="01:00" if wd in (4, 5) else "23:00")
    repo.save_settings(s)
    server = {"id": "rs", "title": "Server", "department": "Restaurant", "hourly_rate": 37.13}
    cook = {"id": "rc", "title": "Cook", "department": "Kitchen", "hourly_rate": 37.13}
    make_employee(emp_id="e1", first="Ana", last="Ruiz", roles=[server])
    make_employee(emp_id="e2", first="Ben", last="Ode", roles=[server, {**cook, "id": "rc2"}])
    make_employee(emp_id="e3", first="Cleo", last="Park", roles=[cook])
    monkeypatch.setattr(admin_routes, "now_local", lambda: NOW)


@pytest.fixture
def admin(setup):
    c = new_client()
    assert _login(c, "admin", ADMIN_PASSWORD).status_code == 303
    return c


@pytest.fixture
def manager(setup):
    c = new_client()
    assert _login(c, "manager", MANAGER_PASSWORD).status_code == 303
    return c


def _s(start, end, emp="e1", title="Server", dept="Restaurant", sid=None, brk=0, at=None):
    return ScheduledShift(id=sid or repo.new_id(), employee_id=emp, department=dept,
                          role_title=title, start=start, end=end, break_minutes=brk,
                          break_at=at)


def _open(start, end, title="Server", dept="Restaurant", sid=None):
    return _s(start, end, emp=None, title=title, dept=dept, sid=sid)


def _add(*shifts: ScheduledShift) -> None:
    schedule.add_shifts(list(shifts), repo.load_settings().overtime.week_start_weekday)


def _slot(start, end, title="Server", dept="Restaurant", count=1) -> StaffingSlot:
    return StaffingSlot(id=repo.new_id(), department=dept, role_title=title,
                        start=start, end=end, counts=[count] * 7)


def _minimum(start, end, title="Server", dept="Restaurant", count=1) -> StaffingMinimum:
    return StaffingMinimum(id=repo.new_id(), department=dept, role_title=title,
                           start=start, end=end, counts=[count] * 7)


def _plan(slots=(), minimums=()) -> None:
    staffing.save(StaffingPlan(slots=list(slots), minimums=list(minimums)))


def _card(page: str) -> str:
    """The card's text, tags and extra spaces taken out."""
    m = re.search(r'<section id="coming-up".*?</section>', page, re.S)
    assert m, "no Coming up card"
    text = re.sub(r"<[^>]+>", " ", m.group(0))
    return re.sub(r"\s+", " ", html.unescape(text)).strip()


def _days(page: str) -> dict[str, str]:
    """Each listed day's link text -> what's said about it."""
    m = re.search(r'<section id="coming-up".*?</section>', page, re.S)
    out = {}
    for li in re.findall(r"<li class=\"flex gap-3 py-2\">(.*?)</li>", m.group(0), re.S):
        label = re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", li))).strip()
        head = html.unescape(re.search(r">([^<]+)</a>", li).group(1)).strip()
        out[head] = label[len(head):].strip()
    return out


def _home(client) -> str:
    r = client.get("/admin")
    assert r.status_code == 200
    return r.text


def _cu() -> coming_up.ComingUp:
    return coming_up.coming_up(NOW, repo.load_settings(), repo.load_employees())


# --- Open shifts -------------------------------------------------------------------

class TestOpenShifts:
    def test_today_and_later_days_show_with_alike_ones_grouped(self, admin):
        _add(_open("2026-11-10T18:00:00", "2026-11-10T23:00:00"),
             _open("2026-11-12T16:00:00", "2026-11-12T23:00:00"),
             _open("2026-11-12T16:00:00", "2026-11-12T23:00:00"),
             _open("2026-11-12T17:00:00", "2026-11-12T22:00:00", "Cook", "Kitchen"),
             _s("2026-11-11T16:00:00", "2026-11-11T23:00:00", "e1"))
        days = _days(_home(admin))
        assert days == {
            "Today": "Open shifts: Server 6p–11p",
            "Thu Nov 12": "Open shifts: 2 × Server 4p–11p · Cook 5p–10p",
        }

    def test_what_ended_earlier_today_is_left_out(self, admin):
        _add(_open("2026-11-10T10:00:00", "2026-11-10T14:00:00", sid="gone"),
             _open("2026-11-10T16:00:00", "2026-11-10T23:00:00", sid="running"),
             _open("2026-11-10T12:00:00", "2026-11-10T17:00:00", sid="ends-now"))
        assert _days(_home(admin)) == {"Today": "Open shifts: Server 4p–11p"}

    def test_a_day_entirely_over_is_not_listed(self, admin):
        _add(_open("2026-11-10T09:00:00", "2026-11-10T13:00:00"),
             _s("2026-11-11T16:00:00", "2026-11-11T23:00:00", "e1"))
        page = _home(admin)
        assert _days(page) == {}
        assert "Every shift for the next 7 days is covered." in _card(page)

    def test_yesterday_and_the_8th_day_are_outside(self, admin):
        _add(_open("2026-11-09T16:00:00", "2026-11-09T23:00:00"),
             _open("2026-11-17T16:00:00", "2026-11-17T23:00:00"),
             _open("2026-11-16T16:00:00", "2026-11-16T23:00:00"))
        assert list(_days(_home(admin))) == ["Mon Nov 16"]

    def test_tomorrow_is_named(self, admin):
        _add(_open("2026-11-11T16:00:00", "2026-11-11T23:00:00"))
        page = _home(admin)
        assert list(_days(page)) == ["Tomorrow"]
        assert 'title="Wednesday, November 11"' in page

    def test_a_long_list_is_cut_short(self, admin):
        _add(*[_open(f"2026-11-12T{h}:00:00", "2026-11-12T23:00:00") for h in range(12, 20)])
        assert _days(_home(admin))["Thu Nov 12"] == (
            "Open shifts: Server 12p–11p · Server 1p–11p · Server 2p–11p · Server 3p–11p"
            " · Server 4p–11p · Server 5p–11p · and 2 more")

    def test_same_title_in_two_departments_is_told_apart(self, admin):
        _add(_open("2026-11-12T16:00:00", "2026-11-12T23:00:00", "Cashier", "Bowling"),
             _open("2026-11-12T16:00:00", "2026-11-12T23:00:00", "Cashier", "Restaurant"))
        assert _days(_home(admin))["Thu Nov 12"] == (
            "Open shifts: Cashier (Bowling) 4p–11p · Cashier (Restaurant) 4p–11p")


# --- Conflicts: a shift whose person can't work it -------------------------------------

def _week_of_server_shifts(emp="e1", title="Server", dept="Restaurant"):
    """One shift a day Nov 10-16 (Fri and Sat till 1a)."""
    for d in range(10, 17):
        end = f"2026-11-{d + 1}T01:00:00" if d in (13, 14) else f"2026-11-{d}T23:00:00"
        _add(_s(f"2026-11-{d}T16:00:00", end, emp, title, dept))


class TestConflicts:
    def test_approved_time_off_is_listed_not_all_clear(self, admin, monkeypatch):
        # The home page's own alert for published shifts says it too: the
        # card mustn't call every shift covered next to it.
        monkeypatch.setattr(schedule_changes, "now_local", lambda: NOW)
        _week_of_server_shifts()
        schedule.publish(WEEK)
        schedule.publish(NEXT)
        availability.save_time_off([TimeOff(id="t1", employee_id="e1", start="2026-11-11",
                                            end="2026-11-11", reason="Trip")])
        page = _home(admin)
        assert "Published shifts that no longer work" in page
        assert _days(page) == {
            "Tomorrow": "Conflicts: Ana Ruiz, Server 4p–11p — On approved time off: Wed Nov 11 (Trip)"}
        assert "Every shift for the next 7 days is covered." not in _card(page)

    def test_an_inactive_persons_shifts_still_to_come(self, admin):
        _week_of_server_shifts("e3", "Cook", "Kitchen")
        _add(_s("2026-11-10T09:00:00", "2026-11-10T13:00:00", "e3", "Cook", "Kitchen"))
        emps = repo.load_employees()
        next(e for e in emps if e.id == "e3").active = False
        repo.save_employees(emps)
        days = _days(_home(admin))
        assert days["Today"] == "Conflicts: Cleo Park, Cook 4p–11p — Cleo Park is inactive"
        assert days["Sat Nov 14"] == "Conflicts: Cleo Park, Cook 4p–1a — Cleo Park is inactive"
        assert len(days) == 7

    def test_a_manager_sees_them_with_no_pay(self, manager):
        _add(_s("2026-11-11T16:00:00", "2026-11-11T23:00:00", "e1"),
             _s("2026-11-11T18:00:00", "2026-11-11T22:00:00", "e1"))
        page = _home(manager)
        assert _days(page) == {"Tomorrow": (
            "Conflicts: Ana Ruiz, Server 4p–11p — Overlaps their Wed 6p–10p shift"
            " · Ana Ruiz, Server 6p–10p — Overlaps their Wed 4p–11p shift")}
        assert not MONEY.search(page) and "37.13" not in page


# --- Staffing needs and minimums -----------------------------------------------------

class TestNeeds:
    def test_an_unfilled_need_shows_how_many_more(self, admin):
        _plan([_slot("open", "close", count=2)])
        # Every day but Thursday has both places filled.
        for d in (10, 11, 13, 14, 15, 16):
            end = "T01:00:00" if d in (13, 14) else "T23:00:00"
            to = f"2026-11-{d + 1}{end}" if d in (13, 14) else f"2026-11-{d}{end}"
            _add(_s(f"2026-11-{d}T16:00:00", to, "e1"), _s(f"2026-11-{d}T16:00:00", to, "e2"))
        _add(_s("2026-11-12T16:00:00", "2026-11-12T23:00:00", "e1"))
        assert _days(_home(admin)) == {"Thu Nov 12": "Unfilled needs: Server 4p–11p, 1 more needed"}

    def test_an_open_shift_planned_for_a_need_is_told_once(self, admin):
        _plan([_slot("open", "close", count=2, title="Cook", dept="Kitchen")])
        _add(_open("2026-11-12T16:00:00", "2026-11-12T23:00:00", "Cook", "Kitchen"))
        cu = _cu()
        thu = next(d for d in cu.days if d.day == date(2026, 11, 12))
        assert thu.open_shifts == ["Cook 4p–11p"]
        assert thu.needs == ["Cook 4p–11p, 1 more needed"]      # 2 places, 1 planned
        _add(_open("2026-11-12T16:00:00", "2026-11-12T23:00:00", "Cook", "Kitchen"))
        thu = next(d for d in _cu().days if d.day == date(2026, 11, 12))
        assert thu.open_shifts == ["2 × Cook 4p–11p"] and thu.needs == []

    def test_needs_that_ended_today_are_left_out(self, admin):
        _plan([_slot("10:00", "14:00", title="Cook", dept="Kitchen"),
               _slot("18:00", "22:00", title="Cook", dept="Kitchen")])
        cu = _cu()
        assert cu.days[0].label == "Today"
        assert cu.days[0].needs == ["Cook 6p–10p, 1 more needed"]
        assert cu.days[1].needs == ["Cook 10a–2p, 1 more needed", "Cook 6p–10p, 1 more needed"]

    def test_a_need_after_midnight_says_so(self, admin):
        # Closing an hour before to half an hour after: Fri and Sat close at 1a.
        _plan([_slot("close-60", "close+30", title="Cook", dept="Kitchen")])
        _add(_s("2026-11-10T16:00:00", "2026-11-10T23:00:00", "e1"))      # something scheduled
        needs = {d.label: d.needs for d in _cu().days}
        assert needs["Today"] == ["Cook 10p–11:30p, 1 more needed"]
        assert needs["Fri Nov 13"] == ["Cook 12a–1:30a after midnight, 1 more needed"]
        # A 12a start early that same morning is not after midnight; today's is over.
        _plan([_slot("00:00", "01:30", title="Cook", dept="Kitchen")])
        needs = {d.label: d.needs for d in _cu().days}
        assert "Today" not in needs and needs["Tomorrow"] == ["Cook 12a–1:30a, 1 more needed"]

    def test_a_closed_date_or_one_without_hours_invents_nothing(self, admin):
        _plan([_slot("open", "close")])
        s = repo.load_settings()
        s.open_hours.days[0] = OpenHoursDay()          # Mondays: no hours set
        repo.save_settings(s)
        hours.save(BusinessHours(dates={"2026-11-12": SpecialDay(name="Staff party", mode="closed")}))
        _add(_s("2026-11-10T16:00:00", "2026-11-10T23:00:00", "e1"))
        listed = {d.day for d in _cu().days}
        assert date(2026, 11, 12) not in listed and date(2026, 11, 16) not in listed
        assert date(2026, 11, 11) in listed

    def test_a_minimum_not_met_shows(self, admin):
        _plan(minimums=[_minimum("18:00", "21:00", count=2)])
        for d in range(10, 17):
            _add(_s(f"2026-11-{d}T16:00:00", f"2026-11-{d}T23:00:00", "e1"),
                 _s(f"2026-11-{d}T16:00:00", f"2026-11-{d}T23:00:00", "e2"))
        _add(_s("2026-11-13T19:00:00", "2026-11-13T23:00:00", "e3", "Cook", "Kitchen"))
        schedule.remove_shifts(WEEK, {s.id for s in schedule.load_week(WEEK).shifts
                                      if s.employee_id == "e2" and s.start.startswith("2026-11-13")})
        assert _days(_home(admin)) == {"Fri Nov 13": "Minimums not met: Server: only 1 of 2 on shift 6p–9p"}

    def test_a_minimum_gap_over_today_is_left_out(self, admin):
        _plan(minimums=[_minimum("12:00", "14:00"), _minimum("16:30", "18:00", title="Cook", dept="Kitchen")])
        _add(_s("2026-11-10T16:00:00", "2026-11-10T23:00:00", "e1"))
        today = _cu().days[0]
        assert today.label == "Today"
        assert today.gaps == ["Cook: only 0 of 1 on shift 4:30p–6p"]


class TestMinimumsOnTheCard:
    """What the card leaves out of the minimums the week and day pages list,
    so the real gaps stand out."""

    def test_dips_only_breaks_cause_get_one_quiet_line(self, admin):
        # One Server on all evening, the minimum is one: every break dips it.
        _plan([_slot("open", "close")], [_minimum("open", "close")])
        for d in range(10, 17):
            end = f"2026-11-{d + 1}T01:00:00" if d in (13, 14) else f"2026-11-{d}T23:00:00"
            # Today's break (4:30p-5p) is over by 5 PM; the others are to come.
            _add(_s(f"2026-11-{d}T16:00:00", end, "e1", brk=30, at=30 if d == 10 else 180))
        cu = _cu()
        thu = schedule.analyze_week(WEEK).days[4]
        assert [(g.text, g.breaks_only) for g in thu.min_gaps] == [
            ("Server: only 0 of 1 working 7p–7:30p (Ana Ruiz on break)", True)]   # the week page's
        assert cu.days == [] and [d.label for d in cu.break_days] == [
            "Tomorrow", "Thu Nov 12", "Fri Nov 13", "Sat Nov 14", "Sun Nov 15", "Mon Nov 16"]
        page = _home(admin)
        card = _card(page)
        assert "Every shift for the next 7 days is covered." in card
        assert ("Breaks take a role below its minimum for a short time on 6 days "
                "(see each day's timeline).") in card
        assert "Minimums not met" not in card and "on break" not in card
        assert ('title="Tomorrow, Thu Nov 12, Fri Nov 13, Sat Nov 14, Sun Nov 15 and Mon Nov 16"'
                in html.unescape(page))
        # One day: said so.
        schedule.remove_shifts(WEEK, {s.id for s in schedule.load_week(WEEK).shifts})
        schedule.remove_shifts(NEXT, {s.id for s in schedule.load_week(NEXT).shifts})
        _add(_s("2026-11-12T16:00:00", "2026-11-12T23:00:00", "e1", brk=30, at=180))
        assert ("on 1 day (see that day's timeline)." in _card(_home(admin)))

    def test_no_line_without_break_dips(self, admin):
        _add(_s("2026-11-11T16:00:00", "2026-11-11T23:00:00", "e1", brk=30, at=180))
        page = _home(admin)
        assert "Breaks take" not in page and 'id="coming-up-breaks"' not in page

    def test_a_shortage_with_a_break_in_it_is_still_listed(self, admin):
        # Two Servers needed 6p-10p, only Ana on: a shortage, though her
        # break takes it lower still. Listed, and not counted as a break dip.
        _plan(minimums=[_minimum("18:00", "22:00", count=2)])
        _add(_s("2026-11-12T16:00:00", "2026-11-12T23:00:00", "e1", brk=30, at=300))
        cu = _cu()
        assert _days(_home(admin))["Thu Nov 12"] == (
            "Minimums not met: Server: only 1 of 2 on shift 6p–10p (0 while Ana Ruiz is on break 9p–9:30p)")
        assert cu.break_days == []

    def test_a_hole_already_told_as_a_need_or_open_shift_is_told_once(self, admin):
        # Thursday: no Cook for the two Cook needs, and the Cook minimum
        # 11a-10p is that same hole. Friday: Ana and an open Server shift
        # 4p-11p, with 2 Servers needed 6p-9p: the open shift is the gap.
        _plan([_slot("10:00", "17:00", title="Cook", dept="Kitchen"),
               _slot("17:00", "22:00", title="Cook", dept="Kitchen")],
              [_minimum("11:00", "22:00", title="Cook", dept="Kitchen"),
               _minimum("18:00", "21:00", count=2)])
        _add(_s("2026-11-12T16:00:00", "2026-11-12T23:00:00", "e1"),
             _s("2026-11-13T16:00:00", "2026-11-14T01:00:00", "e1"),
             _open("2026-11-13T16:00:00", "2026-11-13T23:00:00"))
        wp = schedule.analyze_week(WEEK)
        assert wp.days[4].gaps[0].startswith("Cook: only 0 of 1 on shift 11a–10p")   # the week page's
        days = _days(_home(admin))
        assert days["Thu Nov 12"] == ("Unfilled needs: Cook 10a–5p, 1 more needed · "
                                      "Cook 5p–10p, 1 more needed Minimums not met: Server: only 1 of 2 "
                                      "on shift 6p–9p")
        assert days["Fri Nov 13"] == ("Open shifts: Server 4p–11p Unfilled needs: Cook 10a–5p, 1 more needed · "
                                      "Cook 5p–10p, 1 more needed")
        assert "Server: only" not in days["Fri Nov 13"]
        # A need covering only part of a minimum's gap doesn't hide it.
        _plan([_slot("10:00", "17:00", title="Cook", dept="Kitchen")],
              [_minimum("11:00", "22:00", title="Cook", dept="Kitchen")])
        thu = next(d for d in _cu().days if d.day == date(2026, 11, 12))
        assert thu.needs == ["Cook 10a–5p, 1 more needed"]
        assert thu.gaps == ["Cook: only 0 of 1 on shift 11a–10p"]

    def test_a_hole_deeper_than_what_is_told_stays_listed(self, admin):
        # Two Servers needed 6p-10p and nobody on: one open Server shift fills
        # one of the two places, so the minimum is still listed beside it.
        _plan(minimums=[_minimum("18:00", "22:00", count=2)])
        _add(_open("2026-11-12T16:00:00", "2026-11-12T23:00:00"))
        assert _days(_home(admin))["Thu Nov 12"] == (
            "Open shifts: Server 4p–11p Minimums not met: Server: only 0 of 2 on shift 6p–10p")
        # A second open shift fills both places: told once, as the open shifts.
        _add(_open("2026-11-12T17:00:00", "2026-11-12T22:00:00"))
        assert _days(_home(admin))["Thu Nov 12"] == "Open shifts: Server 4p–11p · Server 5p–10p"
        # Three needed: a need for 3 that the two open shifts half fill (1
        # more needed) and the open shifts make 3 places, for 3 short.
        _plan([_slot("18:00", "22:00", count=3)], [_minimum("18:00", "22:00", count=3)])
        thu = next(d for d in _cu().days if d.day == date(2026, 11, 12))
        assert thu.needs == ["Server 6p–10p, 1 more needed"] and thu.gaps == []
        # The need ends at 9p: from then on only 2 places for 3 short, so listed.
        _plan([_slot("18:00", "21:00", count=3)], [_minimum("18:00", "22:00", count=3)])
        thu = next(d for d in _cu().days if d.day == date(2026, 11, 12))
        assert thu.needs == ["Server 6p–9p, 1 more needed"]
        assert thu.gaps == ["Server: only 0 of 3 on shift 6p–10p"]

    def test_today_only_what_is_left_needs_covering(self, admin):
        # 5 PM: the Cook minimum ran from 4p, the need from 5p covers the rest.
        _plan([_slot("17:00", "22:00", title="Cook", dept="Kitchen")],
              [_minimum("16:00", "22:00", title="Cook", dept="Kitchen")])
        _add(_s("2026-11-10T16:00:00", "2026-11-10T23:00:00", "e1"))
        today = _cu().days[0]
        assert today.label == "Today" and today.needs == ["Cook 5p–10p, 1 more needed"]
        assert today.gaps == []


# --- Weeks: crossing into the next one, publishing ------------------------------------

class TestWeeks:
    def test_the_days_cross_into_next_week_with_two_analyses(self, admin, monkeypatch):
        calls = []
        real = schedule.analyze_week
        monkeypatch.setattr(schedule, "analyze_week",
                            lambda ws, *a, **k: calls.append(ws) or real(ws, *a, **k))
        _add(_open("2026-11-14T16:00:00", "2026-11-15T01:00:00"),
             _open("2026-11-15T16:00:00", "2026-11-15T23:00:00", "Cook", "Kitchen"))
        assert _days(_home(admin)) == {"Sat Nov 14": "Open shifts: Server 4p–1a",
                                       "Sun Nov 15": "Open shifts: Cook 4p–11p"}
        assert calls == [WEEK, NEXT]

    def test_monday_weeks(self, admin, monkeypatch):
        s = repo.load_settings()
        s.overtime.week_start_weekday = 0
        repo.save_settings(s)
        calls = []
        real = schedule.analyze_week
        monkeypatch.setattr(schedule, "analyze_week",
                            lambda ws, *a, **k: calls.append(ws) or real(ws, *a, **k))
        _add(_open("2026-11-15T16:00:00", "2026-11-15T23:00:00"),        # Sunday: this week
             _open("2026-11-16T16:00:00", "2026-11-16T23:00:00", "Cook", "Kitchen"))
        page = _home(admin)
        assert _days(page) == {"Sun Nov 15": "Open shifts: Server 4p–11p",
                               "Mon Nov 16": "Open shifts: Cook 4p–11p"}
        assert calls == [date(2026, 11, 9), date(2026, 11, 16)]
        card = _card(page)
        assert "This week (Nov 9 – Nov 15) isn't published yet: staff can't see it." in card
        assert "Next week (Nov 16 – Nov 22) isn't published yet: staff can't see it." in card
        assert 'href="/admin/schedule?week=2026-11-16"' in page

    def test_on_the_weeks_first_day_one_analysis_and_next_week_still_told(self, admin, monkeypatch):
        monkeypatch.setattr(admin_routes, "now_local", lambda: datetime(2026, 11, 8, 9, 0))
        calls = []
        real = schedule.analyze_week
        monkeypatch.setattr(schedule, "analyze_week",
                            lambda ws, *a, **k: calls.append(ws) or real(ws, *a, **k))
        _add(_s("2026-11-08T16:00:00", "2026-11-08T23:00:00", "e1"))
        schedule.publish(WEEK)
        card = _card(_home(admin))
        assert calls == [WEEK]
        assert "This week" not in card                          # published: nothing to say
        assert "Next week (Nov 15 – Nov 21) has no shifts yet." in card

    def test_publishing_notes(self, admin):
        _add(_s("2026-11-11T16:00:00", "2026-11-11T23:00:00", "e1"),
             _s("2026-11-16T16:00:00", "2026-11-16T23:00:00", "e1"))
        card = _card(_home(admin))
        assert "This week (Nov 8 – Nov 14) isn't published yet: staff can't see it." in card
        assert "Next week (Nov 15 – Nov 21) isn't published yet: staff can't see it." in card
        schedule.publish(WEEK)
        schedule.publish(NEXT)
        card = _card(_home(admin))
        assert "This week" not in card
        assert "Next week (Nov 15 – Nov 21) is published: staff can see it." in card
        _add(_s("2026-11-12T16:00:00", "2026-11-12T23:00:00", "e2"))
        card = _card(_home(admin))
        assert ("This week (Nov 8 – Nov 14) has changes that aren't published yet: "
                "staff still see the old version.") in card
        assert "Next week (Nov 15 – Nov 21) is published" in card

    def test_week_links(self, admin):
        _add(_s("2026-11-11T16:00:00", "2026-11-11T23:00:00", "e1"))
        page = _home(admin)
        section = re.search(r'<section id="coming-up".*?</section>', page, re.S).group(0)
        assert '<a href="/admin/schedule?week=2026-11-08" class="font-medium underline">This week</a>' in section
        assert '<a href="/admin/schedule?week=2026-11-15" class="font-medium underline">Next week</a>' in section

    def test_next_week_status_is_said_once(self, admin):
        _add(_s("2026-11-16T16:00:00", "2026-11-16T23:00:00", "e1"))
        page = _home(admin)
        assert page.count("Next week") == 1
        assert "Next week:" not in page and "draft, not published" not in page


# --- All clear, nothing scheduled -----------------------------------------------------

class TestCalmLines:
    def test_all_clear(self, admin):
        _plan([_slot("open", "close")], [_minimum("open", "close")])
        for d in range(10, 17):
            end = f"2026-11-{d + 1}T01:00:00" if d in (13, 14) else f"2026-11-{d}T23:00:00"
            _add(_s(f"2026-11-{d}T16:00:00", end, "e1"))
        card = _card(_home(admin))
        assert "Every shift for the next 7 days is covered." in card
        assert "Nothing is scheduled" not in card and "Open shifts" not in card

    def test_nothing_scheduled(self, admin):
        _plan([_slot("open", "close")])                    # needs alone don't list every day
        page = _home(admin)
        card = _card(page)
        assert "Nothing is scheduled for the next 7 days yet." in card
        assert "Every shift" not in card and "Unfilled needs" not in card
        section = re.search(r'<section id="coming-up".*?</section>', page, re.S).group(0)
        assert '<a href="/admin/schedule" class="text-indigo-600 hover:underline">Start the schedule</a>' in section
        assert "Open the schedule" not in section          # one link to the same place

    def test_only_shifts_outside_the_7_days_is_nothing_scheduled(self, admin):
        _add(_s("2026-11-18T16:00:00", "2026-11-18T23:00:00", "e1"))
        assert "Nothing is scheduled for the next 7 days yet." in _card(_home(admin))

    def test_only_shifts_over_earlier_today_is_nothing_scheduled(self, admin):
        # 5 PM: the day's only shift ended at 1 PM and nothing else is planned.
        _add(_s("2026-11-10T09:00:00", "2026-11-10T13:00:00", "e1"))
        card = _card(_home(admin))
        assert "Nothing is scheduled for the next 7 days yet." in card
        assert "Every shift" not in card


# --- Links, managers, the rest of the page -----------------------------------------------

class TestPage:
    def test_days_link_to_their_day_pages(self, admin):
        _add(_open("2026-11-10T18:00:00", "2026-11-10T23:00:00"),
             _open("2026-11-15T16:00:00", "2026-11-15T23:00:00"))
        page = _home(admin)
        links = re.findall(r'<a href="(/admin/schedule/day\?date=[^"]+)"', page)
        assert links == ["/admin/schedule/day?date=2026-11-10", "/admin/schedule/day?date=2026-11-15"]
        for url in links:
            assert admin.get(url).status_code == 200

    def test_a_manager_sees_it_with_no_pay(self, manager):
        _plan([_slot("open", "close", count=2)], [_minimum("18:00", "21:00", count=2)])
        _add(_open("2026-11-10T18:00:00", "2026-11-10T23:00:00"),
             _s("2026-11-11T16:00:00", "2026-11-11T23:00:00", "e1"))
        page = _home(manager)
        assert "Manager panel" in page
        card = _card(page)
        assert "Open shifts: Server 6p–11p" in card and "more needed" in card
        # The minimum's gaps are the same holes as the open shift and the need.
        assert "only 1 of 2 on shift" not in card and "Minimums not met" not in card
        assert not MONEY.search(page) and "37.13" not in page

    def test_other_alerts_still_show(self, admin, make_employee):
        make_employee(emp_id="e9", first="Dee", last="Low", rate=5.0)
        _add(_open("2026-11-10T18:00:00", "2026-11-10T23:00:00"))
        page = _home(admin)
        assert "below the minimum wage" in page and "Coming up: next 7 days" in page

    def test_card_comes_before_the_page_links(self, admin):
        page = _home(admin)
        assert page.index('id="coming-up"') < page.index('href="/admin/employees" class="rounded-xl')
