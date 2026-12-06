"""Phase 2: availability and time off, the "who can work it" ranking, and
scheduled vs worked (attendance), with its links into payroll and holiday pay."""

from __future__ import annotations

import json
from datetime import date, datetime, timedelta

import pytest

from app import assign, attendance, availability, repo, schedule
from app.models import Availability, AvailabilityDay, ScheduledShift, TimeOff

WEEK = date(2026, 10, 4)       # a past Sunday, so statuses are settled
WSW = 6


def _sched(start, end, emp="e1", sid=None, title="Cook", brk=0):
    return ScheduledShift(id=sid or repo.new_id(), employee_id=emp, department="Restaurant",
                          role_title=title, start=start, end=end, break_minutes=brk)


@pytest.fixture
def setup(settings_writer, make_employee):
    settings_writer(ot_enabled=True)
    make_employee(emp_id="e1", first="Ana", last="Ruiz", rate=20.0)
    make_employee(emp_id="e2", first="Ben", last="Ode", rate=18.0)
    make_employee(emp_id="e3", first="Cy", last="Park", rate=19.0)


class TestAvailability:
    def test_outside_availability(self):
        a = Availability(days=[AvailabilityDay(mode="off")] + [AvailabilityDay()] * 3
                         + [AvailabilityDay(mode="between", start="16:00", end="01:00")] * 3)
        mon = datetime(2026, 10, 5, 16)
        assert availability.outside_availability(a, mon, mon + timedelta(hours=4)) == "Not available on Mondays"
        fri = datetime(2026, 10, 9, 17)
        assert availability.outside_availability(a, fri, fri + timedelta(hours=7)) is None   # to 12a
        assert "Available only 4p–1a" in availability.outside_availability(
            a, fri, fri + timedelta(hours=9))
        assert availability.outside_availability(None, fri, fri) is None

    def test_time_off_spans(self):
        t = TimeOff(id="t", employee_id="e1", start="2026-10-06", end="2026-10-07", end_time="12:00")
        assert availability.time_off_span(t) == (datetime(2026, 10, 6), datetime(2026, 10, 7, 12))
        assert availability.time_off_label(t) == "Tue Oct 6 to Wed Oct 7 12p"
        with pytest.raises(ValueError):
            TimeOff(id="x", employee_id="e1", start="2026-10-06", end="2026-10-06",
                    start_time="14:00", end_time="09:00")

    def test_week_checks(self, setup):
        availability.save_time_off([
            TimeOff(id="a", employee_id="e1", start="2026-10-06", end="2026-10-06", reason="Exam"),
            TimeOff(id="p", employee_id="e2", start="2026-10-07", end="2026-10-07", status="pending"),
            TimeOff(id="d", employee_id="e3", start="2026-10-08", end="2026-10-08", status="denied"),
        ])
        availability.save_availability("e3", Availability(
            days=[AvailabilityDay()] * 4 + [AvailabilityDay(mode="off")] + [AvailabilityDay()] * 2,
            max_hours=4))
        schedule.add_shifts([
            _sched("2026-10-06T09:00:00", "2026-10-06T13:00:00", "e1"),
            _sched("2026-10-07T09:00:00", "2026-10-07T13:00:00", "e2"),
            _sched("2026-10-08T09:00:00", "2026-10-08T13:00:00", "e3"),
            _sched("2026-10-09T09:00:00", "2026-10-09T13:00:00", "e3"),
        ], WSW)
        wp = schedule.analyze_week(WEEK)
        a, b, c, d = wp.shifts
        assert a.blocking == ["On approved time off: Tue Oct 6 (Exam)"]
        assert b.warnings == ["Time off requested (pending): Wed Oct 7"]
        assert not c.blocking and not c.warnings                     # denied doesn't count
        assert d.warnings == ["Not available on Fridays"]
        row = next(r for r in wp.rows if r.employee.id == "e3")
        assert row.warnings == ["8.0h is over their max of 4h a week"]

    def test_copy_forward_leaves_time_off_open(self, setup):
        schedule.add_shifts([_sched("2026-10-06T09:00:00", "2026-10-06T13:00:00", "e1")], WSW)
        availability.save_time_off([TimeOff(id="a", employee_id="e1", start="2026-10-13", end="2026-10-13")])
        report = schedule.copy_week_forward(WEEK, 1, True, "skip", repo.load_employees())
        assert report.opened == 1


