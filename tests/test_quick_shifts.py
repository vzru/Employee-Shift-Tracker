"""Quick fill in the shift dialog (GET /admin/schedule/quick-shifts,
app/quick_fill.py): the date's standard shifts from Staffing needs, counted
against the draft as the week and day pages count them, and a person's
recent shifts ("Same as last Fri", "Last shift"). The dialog's markup and
script are checked by reading them; clicking the picks is checked in a real
browser outside the suite."""

from __future__ import annotations

import html
import json
import re
from datetime import date, timedelta

import pytest

from app import hours, repo, schedule, staffing
from app.models import (
    BusinessHours, OpenHoursDay, ScheduledShift, SpecialDay, StaffingPlan, StaffingSlot,
)
from tests import jsutil
from tests.conftest import ADMIN_PASSWORD, new_client
from tests.test_manager import MANAGER_PASSWORD, _login, _write_admin

WEEK = date(2026, 11, 8)        # Sunday
FRI = date(2026, 11, 13)
URL = "/admin/schedule/quick-shifts"
EMPTY = {"slots": [], "recent": []}
MONEY = re.compile(r"\$\s?\d")


@pytest.fixture
def setup(data_dir, make_employee):
    """Lakeside Lanes: open 4p–11p, Fri and Sat 4p–1a. Ana Ruiz is a Server,
    Ben Ode a Server and a Cook, Cleo Park a Cook; Dev Lee has left."""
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
    make_employee(emp_id="e4", first="Dev", last="Lee", roles=[server], active=False)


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


def _slot(start, end, title="Server", dept="Restaurant", count=1, **kw) -> StaffingSlot:
    return StaffingSlot(id=repo.new_id(), department=dept, role_title=title,
                        start=start, end=end, counts=[count] * 7, **kw)


def _needs(*slots: StaffingSlot) -> None:
    staffing.save(StaffingPlan(slots=list(slots)))


def _s(start, end, emp="e1", title="Server", dept="Restaurant", sid=None, brk=0) -> ScheduledShift:
    return ScheduledShift(id=sid or repo.new_id(), employee_id=emp, department=dept,
                          role_title=title, start=start, end=end, break_minutes=brk)


def _add(*shifts: ScheduledShift) -> None:
    schedule.add_shifts(list(shifts), repo.load_settings().overtime.week_start_weekday)


def _get(client, day, employee_id="", shift_id="") -> dict:
    r = client.get(URL, params={"day": day.isoformat() if isinstance(day, date) else day,
                                "employee_id": employee_id, "shift_id": shift_id})
    assert r.status_code == 200
    return r.json()


def _short(items) -> list[tuple]:
    return [(i["label"], i.get("missing")) for i in items]


# --- Standard shifts (staffing slots) --------------------------------------------

