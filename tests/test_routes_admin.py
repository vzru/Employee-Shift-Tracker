"""Admin routes via TestClient: auth, employees, shifts, settings, payroll, holiday."""

from __future__ import annotations

import json

from app import repo
from tests.conftest import ADMIN_PASSWORD


# --- Auth --------------------------------------------------------------------

class TestAuth:
    def test_unauthenticated_redirects_to_login(self, client, settings_writer):
        settings_writer(password_hash="x")  # configured, but no session
        r = client.get("/admin")
        assert r.status_code == 303
        assert "/admin/login" in r.headers["location"]

    def test_first_run_redirects_to_setup(self, client):
        # No admin.json at all => not configured => setup.
        r = client.get("/admin/login")
        assert r.status_code == 303
        assert "/admin/setup" in r.headers["location"]

    def test_setup_sets_password_and_logs_in(self, client):
        r = client.post("/admin/setup", data={"password": "abcdef", "confirm": "abcdef"})
        assert r.status_code == 303
        assert r.headers["location"].endswith("/admin")
        assert repo.load_admin().password_hash is not None

    def test_setup_rejects_mismatch(self, client):
        r = client.post("/admin/setup", data={"password": "abcdef", "confirm": "zzzzzz"})
        assert "do+not+match" in r.headers["location"]

    def test_setup_rejects_short(self, client):
        r = client.post("/admin/setup", data={"password": "abc", "confirm": "abc"})
        assert "at+least+6" in r.headers["location"]

    def test_login_wrong_password(self, client, data_dir, settings_writer):
        from app import security
        settings_writer(password_hash=security.hash_password("right"))
        r = client.post("/admin/login", data={"password": "wrong"})
        assert "Incorrect+password" in r.headers["location"]

    def test_logout(self, admin_client):
        r = admin_client.get("/admin/logout")
        assert "/admin/login" in r.headers["location"]
        # Session cleared: admin home now bounces to login.
        assert "/admin/login" in admin_client.get("/admin").headers["location"]


# --- Admin home --------------------------------------------------------------

class TestAdminHome:
    def test_counts(self, admin_client, make_employee):
        make_employee(emp_id="e1")
        make_employee(emp_id="e2", first="Sam", last="Lee", active=False)
        html = admin_client.get("/admin").text
        assert "Admin panel" in html

    def test_misaligned_week_banner(self, admin_client, data_dir):
        bad = data_dir / "2026" / "week-2026-06-29"  # Monday under Sunday scheme
        bad.mkdir(parents=True)
        (bad / "shifts.json").write_text("[]")
        html = admin_client.get("/admin").text
        assert "don't match" in html
        assert "2026/week-2026-06-29" in html

    def test_below_min_wage_warning(self, admin_client, make_employee):
        make_employee(rate=5.0)  # far below min wage
        html = admin_client.get("/admin").text
        assert "below the minimum wage" in html

    def test_long_open_shift_banner(self, admin_client, make_employee, make_shift):
        import datetime
        make_employee(first="Forgot", last="Out")
        ci = (datetime.datetime.now() - datetime.timedelta(hours=20)).strftime("%Y-%m-%dT%H:%M:%S")
        make_shift(ci, None)
        html = admin_client.get("/admin").text
        assert "Still clocked in" in html
        assert "Forgot Out" in html

    def test_no_banner_for_short_open_shift(self, admin_client, make_employee, make_shift):
        import datetime
        make_employee()
        ci = (datetime.datetime.now() - datetime.timedelta(hours=2)).strftime("%Y-%m-%dT%H:%M:%S")
        make_shift(ci, None)
        assert "Still clocked in" not in admin_client.get("/admin").text


# --- Employees ---------------------------------------------------------------

