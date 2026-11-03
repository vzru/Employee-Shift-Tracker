"""Phase 3: auto-fill of open shifts (and undo), and department wage budgets."""

from __future__ import annotations

from datetime import date

import pytest

from app import assign, availability, repo, schedule, staffing
from app.models import (
    Availability, AvailabilityDay, OpenHoursDay, ScheduledShift, StaffingPlan, StaffingSlot,
)

WEEK = date(2026, 11, 8)
WSW = 6


def _open(start, end, sid=None, title="Cook"):
    return ScheduledShift(id=sid or repo.new_id(), department="Restaurant", role_title=title,
                          start=start, end=end)


@pytest.fixture
def setup(settings_writer, make_employee):
    settings_writer(ot_enabled=True)
    make_employee(emp_id="e1", first="Ana", last="Ruiz", rate=20.0)
    make_employee(emp_id="e2", first="Ben", last="Ode", rate=18.0)


class TestAutofill:
    def test_spreads_hours_and_undoes(self, setup):
        schedule.add_shifts([
            _open("2026-11-09T09:00:00", "2026-11-09T17:00:00", "a"),
            _open("2026-11-10T09:00:00", "2026-11-10T17:00:00", "b"),
            _open("2026-11-10T10:00:00", "2026-11-10T14:00:00", "c"),   # overlaps b
            _open("2026-11-11T09:00:00", "2026-11-11T13:00:00", "d", title="Bartender"),
        ], WSW)
        report = assign.autofill(WEEK, include_needs=False)
        got = {s.id: s.employee_id for s in schedule.load_week(WEEK).shifts}
        # Ben is cheaper and starts first; then Ana has fewer hours; c overlaps b.
        assert got["a"] == "e2" and got["b"] == "e1" and got["c"] == "e2"
        assert got["d"] is None
        assert report.left_open == [("Bartender Wed 9a–1p", "no one holds the role")]
        assert "Assigned 3 of 4" in report.message()

        assert assign.undo_autofill(WEEK) == 3
        assert all(s.employee_id is None for s in schedule.load_week(WEEK).shifts)
        assert schedule.load_week(WEEK).last_autofill == []

    def test_warnings_hold_back_unless_allowed(self, setup):
        for e in ("e1", "e2"):
            availability.save_availability(e, Availability(
                days=[AvailabilityDay(mode="off")] + [AvailabilityDay()] * 6))
        schedule.add_shifts([_open("2026-11-09T09:00:00", "2026-11-09T13:00:00", "a")], WSW)
        report = assign.autofill(WEEK, include_needs=False)
        assert schedule.load_week(WEEK).shifts[0].employee_id is None
        assert report.left_open[0][1] == "best fit Ben Ode: not available on Mondays"
        assign.autofill(WEEK, allow_warnings=True, include_needs=False)
        assert schedule.load_week(WEEK).shifts[0].employee_id == "e2"

    def test_fills_needs_first(self, setup):
        s = repo.load_settings()
        s.open_hours.days[4] = OpenHoursDay(open="16:00", close="22:00")
        repo.save_settings(s)
        staffing.save(StaffingPlan(slots=[StaffingSlot(
            id="x", department="Restaurant", role_title="Cook", start="open", end="close",
            counts=[0, 0, 0, 0, 2, 0, 0])]))
        report = assign.autofill(WEEK)
        assert report.needs_added == 2 and len(report.assigned) == 2
        assert schedule.analyze_week(WEEK).missing_total == 0

    def test_undo_skips_shifts_changed_since(self, setup):
        schedule.add_shifts([_open("2026-11-09T09:00:00", "2026-11-09T17:00:00", "a")], WSW)
        assign.autofill(WEEK, include_needs=False)
        s = schedule.load_week(WEEK).shifts[0]
        other = "e1" if s.employee_id == "e2" else "e2"
        schedule.replace_shift(WEEK, s.model_copy(update={"employee_id": other}), WSW)
        assert assign.undo_autofill(WEEK) == 0
        assert schedule.load_week(WEEK).shifts[0].employee_id == other


class TestBudgets:
    def test_over_budget_warns(self, setup):
        staffing.save(StaffingPlan(budgets={"Restaurant": 100.0}))
        schedule.add_shifts([ScheduledShift(
            id="a", employee_id="e1", department="Restaurant", role_title="Cook",
            start="2026-11-09T09:00:00", end="2026-11-09T15:00:00")], WSW)   # 6h x $20
        wp = schedule.analyze_week(WEEK)
        assert wp.budget_lines == [("Restaurant", pytest.approx(124.8), 100.0)]   # + 4% vacation pay
        assert wp.over_budget and any("over the $100 weekly budget" in i[2] for i in wp.issues)


class TestRoutes:
    def test_autofill_routes(self, admin_client, setup):
        schedule.add_shifts([_open("2026-11-09T09:00:00", "2026-11-09T17:00:00", "a")], WSW)
        page = admin_client.get(f"/admin/schedule?week={WEEK.isoformat()}").text
        assert "Auto-fill…" in page
        r = admin_client.post("/admin/schedule/autofill", data={"week": WEEK.isoformat()})
        assert "Assigned+1+of+1" in r.headers["location"]
        assert "Undo auto-fill" in admin_client.get(f"/admin/schedule?week={WEEK.isoformat()}").text
        r = admin_client.post("/admin/schedule/autofill/undo", data={"week": WEEK.isoformat()})
        assert "1+shift" in r.headers["location"]
        assert schedule.load_week(WEEK).shifts[0].employee_id is None

    def test_budget_routes(self, admin_client, setup):
        assert "Weekly labour budgets" in admin_client.get("/admin/schedule/needs").text
        r = admin_client.post("/admin/schedule/needs/budgets",
                              data={"department": ["Restaurant"], "amount": ["$2,500"]})
        assert "Budgets+saved" in r.headers["location"]
        assert staffing.load().budgets == {"Restaurant": 2500.0}
        r = admin_client.post("/admin/schedule/needs/budgets",
                              data={"department": ["Restaurant"], "amount": ["lots"]})
        assert "err=" in r.headers["location"]
        page = admin_client.get(f"/admin/schedule?week={WEEK.isoformat()}").text
        assert "$0 of $2,500" in page
