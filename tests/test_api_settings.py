"""The Settings page and the passwords over the JSON API."""

from __future__ import annotations

import json

import pytest

from app import paths, repo, security, settings_rules, storage, versions
from tests.api_client import (  # noqa: F401
    MANAGER_PASSWORD, V1, approved, audit_log, error, lan, sign_in,
)
from tests.conftest import ADMIN_PASSWORD, new_client

URL = f"{V1}/admin/settings"


@pytest.fixture
def admin(lan):
    return sign_in(approved(admin=True))


def stored() -> dict:
    return repo.load_settings().model_dump(mode="json")


def patch(client, **fields):
    return client.patch(URL, json={"version": client.get(URL).json()["version"], **fields})


class TestSettings:
    def test_reading(self, admin):
        got = admin.get(URL).json()
        part = settings_rules.page_part(repo.load_settings())
        assert got == {**part, "manager_enabled": True, "version": versions.of(part)}
        assert "open_hours" not in got and "scheduling" not in got

    def test_for_the_admin_only(self, admin):
        manager = sign_in(approved(admin=True), "manager")
        for method, path, body in (
                ("GET", "", None), ("PATCH", "", {}), ("POST", "/admin-password", {}),
                ("POST", "/manager-password", {}), ("POST", "/manager-password/turn-off", None)):
            error(manager.request(method, URL + path, json=body), 403, "admin_only")
            error(approved(admin=True).request(method, URL + path, json=body), 401, "signed_out")

    def test_one_field_leaves_the_rest(self, admin, lan):
        before = stored()
        r = patch(admin, overtime={"enabled": True})
        assert r.status_code == 200 and r.json() == admin.get(URL).json()
        assert stored() == {**before, "overtime": {**before["overtime"], "enabled": True}}
        entry = audit_log(lan)[-1]
        assert (entry["action"], entry["actor"], entry["fields"]) == (
            "settings_saved", "admin", ["overtime.enabled"])
        size = len(audit_log(lan))
        assert patch(admin, overtime={"enabled": True}).status_code == 200
        assert len(audit_log(lan)) == size      # nothing changed

    def test_versions(self, admin):
        error(admin.patch(URL, json={"business_name": "Lakeside Lanes"}), 428, "version_required")
        old = admin.get(URL).json()["version"]
        assert patch(admin, business_name="  Lakeside   Lanes ").json()["business_name"] == "Lakeside Lanes"
        r = admin.patch(URL, json={"version": old, "business_name": "Other"})
        assert error(r, 409, "version_conflict")["details"]["current"] == admin.get(URL).json()
        # Open hours and attendance thresholds have versions of their own.
        now = admin.get(URL).json()["version"]
        s = repo.load_settings()
        s.scheduling.late_grace_minutes = 9
        repo.save_settings(s)
        assert admin.get(URL).json()["version"] == now

    @pytest.mark.parametrize("path", settings_rules.LIMITS)
    def test_every_limit(self, admin, path):
        low, high = settings_rules.LIMITS[path]
        group, name = path.split(".")
        before = stored()
        for bad in [low - 1] + ([] if high is None else [high + 1]):
            got = error(patch(admin, **{group: {name: bad}}, confirm=True), 400, "validation_failed")
            assert list(got["fields"]) == [path] and got["message"].startswith("Must be")
        assert stored() == before
        assert patch(admin, **{group: {name: low}}, confirm=True).json()[group][name] == low

    def test_the_contracts_two_examples(self, admin):
        for change in ({"clock_safety": {"buffer_minutes": 600}}, {"auto_clockout": {"threshold_hours": 0}}):
            error(patch(admin, **change), 400, "validation_failed")

    def test_a_value_already_out_of_range_is_left_alone(self, admin):
        s = repo.load_settings()
        s.clock_safety.buffer_minutes = 90      # from before there was a limit
        repo.save_settings(s)
        assert patch(admin, business_name="Lakeside Lanes").status_code == 200
        assert repo.load_settings().clock_safety.buffer_minutes == 90

    def test_the_pages_own_words(self, admin):
        rates = [{"effective": "2026-10-01", "general": 17.95, "student": 16.9}]
        before = stored()
        for change, text in (
                ({"pay_week": {"start_time": "6 AM"}}, settings_rules.BAD_TIME),
                ({"auto_clockout": {"schedule": ["25:00"] + [""] * 6}}, settings_rules.BAD_TIME),
                ({"min_wage": {"rates": rates * 2}}, settings_rules.BAD_MIN_WAGE),
                ({"min_wage": {"rates": []}}, settings_rules.BAD_MIN_WAGE),
                ({"min_wage": {"rates": [{**rates[0], "effective": "soon"}]}}, settings_rules.BAD_MIN_WAGE)):
            assert error(patch(admin, **change), 400, "validation_failed")["message"] == text
        for change, field in (
                ({"auto_clockout": {"schedule": ["01:00"]}}, "auto_clockout.schedule"),
                ({"min_wage": {"rates": [{**rates[0], "student": -1}]}}, "min_wage.rates.0.student"),
                ({"business_name": "x" * 61}, "business_name"),
                ({"role_catalog": {" ": ["Cook"]}}, "role_catalog. "),
                ({"role_catalog": {"Bar": []}}, "role_catalog.Bar"),
                ({"role_catalog": {"Bar": ["Server", " "]}}, "role_catalog.Bar"),
                ({"role_catalog": {"Bar": ["Server"], "Bar ": ["Host"]}}, "role_catalog.Bar "),
                ({"role_catalog": None}, "role_catalog"),
                ({"overtime": {"multiplier": "a lot"}}, "overtime.multiplier")):
            assert list(error(patch(admin, **change), 400, "validation_failed")["fields"]) == [field]
        for change, field in (({"overtime": {"rate": 1}}, "overtime.rate"), ({"open_hours": {}}, "open_hours")):
            assert error(patch(admin, **change), 400, "unknown_field")["field"] == field
        r = admin.patch(URL, content='{"version": "%s", "overtime": {"multiplier": Infinity}}'
                        % admin.get(URL).json()["version"], headers={"Content-Type": "application/json"})
        assert r.status_code in (400, 422)
        assert stored() == before

    def test_maps_and_lists_are_replaced_whole(self, admin):
        got = patch(admin, role_catalog={"Bar": [" Server", "Server"]},
                    auto_clockout={"schedule": ["01:00", *[""] * 6]}).json()
        assert got["role_catalog"] == {"Bar": ["Server"]}
        assert got["auto_clockout"]["schedule"][:2] == ["01:00", ""]
        assert got["auto_clockout"]["threshold_hours"] == 24

    def test_when_weeks_start(self, admin, make_employee, make_shift):
        make_employee()
        make_shift("2026-11-09T09:00:00", "2026-11-09T17:00:00")
        before = stored()
        got = error(patch(admin, overtime={"week_start_weekday": 0}), 409, "confirm_required")
        assert got["details"] == {"hidden_weeks": 1}
        assert "Weeks will start on Monday" in got["message"] and "rebucket_weeks.py" in got["message"]
        assert stored() == before
        # Sent as it is, there's nothing to confirm.
        assert patch(admin, overtime={"week_start_weekday": 6}).status_code == 200
        got = patch(admin, overtime={"week_start_weekday": 0}, confirm=True).json()
        assert got["overtime"]["week_start_weekday"] == 0 and "confirm" not in got
        assert got["pay_week"] == before["pay_week"]


