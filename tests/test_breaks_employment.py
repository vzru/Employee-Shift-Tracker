"""Planned break times (place_breaks), employment details and their
reminders, and the ESA 48-hour week."""

from __future__ import annotations

from datetime import date, datetime

import pytest

from app import assign, employment, payroll, repo, schedule, schedule_undo, staffing
from app.models import Employee, ScheduledShift, StaffingMinimum, StaffingPlan, StaffingSlot

WEEK = date(2026, 11, 8)        # Sunday
MON = "2026-11-09"


def _sh(emp, start, end, title="Server", brk=30, at=None, dept="Restaurant"):
    return ScheduledShift(id=repo.new_id(), employee_id=emp, department=dept, role_title=title,
                          start=f"{MON}T{start}:00" if len(start) == 5 else start,
                          end=f"{MON}T{end}:00" if len(end) == 5 else end,
                          break_minutes=brk, break_at=at)


def _servers(make_employee, n):
    for i in range(1, n + 1):
        make_employee(emp_id=f"e{i}", first=f"S{i}", last="X", roles=[
            {"id": f"r{i}", "title": "Server", "department": "Restaurant", "hourly_rate": 18.0}])


def _minimum(count, title="Server", start="16:00", end="23:00"):
    return StaffingMinimum(id=repo.new_id(), department="Restaurant", role_title=title,
                           start=start, end=end, counts=[count, 0, 0, 0, 0, 0, 0])


def _breaks(ws=WEEK):
    wp = schedule.analyze_week(ws)
    return {p.shift.employee_id: p.break_span for p in wp.shifts}, wp


