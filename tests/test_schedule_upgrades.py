"""The scheduling review batch: closed-day checks, employee changes vs the
schedule, published conflicts, auto clock-out following open hours, moving and
bulk-editing shifts, editable templates and rotations, undoing them,
target hours, absences, publish history, kiosk extras, printing, full labour
cost, the three-hour cost, the overview, and re-filing week folders."""

from __future__ import annotations

import json
import sys
from datetime import date, datetime, timedelta
from pathlib import Path

import pytest

from app import (
    assign, attendance, availability, hours, repo, schedule, schedule_changes, schedule_undo,
    staffing,
)
from app.models import (
    Availability, BusinessHours, OpenHoursDay, ScheduledShift, SpecialDay, StaffingPlan, TimeOff,
)

WEEK = date(2026, 11, 8)       # Sunday
WSW = 6


def _s(start, end, emp="e1", sid=None, title="Cook", brk=0):
    return ScheduledShift(id=sid or repo.new_id(), employee_id=emp, department="Restaurant",
                          role_title=title, start=start, end=end, break_minutes=brk)


@pytest.fixture
def setup(settings_writer, make_employee):
    settings_writer()
    s = repo.load_settings()
    for wd in range(7):
        s.open_hours.days[wd] = OpenHoursDay(open="11:00", close="23:00")
    repo.save_settings(s)
    make_employee(emp_id="e1", first="Ana", last="Ruiz", rate=20.0)
    make_employee(emp_id="e2", first="Ben", last="Ode", rate=18.0)


class TestChecks:
    def test_closed_day_and_outside_hours(self, setup):
        hours.save(BusinessHours(dates={"2026-11-11": SpecialDay(name="Staff party", mode="closed")}))
        schedule.add_shifts([
            _s("2026-11-11T12:00:00", "2026-11-11T16:00:00", sid="closed"),
            _s("2026-11-12T05:00:00", "2026-11-12T10:00:00", sid="early"),
            _s("2026-11-13T12:00:00", "2026-11-13T16:00:00", emp=None, title="Bartender", sid="nobody"),
        ], WSW)
        by = {p.id: p for p in schedule.analyze_week(WEEK).shifts}
        assert "The business is closed Wed Nov 11 (Staff party)" in by["closed"].warnings
        assert "Over 2h outside open hours (11a–11p)" in by["early"].notes
        assert "No active employee holds this role" in by["nobody"].warnings

    def test_three_hour_cost_and_full_cost(self, setup):
        staffing.save(StaffingPlan(employer_cost_percent=10, budgets={"Restaurant": 50}))
        schedule.add_shifts([_s("2026-11-09T12:00:00", "2026-11-09T14:00:00")], WSW)   # 2h at $20
        wp = schedule.analyze_week(WEEK)
        p = wp.shifts[0]
        assert p.cost == pytest.approx(60.0)                    # costed as 3h
        assert p.full_cost == pytest.approx(60 * 1.04 * 1.10)
        assert wp.over_budget[0][1] == pytest.approx(68.64)


class TestEmployeeChanges:
    def test_rename_role_and_release(self, admin_client, setup):
        now = datetime.now().replace(microsecond=0)
        day = (now + timedelta(days=3)).date()
        schedule.add_shifts([_s(f"{day}T12:00:00", f"{day}T16:00:00", sid="x")],
                            repo.load_settings().overtime.week_start_weekday)
        roles = [{"id": "r1", "title": "Line cook", "department": "Kitchen", "hourly_rate": 20.0}]
        r = admin_client.post("/admin/employees/e1/edit", data={
            "first_name": "Ana", "last_name": "Ruiz", "roles_json": json.dumps(roles), "active": "on"})
        assert "moved+to+the+renamed+role" in r.headers["location"]
        ws = schedule.week_start_for(day, repo.load_settings().overtime.week_start_weekday)
        s = schedule.find_shift(ws, "x")
        assert (s.department, s.role_title) == ("Kitchen", "Line cook")

        r = admin_client.post("/admin/employees/e1/set-active", data={"active": "false"})
        assert "need+someone+else" in r.headers["location"]
        page = admin_client.get("/admin/employees").text
        assert "Scheduled shifts that need someone else" in page
        r = admin_client.post("/admin/schedule/employee/release", data={
            "employee_id": "e1", "return_to": "/admin/employees"})
        assert r.headers["location"].startswith("/admin/employees?ok=1+of")
        assert schedule.find_shift(ws, "x").employee_id is None

    def test_published_conflicts_on_home(self, admin_client, setup):
        now = datetime.now().replace(microsecond=0)
        day = (now + timedelta(days=2)).date()
        wsw = repo.load_settings().overtime.week_start_weekday
        schedule.add_shifts([_s(f"{day}T12:00:00", f"{day}T16:00:00")], wsw)
        schedule.publish(schedule.week_start_for(day, wsw))
        availability.save_time_off([TimeOff(id="t", employee_id="e1", start=day.isoformat(),
                                            end=day.isoformat())])
        conflicts = schedule_changes.published_conflicts(repo.load_settings(), repo.load_employees())
        assert conflicts[0]["reasons"] == ["approved time off"]
        assert "Published shifts that no longer work" in admin_client.get("/admin").text