class TestCandidates:
    def test_ranking(self, setup):
        schedule.add_shifts([
            _sched("2026-10-06T08:00:00", "2026-10-06T12:00:00", "e1"),   # busy then
            _sched("2026-10-05T09:00:00", "2026-10-05T17:00:00", "e3"),   # 8h this week
        ], WSW)
        start, end = datetime(2026, 10, 6, 10), datetime(2026, 10, 6, 14)
        names = [c.employee.id for c in assign.candidates("Restaurant", "Cook", start, end)]
        assert names == ["e2", "e3", "e1"]       # free & fewest hours, then e3, busy e1 last
        e1 = assign.candidates("Restaurant", "Cook", start, end)[-1]
        assert e1.blockers == ["Already working Tue 8a–12p"]
        assert assign.candidates("Restaurant", "Bartender", start, end) == []

    def test_overtime_and_rest_warnings(self, setup):
        schedule.add_shifts([_sched(f"2026-10-0{d}T08:00:00", f"2026-10-0{d}T19:00:00", "e1")
                             for d in (4, 5, 6, 7)], WSW)                        # 44h
        c = next(c for c in assign.candidates(
            "Restaurant", "Cook", datetime(2026, 10, 8, 2), datetime(2026, 10, 8, 6))
            if c.employee.id == "e1")
        assert "4.0h overtime" in c.warnings
        assert any("off since the previous shift" in w or "11h off" in w for w in c.warnings)

    def test_editing_excludes_itself(self, setup):
        schedule.add_shifts([_sched("2026-10-06T10:00:00", "2026-10-06T14:00:00", "e1", sid="x")], WSW)
        c = assign.candidates("Restaurant", "Cook", datetime(2026, 10, 6, 10),
                                datetime(2026, 10, 6, 14), exclude_id="x")
        assert all(not x.blockers for x in c)


class TestAttendance:
    def test_statuses(self, setup, make_shift):
        schedule.add_shifts([
            _sched("2026-10-05T09:00:00", "2026-10-05T17:00:00", "e1", sid="ontime"),
            _sched("2026-10-06T09:00:00", "2026-10-06T17:00:00", "e1", sid="late"),
            _sched("2026-10-07T09:00:00", "2026-10-07T17:00:00", "e1", sid="noshow"),
            _sched("2026-10-08T09:00:00", "2026-10-08T17:00:00", "e1", sid="auto", title="Cook"),
        ], WSW)
        schedule.publish(WEEK)
        make_shift("2026-10-05T08:58:00", "2026-10-05T16:30:00")                 # left 30m early
        make_shift("2026-10-06T09:20:00", "2026-10-06T18:00:00")                 # late 20m, stayed 60m
        make_shift("2026-10-08T09:00:00", "2026-10-09T09:00:00", auto_clocked_out=True)
        make_shift("2026-10-09T12:00:00", "2026-10-09T15:00:00", emp_id="e2")    # unscheduled
        items = {it.scheduled.id if it.scheduled else "un": it
                 for it in attendance.week_attendance(WEEK)}
        assert items["ontime"].status == "on_time" and items["ontime"].flags == ["Left 30m early"]
        assert items["late"].flags == ["Late 20m", "Stayed 1h late"]
        assert items["noshow"].status == "no_show" and items["noshow"].can_add_worked
        assert "Auto clock-out" in items["auto"].flags and items["auto"].can_use_scheduled_end
        assert items["un"].status == "unscheduled"
        summary = {p.employee_id: p for p in attendance.summarize(list(items.values()))}
        assert (summary["e1"].late, summary["e1"].no_show, summary["e1"].left_early) == (1, 1, 1)

    def test_live_statuses(self, setup):
        schedule.add_shifts([_sched("2026-10-05T09:00:00", "2026-10-05T17:00:00", "e1")], WSW)
        def status(now):
            return attendance.week_attendance(WEEK, now=now)[0].status
        assert status(datetime(2026, 10, 5, 8)) == "upcoming"
        assert status(datetime(2026, 10, 5, 9, 3)) == "due"
        assert status(datetime(2026, 10, 5, 9, 15)) == "not_in"
        assert status(datetime(2026, 10, 5, 9, 45)) == "no_show"

    def test_published_version_is_compared(self, setup):
        schedule.add_shifts([_sched("2026-10-05T09:00:00", "2026-10-05T17:00:00", "e1", sid="a")], WSW)
        schedule.publish(WEEK)
        schedule.remove_shifts(WEEK, {"a"})                       # draft edit after publishing
        assert [it.scheduled.id for it in attendance.week_attendance(WEEK)] == ["a"]

    def test_scheduled_hours_and_holiday(self, setup, make_shift):
        schedule.add_shifts([_sched("2026-10-05T09:00:00", "2026-10-05T17:00:00", "e1", brk=30),
                             _sched("2026-10-13T09:00:00", "2026-10-13T17:00:00", "e1")], WSW)
        hrs = attendance.scheduled_hours_by_employee(datetime(2026, 10, 4), datetime(2026, 10, 11), WSW)
        assert hrs == {"e1": 7.5}
        make_shift("2026-10-05T09:00:00", "2026-10-05T17:00:00")
        last, first = attendance.around_holiday(date(2026, 10, 12))["e1"]   # Thanksgiving
        assert last.status == "on_time" and first.status == "no_show"