class TestEmployees:
    def test_add_employee_with_vacation(self, admin_client):
        roles = json.dumps([{"title": "Cook", "department": "Restaurant", "hourly_rate": 20}])
        r = admin_client.post("/admin/employees/add", data={
            "first_name": "New", "last_name": "Hire", "roles_json": roles,
            "active": "on", "vacation_pay_percent": "6"})
        assert r.status_code == 303
        emps = repo.load_employees()
        assert len(emps) == 1
        assert emps[0].vacation_pay_percent == 6.0
        assert emps[0].name == "New Hire"

    def test_add_with_preferred_name(self, admin_client):
        roles = json.dumps([{"title": "Cook", "department": "Restaurant", "hourly_rate": 20}])
        admin_client.post("/admin/employees/add", data={
            "first_name": "Ranveer K", "last_name": "Jassal", "preferred_name": "Rob",
            "roles_json": roles, "active": "on", "vacation_pay_percent": "4"})
        e = repo.load_employees()[0]
        assert e.preferred_name == "Rob"
        assert e.short_name == "Rob J."

    def test_edit_preferred_name(self, admin_client, make_employee):
        make_employee(emp_id="e1", first="Ranveer K", last="Jassal")
        roles = json.dumps([{"id": "r1", "title": "Cook", "department": "Restaurant", "hourly_rate": 20}])
        admin_client.post("/admin/employees/e1/edit", data={
            "first_name": "Ranveer K", "last_name": "Jassal", "preferred_name": "Rob",
            "roles_json": roles, "active": "on", "vacation_pay_percent": "4"})
        assert repo.get_employee("e1").preferred_name == "Rob"

    def test_add_requires_name(self, admin_client):
        roles = json.dumps([{"title": "Cook", "department": "Restaurant", "hourly_rate": 20}])
        r = admin_client.post("/admin/employees/add", data={
            "first_name": "", "last_name": "", "roles_json": roles})
        assert "name+required" in r.headers["location"]

    def test_add_requires_role(self, admin_client):
        r = admin_client.post("/admin/employees/add", data={
            "first_name": "No", "last_name": "Roles", "roles_json": "[]"})
        assert "role+is+required" in r.headers["location"]

    def test_edit_employee_changes_vacation(self, admin_client, make_employee):
        make_employee(emp_id="e1", vacation_pay_percent=4.0)
        roles = json.dumps([{"id": "r1", "title": "Cook", "department": "Restaurant", "hourly_rate": 20}])
        r = admin_client.post("/admin/employees/e1/edit", data={
            "first_name": "Jane", "last_name": "Doe", "roles_json": roles,
            "active": "on", "vacation_pay_percent": "6"})
        assert r.status_code == 303
        assert repo.get_employee("e1").vacation_pay_percent == 6.0

    def test_edit_role_persists(self, admin_client, make_employee):
        # Regression: the getter/spread bug once made role edits silently no-op.
        make_employee(emp_id="e1")
        roles = json.dumps([{"title": "Manager", "department": "Bowling", "hourly_rate": 30}])
        admin_client.post("/admin/employees/e1/edit", data={
            "first_name": "Jane", "last_name": "Doe", "roles_json": roles,
            "active": "on", "vacation_pay_percent": "4"})
        e = repo.get_employee("e1")
        assert e.roles[0].title == "Manager"
        assert e.roles[0].hourly_rate == 30.0

    def test_deactivate_and_reactivate(self, admin_client, make_employee):
        make_employee(emp_id="e1")
        admin_client.post("/admin/employees/e1/set-active", data={"active": "false"})
        assert repo.get_employee("e1").active is False
        admin_client.post("/admin/employees/e1/set-active", data={"active": "true"})
        assert repo.get_employee("e1").active is True


# --- Shifts ------------------------------------------------------------------