class TestSlots:
    def test_counts_reflect_the_draft_and_short_ones_come_first(self, admin):
        _needs(_slot("open", "close", count=2),
               _slot("17:00", "22:00", title="Cook", dept="Kitchen"),
               _slot("18:00", "23:00"))
        _add(_s("2026-11-13T16:00:00", "2026-11-14T01:00:00", "e1"),
             _s("2026-11-13T17:00:00", "2026-11-13T22:00:00", "e3", "Cook", "Kitchen"))
        got = _get(admin, FRI)
        assert _short(got["slots"]) == [
            ("Server 4p–1a", 1),        # 1 of 2 filled
            ("Server 6p–11p", 1),
            ("Cook 5p–10p", 0),         # filled: after the short ones
        ]
        first = got["slots"][0]
        assert first == {
            "value": "Restaurant||Server", "department": "Restaurant", "role_title": "Server",
            "day": "2026-11-13", "start": "16:00", "end": "01:00",
            "label": "Server 4p–1a", "count": 2, "missing": 1, "open": 0,
        }
        assert got["recent"] == []      # an open shift has no recent ones

    def test_an_open_shift_counts_as_planned(self, admin):
        _needs(_slot("open", "close", count=2))
        _add(ScheduledShift(id="o1", department="Restaurant", role_title="Server",
                            start="2026-11-13T16:00:00", end="2026-11-14T01:00:00"))
        assert _short(_get(admin, FRI)["slots"]) == [("Server 4p–1a", 1)]
        # ...and says so, so the pick doesn't read as "already planned" for
        # someone: the open shift is better assigned than added again.
        assert _get(admin, FRI)["slots"][0]["open"] == 1
        assert _get(admin, FRI, employee_id="e1")["slots"][0]["open"] == 1

    def test_counts_match_the_week_and_day_pages(self, admin):
        _needs(_slot("open", "close", count=2), _slot("close-60", "close+30", title="Cook", dept="Kitchen"))
        _add(_s("2026-11-09T16:00:00", "2026-11-09T23:00:00", "e1"),
             _s("2026-11-13T16:00:00", "2026-11-14T01:00:00", "e2"),
             # Start after midnight: fill Friday's and Saturday's closing Cook
             # places, Saturday's from next week's file.
             _s("2026-11-14T00:00:00", "2026-11-14T01:30:00", "e3", "Cook", "Kitchen"),
             _s("2026-11-15T00:00:00", "2026-11-15T01:30:00", "e3", "Cook", "Kitchen"))
        wp = schedule.analyze_week(WEEK)
        for dp in wp.days:
            got = _get(admin, dp.day)["slots"]
            assert sorted((i["label"].split(" (")[0], i["count"], i["missing"]) for i in got) == sorted(
                (f"{n.slot.role_title} {n.label}", n.count, n.missing) for n in dp.needs), dp.day
        sat = {i["label"]: i["missing"] for i in _get(admin, "2026-11-14")["slots"]}
        assert sat["Cook 12a–1:30a (after midnight)"] == 0

    def test_order_among_equals_is_by_start(self, admin):
        _needs(_slot("19:00", "23:00"), _slot("16:00", "20:00"), _slot("17:00", "22:00", title="Cook", dept="Kitchen"))
        assert [i["start"] for i in _get(admin, FRI)["slots"]] == ["16:00", "17:00", "19:00"]

    def test_end_past_midnight(self, admin):
        _needs(_slot("22:00", "close+30"))
        [slot] = _get(admin, FRI)["slots"]
        assert (slot["day"], slot["start"], slot["end"], slot["label"]) == (
            "2026-11-13", "22:00", "01:30", "Server 10p–1:30a")

    def test_start_after_midnight_carries_its_date(self, admin):
        _needs(_slot("close", "close+60", title="Cook", dept="Kitchen"))
        [slot] = _get(admin, FRI)["slots"]
        assert (slot["day"], slot["start"], slot["end"], slot["label"]) == (
            "2026-11-14", "01:00", "02:00", "Cook 1a–2a (after midnight)")

    def test_closed_date_hours_not_set_and_no_slots(self, admin):
        assert _get(admin, FRI) == EMPTY                    # no staffing needs at all
        _needs(_slot("open", "close"), _slot("10:00", "14:00", title="Cook", dept="Kitchen"))
        hours.save(BusinessHours(dates={"2026-11-13": SpecialDay(name="Staff party", mode="closed")}))
        assert _get(admin, FRI)["slots"] == []              # a date set to Closed
        s = repo.load_settings()
        s.open_hours.days[0] = OpenHoursDay()               # closed on Mondays
        repo.save_settings(s)
        # Only the slot at set times applies on a regular closed day, as on the day page.
        assert _short(_get(admin, "2026-11-09")["slots"]) == [("Cook 10a–2p", 1)]
        _needs(_slot("open", "close"))
        assert _get(admin, "2026-11-09")["slots"] == []     # tied to opening: closed
        s.open_hours.days = [OpenHoursDay() for _ in range(7)]
        repo.save_settings(s)
        assert hours.day_hours(FRI - timedelta(days=1), s).unset
        assert _get(admin, FRI - timedelta(days=1))["slots"] == []   # hours not set

    def test_only_roles_the_person_holds(self, admin):
        _needs(_slot("open", "close"), _slot("17:00", "22:00", title="Cook", dept="Kitchen"))
        labels = lambda emp: [i["label"] for i in _get(admin, FRI, emp)["slots"]]
        assert labels("") == ["Server 4p–1a", "Cook 5p–10p"]
        assert labels("e1") == ["Server 4p–1a"]
        assert labels("e2") == ["Server 4p–1a", "Cook 5p–10p"]
        assert labels("e3") == ["Cook 5p–10p"]

    def test_role_spelling_follows_the_role_list(self, admin):
        _needs(_slot("open", "close", title="server", dept="restaurant"))
        [slot] = _get(admin, FRI, "e1")["slots"]
        assert (slot["value"], slot["label"]) == ("Restaurant||Server", "Server 4p–1a")

    def test_a_role_no_one_can_be_given_is_left_out(self, admin):
        _needs(_slot("open", "close", title="Mechanic", dept="Lanes"))
        assert _get(admin, FRI)["slots"] == []

    def test_monday_week_start(self, admin):
        s = repo.load_settings()
        s.overtime.week_start_weekday = 0
        repo.save_settings(s)
        _needs(_slot("open", "close", count=2))
        _add(_s("2026-11-16T16:00:00", "2026-11-16T23:00:00", "e1"))   # Monday, a week's first day
        assert _short(_get(admin, "2026-11-16")["slots"]) == [("Server 4p–11p", 1)]
        assert _short(_get(admin, "2026-11-15")["slots"]) == [("Server 4p–11p", 2)]