class TestPlanBreaks:
    def test_staggered_to_keep_the_minimum(self, settings_writer, make_employee):
        settings_writer()
        _servers(make_employee, 3)
        staffing.save(StaffingPlan(minimums=[_minimum(2)]))
        schedule.add_shifts([_sh(f"e{i}", "16:00", "23:00") for i in (1, 2, 3)], 6)
        report = schedule.place_breaks(WEEK)
        assert (report.placed, report.short) == (3, [])
        spans, wp = _breaks()
        spans = sorted(spans.values())
        assert all(a[1] <= b[0] for a, b in zip(spans, spans[1:]))     # no two at once
        assert wp.days[1].gaps == []

    def test_within_the_shift_window(self, settings_writer, make_employee):
        # 8h shift: not in the first or last hour, at most 5h worked before it.
        settings_writer()
        _servers(make_employee, 1)
        schedule.add_shifts([_sh("e1", "10:00", "18:00")], 6)
        schedule.place_breaks(WEEK)
        (b0, b1), = _breaks()[0].values()
        assert datetime(2026, 11, 9, 12, 30) <= b0 <= datetime(2026, 11, 9, 15, 0)
        assert b0.minute % 15 == 0 and (b1 - b0).seconds == 1800

    def test_prefers_quiet_time(self, settings_writer, make_employee):
        settings_writer()
        _servers(make_employee, 1)
        staffing.save(StaffingPlan(slots=[StaffingSlot(
            id="s1", department="Restaurant", role_title="Server", start="18:00", end="21:00",
            counts=[3, 0, 0, 0, 0, 0, 0])]))
        schedule.add_shifts([_sh("e1", "16:00", "23:00")], 6)
        schedule.place_breaks(WEEK)
        (b0, b1), = _breaks()[0].values()
        assert b1 <= datetime(2026, 11, 9, 18) or b0 >= datetime(2026, 11, 9, 21)

    def test_reports_when_a_minimum_cant_be_kept(self, settings_writer, make_employee):
        settings_writer()
        _servers(make_employee, 2)
        staffing.save(StaffingPlan(minimums=[_minimum(2)]))
        schedule.add_shifts([_sh(f"e{i}", "16:00", "23:00") for i in (1, 2)], 6)
        report = schedule.place_breaks(WEEK)
        assert len(report.short) == 2 and "under its minimum" in report.message()
        # The check sees people on break as off the floor.
        gaps = _breaks()[1].days[1].gaps
        assert any("only 1 of 2 working" in g and "on break)" in g for g in gaps)

    def test_a_shortage_is_not_worded_as_a_break(self, settings_writer, make_employee):
        # Two Servers needed 4p-11p. S1 works 4p-11p with a break at 9p; S2
        # only 4p-8p. From 8p only 1 of 2 is on shift: a 3-hour shortage, not
        # a break, even though S1's break takes it to 0 for half an hour.
        settings_writer()
        _servers(make_employee, 2)
        staffing.save(StaffingPlan(minimums=[_minimum(2)]))
        schedule.add_shifts([_sh("e1", "16:00", "23:00", at=300), _sh("e2", "16:00", "20:00", brk=0)], 6)
        gaps = _breaks()[1].days[1].min_gaps
        assert [(g.text, g.breaks_only) for g in gaps] == [
            ("Server: only 1 of 2 on shift 8p–11p (0 while S1 X is on break 9p–9:30p)", False)]
        assert (gaps[0].department, gaps[0].role_title) == ("Restaurant", "Server")
        # Now S2 stays till 11p too, and S1's break is the only dip: breaks only.
        schedule.add_shifts([_sh("e2", "20:00", "23:00", brk=0)], 6)
        gaps = _breaks()[1].days[1].min_gaps
        assert [(g.text, g.breaks_only) for g in gaps] == [
            ("Server: only 1 of 2 working 9p–9:30p (S1 X on break)", True)]

    def test_a_break_next_to_a_shortage_is_its_own_stretch(self, settings_writer, make_employee):
        # S2 leaves at 8p and S1's break is 7:30p-8p, just before: the break
        # dip (2 on shift) and the shortage after it (1 on shift) are told apart.
        settings_writer()
        _servers(make_employee, 2)
        staffing.save(StaffingPlan(minimums=[_minimum(2)]))
        schedule.add_shifts([_sh("e1", "16:00", "23:00", at=210), _sh("e2", "16:00", "20:00", brk=0)], 6)
        gaps = _breaks()[1].days[1].min_gaps
        assert [(g.text, g.breaks_only) for g in gaps] == [
            ("Server: only 1 of 2 working 7:30p–8p (S1 X on break)", True),
            ("Server: only 1 of 2 on shift 8p–11p", False)]

    def test_a_shift_whose_person_is_gone_is_someone(self, settings_writer, make_employee):
        # A shift for an id that is no longer an employee (a hand edit, a
        # restored file), on break inside a shortage: the warning says
        # "someone", rather than failing every schedule page.
        settings_writer()
        _servers(make_employee, 1)
        staffing.save(StaffingPlan(minimums=[_minimum(3)]))
        schedule.add_shifts([_sh("e1", "16:00", "23:00", brk=0), _sh("gone", "16:00", "23:00", at=120)], 6)
        gaps = _breaks()[1].days[1].min_gaps
        assert [g.text for g in gaps] == [
            "Server: only 2 of 3 on shift 4p–11p (1 while someone is on break 6p–6:30p)"]
        # The same with the minimum met but for the break: a break-only dip.
        staffing.save(StaffingPlan(minimums=[_minimum(2)]))
        gaps = _breaks()[1].days[1].min_gaps
        assert [(g.text, g.breaks_only) for g in gaps] == [
            ("Server: only 1 of 2 working 6p–6:30p (someone on break)", True)]

    def test_keep_existing_and_undo(self, settings_writer, make_employee):
        settings_writer()
        _servers(make_employee, 2)
        schedule.add_shifts([_sh("e1", "16:00", "23:00", at=120), _sh("e2", "16:00", "23:00")], 6)
        with schedule_undo.recording("Planned breaks"):
            assert schedule.place_breaks(WEEK, replace=False).placed == 1
        assert schedule.find_shift(WEEK, schedule.load_week(WEEK).shifts[0].id).break_at == 120
        assert schedule.load_week(WEEK).shifts[1].break_at is not None
        target = schedule_undo.undo_target([WEEK])
        assert target.ok and target.label == "Planned breaks"
        schedule_undo.apply_undo(target.id)
        assert [s.break_at for s in schedule.load_week(WEEK).shifts] == [120, None]

    def test_templates_and_copy_keep_the_time(self, settings_writer, make_employee):
        settings_writer()
        _servers(make_employee, 1)
        schedule.add_shifts([_sh("e1", "16:00", "23:00", at=180)], 6)
        t = schedule.save_template_from_week("T", WEEK, keep_employees=True)
        assert t.shifts[0].break_at == 180
        schedule.copy_week_forward(WEEK, 1, True, "skip", repo.load_employees())
        assert schedule.load_week(date(2026, 11, 15)).shifts[0].break_at == 180


class TestBreakRoutes:
    def test_dialog_move_plan_and_kiosk(self, admin_client, make_employee):
        make_employee()
        form = {"return_to": "/admin/schedule?week=2026-11-08", "employee_id": "e1",
                "role": "Restaurant||Cook", "day": MON, "start": "16:00", "end": "22:00",
                "break_minutes": "30", "break_time": "19:00"}
        admin_client.post("/admin/schedule/shift/save", data=form)
        s = schedule.load_week(WEEK).shifts[0]
        assert s.break_at == 180
        r = admin_client.post("/admin/schedule/shift/save", data={**form, "break_time": "21:45"})
        assert "fit" in r.headers["location"]
        # Moving the whole shift moves the break; cutting it short drops it.
        move = {"shift_id": s.id, "week": "2026-11-08"}
        admin_client.post("/admin/schedule/shift/move",
                          data={**move, "start": f"{MON}T17:00", "end": f"{MON}T23:00"})
        assert schedule.load_week(WEEK).shifts[0].break_at == 180
        admin_client.post("/admin/schedule/shift/move",
                          data={**move, "start": f"{MON}T17:00", "end": f"{MON}T20:15"})
        assert schedule.load_week(WEEK).shifts[0].break_at is None
        r = admin_client.post("/admin/schedule/breaks/plan",
                              data={"week": "2026-11-08", "return_to": "/admin/schedule?week=2026-11-08"})
        assert "Planned 1 break" in r.headers["location"].replace("+", " ")
        assert schedule.load_week(WEEK).shifts[0].break_at is not None
        admin_client.post("/admin/schedule/publish", data={"week": "2026-11-08"})
        assert "Break " in admin_client.get("/schedule?week=2026-11-08").text
        assert "Plan breaks" in admin_client.get(f"/admin/schedule/day?date={MON}").text