class TestShifts:
    def test_shifts_page_renders(self, admin_client, make_employee, make_shift):
        make_employee()
        make_shift("2026-06-29T09:00:00", "2026-06-29T17:00:00")
        r = admin_client.get("/admin/shifts?week_start=2026-06-28")
        assert r.status_code == 200
        assert "Jane Doe" in r.text

    def test_edit_shift(self, admin_client, make_employee, make_shift):
        make_employee()
        sid = make_shift("2026-06-29T09:00:00", "2026-06-29T17:00:00")
        r = admin_client.post("/admin/shifts/edit", data={
            "week_start": "2026-06-28", "shift_id": sid,
            "clock_in": "2026-06-29T09:00", "clock_out": "2026-06-29T12:00"})
        assert "Shift+updated" in r.headers["location"]
        s = next(s for s in repo.load_week_shifts(__import__("datetime").date(2026, 6, 28)) if s.id == sid)
        assert s.hours == 3.0

    def test_edits_are_flagged(self, admin_client, make_employee, make_shift):
        from datetime import date as _date
        make_employee()
        a = make_shift("2026-06-29T09:00:00", "2026-06-29T17:00:00")
        b = make_shift("2026-06-30T09:00:00", "2026-06-30T17:00:00")
        c = make_shift("2026-07-01T09:00:00", "2026-07-01T17:00:00")
        base = {"week_start": "2026-06-28", "clock_in": "2026-06-29T09:00",
                "clock_out": "2026-06-29T17:00"}
        # Saved without a change: not an edit.
        admin_client.post("/admin/shifts/edit", data={**base, "shift_id": a})
        # A new clock-out, and (on another shift) only a break override.
        admin_client.post("/admin/shifts/edit", data={
            **base, "shift_id": b, "clock_in": "2026-06-30T09:00", "clock_out": "2026-06-30T15:00"})
        admin_client.post("/admin/shifts/edit", data={
            **base, "shift_id": c, "clock_in": "2026-07-01T09:00", "clock_out": "2026-07-01T17:00",
            "break_override": "0"})
        edited = {s.id: s.edited for s in repo.load_week_shifts(_date(2026, 6, 28))}
        assert edited == {a: False, b: True, c: True}
        html = admin_client.get("/admin/shifts?week_start=2026-06-28").text
        assert "2 edited" in html
        assert '"edited": true' in html     # the details popup's badge

    def test_auto_clock_outs_are_flagged(self, admin_client, make_employee, make_shift):
        make_employee()
        make_employee(emp_id="e2", first="Sam", last="Lee")
        make_shift("2026-06-29T09:00:00", "2026-06-30T09:00:00", auto_clocked_out=True)
        make_shift("2026-07-01T09:00:00", "2026-07-02T09:00:00", auto_clocked_out=True)
        make_shift("2026-06-29T09:00:00", "2026-06-30T09:00:00", emp_id="e2",
                   auto_clocked_out=True)
        make_shift("2026-07-01T09:00:00", "2026-07-02T09:00:00", emp_id="e2",
                   auto_clocked_out=True, voided=True)   # voided: not counted
        html = admin_client.get("/admin/shifts?week_start=2026-06-28").text
        assert "2 auto clock-outs" in html
        assert "1 auto clock-out<" in html

    def test_edit_bad_week_is_friendly(self, admin_client):
        r = admin_client.post("/admin/shifts/edit", data={
            "week_start": "garbage", "shift_id": "x", "clock_in": "2026-06-29T09:00"})
        assert r.status_code == 303
        assert "Invalid+week" in r.headers["location"]

    def test_edit_bad_break_override_is_friendly(self, admin_client, make_employee, make_shift):
        make_employee()
        sid = make_shift("2026-06-29T09:00:00", "2026-06-29T17:00:00")
        r = admin_client.post("/admin/shifts/edit", data={
            "week_start": "2026-06-28", "shift_id": sid,
            "clock_in": "2026-06-29T09:00", "clock_out": "2026-06-29T17:00",
            "break_override": "abc"})
        assert "whole+number" in r.headers["location"]

    def test_void_shift(self, admin_client, make_employee, make_shift):
        make_employee()
        sid = make_shift("2026-06-29T09:00:00", "2026-06-29T17:00:00")
        r = admin_client.post("/admin/shifts/void", data={
            "week_start": "2026-06-28", "shift_id": sid, "voided": "true"})
        assert "Shift+voided" in r.headers["location"]

    def test_add_shift(self, admin_client, make_employee):
        make_employee()
        r = admin_client.post("/admin/shifts/add", data={
            "week_start": "2026-06-28", "employee_id": "e1", "role_id": "r1",
            "clock_in": "2026-06-29T09:00", "clock_out": "2026-06-29T17:00"})
        assert "Shift+added" in r.headers["location"]
        # Landed in the week of the clock-in (Sunday 2026-06-28).
        assert "week_start=2026-06-28" in r.headers["location"]
        from datetime import date as _date
        stored = repo.load_week_shifts(_date(2026, 6, 28))
        assert len(stored) == 1 and stored[0].hours == 8.0

    def test_add_shift_back_dated_no_limit(self, admin_client, make_employee):
        # Admin entry ignores the kiosk's 7-day past bound.
        make_employee()
        r = admin_client.post("/admin/shifts/add", data={
            "week_start": "2026-06-28", "employee_id": "e1", "role_id": "r1",
            "clock_in": "2024-01-02T09:00", "clock_out": "2024-01-02T12:00"})
        assert "Shift+added" in r.headers["location"]
        assert "week_start=2023-12-31" in r.headers["location"]  # Sunday of that week

    def test_add_shift_out_before_in_is_friendly(self, admin_client, make_employee):
        make_employee()
        r = admin_client.post("/admin/shifts/add", data={
            "week_start": "2026-06-28", "employee_id": "e1", "role_id": "r1",
            "clock_in": "2026-06-29T17:00", "clock_out": "2026-06-29T09:00"})
        assert "before+clock-in" in r.headers["location"]

    def test_add_shift_unknown_employee_is_friendly(self, admin_client):
        r = admin_client.post("/admin/shifts/add", data={
            "week_start": "2026-06-28", "employee_id": "ghost", "role_id": "r1",
            "clock_in": "2026-06-29T09:00", "clock_out": "2026-06-29T17:00"})
        assert "Unknown+employee" in r.headers["location"]