# --- The person's recent shifts -----------------------------------------------------

class TestRecent:
    def test_same_weekday_last_week_across_the_week_boundary(self, admin):
        # Sunday Nov 15 starts a week; last Sunday is in the week before.
        _add(_s("2026-11-08T17:00:00", "2026-11-08T22:00:00", "e1", brk=30),
             _s("2026-11-08T10:00:00", "2026-11-08T14:00:00", "e1"))
        got = _get(admin, "2026-11-15", "e1")["recent"]
        assert got[0] == {
            "value": "Restaurant||Server", "department": "Restaurant", "role_title": "Server",
            "start": "10:00", "end": "14:00", "break_minutes": 0,
            "label": "Same as last Sun: Server 10a–2p",     # the earliest that day
        }
        assert got[1]["label"] == "Last shift (Sun Nov 8): Server 5p–10p"
        assert got[1]["break_minutes"] == 30
        assert len(got) == 2

    def test_same_weekday_with_a_monday_week_start(self, admin):
        s = repo.load_settings()
        s.overtime.week_start_weekday = 0
        repo.save_settings(s)
        _add(_s("2026-11-09T16:00:00", "2026-11-09T23:00:00", "e1"))   # Mon, the week before
        assert [i["label"] for i in _get(admin, "2026-11-16", "e1")["recent"]] == [
            "Same as last Mon: Server 4p–11p"]

    def test_last_shift_is_the_latest_within_28_days(self, admin):
        _add(_s("2026-10-15T12:00:00", "2026-10-15T18:00:00", "e1"),     # 29 days before
             _s("2026-11-03T16:00:00", "2026-11-03T22:00:00", "e1"),
             _s("2026-11-10T18:00:00", "2026-11-11T01:00:00", "e1"),     # Tue, overnight
             _s("2026-11-13T16:00:00", "2026-11-13T20:00:00", "e1"),     # the day itself: not before
             _s("2026-11-12T16:00:00", "2026-11-12T23:00:00", "e2"))     # someone else's
        got = _get(admin, FRI, "e1")["recent"]
        assert [(i["label"], i["start"], i["end"]) for i in got] == [
            ("Last shift (Tue Nov 10): Server 6p–1a", "18:00", "01:00")]
        assert _get(admin, FRI, "e3")["recent"] == []

    def test_the_window_edge(self, admin):
        _add(_s("2026-10-15T12:00:00", "2026-10-15T18:00:00", "e1"))
        assert [i["label"] for i in _get(admin, "2026-11-12", "e1")["recent"]] == [
            "Last shift (Thu Oct 15): Server 12p–6p"]               # 28 days before
        assert _get(admin, "2026-11-13", "e1")["recent"] == []     # 29 days before

    def test_a_repeat_of_the_same_shift_is_dropped(self, admin):
        # Last Friday's shift is also their latest: offered once.
        _add(_s("2026-11-06T16:00:00", "2026-11-06T23:00:00", "e1"))
        assert [i["label"] for i in _get(admin, FRI, "e1")["recent"]] == [
            "Same as last Fri: Server 4p–11p"]
        # A later shift with the same role and times: still once.
        _add(_s("2026-11-11T16:00:00", "2026-11-11T23:00:00", "e1"))
        assert [i["label"] for i in _get(admin, FRI, "e1")["recent"]] == [
            "Same as last Fri: Server 4p–11p"]
        # Different times: both.
        _add(_s("2026-11-12T12:00:00", "2026-11-12T18:00:00", "e1"))
        assert [i["label"] for i in _get(admin, FRI, "e1")["recent"]] == [
            "Same as last Fri: Server 4p–11p", "Last shift (Thu Nov 12): Server 12p–6p"]

    def test_the_shift_being_edited_is_left_out(self, admin):
        _add(_s("2026-11-06T16:00:00", "2026-11-06T23:00:00", "e1", sid="lastfri"),
             _s("2026-11-10T12:00:00", "2026-11-10T18:00:00", "e1", sid="tue"))
        assert len(_get(admin, FRI, "e1")["recent"]) == 2
        assert [i["label"] for i in _get(admin, FRI, "e1", "lastfri")["recent"]] == [
            "Last shift (Tue Nov 10): Server 12p–6p"]
        assert [i["label"] for i in _get(admin, FRI, "e1", "tue")["recent"]] == [
            "Same as last Fri: Server 4p–11p"]

    def test_a_role_no_longer_held_is_skipped(self, admin):
        _add(_s("2026-11-06T09:00:00", "2026-11-06T13:00:00", "e1", "Cook", "Kitchen"),
             _s("2026-11-06T16:00:00", "2026-11-06T23:00:00", "e1"),
             _s("2026-11-11T08:00:00", "2026-11-11T12:00:00", "e1", "Cook", "Kitchen"))
        assert [i["label"] for i in _get(admin, FRI, "e1")["recent"]] == [
            "Same as last Fri: Server 4p–11p"]

    def test_unknown_or_inactive_person_gets_nothing(self, admin):
        _needs(_slot("open", "close"))
        _add(_s("2026-11-06T16:00:00", "2026-11-06T23:00:00", "e4"))
        assert _get(admin, FRI, "e4") == EMPTY
        assert _get(admin, FRI, "nobody") == EMPTY


