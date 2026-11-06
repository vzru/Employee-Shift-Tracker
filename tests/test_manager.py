"""Manager sign-in: one shared password, the same /admin pages with hours
only — no rates, wages, costs or budgets anywhere in what's sent — and no
Settings, shift import or payroll CSV."""

from __future__ import annotations

import json
import re
from datetime import date

import pytest
from fastapi.testclient import TestClient

from app import repo, security
from app.main import create_app

from tests.conftest import ADMIN_PASSWORD, _settings_dict

MANAGER_PASSWORD = "manager-pass-456"
RATE = 37.13        # distinctive, so a leak is easy to spot
MONEY = re.compile(r"\$\s?\d")


def _write_admin(data_dir, manager=True, **settings):
    (data_dir / "admin.json").write_text(json.dumps({
        "password_hash": security.hash_password(ADMIN_PASSWORD),
        "manager_password_hash": security.hash_password(MANAGER_PASSWORD) if manager else None,
        "settings": _settings_dict(**settings),
    }))


def _login(client, role, password):
    return client.post("/admin/login", data={"role": role, "password": password})


@pytest.fixture
def manager_client(data_dir, client):
    _write_admin(data_dir)
    assert _login(client, "manager", MANAGER_PASSWORD).headers["location"] == "/admin"
    return client


def _no_pay(html: str) -> None:
    assert "37.13" not in html
    assert not MONEY.search(html), MONEY.search(html).group(0)


def _audit(data_dir) -> list[dict]:
    lines = (data_dir / "audit.log").read_text(encoding="utf-8").strip().splitlines()
    return [json.loads(x) for x in lines]


class TestLogin:
    def test_manager_password_signs_in_as_manager(self, manager_client):
        html = manager_client.get("/admin").text
        assert "Manager panel" in html
        assert 'href="/admin/settings"' not in html

    def test_wrong_password_is_rejected(self, data_dir, client):
        _write_admin(data_dir)
        r = _login(client, "manager", "nope-nope")
        assert "err=" in r.headers["location"] and "as=manager" in r.headers["location"]
        assert "/admin/login" in client.get("/admin").headers["location"]

    def test_passwords_do_not_cross_over(self, data_dir, client):
        _write_admin(data_dir)
        assert "err=" in _login(client, "manager", ADMIN_PASSWORD).headers["location"]
        assert "err=" in _login(client, "admin", MANAGER_PASSWORD).headers["location"]

    def test_no_manager_sign_in_until_turned_on(self, data_dir, client):
        _write_admin(data_dir, manager=False)
        assert "err=" in _login(client, "manager", MANAGER_PASSWORD).headers["location"]

    def test_login_page_can_preselect_manager(self, data_dir, client):
        _write_admin(data_dir)
        html = client.get("/admin/login?as=manager").text
        assert 'value="manager" x-model="role" class="sr-only"\n                 checked' in html

    def test_admin_login_without_role_still_works(self, admin_client):
        assert "Admin panel" in admin_client.get("/admin").text


class TestAdminOnly:
    @pytest.mark.parametrize("url", [
        "/admin/settings", "/admin/payroll/export?start=2026-07-01&end=2026-07-07",
    ])
    def test_admin_pages_send_a_manager_home(self, manager_client, url):
        r = manager_client.get(url)
        assert r.status_code == 303 and r.headers["location"].startswith("/admin?err=")

    @pytest.mark.parametrize("url, data", [
        ("/admin/settings", {}),
        ("/admin/password", {"current": "x", "password": "yyyyyy", "confirm": "yyyyyy"}),
        ("/admin/manager-password", {"password": "zzzzzz", "confirm": "zzzzzz"}),
        ("/admin/schedule/needs/budgets", {}),
        ("/admin/shifts/import/confirm", {"token": "x"}),
    ])
    def test_admin_actions_refused(self, manager_client, url, data):
        r = manager_client.post(url, data=data)
        assert r.status_code == 303 and r.headers["location"].startswith("/admin?err=")

    def test_import_upload_refused(self, manager_client):
        r = manager_client.post("/admin/shifts/import",
                                files={"file": ("x.csv", b"a,b\n", "text/csv")})
        assert r.headers["location"].startswith("/admin?err=")

    def test_settings_untouched(self, manager_client):
        before = repo.load_settings()
        manager_client.post("/admin/settings", data={"ot_enabled": "on"})
        assert repo.load_settings() == before