class TestAutoClockout:
    def test_follows_holiday_close(self, setup):
        s = repo.load_settings()
        s.auto_clockout.schedule_enabled = True
        s.auto_clockout.follow_open_hours = True
        s.auto_clockout.after_close_minutes = 30
        s.auto_clockout.schedule = ["23:59"] * 7
        repo.save_settings(s)
        hours.save(BusinessHours(dates={"2026-12-24": SpecialDay(
            name="Christmas Eve", mode="custom", open="10:00", close="17:00")}))
        shift = {"clock_in": "2026-12-24T09:30:00", "opened_at": None}
        assert repo.scheduled_close(shift, s) == datetime(2026, 12, 24, 17, 30)
        late = {"clock_in": "2026-12-23T22:00:00", "opened_at": None}            # regular 11p close
        assert repo.scheduled_close(late, s) == datetime(2026, 12, 23, 23, 30)
        hours.save(BusinessHours(dates={"2026-12-25": SpecialDay(mode="closed")}))
        closed = {"clock_in": "2026-12-25T09:00:00", "opened_at": None}         # falls back
        assert repo.scheduled_close(closed, s) == datetime(2026, 12, 25, 23, 59)

    def test_settings_form(self, admin_client, setup):
        admin_client.post("/admin/settings", data={
            "auto_schedule_enabled": "on", "auto_schedule": [""] * 7,
            "auto_follow_open_hours": "on", "auto_after_close_minutes": "45"})
        ac = repo.load_settings().auto_clockout
        assert ac.follow_open_hours and ac.after_close_minutes == 45


class TestWeekEditing:
    def test_move_copy_swap_bulk(self, setup):
        schedule.add_shifts([_s("2026-11-09T12:00:00", "2026-11-09T16:00:00", sid="a"),
                             _s("2026-11-10T12:00:00", "2026-11-10T16:00:00", emp="e2", sid="b")], WSW)
        emps = repo.load_employees()
        assert schedule_changes.move_shift(WEEK, "a", date(2026, 11, 11), "e2", False, emps, WSW) is None
        a = schedule.find_shift(WEEK, "a")
        assert (a.start, a.employee_id) == ("2026-11-11T12:00:00", "e2")
        assert schedule_changes.move_shift(WEEK, "a", date(2026, 11, 12), None, True, emps, WSW) is None
        assert len(schedule.load_week(WEEK).shifts) == 3
        # Moving into next week files it there.
        assert schedule_changes.move_shift(WEEK, "a", date(2026, 11, 15), "e1", False, emps, WSW) is None
        assert schedule.find_shift(WEEK + timedelta(weeks=1), "a").employee_id == "e1"

        assert schedule_changes.swap_shifts(WEEK, "b", "b", emps) is None
        schedule.add_shifts([_s("2026-11-13T12:00:00", "2026-11-13T16:00:00", sid="c")], WSW)
        assert schedule_changes.swap_shifts(WEEK, "b", "c", emps) is None
        assert (schedule.find_shift(WEEK, "b").employee_id, schedule.find_shift(WEEK, "c").employee_id) == ("e1", "e2")

        done, skipped = schedule_changes.bulk_change(WEEK, ["b", "c"], "open", emps, wsw=WSW)
        assert (done, skipped) == (2, 0)
        schedule_changes.bulk_change(WEEK, ["b"], "shift", emps, days=1, wsw=WSW)
        assert schedule.find_shift(WEEK, "b").start == "2026-11-11T12:00:00"
        with schedule_undo.recording("Deleted 1 shift"):
            schedule_changes.bulk_change(WEEK, ["c"], "delete", emps, wsw=WSW)
        assert schedule.find_shift(WEEK, "c") is None
        schedule_undo.apply_undo(schedule_undo.undo_target([WEEK]).id)
        assert schedule.find_shift(WEEK, "c") is not None

    def test_routes(self, admin_client, setup):
        schedule.add_shifts([_s("2026-11-09T12:00:00", "2026-11-09T16:00:00", sid="a")], WSW)
        r = admin_client.post("/admin/schedule/shift/move-to", data={
            "shift_id": "a", "week": WEEK.isoformat(), "day": "2026-11-10", "employee_id": "e2"})
        assert r.json() == {"ok": True}
        r = admin_client.post("/admin/schedule/shift/move-to", data={
            "shift_id": "a", "week": WEEK.isoformat(), "day": "2026-11-10", "employee_id": "e2",
            "duplicate": "1"})
        assert len(schedule.load_week(WEEK).shifts) == 2
        r = admin_client.post("/admin/schedule/bulk", data={
            "week": WEEK.isoformat(), "shift_ids": [s.id for s in schedule.load_week(WEEK).shifts],
            "action": "later"})
        assert "2+shift%28s%29+moved" in r.headers["location"]
        page = admin_client.get(f"/admin/schedule?week={WEEK.isoformat()}").text
        assert 'id="undo-form"' in page and "Undo: Moved 2 shifts a day later" in page
        assert "History" in page
        target = schedule_undo.undo_target([WEEK])
        r = admin_client.post("/admin/schedule/undo", data={
            "weeks": WEEK.isoformat(), "entry_id": target.id,
            "return_to": f"/admin/schedule?week={WEEK.isoformat()}"})
        assert "Undone" in r.headers["location"]
        assert sorted(s.start[:10] for s in schedule.load_week(WEEK).shifts) == ["2026-11-10"] * 2


