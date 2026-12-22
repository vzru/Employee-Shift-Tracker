"""Faster schedule building: adding a shift on several days at once,
duplicating selected shifts, a date's normal hours for Custom, and the
typed time picker replacing every native time field."""

from __future__ import annotations

import re
from datetime import date, timedelta

import pytest

from app import hours, repo, schedule, schedule_changes, schedule_undo
from app.models import BusinessHours, OpenHoursDay, ScheduledShift, Season

WEEK = date(2026, 11, 8)       # Sunday
WSW = 6


@pytest.fixture
def setup(settings_writer, make_employee):
    settings_writer()
    s = repo.load_settings()
    for wd in range(7):
        s.open_hours.days[wd] = OpenHoursDay(open="11:00", close="23:00")
    repo.save_settings(s)
    make_employee(emp_id="e1", first="Ana", last="Ruiz")
    make_employee(emp_id="e2", first="Ben", last="Ode")


def _add(client, **fields):
    data = {"return_to": f"/admin/schedule?week={WEEK.isoformat()}",
            "employee_id": "e1", "role": "Restaurant||Cook", "day": "2026-11-09",
            "start": "16:00", "end": "22:00", "break_minutes": "30", "break_time": "19:00"}
    data.update(fields)
    return client.post("/admin/schedule/shift/save", data=data)


def _starts(week=WEEK):
    return sorted(s.start for s in schedule.load_week(week).shifts)


class TestAddOnSeveralDays:
    def test_also_days(self, admin_client, setup):
        r = _add(admin_client, also=["2026-11-10", "2026-11-12", "2026-11-09", "2026-11-12"])
        assert "3+shifts+added" in r.headers["location"]
        assert _starts() == ["2026-11-09T16:00:00", "2026-11-10T16:00:00", "2026-11-12T16:00:00"]
        shifts = schedule.load_week(WEEK).shifts
        assert {(s.employee_id, s.break_minutes, s.break_at, s.series_id) for s in shifts} == {("e1", 30, 180, None)}
        assert len({s.id for s in shifts}) == 3

    def test_overnight_on_each_day(self, admin_client, setup):
        _add(admin_client, start="18:00", end="01:00", break_time="", also=["2026-11-14"])
        s = sorted(schedule.load_week(WEEK).shifts, key=lambda s: s.start)
        assert [(x.start, x.end) for x in s] == [
            ("2026-11-09T18:00:00", "2026-11-10T01:00:00"),
            ("2026-11-14T18:00:00", "2026-11-15T01:00:00"),   # Saturday into next week's Sunday
        ]

    def test_also_with_repeat_makes_a_series_per_day(self, admin_client, setup):
        r = _add(admin_client, also=["2026-11-11"], repeat_until="2026-11-23")
        assert "5+shifts+added" in r.headers["location"]     # Mon x3 (9, 16, 23), Wed x2 (11, 18)
        all_shifts = [s for k in range(3) for s in schedule.load_week(WEEK + timedelta(weeks=k)).shifts]
        by_series: dict[str, list[str]] = {}
        for s in all_shifts:
            by_series.setdefault(s.series_id, []).append(s.start[:10])
        assert sorted(sorted(v) for v in by_series.values()) == [
            ["2026-11-09", "2026-11-16", "2026-11-23"], ["2026-11-11", "2026-11-18"]]

    def test_single_day_messages_unchanged(self, admin_client, setup):
        assert "ok=Shift+added" in _add(admin_client).headers["location"]
        r = _add(admin_client, day="2026-11-10", repeat_until="2026-11-24")
        assert "3+weekly+shifts+added" in r.headers["location"]

    def test_bad_also(self, admin_client, setup):
        r = _add(admin_client, also=["nope"])
        assert "err=" in r.headers["location"]
        days = [(date(2026, 11, 9) + timedelta(days=k)).isoformat() for k in range(1, 8)]
        r = _add(admin_client, also=days)
        assert "err=" in r.headers["location"]
        assert schedule.load_week(WEEK).shifts == []