class TestNoPayShown:
    def test_home(self, manager_client, make_employee):
        make_employee(rate=5.0)   # below minimum wage: the admin's warning, not theirs
        html = manager_client.get("/admin").text
        assert "Below min wage" not in html
        _no_pay(html)

    def test_employees(self, manager_client, make_employee):
        make_employee(rate=RATE, vacation_pay_percent=6.0, student=True)
        html = manager_client.get("/admin/employees").text
        assert "Jane Doe" in html and "Cook" in html
        assert "hourly_rate\": 37.13" not in html and "Vacation pay" not in html
        assert '"vacation_pay_percent": 6' not in html
        _no_pay(html)

    def test_shifts_page_hides_import(self, manager_client, make_employee, make_shift):
        make_employee(rate=RATE)
        make_shift("2026-07-01T09:00:00", "2026-07-01T13:00:00", rate=RATE)
        html = manager_client.get("/admin/shifts?week_start=2026-07-01").text
        assert "Import CSV" not in html and "+ Add shift" in html
        _no_pay(html)

    def test_payroll_hours_only(self, manager_client, make_employee, make_shift):
        make_employee(rate=RATE)
        make_shift("2026-07-01T09:00:00", "2026-07-01T13:00:00", rate=RATE)
        html = manager_client.get("/admin/payroll?start=2026-06-28T00:00&end=2026-07-05T00:00").text
        assert "Payroll hours" in html and "4.0" in html
        assert "148.52" not in html                 # 4h x 37.13
        assert "Download CSV" not in html and "Total wages" not in html
        for key in ("regular_pay", "total_pay", "vacation_pay", "&#34;pay&#34;", '"pay"'):
            assert key not in html.split("payrollTables(")[1].split(")'")[0]
        _no_pay(html)

    def test_payroll_drops_min_wage_flags(self, manager_client, make_employee, make_shift):
        make_employee(rate=5.0)
        make_shift("2026-07-01T09:00:00", "2026-07-01T13:00:00", rate=5.0)
        html = manager_client.get("/admin/payroll?start=2026-06-28T00:00&end=2026-07-05T00:00").text
        assert "min wage" not in html.split("payrollTables(")[1].split(")'")[0]

    def test_summary_hours_only(self, manager_client, make_employee, make_shift):
        make_employee(rate=5.0)
        make_shift("2026-07-01T09:00:00", "2026-07-01T13:00:00", rate=5.0)
        html = manager_client.get("/admin/payroll/summary?start=2026-06-28T00:00&end=2026-07-05T00:00").text
        assert "Hours Summary" in html and "4.00" in html
        assert "Total wages" not in html and "below the minimum wage" not in html
        assert "20.00" not in html                  # 4h x $5
        # The rules line quotes the public minimum wage, which is fine; no
        # other dollar amounts.
        rest = re.sub(r"minimum wage \$[\d.]+ \(student \$[\d.]+\)", "", html)
        _no_pay(rest)

    def test_holiday_hours_only(self, data_dir, client, make_employee, make_shift):
        _write_admin(data_dir, holiday_enabled=True)
        _login(client, "manager", MANAGER_PASSWORD)
        make_employee(rate=RATE)
        make_shift("2026-06-10T09:00:00", "2026-06-10T17:00:00", rate=RATE)
        html = client.get("/admin/holiday?holiday=2026-07-01").text
        assert "Public holiday hours" in html and "8.00" in html
        assert "$ Pay" not in html and "Save eligibility" in html
        _no_pay(html)

    def test_holiday_eligibility_saves(self, data_dir, client, make_employee, make_shift):
        _write_admin(data_dir, holiday_enabled=True)
        _login(client, "manager", MANAGER_PASSWORD)
        make_employee()
        r = client.post("/admin/holiday/eligibility",
                        data={"holiday": "2026-07-01", "employee_ids": ["e1"]})
        assert "ok=" in r.headers["location"]
        assert repo.load_holiday_ineligible(date(2026, 7, 1)) == {"e1"}