NEW = "another-pass-9"


class TestPasswords:
    def test_the_admins(self, admin, lan):
        other = sign_in(approved(admin=True))
        r = admin.post(f"{URL}/admin-password", json={"current_password": ADMIN_PASSWORD,
                                                      "new_password": NEW})
        assert r.status_code == 200, r.text
        assert r.json()["message"] == "Password changed" and r.json()["view"] == admin.get(URL).json()
        error(other.get(URL), 401, "signed_out")
        assert security.check_admin_password(NEW)
        entry = audit_log(lan)[-1]
        assert (entry["action"], entry["actor"]) == ("admin_password_changed", "admin")
        assert NEW not in r.text + json.dumps(audit_log(lan))

    def test_refused(self, admin):
        for current, new, field, text in (
                ("wrong", NEW, "current_password", "Current password incorrect"),
                (ADMIN_PASSWORD, "short", "new_password", "New password too short"),
                (ADMIN_PASSWORD, MANAGER_PASSWORD, "new_password",
                 "Use a different password from the manager password")):
            r = admin.post(f"{URL}/admin-password", json={"current_password": current, "new_password": new})
            assert error(r, 400, "validation_failed")["fields"] == {field: text}
        for new, text in (("short", "Manager password must be at least 6 characters"),
                          (ADMIN_PASSWORD, "The manager password must be different from the admin password")):
            r = admin.post(f"{URL}/manager-password", json={"new_password": new})
            assert error(r, 400, "validation_failed")["fields"] == {"new_password": text}
        r = admin.post(f"{URL}/admin-password", json={"current_password": 12345678, "new_password": [NEW]})
        error(r, 422, "invalid_request")
        assert "12345678" not in r.text and NEW not in r.text
        assert security.check_admin_password(ADMIN_PASSWORD)
        assert security.check_manager_password(MANAGER_PASSWORD)

    def test_managers(self, admin, lan):
        manager = sign_in(approved(admin=True), "manager")
        got = admin.post(f"{URL}/manager-password", json={"new_password": NEW}).json()
        assert got["message"] == "Manager password changed; managers need to sign in again"
        error(manager.get(f"{V1}/admin/home"), 401, "signed_out")
        got = admin.post(f"{URL}/manager-password/turn-off").json()
        assert (got["message"], got["result"], got["view"]["manager_enabled"]) == (
            "Manager access turned off", {"manager_enabled": False}, False)
        got = admin.post(f"{URL}/manager-password", json={"new_password": NEW}).json()
        assert got["message"] == "Manager access turned on" and got["result"]["manager_enabled"]
        assert [e["action"] for e in audit_log(lan)[-3:]] == [
            "manager_password_changed", "manager_access_turned_off", "manager_access_turned_on"]

    def test_no_key_keeps_a_password(self, admin):
        """Not among the endpoints that take an Idempotency-Key."""
        admin.post(f"{URL}/manager-password", json={"new_password": NEW},
                   headers={"Idempotency-Key": "0b6c8f5e-6f0c-4a3e-9f0a-2f7a7d1f0c11"})
        assert storage.read_json(paths.idempotency_file(), default={}) == {}


def test_the_web_page_still_brings_values_into_range(lan):
    web = new_client()
    web.post("/admin/login", data={"password": ADMIN_PASSWORD})
    r = web.post("/admin/settings", data={
        "clock_buffer_minutes": "600", "auto_after_close_minutes": "-5", "pay_week_weekday": "9",
        "holiday_premium_multiplier": "0.5", "auto_clockout_threshold_hours": "0.5",
        "business_name": "n" * 70, "role_catalog_json": json.dumps({"Bar": ["Server", ""], "": ["x"]})})
    assert r.headers["location"] == "/admin/settings?ok=Settings+saved"
    s = repo.load_settings()
    assert (s.clock_safety.buffer_minutes, s.auto_clockout.after_close_minutes, s.pay_week.weekday,
            s.holiday_pay.premium_multiplier, s.auto_clockout.threshold_hours) == (60, 0, 6, 1.0, 0.5)
    assert s.business_name == "n" * 60 and s.role_catalog == {"Bar": ["Server"]}