class TestBulkDuplicate:
    def _seed(self):
        schedule.add_shifts([
            ScheduledShift(id="a", series_id="ser", employee_id="e1", department="Restaurant",
                           role_title="Cook", start="2026-11-09T12:00:00", end="2026-11-09T16:00:00"),
            ScheduledShift(id="b", employee_id=None, department="Restaurant",
                           role_title="Cook", start="2026-11-13T18:00:00", end="2026-11-14T01:00:00"),
        ], WSW)

    def test_copy_a_day_later_keeps_originals(self, setup):
        self._seed()
        with schedule_undo.recording("Duplicated 2 shifts to the next day"):
            done, skipped = schedule_changes.bulk_change(WEEK, ["a", "b"], "copy", [], days=1, wsw=WSW)
        assert (done, skipped) == (2, 0)
        w = schedule.load_week(WEEK)
        assert sorted(s.start for s in w.shifts) == [
            "2026-11-09T12:00:00", "2026-11-10T12:00:00", "2026-11-13T18:00:00", "2026-11-14T18:00:00"]
        copies = [s for s in w.shifts if s.id not in ("a", "b")]
        assert all(s.series_id is None for s in copies)
        assert {s.employee_id for s in copies} == {"e1", None}
        target = schedule_undo.undo_target([WEEK])
        assert target.ok and target.label == "Duplicated 2 shifts to the next day"
        schedule_undo.apply_undo(target.id)
        assert {s.id for s in schedule.load_week(WEEK).shifts} == {"a", "b"}

    def test_copy_to_next_week_can_be_undone_there(self, setup):
        self._seed()
        nxt = WEEK + timedelta(weeks=1)
        schedule.add_shifts([ScheduledShift(id="c", employee_id="e2", department="Restaurant",
                                            role_title="Cook", start="2026-11-17T12:00:00",
                                            end="2026-11-17T16:00:00")], WSW)
        with schedule_undo.recording("Duplicated 1 shift into next week"):
            schedule_changes.bulk_change(WEEK, ["a"], "copy", [], days=7, wsw=WSW)
        assert {s.id for s in schedule.load_week(WEEK).shifts} == {"a", "b"}
        assert sorted(s.start for s in schedule.load_week(nxt).shifts) == [
            "2026-11-16T12:00:00", "2026-11-17T12:00:00"]
        target = schedule_undo.undo_target([nxt])
        assert target.ok and target.label == "Duplicated 1 shift into next week"
        schedule_undo.apply_undo(target.id)
        assert [s.id for s in schedule.load_week(nxt).shifts] == ["c"]

    def test_route(self, admin_client, setup):
        self._seed()
        r = admin_client.post("/admin/schedule/bulk", data={
            "week": WEEK.isoformat(), "shift_ids": ["a"], "action": "copy", "copy_days": "-1"})
        assert "1+shift%28s%29+duplicated" in r.headers["location"]
        assert "2026-11-08T12:00:00" in _starts()
        r = admin_client.post("/admin/schedule/bulk", data={
            "week": WEEK.isoformat(), "shift_ids": ["a"], "action": "copy", "copy_days": "7"})
        assert "duplicated+into+next+week" in r.headers["location"]
        r = admin_client.post("/admin/schedule/bulk", data={
            "week": WEEK.isoformat(), "shift_ids": ["a"], "action": "copy", "copy_days": "3"})
        assert "err=" in r.headers["location"]
        # "A day later" still moves, whatever the duplicate list says.
        r = admin_client.post("/admin/schedule/bulk", data={
            "week": WEEK.isoformat(), "shift_ids": ["b"], "action": "later", "copy_days": "7"})
        assert "moved" in r.headers["location"]
        assert schedule.find_shift(WEEK, "b").start == "2026-11-14T18:00:00"


class TestNormalHours:
    def test_normal_day_ignores_date_settings(self, setup):
        bh = BusinessHours(seasons=[Season(id="s1", name="Summer", start="2026-07-01", end="2026-08-31",
                                           days=[OpenHoursDay(open="10:00", close="01:00")] * 7)])
        settings = repo.load_settings()
        assert hours.normal_day(date(2026, 7, 15), settings, bh).open == "10:00"
        assert hours.normal_day(date(2026, 9, 15), settings, bh).open == "11:00"

    def test_date_forms_carry_normal_hours(self, admin_client, setup):
        html = admin_client.get("/admin/schedule/hours?month=2026-12").text
        assert '"normal_label": "11a\\u201311p"' in html or '"normal_label": "11a–11p"' in html
        assert "Copy to…" in html and "Same as the regular week" not in html   # no seasons yet


class TestTimeFields:
    PAGES = [
        f"/admin/schedule?week={WEEK.isoformat()}", "/admin/schedule/day?date=2026-11-09",
        "/admin/schedule/hours", "/admin/schedule/needs", "/admin/schedule/availability",
        "/admin/schedule/templates", "/admin/settings", "/admin/payroll",
    ]

    def test_no_native_time_inputs_left(self, admin_client, setup):
        for url in self.PAGES:
            html = admin_client.get(url).text
            assert 'type="time"' not in html, url
        week = admin_client.get(self.PAGES[0]).text
        assert "timePick(" in week and 'name="start"' in week and "/static/js/timepick.js" in week

    def test_static_value_and_names(self, admin_client, setup):
        html = admin_client.get("/admin/settings").text
        assert re.search(r'<input type="hidden" name="pay_week_start_time" :value="tpValue">', html)
        assert '"value": "00:00"' in html
        assert html.count('name="auto_schedule"') == 7
        hours_html = admin_client.get("/admin/schedule/hours").text
        for wd in range(7):
            assert f'name="open_{wd}"' in hours_html and f'name="close_{wd}"' in hours_html

    def test_saving_hours_from_the_hidden_fields(self, admin_client, setup):
        data = {f"open_{i}": "11:00" for i in range(7)} | {f"close_{i}": "23:30" for i in range(7)}
        data |= {"open_6": "", "close_6": ""}
        r = admin_client.post("/admin/schedule/hours/regular", data=data)
        assert "ok=" in r.headers["location"]
        days = repo.load_settings().open_hours.days
        assert (days[0].open, days[0].close, days[6].is_open) == ("11:00", "23:30", False)