# --- Who can ask, and what they get ---------------------------------------------------

class TestAccess:
    def _seed(self):
        _needs(_slot("open", "close", count=2), _slot("17:00", "22:00", title="Cook", dept="Kitchen"))
        _add(_s("2026-11-06T16:00:00", "2026-11-06T23:00:00", "e2", brk=30),
             _s("2026-11-13T17:00:00", "2026-11-13T22:00:00", "e2", "Cook", "Kitchen"))

    def test_manager_gets_the_same_and_no_pay(self, admin, manager):
        self._seed()
        for emp in ("", "e2"):
            a, m = _get(admin, FRI, emp), _get(manager, FRI, emp)
            assert a == m and (a["slots"] or a["recent"])
            text = json.dumps(m)
            assert "37.13" not in text and not MONEY.search(text)
            for item in m["slots"] + m["recent"]:
                assert not {"rate", "hourly_rate", "cost", "wage", "wages"} & set(item)

    def test_signed_out_is_refused(self, setup):
        r = new_client().get(URL, params={"day": "2026-11-13"})
        assert r.status_code in (303, 401, 403)

    @pytest.mark.parametrize("params", [
        {}, {"day": ""}, {"day": "nope"}, {"day": "2026-13-01"}, {"day": "13/11/2026"},
        {"day": "9999-12-31"}, {"day": "0001-01-01"}, {"day": "9999-12-31", "employee_id": "e1"},
        {"day": "0001-01-01", "employee_id": "e1"},
        {"day": "2026-11-13", "employee_id": "nobody"},
        {"day": "2026-11-13", "employee_id": "e2", "shift_id": "x" * 500},
    ])
    def test_bad_input_gives_empty_lists(self, admin, params):
        self._seed()
        r = admin.get(URL, params=params)
        assert r.status_code == 200
        got = r.json()
        assert set(got) == {"slots", "recent"}
        if params.get("shift_id"):
            assert got["recent"]            # an unknown shift id just excludes nothing
        else:
            assert got == EMPTY


# --- The dialog --------------------------------------------------------------------

