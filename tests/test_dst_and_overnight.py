"""Daylight saving (real time across the clock changes, the repeated hour)
and staffing needs that run past midnight."""

from __future__ import annotations

from datetime import date, datetime, timedelta

import pytest

from app import breaks, hours, payroll, repo, schedule, staffing, timeutil
from app.models import (
    BusinessHours, OpenHoursDay, ScheduledShift, Shift, ShiftBreak, SpecialDay, StaffingMinimum,
    StaffingPlan,
    StaffingSlot,
)
from app.timeutil import elapsed_hours, hours_between, parse_iso, to_iso

H = timedelta(hours=1)


@pytest.fixture
def toronto(monkeypatch):
    """Ontario's 2026 clock changes, whatever this PC's time zone: EDT from
    Mar 8 2 AM, back to EST on Nov 1, when 1–2 AM happens twice."""
    def offset(dt: datetime) -> timedelta:
        if datetime(2026, 3, 8, 2) <= dt < datetime(2026, 11, 1, 1):
            return -4 * H
        if datetime(2026, 11, 1, 1) <= dt < datetime(2026, 11, 1, 2):
            return -5 * H if dt.fold else -4 * H
        return -5 * H
    monkeypatch.setattr(timeutil, "utc_offset", offset)


class TestClockChanges:
    def test_real_hours_across_the_change(self, toronto):
        assert hours_between("2026-10-31T21:00:00", "2026-11-01T03:00:00") == 7.0
        assert hours_between("2026-03-07T21:00:00", "2026-03-08T03:00:00") == 5.0
        assert hours_between("2026-07-01T21:00:00", "2026-07-02T03:00:00") == 6.0

    def test_repeated_hour_round_trips(self, toronto):
        second = datetime(2026, 11, 1, 1, 30, fold=1)
        assert to_iso(second) == "2026-11-01T01:30:00-05:00"
        assert parse_iso(to_iso(second)).fold == 1
        assert to_iso(second.replace(fold=0)) == "2026-11-01T01:30:00"
        assert hours_between("2026-11-01T01:30:00", "2026-11-01T01:30:00-05:00") == 1.0

    def test_payroll_pays_the_extra_hour(self, toronto, settings_writer, make_employee, make_shift):
        settings_writer()
        make_employee()
        make_shift("2026-10-31T21:00:00", "2026-11-01T03:00:00")
        row = payroll.compute_payroll(date(2026, 10, 25), date(2026, 11, 7))[0]
        assert row.regular_hours == pytest.approx(7.0)

    def test_rest_between_shifts_is_real_time(self, toronto, settings_writer, make_employee,
                                              make_shift):
        # Off 00:30 to 07:30 by the wall clock, but 8 real hours: no flag.
        settings_writer()
        make_employee()
        make_shift("2026-10-31T16:30:00", "2026-11-01T00:30:00")
        make_shift("2026-11-01T07:30:00", "2026-11-01T15:30:00")
        rows = payroll.compute_payroll(date(2026, 10, 25), date(2026, 11, 7))
        assert not any("off since" in r for f in rows[0].flagged_shifts for r in f.reasons)

    def test_planned_shift_hours(self, toronto, settings_writer, make_employee):
        settings_writer()
        make_employee()
        schedule.add_shifts([ScheduledShift(
            id="p1", employee_id="e1", department="Restaurant", role_title="Cook",
            start="2026-10-31T21:00:00", end="2026-11-01T03:00:00")], 6)
        assert schedule.analyze_week(date(2026, 10, 25)).shifts[0].hours == 7.0

    def test_break_across_the_change(self, toronto):
        def ends(start: str) -> str:
            shift = Shift(id="s", employee_id="e1", clock_in="2026-10-31T21:00:00",
                          clock_out="2026-11-01T03:00:00",
                          breaks=[ShiftBreak(id="b", start=start, minutes=30)])
            assert breaks.taken_minutes(shift) == 30
            return to_iso(breaks.spans(shift)[0].end)
        # 30 minutes after the first 1:45 is the second 1:15.
        assert ends("2026-11-01T01:45:00") == "2026-11-01T01:15:00-05:00"
        assert ends("2026-11-01T01:45:00-05:00") == "2026-11-01T02:15:00"

    def test_kiosk_time_in_the_repeated_hour(self, toronto, client, settings_writer,
                                             make_employee, make_shift, monkeypatch):
        settings_writer()
        make_employee()
        make_shift("2026-10-31T21:00:00", None)
        from app.routes import kiosk
        now = lambda: datetime(2026, 11, 1, 1, 42, fold=1)
        monkeypatch.setattr(kiosk, "now_local", now)
        # The open-shift lookup looks back from "now" too; left on the real
        # date, the shift fell out of its window once that was 6 weeks on.
        monkeypatch.setattr(repo, "now_local", now)
        client.post("/clock", data={"employee_id": "e1", "role_id": "r1",
                                    "timestamp": "2026-11-01T01:40"})
        shift = repo.load_week_shifts(date(2026, 10, 25))[0]
        assert shift.clock_out == "2026-11-01T01:40:00-05:00"
        assert shift.hours == pytest.approx(5.67)

    def test_admin_edit_keeps_or_resolves_the_repeated_hour(self, toronto, admin_client,
                                                            make_employee, make_shift):
        make_employee()
        sid = make_shift("2026-11-01T00:45:00", "2026-11-01T01:15:00-05:00")
        form = {"week_start": "2026-11-01", "shift_id": sid, "clock_in": "2026-11-01T00:45",
                "clock_out": "2026-11-01T01:15"}
        admin_client.post("/admin/shifts/edit", data=form)
        assert repo.load_week_shifts(date(2026, 11, 1))[0].clock_out == "2026-11-01T01:15:00-05:00"
        # A new time typed before the clock-in can only be the second 1:10.
        admin_client.post("/admin/shifts/edit", data={**form, "clock_in": "2026-11-01T01:20",
                                                      "clock_out": "2026-11-01T01:10"})
        s = repo.load_week_shifts(date(2026, 11, 1))[0]
        assert (s.clock_in, s.clock_out) == ("2026-11-01T01:20:00", "2026-11-01T01:10:00-05:00")
        assert s.hours == pytest.approx(0.83)

    def test_elapsed_handles_open_ended_sentinels(self):
        assert elapsed_hours(datetime.min, datetime(2026, 1, 1)) > 0