class TestTemplatesAndUndo:
    def test_edit_rotation_and_undo(self, admin_client, setup):
        schedule.add_shifts([_s("2026-11-09T12:00:00", "2026-11-09T16:00:00")], WSW)
        a = schedule.save_template_from_week("Week A", WEEK, True)
        b = schedule.save_template_from_week("Week B", WEEK, False)
        assert "Week A" in admin_client.get("/admin/schedule/templates").text
        r = admin_client.post("/admin/schedule/template/update", data={
            "template_id": b.id, "name": "Week B",
            "shifts_json": json.dumps([{"day": 5, "start": "16:00", "end": "01:00",
                                        "role": "Restaurant||Cook", "employee_id": "e2",
                                        "break_minutes": 30, "note": "Late"}])})
        assert "Saved" in r.headers["location"]
        t = schedule.get_template(b.id)
        assert (t.shifts[0].day, t.shifts[0].end, t.shifts[0].employee_id) == (5, "01:00", "e2")

        start = WEEK + timedelta(weeks=1)
        r = admin_client.post("/admin/schedule/template/rotation", data={
            "template_ids": [a.id, b.id, ""], "week": start.isoformat(), "count": "4",
            "keep_employees": "1", "mode": "skip"})
        assert "to+4+weeks" in r.headers["location"]
        firsts = [schedule.load_week(start + timedelta(weeks=k)).shifts[0] for k in range(4)]
        assert [f.employee_id for f in firsts] == ["e1", "e2", "e1", "e2"]

        r = admin_client.post("/admin/schedule/copy", data={
            "week": WEEK.isoformat(), "count": "1", "keep_employees": "1", "mode": "replace"})
        target = schedule_undo.undo_target([start])
        assert target.ok and target.label == "Copied the week of Nov 8 into next week"
        schedule_undo.apply_undo(target.id)
        assert schedule.load_week(start).shifts[0].employee_id == "e1"
        # The rotation before it is next, across its four weeks.
        target = schedule_undo.undo_target([start])
        assert target.ok and target.label == "Applied the Week A / Week B rotation"
        schedule_undo.apply_undo(target.id)
        assert all(not schedule.load_week(start + timedelta(weeks=k)).shifts for k in range(4))