class TestDialog:
    @pytest.mark.parametrize("url", ["/admin/schedule?week=2026-11-08", "/admin/schedule/day?date=2026-11-13"])
    def test_both_pages_have_quick_fill(self, admin, url):
        page = html.unescape(admin.get(url).text)
        assert 'id="quick-fill"' in page and ">Quick fill</span>" in page
        assert 'x-for="c in quickChips()"' in page and '@click="applyQuick(c)"' in page
        assert ':aria-pressed="quickOn(c)"' in page and "c.missing + ' needed'" in page
        assert 'x-show="c.open > 0"' in page and "c.open + ' open'" in page
        assert 'type="button" @click="applyQuick(c)"' in page       # never submits the form
        assert "loadQuick(true)" in page                            # the date reloads it

    def test_a_pick_covered_by_an_open_shift_says_so(self):
        # Not just "already planned": adding it for someone would leave the
        # open shift on the kiosk, so the tooltip says to assign that instead.
        title = jsutil.method(jsutil.read(), "quickTitle")
        for bit in ("Number(c.open)", "'an open shift covers it'",
                    "assign ${them} on the roster rather than add another", "besides ${plural(open, 'open shift')}"):
            assert jsutil.has(title, bit), bit

    def test_manager_page_has_it_too(self, manager):
        assert 'id="quick-fill"' in manager.get("/admin/schedule/day?date=2026-11-13").text

    def test_who_can_work_it_keys_include_the_index(self, admin):
        # Two identical blocker texts (two identical shifts) must not share a key.
        page = html.unescape(admin.get("/admin/schedule?week=2026-11-08").text)
        assert 'x-for="(b, i) in c.blockers" :key="i + \':\' + b"' in page
        assert 'x-for="(w, i) in c.warnings" :key="i + \':\' + w"' in page
        assert ':key="b"' not in page and ':key="w"' not in page

    def test_two_identical_shifts_give_two_identical_blockers(self, admin):
        # What the key fix is for: the list really can repeat a text.
        _add(_s("2026-11-13T16:00:00", "2026-11-13T22:00:00", "e1"),
             _s("2026-11-13T16:00:00", "2026-11-13T22:00:00", "e1"))
        r = admin.get("/admin/schedule/candidates", params={
            "role": "Restaurant||Server", "day": "2026-11-13", "start": "17:00", "end": "21:00"})
        ana = next(c for c in r.json()["candidates"] if c["id"] == "e1")
        assert len(ana["blockers"]) == 2 and ana["blockers"][0] == ana["blockers"][1]

    def test_the_script(self):
        js = jsutil.read()
        body = lambda name: jsutil.method(js, name)
        for opener in ("openAdd", "openEdit", "duplicate"):
            assert jsutil.has(body(opener), "this.loadQuick(true)"), opener
        assert jsutil.has(body("onEmployeeChange"), "this.loadQuick()")   # the person changes...
        pick = body("pick")                                               # ...or is picked
        assert jsutil.has(pick, "this.f.employee_id = c.id") and jsutil.has(pick, "this.loadQuick()")
        assert jsutil.has(body("loadQuick"), "'/admin/schedule/quick-shifts?'")
        assert jsutil.has(body("loadQuick"), "seq !== this.quickSeq")    # out-of-order answers ignored
        assert "setTimeout" in body("loadQuick")                         # debounced
        apply = body("applyQuick")
        assert jsutil.has(apply, "this.autoBreak()") and jsutil.has(apply, "this.loadCandidates()")
        assert "submit" not in apply and "post(" not in apply            # it never saves

    def test_picks_go_by_their_date(self):
        # A standard shift after midnight is for the next morning; the other
        # picks are for the date they were asked for. Editing a 1a shift on
        # Saturday must not show Saturday's own after-midnight pick (Sunday
        # 1a) as selected, and after that pick moved the date, a recent pick
        # ("Same as last Fri") goes back to Friday rather than landing on
        # Saturday.
        js = jsutil.read()
        assert jsutil.has(jsutil.method(js, "quickDay"), "return (c.kind === 'slot' && c.day) || this.quick.day;")
        assert jsutil.has(jsutil.method(js, "quickOn"), "this.quickDay(c) === f.date")
        apply = jsutil.method(js, "applyQuick")
        assert jsutil.has(apply, "day = this.quickDay(c)")
        assert jsutil.has(apply, "if (day && day !== f.date) { f.date = day; this.syncAlso(); }")

    def test_a_person_change_that_changes_the_role_reloads_who_can_work_it(self):
        # Otherwise the list stays empty and says "No active employee holds
        # this role" for a role the person just chosen holds.
        body = jsutil.squash(jsutil.method(jsutil.read(), "onEmployeeChange"))
        role_set = body.index(jsutil.squash("this.f.role = choices.length"))
        assert body.index(jsutil.squash("this.loadCandidates()")) > role_set