# --- Settings ----------------------------------------------------------------

class TestSettings:
    def test_settings_page_renders(self, admin_client):
        assert admin_client.get("/admin/settings").status_code == 200

    def test_business_name_shows_in_header(self, admin_client):
        assert "Employee Shift Tracker" in admin_client.get("/admin").text
        admin_client.post("/admin/settings", data={"business_name": "  Lakeside   Lanes "})
        assert repo.load_settings().business_name == "Lakeside Lanes"
        html = admin_client.get("/admin").text
        assert "Lakeside Lanes — Shift Tracker" in html
        assert "<title>Lakeside Lanes — " in html
        summary = admin_client.get("/admin/payroll/summary?start=2026-07-05&end=2026-07-12").text
        assert '<div class="biz">Lakeside Lanes</div>' in summary
        assert "Lakeside Lanes — Schedule" in admin_client.get("/admin/schedule/print?week=2026-07-05").text

    def test_demo_data_says_so(self, admin_client, data_dir):
        # data/DEMO.txt (tools/make_demo_data.py) marks made-up data, so a demo
        # window can't be taken for the real one.
        html = admin_client.get("/admin").text
        assert ">Demo</span>" not in html and "<title>Demo" not in html
        (data_dir / "DEMO.txt").write_text("made up", encoding="utf-8")
        for page in ("/admin", "/admin/schedule", "/"):
            html = admin_client.get(page).text
            assert ">Demo</span>" in html, page
            assert "<title>Demo · " in html, page

    def test_save_settings(self, admin_client):
        r = admin_client.post("/admin/settings", data={
            "break_duration_minutes": "45", "break_trigger_hours": "5",
            "ot_multiplier": "2", "ot_weekly_threshold": "40", "ot_week_start_weekday": "0",
            "min_wage_effective": ["2025-10-01", "2026-10-01"],
            "min_wage_general": ["18.00", "18.50"], "min_wage_student": ["17.00", "17.50"],
            "role_catalog_json": "{}",
            "auto_clockout_threshold_hours": "12"})
        assert "Settings+saved" in r.headers["location"]
        s = repo.load_settings()
        assert s.overtime.weekly_threshold == 40.0
        assert s.overtime.week_start_weekday == 0
        assert [(r.effective, r.general, r.student) for r in s.min_wage.rates] == [
            ("2025-10-01", 18.0, 17.0), ("2026-10-01", 18.5, 17.5)]
        # Unchecked checkboxes => disabled.
        assert s.break_rules.enabled is False
        assert s.overtime.enabled is False

    def test_change_password(self, admin_client):
        r = admin_client.post("/admin/password", data={
            "current": ADMIN_PASSWORD, "password": "newpass1", "confirm": "newpass1"})
        assert "Password+changed" in r.headers["location"]
        from app import security
        assert security.check_admin_password("newpass1")

    def test_change_password_wrong_current(self, admin_client):
        r = admin_client.post("/admin/password", data={
            "current": "wrong", "password": "newpass1", "confirm": "newpass1"})
        assert "incorrect" in r.headers["location"]