class TestTargetsAbsencesHistory:
    def test_target_hours_rank(self, setup):
        availability.save_availability("e1", Availability(min_hours=20))
        c = assign.candidates("Restaurant", "Cook", datetime(2026, 11, 9, 12), datetime(2026, 11, 9, 16))
        assert [x.employee.id for x in c] == ["e1", "e2"] and c[0].under_target

    def test_absence(self, admin_client, setup):
        past = date(2026, 10, 4)
        schedule.add_shifts([_s("2026-10-05T09:00:00", "2026-10-05T13:00:00", sid="z")], WSW)
        r = admin_client.post("/admin/schedule/attendance/absence", data={
            "week": past.isoformat(), "shift_id": "z", "reason": "sick", "note": "Flu"})
        assert "Marked+sick" in r.headers["location"]
        it = attendance.week_attendance(past)[0]
        assert (it.status, it.absence_note) == ("sick", "Flu")
        assert attendance.summarize([it])[0].absent == 1
        assert "Sick" in admin_client.get(f"/admin/schedule/attendance?week={past.isoformat()}").text
        admin_client.post("/admin/schedule/attendance/absence", data={"week": past.isoformat(), "shift_id": "z"})
        assert attendance.week_attendance(past)[0].status == "no_show"

    def test_history_and_kiosk_badges(self, admin_client, client, setup):
        schedule.add_shifts([_s("2026-11-09T12:00:00", "2026-11-09T16:00:00", sid="keep"),
                             _s("2026-11-10T12:00:00", "2026-11-10T16:00:00", sid="drop")], WSW)
        schedule.publish(WEEK)
        schedule.remove_shifts(WEEK, {"drop"})
        schedule.add_shifts([_s("2026-11-11T12:00:00", "2026-11-11T16:00:00", emp="e2", sid="new")], WSW)
        schedule.publish(WEEK)
        w = schedule.load_week(WEEK)
        assert len(w.history) == 1
        added, changed, removed = schedule.compare_versions(schedule.previous_published(w), w.published_shifts)
        assert added == {"new"} and not changed and [s.id for s in removed] == ["drop"]
        page = admin_client.get(f"/admin/schedule/history?week={WEEK.isoformat()}").text
        assert "Published (current)" in page and "Removed" in page
        staff = client.get(f"/schedule?week={WEEK.isoformat()}").text
        assert ">New<" in staff and "1 shift removed since the last version" in staff
        assert "Find me" in staff and "Ben O." in staff
        schedule.unpublish(WEEK)
        assert len(schedule.load_week(WEEK).history) == 2


class TestPagesAndTools:
    def test_upcoming_print_overview(self, admin_client, client, setup):
        now = datetime.now().replace(microsecond=0, second=0, minute=0)
        st = now + timedelta(days=1)
        wsw = repo.load_settings().overtime.week_start_weekday
        schedule.add_shifts([_s(st.strftime("%Y-%m-%dT%H:%M:%S"),
                                (st + timedelta(hours=4)).strftime("%Y-%m-%dT%H:%M:%S"))], wsw)
        ws = schedule.week_start_for(st, wsw)
        schedule.publish(ws)
        assert '"upcoming": {"e1": [' in client.get("/").text.replace("upcoming: {", '"upcoming": {')
        page = admin_client.get(f"/admin/schedule/print?week={ws.isoformat()}").text
        assert "Ana R." in page and "DRAFT" not in page
        assert "DRAFT" in admin_client.get(f"/admin/schedule/print?week={ws.isoformat()}&version=draft").text
        page = admin_client.get("/admin/schedule/overview").text
        assert "Schedule overview" in page and "Next week" in page

    def test_budget_form_saves_employer_percent(self, admin_client, setup):
        r = admin_client.post("/admin/schedule/needs/budgets", data={
            "department": ["Restaurant"], "amount": ["1000"], "employer_cost_percent": "12.5"})
        assert "saved" in r.headers["location"]
        assert staffing.load().employer_cost_percent == 12.5

    def test_rebucket_tool(self, setup, data_dir):
        sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "tools"))
        import rebucket_weeks
        old = data_dir / "2026" / "week-2026-11-09"          # a Monday: misaligned (Sunday weeks)
        old.mkdir(parents=True)
        (old / "shifts.json").write_text(json.dumps([{"id": "w1", "employee_id": "e1",
            "clock_in": "2026-11-14T10:00:00", "clock_out": "2026-11-14T12:00:00"}]))
        (old / "adjustments.json").write_text(json.dumps({"w1": {"minutes": 0}}))
        (old / "schedule.json").write_text(json.dumps({
            "published_at": "2026-11-01T10:00:00",
            "shifts": [_s("2026-11-15T10:00:00", "2026-11-15T12:00:00", sid="p1").model_dump()],
            "published_shifts": [_s("2026-11-15T10:00:00", "2026-11-15T12:00:00", sid="p1").model_dump()],
            "absences": {"p1": {"reason": "sick"}}}))
        dry = rebucket_weeks.rebucket(data_dir)
        assert (dry["folders"], dry["shifts"], dry["scheduled"]) == (1, 1, 1) and old.exists()
        (data_dir / "schedule_undo.json").write_text(json.dumps({"undo": [], "redo": []}))
        rebucket_weeks.rebucket(data_dir, apply=True)
        assert not old.exists()
        assert not (data_dir / "schedule_undo.json").exists()    # it names the old weeks
        assert [s.id for s in repo.load_week_shifts(date(2026, 11, 8))] == ["w1"]
        assert repo.load_adjustments(date(2026, 11, 8)) == {"w1": {"minutes": 0}}
        nxt = schedule.load_week(date(2026, 11, 15))
        assert [s.id for s in nxt.shifts] == ["p1"] and nxt.published_shifts and nxt.absences
        assert rebucket_weeks.rebucket(data_dir)["folders"] == 0