class TestEmployment:
    def _emp(self, **kw):
        return Employee(id="e1", first_name="Jane", last_name="Doe", **kw)

    def test_reminders(self):
        today = date(2026, 11, 8)
        names = lambda emps: [r.text for r in employment.reminders(emps, today)]  # noqa: E731
        assert "vacation pay should be at least 6%" in names([self._emp(hire_date="2021-06-01")])[0]
        assert names([self._emp(hire_date="2021-06-01", vacation_pay_percent=6)]) == []
        assert "Turned 18" in names([self._emp(birth_date="2008-10-01", student=True)])[0]
        assert "Last day was" in names([self._emp(end_date="2026-11-01")])[0]
        soon = employment.reminders([self._emp(end_date="2026-11-20")], today)
        assert not soon[0].due
        assert employment.service_label(self._emp(hire_date="2023-08-08"), today) == "3 yrs 3 mo"

    def test_no_shifts_after_the_last_day(self, settings_writer, make_employee):
        settings_writer()
        make_employee()
        emps = repo.load_employees()
        emps[0].end_date = "2026-11-08"
        repo.save_employees(emps)
        schedule.add_shifts([_sh("e1", "16:00", "22:00", title="Cook")], 6)
        p = schedule.analyze_week(WEEK).shifts[0]
        assert "After their last day (Sun Nov 8)" in p.blocking
        cands = assign.candidates("Restaurant", "Cook", datetime(2026, 11, 9, 16), datetime(2026, 11, 9, 22))
        assert "After their last day (Sun Nov 8)" in cands[0].blockers

    def test_edit_form_saves_details(self, admin_client, make_employee):
        make_employee()
        roles = '[{"id": "r1", "title": "Cook", "department": "Restaurant", "hourly_rate": 20}]'
        base = {"first_name": "Jane", "last_name": "Doe", "roles_json": roles, "active": "on",
                "vacation_pay_percent": "4"}
        admin_client.post("/admin/employees/e1/edit", data={
            **base, "hire_date": "2021-06-01", "phone": "705-555-0100",
            "excess_hours_agreement": "on"})
        e = repo.get_employee("e1")
        assert (e.hire_date, e.phone, e.excess_hours_agreement) == ("2021-06-01", "705-555-0100", True)
        assert "6%" in admin_client.get("/admin").text
        r = admin_client.post("/admin/employees/e1/edit", data={**base, "hire_date": "2026-13-40"})
        assert "valid+date" in r.headers["location"]


class TestFortyEightHours:
    def _long_week(self, make_shift, days=5):
        for d in range(9, 9 + days):         # Mon.. 10h shifts
            make_shift(f"2026-11-{d:02d}T08:00:00", f"2026-11-{d:02d}T18:00:00")

    def test_payroll_flags_without_agreement(self, settings_writer, make_employee, make_shift):
        settings_writer()
        make_employee()
        self._long_week(make_shift)
        row = payroll.compute_payroll(date(2026, 11, 8), date(2026, 11, 14))[0]
        assert row.excess_hours_weeks == ["Nov 8"]
        assert "NEEDS A WRITTEN EXCESS HOURS AGREEMENT" in payroll.to_csv(
            [row], date(2026, 11, 8), date(2026, 11, 14))
        emps = repo.load_employees()
        emps[0].excess_hours_agreement = True
        repo.save_employees(emps)
        assert payroll.compute_payroll(date(2026, 11, 8), date(2026, 11, 14))[0].excess_hours_weeks == []

    def test_schedule_and_candidates_warn(self, settings_writer, make_employee):
        settings_writer()
        make_employee()
        schedule.add_shifts([_sh("e1", f"2026-11-{d:02d}T08:00:00", f"2026-11-{d:02d}T18:00:00",
                                 title="Cook", brk=0) for d in range(9, 14)], 6)
        row = schedule.analyze_week(WEEK).rows[0]
        assert any("over 48h" in w for w in row.warnings)
        c = assign.candidates("Restaurant", "Cook", datetime(2026, 11, 14, 8), datetime(2026, 11, 14, 12))[0]
        assert any("over 48h" in w for w in c.warnings)