class TestRoutes:
    def test_availability_page_and_actions(self, admin_client, setup):
        assert "Usual availability" in admin_client.get("/admin/schedule/availability").text
        r = admin_client.post("/admin/schedule/availability/save", data={
            "employee_id": "e1", "mode_4": "off", "mode_5": "between", "start_5": "16:00",
            "end_5": "01:00", "max_hours": "30"})
        assert "ok=" in r.headers["location"]
        a = availability.load_availability()["e1"]
        assert a.days[4].mode == "off" and a.days[5].end == "01:00" and a.max_hours == 30
        r = admin_client.post("/admin/schedule/availability/save", data={
            "employee_id": "e1", "mode_0": "between"})
        assert "err=" in r.headers["location"]

        r = admin_client.post("/admin/schedule/time-off/save", data={
            "employee_id": "e2", "start": "2026-12-01", "end": "2026-12-03", "status": "pending",
            "reason": "Trip"})
        t = availability.load_time_off()[0]
        assert (t.start, t.end, t.status) == ("2026-12-01", "2026-12-03", "pending")
        assert "Trip" in admin_client.get("/admin/schedule/availability").text
        admin_client.post("/admin/schedule/time-off/status", data={"id": t.id, "status": "approved"})
        assert availability.load_time_off()[0].status == "approved"
        admin_client.post("/admin/schedule/time-off/delete", data={"id": t.id})
        assert availability.load_time_off() == []

    def test_candidates_json(self, admin_client, setup):
        r = admin_client.get("/admin/schedule/candidates", params={
            "role": "Restaurant||Cook", "day": "2026-10-06", "start": "10:00", "end": "14:00"})
        assert [c["name"] for c in r.json()["candidates"]] == ["Ben Ode", "Cy Park", "Ana Ruiz"]
        assert admin_client.get("/admin/schedule/candidates").json() == {"candidates": []}

    def test_attendance_page_and_fixes(self, admin_client, setup, make_shift):
        schedule.add_shifts([
            _sched("2026-10-07T09:00:00", "2026-10-07T17:00:00", "e1", sid="noshow"),
            _sched("2026-10-08T09:00:00", "2026-10-08T17:00:00", "e2", sid="auto"),
        ], WSW)
        auto_id = make_shift("2026-10-08T09:00:00", "2026-10-09T09:00:00", emp_id="e2",
                             auto_clocked_out=True)
        page = admin_client.get(f"/admin/schedule/attendance?week={WEEK.isoformat()}").text
        assert "No-show" in page and "Add as worked" in page and "Use scheduled end (5p)" in page

        r = admin_client.post("/admin/schedule/attendance/add-worked", data={
            "week": WEEK.isoformat(), "shift_id": "noshow"})
        assert "ok=" in r.headers["location"]
        worked = [s for s in repo.load_week_shifts(WEEK) if s.employee_id == "e1"]
        assert [(s.clock_in, s.clock_out, s.role_title) for s in worked] == [
            ("2026-10-07T09:00:00", "2026-10-07T17:00:00", "Cook")]

        admin_client.post("/admin/schedule/attendance/use-scheduled-end", data={
            "week": WEEK.isoformat(), "shift_id": auto_id, "end": "2026-10-08T17:00:00"})
        fixed = next(s for s in repo.load_week_shifts(WEEK) if s.id == auto_id)
        assert fixed.clock_out == "2026-10-08T17:00:00" and fixed.hours == 8.0
        assert fixed.edited and fixed.auto_clocked_out   # both stay flagged

        r = admin_client.post("/admin/schedule/attendance/settings", data={
            "late_grace_minutes": "10", "no_show_minutes": "60", "stayed_late_minutes": "45"})
        assert repo.load_settings().scheduling.no_show_minutes == 60
        # The Settings page rebuilds settings from its form; thresholds survive.
        admin_client.post("/admin/settings", data={"auto_schedule": [""] * 7})
        assert repo.load_settings().scheduling.no_show_minutes == 60
        r = admin_client.post("/admin/schedule/attendance/settings", data={
            "late_grace_minutes": "90", "no_show_minutes": "30", "stayed_late_minutes": "0"})
        assert "err=" in r.headers["location"]

    def test_home_payroll_and_holiday_links(self, admin_client, setup, make_shift):
        now = datetime.now().replace(second=0, microsecond=0)
        start = now - timedelta(hours=2)
        schedule.add_shifts([_sched(start.strftime("%Y-%m-%dT%H:%M:00"),
                                    (start + timedelta(hours=6)).strftime("%Y-%m-%dT%H:%M:00"), "e1")], WSW)
        assert "Scheduled but not clocked in" in admin_client.get("/admin").text

        schedule.add_shifts([_sched("2026-10-05T09:00:00", "2026-10-05T17:00:00", "e2")], WSW)
        make_shift("2026-10-05T09:00:00", "2026-10-05T19:00:00", emp_id="e2")
        page = admin_client.get("/admin/payroll?start=2026-10-04&end=2026-10-10").text
        assert "Scheduled hrs" in page
        data = page.split("payrollData(", 1)[1] if "payrollData(" in page else page
        assert '"scheduled_hours": 8.0' in data and '"hours_variance": 2.0' in data

        page = admin_client.get("/admin/holiday?holiday=2026-10-12").text
        assert "Last scheduled day before: Mon Oct 5" in page