class TestEveryPage:
    URLS = [
        "/admin", "/admin/employees", "/admin/shifts?week_start=2026-11-08", "/admin/payroll",
        "/admin/payroll?start=2026-11-08T00:00&end=2026-11-15T00:00",
        "/admin/payroll/summary?start=2026-11-08T00:00&end=2026-11-15T00:00",
        "/admin/holiday", "/admin/holiday?holiday=2026-12-25",
        "/admin/schedule?week=2026-11-08", "/admin/schedule/day?date=2026-11-10",
        "/admin/schedule/month?month=2026-11", "/admin/schedule/overview",
        "/admin/schedule/history?week=2026-11-08", "/admin/schedule/print?week=2026-11-08",
        "/admin/schedule/templates", "/admin/schedule/needs", "/admin/schedule/hours",
        "/admin/schedule/availability", "/admin/schedule/attendance?week=2026-11-08",
    ]

    def test_renders_without_pay(self, data_dir, client, make_employee, make_shift):
        _write_admin(data_dir, holiday_enabled=True)
        _login(client, "manager", MANAGER_PASSWORD)
        make_employee(rate=RATE)
        make_shift("2026-11-09T09:00:00", "2026-11-09T13:00:00", rate=RATE)
        make_shift("2026-12-01T09:00:00", "2026-12-01T17:00:00", rate=RATE)
        client.post("/admin/schedule/shift/save", data={
            "return_to": "/admin/schedule?week=2026-11-08", "employee_id": "e1",
            "role": "Restaurant||Cook", "day": "2026-11-10", "start": "16:00", "end": "22:00",
            "break_minutes": "30"})
        client.post("/admin/schedule/publish", data={"week": "2026-11-08"})
        for url in self.URLS:
            r = client.get(url)
            assert r.status_code == 200, url
            html = r.text
            if "summary" in url:   # the rules line quotes the public minimum wage
                html = re.sub(r"minimum wage \$[\d.]+ \(student \$[\d.]+\)", "", html)
            assert "37.13" not in html and not MONEY.search(html), url


class TestSchedule:
    def _add(self, client, **fields):
        data = {"return_to": "/admin/schedule?week=2026-11-08", "employee_id": "e1",
                "role": "Restaurant||Cook", "day": "2026-11-09", "start": "16:00",
                "end": "22:00", "break_minutes": "30"}
        data.update(fields)
        return client.post("/admin/schedule/shift/save", data=data)

    def test_manager_builds_schedule_without_costs(self, manager_client, make_employee):
        make_employee(rate=RATE)
        assert self._add(manager_client).status_code == 303
        for url in ("/admin/schedule?week=2026-11-08", "/admin/schedule/day?date=2026-11-09",
                    "/admin/schedule/month?month=2026-11", "/admin/schedule/overview"):
            html = manager_client.get(url).text
            assert "Jane" in html or "/day" not in url and "week=" not in url, url
            assert "est. wages" not in html and "Labour cost" not in html, url
            _no_pay(html)

    def test_budgets_and_rate_warnings_hidden(self, data_dir, manager_client, make_employee):
        from app import staffing
        make_employee(rate=5.0)   # below minimum wage
        assert self._add(manager_client).status_code == 303
        plan = staffing.load()
        plan.budgets = {"Restaurant": 1.0}
        staffing.save(plan)
        html = manager_client.get("/admin/schedule?week=2026-11-08").text
        assert "budget" not in html.lower().replace("budgets", "")
        assert "below minimum wage" not in html
        _no_pay(html)
        html = manager_client.get("/admin/schedule/needs").text
        assert "Weekly labour budgets" not in html

    def test_candidates_have_no_rate(self, manager_client, make_employee):
        make_employee(rate=RATE)
        r = manager_client.get("/admin/schedule/candidates", params={
            "role": "Restaurant||Cook", "day": "2026-11-09", "start": "16:00", "end": "22:00"})
        found = r.json()["candidates"]
        assert found and all("rate" not in c for c in found)

    def test_admin_still_sees_costs(self, admin_client, make_employee):
        make_employee(rate=RATE)
        assert self._add(admin_client).status_code == 303
        html = admin_client.get("/admin/schedule?week=2026-11-08").text
        assert "est. wages" in html


