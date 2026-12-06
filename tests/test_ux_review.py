"""Fixes from the UX review: namesakes told apart by role, people on shift
not flagged as forgotten clock-outs, "Hours not set" before open hours are
entered, name order, the admin section nav and the kiosk's search/clock."""

from __future__ import annotations

from datetime import date, timedelta

from app import hours, payroll, repo, shift_import
from app.models import Employee, OpenHoursDay, Role
from app.timeutil import TS_FORMAT, TS_FORMAT_MINUTE, now_local
from tests.conftest import ADMIN_PASSWORD

RANGE = (date(2026, 6, 28), date(2026, 7, 5))


def _emp(eid, first="Jordan", last="Pike", titles=("Cashier",), active=True):
    return Employee(id=eid, first_name=first, last_name=last, active=active,
                    roles=[Role(id=f"{eid}{i}", title=t, department="Bowling", hourly_rate=0)
                           for i, t in enumerate(titles)])


class TestDisplayNames:
    def test_unique_names_unchanged(self):
        assert repo.display_names([_emp("a"), _emp("b", first="Riley", last="Ames")]) == {
            "a": "Jordan Pike", "b": "Riley Ames"}

    def test_namesakes_get_their_roles(self):
        names = repo.display_names([_emp("a", active=False),
                                    _emp("b", titles=("Cashier", "Outside Work"))])
        assert names == {"a": "Jordan Pike (Cashier)",
                         "b": "Jordan Pike (Cashier, Outside Work)"}

    def test_same_roles_marks_the_inactive_one(self):
        names = repo.display_names([_emp("a", active=False), _emp("b")])
        assert names == {"a": "Jordan Pike (Cashier, inactive)",
                         "b": "Jordan Pike (Cashier)"}

    def test_payroll_and_import_use_the_label(self, settings_writer, make_employee, make_shift):
        settings_writer()
        make_employee(emp_id="e1", first="Sam", last="Lee")
        make_employee(emp_id="e2", first="Sam", last="Lee", roles=[
            {"id": "r2", "title": "Server", "department": "Restaurant", "hourly_rate": 20.0}])
        make_shift("2026-06-29T09:00:00", "2026-06-29T17:00:00", emp_id="e2",
                   role_id="r2", role_title="Server")
        rows = {r.employee_id: r.name for r in payroll.compute_payroll(*RANGE)}
        assert rows == {"e1": "Sam Lee (Cook)", "e2": "Sam Lee (Server)"}
        # An exported CSV with the label imports to the right person.
        plan = shift_import.plan_import(
            "Itemized shifts\nEmployee,Date,Clock in,Clock out,Department,Role,Raw Hours,"
            "Break (min),Paid Hours,Rate,Flags\n"
            "Sam Lee (Server),2026-06-30,09:00,17:00,Restaurant,Server,,0,,20.00,\n")
        assert [(r.status, r.shift.employee_id) for r in plan.rows] == [("new", "e2")]


class TestEatingPeriodRemoved:
    def test_not_in_payroll_flags_or_csv(self, settings_writer, make_employee, make_shift):
        settings_writer()                                   # break deduction off
        make_employee()
        make_shift("2026-06-29T09:00:00", "2026-06-29T17:00:00")
        rows = payroll.compute_payroll(*RANGE)
        assert rows[0].flagged_shifts == []
        assert "EATING" not in payroll.to_csv(rows, *RANGE).upper()


class TestShiftsPageOpenShifts:
    def test_on_shift_now_is_not_a_problem(self, admin_client, make_employee, make_shift):
        make_employee()
        ci = now_local() - timedelta(hours=1)
        make_shift(ci.strftime(TS_FORMAT), None)
        html = admin_client.get(f"/admin/shifts?week_start={ci.date().isoformat()}").text
        assert "Clocked in now" in html
        assert "1 person is clocked in right now" in html
        assert "never clocked out" not in html

    def test_forgotten_clock_out_is_flagged(self, admin_client, make_employee, make_shift):
        make_employee()
        ci = now_local() - timedelta(hours=20)
        make_shift(ci.strftime(TS_FORMAT), None)
        html = admin_client.get(f"/admin/shifts?week_start={ci.date().isoformat()}").text
        assert "<strong>1</strong> shift(s) this week were never clocked out" in html
        assert "1 not clocked out" in html

    def test_readable_times_and_add_date_follows_week(self, admin_client, make_employee, make_shift):
        make_employee()
        make_shift("2026-09-14T16:30:00", "2026-09-14T21:00:00")
        html = admin_client.get("/admin/shifts?week_start=2026-09-14").text
        assert '"clock_in_label": "Mon Sep 14, 4:30 PM"' in html
        assert '"clock_out_label": "9:00 PM"' in html
        assert "addCi: { date: '2026-09-13'" in html     # the viewed week's first day