# --- Payroll & holiday -------------------------------------------------------

class TestPayroll:
    def test_preview_renders_with_vacation(self, admin_client, make_employee, make_shift):
        make_employee(rate=20.0)
        make_shift("2026-06-29T09:00:00", "2026-06-29T17:00:00")
        r = admin_client.get("/admin/payroll?start=2026-06-28&end=2026-07-04")
        assert r.status_code == 200
        assert "Vacation pay" in r.text

    def test_preview_breaks_employees_down_by_position(self, admin_client, make_employee,
                                                       make_shift, settings_writer):
        settings_writer(holiday_enabled=True)
        make_employee(rate=20.0)
        desk = dict(rate=18.0, role_id="r2", role_title="Desk", department="Lanes")
        make_shift("2026-06-29T12:00:00", "2026-06-29T14:30:00")
        make_shift("2026-06-29T14:30:00", "2026-06-29T15:30:00", **desk)   # same day, other role
        make_shift("2026-07-01T09:00:00", "2026-07-01T13:00:00", **desk)   # Canada Day
        make_shift("2026-07-02T09:00:00", None, role_id="r3", role_title="Host", department="Party")
        html = admin_client.get("/admin/payroll?start=2026-06-28&end=2026-07-04").text
        data = json.loads(html.split("payrollTables(", 1)[1].split(")'>", 1)[0])
        (jane,) = data["main"]
        assert (jane["regular_hours"], jane["premium_hours"], jane["total_hours"]) == (3.5, 4.0, 7.5)
        assert [(p["role_title"], p["regular_hours"], p["premium_hours"], p["hours"],
                 p["rates"], p["regular_pay"], p["premium_pay"], p["pay"])
                for p in jane["positions"]] == [
            ("Desk", 1.0, 4.0, 5.0, [18.0], 18.0, 108.0, 126.0),
            ("Host", 0.0, 0.0, 0.0, [], 0.0, 0.0, 0.0),            # open: nothing paid yet
            ("Cook", 2.5, 0.0, 2.5, [20.0], 50.0, 0.0, 50.0)]
        assert [(p["role_title"], p["hours"]) for p in data["role"]] == [("Desk", 5.0), ("Cook", 2.5)]
        assert "Position<" in html and "Holiday hrs<" in html

    def test_holiday_hours_show_without_pay_rates(self, admin_client, make_employee,
                                                  make_shift, settings_writer):
        settings_writer(holiday_enabled=True)
        make_employee(rate=0.0)                                             # rates not entered
        make_shift("2026-07-01T09:00:00", "2026-07-01T13:00:00", rate=0.0)
        html = admin_client.get("/admin/payroll?start=2026-06-28&end=2026-07-04").text
        assert "Holiday hrs<" in html and "Holiday pay<span" not in html   # no $ to show
        data = json.loads(html.split("payrollTables(", 1)[1].split(")'>", 1)[0])
        assert data["main"][0]["premium_hours"] == 4.0
        assert data["main"][0]["positions"][0]["rates"] == []

    def test_export_csv(self, admin_client, make_employee, make_shift):
        make_employee(rate=20.0)
        make_shift("2026-06-29T09:00:00", "2026-06-29T17:00:00")
        r = admin_client.get("/admin/payroll/export?start=2026-06-28&end=2026-07-04")
        assert r.status_code == 200
        assert r.headers["content-type"].startswith("text/csv")
        assert "Vacation Pay" in r.text

    def test_export_bad_range_is_friendly(self, admin_client):
        r = admin_client.get("/admin/payroll/export")
        assert r.status_code == 303
        assert "valid+date+range" in r.headers["location"]

    def test_export_end_before_start_friendly(self, admin_client):
        r = admin_client.get("/admin/payroll/export?start=2026-07-10&end=2026-07-01")
        assert r.status_code == 303
        assert "valid+date+range" in r.headers["location"]

    def test_print_summary(self, admin_client, make_employee, make_shift):
        make_employee(rate=20.0)
        make_shift("2026-06-29T09:00:00", "2026-06-29T17:00:00")
        r = admin_client.get("/admin/payroll/summary?start=2026-06-28&end=2026-07-04")
        assert r.status_code == 200
        assert "Payroll Summary" in r.text
        assert "Jane Doe" in r.text
        assert "$166.40" in r.text                # 160 wages + 4% vacation
        assert "Jun 28, 2026 – Jul 4, 2026" in r.text
        assert "Mon Jun 29" in r.text and "Total hrs" in r.text   # hours-by-day grid
        assert "Reg pay" not in r.text and "Week of" not in r.text
        for heading in ("Position", "Reg hrs", "Holiday hrs", "OT hrs"):
            assert f">{heading}</th>" in r.text
        assert ">Cook</td>" in r.text and "All positions" not in r.text   # one position: no subtotal

    def test_print_summary_several_positions(self, admin_client, make_employee, make_shift):
        make_employee(rate=20.0)
        make_shift("2026-06-29T09:00:00", "2026-06-29T17:00:00")
        make_shift("2026-06-30T09:00:00", "2026-06-30T13:00:00",
                   role_id="r2", role_title="Desk", department="Lanes")
        html = admin_client.get("/admin/payroll/summary?start=2026-06-28&end=2026-07-04").text
        assert html.count(">Jane Doe</td>") == 1 and 'rowspan="3"' in html
        assert ">Cook</td>" in html and ">Desk</td>" in html and "All positions" in html

    def test_print_summary_two_weeks(self, admin_client, make_employee, make_shift):
        make_employee(rate=20.0)
        make_shift("2026-06-29T09:00:00", "2026-06-29T17:00:00")
        make_shift("2026-07-06T09:00:00", "2026-07-06T13:00:00")
        make_shift("2026-07-07T09:00:00", None)
        r = admin_client.get("/admin/payroll/summary?start=2026-06-28&end=2026-07-11")
        assert r.status_code == 200
        assert "Week of" in r.text and "Jun 28" in r.text and "Jul 5" in r.text
        assert 'rowspan="2"' in r.text            # one employee, two week rows
        assert "no clock-out yet" in r.text       # open-shift legend

    def test_print_summary_bad_range_is_friendly(self, admin_client):
        r = admin_client.get("/admin/payroll/summary?start=2026-07-10&end=2026-07-01")
        assert r.status_code == 303
        assert "valid+date+range" in r.headers["location"]

    def test_preview_links_to_print_summary(self, admin_client, make_employee, make_shift):
        make_employee(rate=20.0)
        make_shift("2026-06-29T09:00:00", "2026-06-29T17:00:00")
        r = admin_client.get("/admin/payroll?start=2026-06-28&end=2026-07-04")
        # Date-only params are whole days (end inclusive), normalized to [start, end).
        assert "/admin/payroll/summary?start=2026-06-28T00:00&amp;end=2026-07-05T00:00" in r.text             or "/admin/payroll/summary?start=2026-06-28T00:00&end=2026-07-05T00:00" in r.text

    def test_holiday_page(self, admin_client, make_employee, make_shift):
        make_employee(rate=20.0)
        make_shift("2026-06-15T09:00:00", "2026-06-15T17:00:00")  # in the 4wk window
        r = admin_client.get("/admin/holiday?holiday=2026-07-01")
        assert r.status_code == 200
        assert "Holiday pay" in r.text or "holiday pay" in r.text

    def test_holiday_page_names_holiday_and_other_date(self, admin_client, make_employee, make_shift):
        make_employee(rate=20.0)
        make_shift("2026-06-15T09:00:00", "2026-06-15T17:00:00")
        r = admin_client.get("/admin/holiday?holiday=2026-07-01")
        assert "Canada Day" in r.text and "$160.00" in r.text and "Total" in r.text
        # Hours view (the default) alongside the $ view.
        assert "Regular hours (4 wks)" in r.text and "view: 'hours'" in r.text
        assert "0.40 h" in r.text and "0.42 h" in r.text   # 8 / 20; 8 x 1.04 / 20
        r = admin_client.get("/admin/holiday?holiday=2026-07-01&holiday_other=2026-07-02")
        assert "isn&#39;t one of Ontario" in r.text or "isn't one of Ontario" in r.text

    def test_holiday_bad_date_friendly(self, admin_client):
        r = admin_client.get("/admin/holiday?holiday=notadate")
        assert r.status_code == 200
        assert "valid holiday date" in r.text