class TestEmployeeEdits:
    def test_edit_keeps_pay_fields(self, manager_client, make_employee):
        make_employee(rate=RATE, vacation_pay_percent=6.0, student=True)
        roles = [{"id": "r1", "title": "Cook", "department": "Restaurant", "hourly_rate": 99},
                 {"id": None, "title": "Cook", "department": "Bar", "hourly_rate": 50}]
        r = manager_client.post("/admin/employees/e1/edit", data={
            "first_name": "Janet", "last_name": "Doe", "roles_json": json.dumps(roles),
            "active": "on", "vacation_pay_percent": "10"})
        assert "ok=" in r.headers["location"]
        e = repo.load_employees()[0]
        assert e.first_name == "Janet"
        assert [(r.department, r.hourly_rate) for r in e.roles] == [("Restaurant", RATE), ("Bar", 0.0)]
        assert e.vacation_pay_percent == 6.0 and e.student is True

    def test_add_has_no_rate(self, manager_client):
        roles = [{"id": None, "title": "Cook", "department": "Restaurant", "hourly_rate": 42}]
        manager_client.post("/admin/employees/add", data={
            "first_name": "Sam", "last_name": "Lee", "roles_json": json.dumps(roles),
            "active": "on", "vacation_pay_percent": "10", "student": "on"})
        e = repo.load_employees()[0]
        assert e.roles[0].hourly_rate == 0.0
        assert e.vacation_pay_percent == 4.0 and e.student is False

    def test_admin_home_flags_missing_rate(self, data_dir, manager_client):
        roles = [{"id": None, "title": "Cook", "department": "Restaurant"}]
        manager_client.post("/admin/employees/add", data={
            "first_name": "Sam", "last_name": "Lee", "roles_json": json.dumps(roles), "active": "on"})
        admin = TestClient(create_app(), follow_redirects=False)
        _login(admin, "admin", ADMIN_PASSWORD)
        assert "No pay rate yet" in admin.get("/admin").text

    def test_audit_records_manager(self, data_dir, manager_client):
        roles = [{"id": None, "title": "Cook", "department": "Restaurant"}]
        manager_client.post("/admin/employees/add", data={
            "first_name": "Sam", "last_name": "Lee", "roles_json": json.dumps(roles), "active": "on"})
        assert _audit(data_dir)[-1]["action"] == "employee_added"
        assert _audit(data_dir)[-1]["actor"] == "manager"


class TestManagerPassword:
    def _admin(self, data_dir, manager=True):
        _write_admin(data_dir, manager=manager)
        c = TestClient(create_app(), follow_redirects=False)
        _login(c, "admin", ADMIN_PASSWORD)
        return c

    def test_turn_on_from_settings(self, data_dir):
        admin = self._admin(data_dir, manager=False)
        assert "Turn on manager access" in admin.get("/admin/settings").text
        r = admin.post("/admin/manager-password", data={"password": "abcdef", "confirm": "abcdef"})
        assert "ok=" in r.headers["location"]
        assert security.check_manager_password("abcdef")
        assert _audit(data_dir)[-1] == {**_audit(data_dir)[-1], "action": "manager_access_turned_on",
                                        "actor": "admin"}

    @pytest.mark.parametrize("pw, confirm", [("short", "short"), ("abcdef", "abcdeg"),
                                             (ADMIN_PASSWORD, ADMIN_PASSWORD)])
    def test_rejects_bad_password(self, data_dir, pw, confirm):
        admin = self._admin(data_dir, manager=False)
        r = admin.post("/admin/manager-password", data={"password": pw, "confirm": confirm})
        assert "err=" in r.headers["location"]
        assert not security.is_manager_configured()

    def test_admin_password_cannot_match_manager(self, data_dir):
        admin = self._admin(data_dir)
        r = admin.post("/admin/password", data={
            "current": ADMIN_PASSWORD, "password": MANAGER_PASSWORD, "confirm": MANAGER_PASSWORD})
        assert "err=" in r.headers["location"]
        assert security.check_admin_password(ADMIN_PASSWORD)

    def test_change_signs_managers_out(self, data_dir):
        admin = self._admin(data_dir)
        manager = TestClient(create_app(), follow_redirects=False)
        _login(manager, "manager", MANAGER_PASSWORD)
        assert manager.get("/admin").status_code == 200
        admin.post("/admin/manager-password", data={"password": "new-one-1", "confirm": "new-one-1"})
        assert "/admin/login" in manager.get("/admin").headers["location"]
        assert admin.get("/admin").status_code == 200   # the admin stays in

    def test_turn_off_signs_managers_out(self, data_dir):
        admin = self._admin(data_dir)
        manager = TestClient(create_app(), follow_redirects=False)
        _login(manager, "manager", MANAGER_PASSWORD)
        admin.post("/admin/manager-password", data={"turn_off": "1"})
        assert not security.is_manager_configured()
        assert "/admin/login" in manager.get("/admin").headers["location"]
        assert "err=" in _login(manager, "manager", MANAGER_PASSWORD).headers["location"]