class TestNeedsAfterMidnight:
    """Closing at 2 AM puts "close-120" at midnight: the slot is filled by a
    shift starting the next date, here in the next week's file."""

    @pytest.fixture
    def late_saturday(self, settings_writer, make_employee):
        settings_writer()
        s = repo.load_settings()
        s.open_hours.days = [OpenHoursDay(open="16:00", close="23:00")] * 7
        repo.save_settings(s)
        hours.save(BusinessHours(dates={"2026-11-14": SpecialDay(
            name="Glow bowl", mode="custom", open="09:00", close="02:00")}))
        for eid in ("e1", "e2"):
            make_employee(emp_id=eid, first=eid, last="X", roles=[
                {"id": f"r{eid}", "title": "Janitor", "department": "Maintenance",
                 "hourly_rate": 18.0}])

    def _add(self, emp, start, end):
        schedule.add_shifts([ScheduledShift(
            id=repo.new_id(), employee_id=emp, department="Maintenance", role_title="Janitor",
            start=start, end=end)], 6)

    def test_slot_after_midnight_is_filled(self, late_saturday):
        staffing.save(StaffingPlan(slots=[StaffingSlot(
            id="s1", department="Maintenance", role_title="Janitor", start="close-120",
            end="close+90", counts=[0, 0, 0, 0, 0, 1, 0])]))
        self._add("e1", "2026-11-15T00:00:00", "2026-11-15T03:30:00")   # next week's file
        wp = schedule.analyze_week(date(2026, 11, 8))
        need = wp.days[6].needs[0]
        assert (need.missing, need.who) == (0, ["e1 X"])
        assert schedule.fill_needs(wp, repo.load_settings()) == 0
        assert len(schedule.load_week(date(2026, 11, 15)).shifts) == 1

    def test_one_shift_fills_one_day(self, late_saturday):
        # Friday's and Saturday's late slots can't both use Saturday's shift.
        staffing.save(StaffingPlan(slots=[StaffingSlot(
            id="s1", department="Maintenance", role_title="Janitor", start="22:00",
            end="04:00", counts=[0, 0, 0, 0, 1, 1, 0])]))
        self._add("e1", "2026-11-14T00:00:00", "2026-11-14T04:00:00")
        wp = schedule.analyze_week(date(2026, 11, 8))
        assert [d.needs[0].missing for d in wp.days[5:7]] == [0, 1]

    def test_minimum_counts_shifts_starting_after_midnight(self, late_saturday):
        staffing.save(StaffingPlan(minimums=[StaffingMinimum(
            id="m1", department="Maintenance", role_title="Janitor", start="22:00",
            end="close", counts=[0, 0, 0, 0, 0, 1, 0])]))
        self._add("e1", "2026-11-14T20:00:00", "2026-11-15T00:00:00")
        self._add("e2", "2026-11-15T00:00:00", "2026-11-15T03:00:00")
        assert schedule.analyze_week(date(2026, 11, 8)).days[6].gaps == []