class TestOpenHoursUnset:
    def test_label_before_and_after_setting_hours(self, settings_writer):
        settings_writer()
        s = repo.load_settings()
        assert hours.day_hours(date(2026, 11, 9), s).label == "Hours not set"
        s.open_hours.days[0] = OpenHoursDay(open="11:00", close="23:00")   # Mondays only
        assert hours.day_hours(date(2026, 11, 9), s).label == "11a–11p"
        assert hours.day_hours(date(2026, 11, 10), s).label == "Closed"

    def test_schedule_pages_prompt_to_set_hours(self, admin_client):
        html = admin_client.get("/admin/schedule?week=2026-11-08").text
        assert "Hours not set" in html and "Set your regular week" in html
        assert "Set your regular week" not in admin_client.get("/admin/schedule/hours").text


class TestHistory:
    def test_published_and_unchanged(self, admin_client, make_employee):
        make_employee()
        admin_client.post("/admin/schedule/shift/save", data={
            "return_to": "/admin/schedule?week=2026-11-08", "employee_id": "e1",
            "role": "Restaurant||Cook", "day": "2026-11-09", "start": "16:00", "end": "22:00",
            "break_minutes": "30"})
        admin_client.post("/admin/schedule/publish", data={"week": "2026-11-08"})
        html = admin_client.get("/admin/schedule/history?week=2026-11-08").text
        assert "No unpublished changes" in html
        assert "Unpublished changes" not in html


class TestAdminPages:
    def test_wrong_password_shown_once(self, admin_client):
        admin_client.get("/admin/logout")
        r = admin_client.post("/admin/login", data={"password": "nope"})
        assert admin_client.get(r.headers["location"]).text.count("Incorrect password") == 1

    def test_section_nav(self, admin_client):
        html = admin_client.get("/admin/schedule/month").text
        assert 'aria-label="Admin sections"' in html
        assert "/admin/payroll" in html and "/admin/settings" in html

    def test_employees_in_name_order(self, admin_client, make_employee):
        make_employee(emp_id="e1", first="Zoe", last="Adams")
        make_employee(emp_id="e2", first="amy", last="Zane")
        html = admin_client.get("/admin/employees").text
        assert html.index("amy Zane") < html.index("Zoe Adams")

    def test_payroll_preview_leaves_out_people_without_hours(self, admin_client, make_employee, make_shift):
        make_employee(emp_id="e1", first="Jane", last="Doe")
        make_employee(emp_id="e2", first="Idle", last="Person")
        make_shift("2026-06-29T09:00:00", "2026-06-29T17:00:00")
        html = admin_client.get("/admin/payroll?start=2026-06-28T00:00&end=2026-07-05T00:00").text
        assert "Jane Doe" in html and "Idle Person" not in html

    def test_holiday_picks_most_recent_first(self, admin_client):
        html = admin_client.get("/admin/holiday").text
        past = html.index('label="Past"')
        today = now_local().date()
        recent = max(d for y in (today.year - 1, today.year)
                     for d, _ in payroll.ontario_public_holidays(y) if d < today)
        oldest = date(today.year - 1, 1, 1)
        assert past < html.index(f'value="{recent.isoformat()}"') < html.index(
            f'value="{oldest.isoformat()}"')


class TestKiosk:
    def test_message_uses_kiosk_name(self, client, settings_writer, make_employee):
        settings_writer()
        make_employee()
        r = client.post("/clock", data={"employee_id": "e1", "role_id": "r1",
                                         "timestamp": now_local().strftime(TS_FORMAT_MINUTE)})
        assert r.headers["location"] == "/?ok=Jane+D.+clocked+in"

    def test_cards_keep_name_order_and_search_and_clock(self, client, settings_writer,
                                                       make_employee, make_shift):
        settings_writer()
        make_employee(emp_id="e1", first="Amy", last="Adams")
        make_employee(emp_id="e2", first="Zed", last="Zane")
        make_shift((now_local() - timedelta(hours=1)).strftime(TS_FORMAT), None, emp_id="e2")
        html = client.get("/").text
        assert html.index("Amy A.") < html.index("Zed Z.")        # clocked-in Zed stays put
        assert "1 clocked in" in html
        assert "Find your name" in html and "clockTime()" in html
        assert "setFromDate(new Date(serverNow()))" in html       # time read on open (main PC's clock)
