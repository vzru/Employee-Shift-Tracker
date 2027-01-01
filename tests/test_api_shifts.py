"""Recorded shifts over the JSON API: a week of them, adding, correcting,
voiding and restoring, and importing a payroll CSV."""

from __future__ import annotations

import json
import uuid
from datetime import date, datetime, timedelta, timezone

import pytest

from app import paths, repo, shift_import, versions
from app.api import bodies
from app.timeutil import now_local, parse_iso, to_iso, to_offset_iso, week_start_for
from tests.api_client import V1, approved, audit_log, error, lan, sign_in  # noqa: F401
from tests.conftest import ADMIN_PASSWORD, new_client
from tests.test_dst_and_overnight import toronto  # noqa: F401

URL = f"{V1}/admin/shifts"
WEEK = "2026-11-08"         # a Sunday


def at(text: str) -> str:
    """A local time as the app sends it."""
    return to_offset_iso(parse_iso(text))


@pytest.fixture
def ana(lan, make_employee):
    make_employee("e1", "Ana", "Ruiz", rate=23.45)


@pytest.fixture
def manager(ana):
    return sign_in(approved(admin=True), "manager")


def stored(shift_id: str = "s1", week: str = WEEK) -> dict:
    return next(s for s in json.loads(paths.shifts_file(date.fromisoformat(week)).read_text("utf-8"))
                if s["id"] == shift_id)


def read(client, week: str = WEEK) -> dict:
    r = client.get(URL, params={"week": week})
    assert r.status_code == 200, r.text
    return r.json()


def one(client, shift_id: str = "s1", week: str = WEEK) -> dict:
    return next(s for s in read(client, week)["shifts"] if s["id"] == shift_id)


def patch(client, shift_id: str = "s1", **fields):
    return client.patch(f"{URL}/{shift_id}", json={
        "week_key": WEEK, "version": one(client, shift_id)["version"], **fields})


class TestAWeek:
    def test_every_shift_and_the_totals(self, manager, make_shift, settings_writer):
        settings_writer(break_enabled=True)
        make_shift("2026-11-09T09:00:05", "2026-11-09T17:00:05", shift_id="s1")
        make_shift("2026-11-10T09:00:00", "2026-11-10T11:00:00", shift_id="s2")
        make_shift("2026-11-11T09:00:00", "2026-11-11T17:00:00", shift_id="s3", voided=True)
        make_shift("2026-11-12T09:00:00", None, shift_id="s4")
        got = read(manager, "2026-11-12")       # any date in the week
        assert {k: got[k] for k in ("week_start", "week_end", "prev", "next")} == {
            "week_start": WEEK, "week_end": "2026-11-14", "prev": "2026-11-01", "next": "2026-11-15"}
        assert got["this_week"] == week_start_for(now_local(), 6).isoformat()
        assert got["summary"] == [{
            "employee_id": "e1", "name": "Ana Ruiz", "total_hours": 10.0, "paid_hours": 9.5,
            "shift_count": 3, "open_count": 1, "working_count": 0, "auto_count": 0,
            "edited_count": 0, "voided_count": 1}]
        assert (got["open_count"], got["working_count"]) == (1, 0)
        first = got["shifts"][0]
        assert first == {
            "id": "s1", "week_key": WEEK, "version": first["version"], "employee_id": "e1",
            "name": "Ana Ruiz", "role_id": "r1", "role_title": "Cook", "department": "Restaurant",
            "clock_in": at("2026-11-09T09:00:05"), "clock_out": at("2026-11-09T17:00:05"),
            "hours": 8.0, "paid_hours": 7.5, "break_minutes": 30, "break_override_minutes": None,
            "breaks": [], "open": False, "working": False, "short": False,
            "auto_clocked_out": False, "edited": False, "voided": False}
        second, voided, still = got["shifts"][1:]
        assert (second["short"], second["paid_hours"], second["break_minutes"]) == (True, 2.0, 0)
        assert voided["voided"] and still["open"]
        assert still["clock_out"] is still["hours"] is still["paid_hours"] is None

    def test_pay_is_the_admins(self, ana, make_shift):
        make_shift("2026-11-09T09:00:00", "2026-11-09T17:00:00", shift_id="s1", rate=23.45)
        assert one(sign_in(approved(admin=True)))["hourly_rate"] == 23.45
        r = sign_in(approved(admin=True), "manager").get(URL, params={"week": WEEK})
        assert "hourly_rate" not in r.text and "23.45" not in r.text

    def test_breaks_from_the_kiosk(self, manager, make_shift):
        make_shift("2026-11-09T09:00:00", "2026-11-09T17:00:00", shift_id="s1")
        file = paths.shifts_file(date.fromisoformat(WEEK))
        [s] = json.loads(file.read_text("utf-8"))
        file.write_text(json.dumps([{**s, "breaks": [
            {"id": "b1", "start": "2026-11-09T12:00:00", "minutes": 45}]}]), "utf-8")
        got = one(manager)
        assert got["breaks"] == [{"id": "b1", "start": at("2026-11-09T12:00:00"),
                                  "end": at("2026-11-09T12:45:00"), "minutes": 45}]
        assert (got["hours"], got["paid_hours"], got["break_minutes"]) == (8.0, 7.25, 45)

    def test_this_week_and_bad_ones(self, manager):
        assert manager.get(URL).json()["week_start"] == manager.get(URL).json()["this_week"]
        for bad in ("2026-02-30", "soon", "9999-12-31"):
            error(manager.get(URL, params={"week": bad}), 422, "invalid_request")


class TestAdding:
    body = {"employee_id": "e1", "role_id": "r1"}

    def test_it_goes_in_the_week_of_its_clock_in(self, manager, lan):
        times = {"clock_in": at("2026-11-14T20:00:00"), "clock_out": at("2026-11-15T02:30:00")}
        key = {"Idempotency-Key": str(uuid.uuid4())}
        r = manager.post(URL, json={**self.body, **times}, headers=key)
        assert r.status_code == 201, r.text
        got = r.json()
        assert got == one(manager, got["id"]) and got["week_key"] == WEEK and got["hours"] == 6.5
        assert stored(got["id"])["hourly_rate"] == 23.45 and "23.45" not in r.text
        entry = audit_log(lan)[-1]
        assert (entry["action"], entry["actor"], entry["via"]) == ("shift_added", "manager", "api")
        again = manager.post(URL, json={**times, **self.body}, headers=key)
        assert again.json() == got and len(read(manager)["shifts"]) == 1

    def test_another_offset_is_converted(self, manager):
        start = datetime(2026, 11, 10, 15, tzinfo=timezone.utc)
        got = manager.post(URL, json={**self.body, "clock_in": "2026-11-10T15:00:00Z",
                                      "clock_out": "2026-11-10T20:00:00+00:00"}).json()
        assert datetime.fromisoformat(got["clock_in"]) == start and got["hours"] == 5

    def test_refused(self, manager, make_employee):
        make_employee("e2", "Bo", "Chen", active=False)
        times = {"clock_in": at("2026-11-10T09:00:00"), "clock_out": at("2026-11-10T17:00:00")}
        for body, field, text in (
                ({**times, "employee_id": "e9"}, "employee_id", "Unknown employee."),
                ({**times, "employee_id": "e2"}, "employee_id", "Bo Chen is inactive"),
                ({**times, "role_id": "r9"}, "role_id", "Unknown role."),
                ({**times, "clock_out": at("2026-11-10T08:00:00")}, "clock_out",
                 "Clock-out time cannot be before clock-in time.")):
            got = error(manager.post(URL, json={**self.body, **body}), 400, "validation_failed")
            assert got["field"] == field and got["message"].startswith(text)
        bare = {**self.body, **times, "clock_out": "2026-11-10T17:00:00"}
        assert "clock_out" in error(manager.post(URL, json=bare), 422, "offset_required")["fields"]
        error(manager.post(URL, json=self.body), 422, "invalid_request")
        assert read(manager)["shifts"] == []


class TestCorrecting:
    @pytest.fixture(autouse=True)
    def shift(self, manager, make_shift):
        make_shift("2026-11-09T09:00:05", "2026-11-09T17:00:10", shift_id="s1")

    def test_only_what_is_sent(self, manager, lan):
        r = patch(manager, clock_out=at("2026-11-09T18:00:00"))
        assert r.status_code == 200 and r.json() == one(manager)
        now = stored()
        assert (now["clock_in"], now["clock_out"], now["edited"]) == (
            "2026-11-09T09:00:05", "2026-11-09T18:00:00", True)
        entry = audit_log(lan)[-1]
        assert entry["changes"] == {"clock_out": ["2026-11-09T17:00:10", "2026-11-09T18:00:00"]}
        assert entry["actor"] == "manager"

    def test_a_time_left_as_it_was_keeps_its_seconds(self, manager):
        r = patch(manager, clock_in=at("2026-11-09T09:00:00"), clock_out=at("2026-11-09T17:00:00"))
        assert r.status_code == 200
        assert (stored()["clock_in"], stored()["clock_out"]) == (
            "2026-11-09T09:00:05", "2026-11-09T17:00:10")
        assert not stored().get("edited")

    def test_the_break(self, manager):
        got = patch(manager, break_override_minutes=20).json()
        assert (got["break_override_minutes"], got["break_minutes"], got["edited"]) == (20, 20, True)
        assert patch(manager, break_override_minutes=0).json()["break_override_minutes"] == 0
        assert patch(manager, break_override_minutes=None).json()["break_override_minutes"] is None
        got = error(patch(manager, break_override_minutes=-5), 400, "validation_failed")
        assert got["fields"] == {"break_override_minutes": "Break override cannot be negative"}

    def test_back_to_still_open(self, manager):
        got = patch(manager, clock_out=None).json()
        assert got["open"] and got["hours"] is None and stored()["clock_out"] is None

    def test_versions(self, manager):
        url, body = f"{URL}/s1", {"week_key": WEEK, "break_override_minutes": 15}
        error(manager.patch(url, json=body), 428, "version_required")
        old = one(manager)["version"]
        # Its break set by hand is part of the record.
        assert manager.patch(url, json={**body, "version": old}).status_code == 200
        r = manager.patch(url, json={**body, "version": old, "break_override_minutes": 45})
        now = error(r, 409, "version_conflict")["details"]["current"]
        assert now == one(manager) and now["break_override_minutes"] == 15
        assert "hourly_rate" not in r.text
        shift = repo.load_week_shifts(date.fromisoformat(WEEK))[0]
        assert now["version"] == versions.of({"shift": shift, "break": 15})     # as on the web

    def test_the_wrong_week(self, manager, lan):
        before = sorted(p.relative_to(lan) for p in lan.rglob("*") if p.name != "secret.json")
        version = one(manager)["version"]
        for what in ("2026-11-15", "2026-11-09", "1999-01-03"):
            r = manager.patch(f"{URL}/s1", json={"week_key": what, "version": version, "clock_out": None})
            error(r, 404, "not_found")
            for action in ("void", "restore"):
                r = manager.post(f"{URL}/s1/{action}", json={"week_key": what, "version": version})
                error(r, 404, "not_found")
        error(manager.patch(f"{URL}/s9", json={"week_key": WEEK, "version": version}), 404, "not_found")
        for bad in ({}, {"week_key": "soon"}, {"week_key": None}):
            r = manager.patch(f"{URL}/s1", json={"version": version, **bad})
            assert list(error(r, 422, "invalid_request")["fields"]) == ["week_key"]
        after = sorted(p.relative_to(lan) for p in lan.rglob("*") if p.name != "secret.json")
        assert after == before          # no stray week folder

    def test_refused(self, manager):
        before = stored()
        assert error(patch(manager, role_id="r2"), 400, "unknown_field")["field"] == "role_id"
        for change, status, code, field in (
                ({"clock_in": None}, 400, "validation_failed", "clock_in"),
                ({"clock_in": at("2026-11-09T18:00:00")}, 400, "validation_failed", "clock_out"),
                ({"clock_in": "2026-11-09T10:00:00"}, 422, "offset_required", "clock_in"),
                ({"break_override_minutes": "lots"}, 400, "validation_failed", "break_override_minutes")):
            assert list(error(patch(manager, **change), status, code)["fields"]) == [field]
        assert stored() == before

    def test_void_and_restore(self, manager, lan):
        manager.patch(f"{URL}/s1", json={"week_key": WEEK, "version": one(manager)["version"],
                                         "break_override_minutes": 25})
        for action, voided, message in (("void", True, "Shift voided"),
                                        ("restore", False, "Shift restored")):
            old = one(manager)["version"]
            error(manager.post(f"{URL}/s1/{action}", json={"week_key": WEEK}), 428, "version_required")
            got = manager.post(f"{URL}/s1/{action}", json={"week_key": WEEK, "version": old}).json()
            assert got == {"result": {"id": "s1", "week_key": WEEK}, "message": message,
                           "view": read(manager)}
            assert got["view"]["shifts"][0]["voided"] is voided
            error(manager.post(f"{URL}/s1/{action}", json={"week_key": WEEK, "version": old}), 409,
                  "version_conflict")
        assert one(manager)["break_override_minutes"] == 25
        assert [e["action"] for e in audit_log(lan)[-2:]] == ["shift_voided", "shift_unvoided"]


def test_the_hour_that_repeats(toronto, manager, make_shift):  # noqa: F811
    """1:30 AM comes twice on Nov 1: the offset says which."""
    make_shift("2026-10-31T20:00:00", "2026-11-01T01:30:20", shift_id="s1")
    week = "2026-10-25"
    got = one(manager, week=week)
    assert (got["clock_out"], got["hours"]) == ("2026-11-01T01:30:20-04:00", 5.51)

    def out(value: str) -> dict:
        r = manager.patch(f"{URL}/s1", json={"week_key": week, "clock_out": value,
                                             "version": one(manager, week=week)["version"]})
        assert r.status_code == 200, r.text
        return r.json()
    assert out("2026-11-01T01:30:00-04:00")["edited"] is False      # the same one, to the minute
    second = out("2026-11-01T01:30:00-05:00")
    assert (second["clock_out"], second["hours"], second["edited"]) == (
        "2026-11-01T01:30:00-05:00", 6.5, True)


# --- The CSV import -----------------------------------------------------------------

HEAD = "Employee,Date,Clock in,Clock out,Role,Department,Rate,Break (min),Flags\n"


def sheet(*rows: str) -> bytes:
    return ("Itemized shifts\n" + HEAD + "\n".join(rows) + "\n").encode()


def upload(client, data: bytes, name: str = "payroll.csv"):
    return client.post(f"{URL}/import", files={"file": (name, data, "text/csv")})


class TestImport:
    rows = ("Ana Ruiz,2026-11-09,09:00,17:00,Cook,Restaurant,$23.45,0,",
            "Ana Ruiz,2026-11-10,09:00,17:00,Host,Restaurant,$19.00,0,",
            "New Person,2026-11-11,09:00,17:00,Cook,Restaurant,$18.00,0,",
            "Cher,2026-11-12,09:00,17:00,Cook,Restaurant,$18.00,0,",
            "Ana Ruiz,2026-11-13,09:00,—,Cook,Restaurant,$23.45,0,")

    @pytest.fixture
    def admin(self, ana):
        return sign_in(approved(admin=True))

    def test_upload_add_what_is_missing_and_confirm(self, admin, lan):
        r = upload(admin, sheet(*self.rows))
        assert r.status_code == 200, r.text
        got = r.json()
        assert read(admin)["shifts"] == [] and got["filename"] == "payroll.csv"
        assert got["counts"] == {"new": 2, "duplicate": 0, "conflict": 0, "skipped": 1, "error": 2}
        assert got["rows"][0] == {
            "line": 3, "employee": "Ana Ruiz", "date": "2026-11-09", "clock_in": "09:00",
            "clock_out": "17:00", "role": "Cook — Restaurant", "status": "new", "reason": ""}
        new, cher = got["missing_employees"]
        assert new == {"key": new["key"], "name": "New Person", "first_name": "New",
                       "last_name": "Person", "rows": 1, "roles": [
                           {"title": "Cook", "department": "Restaurant", "hourly_rate": 18.0}]}
        [role] = got["missing_roles"]
        assert (role["employee_id"], role["title"], role["hourly_rate"]) == ("e1", "Host", 19.0)

        body = {"token": got["token"], "roles": [role["key"]], "employees": [
            {"key": new["key"], "first_name": "New", "last_name": "Person"},
            {"key": cher["key"], "first_name": "Cher", "last_name": ""}]}
        added = admin.post(f"{URL}/import/add-missing", json=body).json()
        assert added["result"] == {"created": 1, "roles_added": 1, "skipped_names": ["Cher"]}
        assert added["message"] == ("Added 1 employee(s), added 1 role(s) — preview updated. "
                                    "1 name(s) skipped: first and last name are both required.")
        view = added["view"]
        assert view["counts"]["new"] == 3 and view["token"] != got["token"]
        assert view["missing_roles"] == [] and len(view["missing_employees"]) == 1
        # A token works once.
        error(admin.post(f"{URL}/import/add-missing", json=body), 404, "import_expired")

        key, confirm = {"Idempotency-Key": str(uuid.uuid4())}, {"token": view["token"]}
        r = admin.post(f"{URL}/import/confirm", json=confirm, headers=key)
        done = r.json()
        assert done["result"] == {"count": 3, "skipped": 2}
        assert done["message"] == "Imported 3 shift(s), skipped 2" and done["view"] == read(admin)
        assert admin.post(f"{URL}/import/confirm", json=confirm, headers=key).json() == done
        error(admin.post(f"{URL}/import/confirm", json=confirm), 404, "import_expired")
        assert [s["hourly_rate"] for s in read(admin)["shifts"]] == [23.45, 19.0, 18.0]
        assert [e["action"] for e in audit_log(lan)[-3:]] == [
            "employee_added", "employee_role_added", "shifts_imported"]

        again = upload(admin, sheet(*self.rows)).json()
        assert again["counts"]["duplicate"] == 3 and again["counts"]["new"] == 0
        nothing = admin.post(f"{URL}/import/confirm", json={"token": again["token"]}).json()
        assert nothing["result"] == {"count": 0, "skipped": 5}
        assert nothing["view"]["week_start"] == nothing["view"]["this_week"]

    def test_an_hour_and_no_longer(self, admin, monkeypatch):
        token = upload(admin, sheet(*self.rows)).json()["token"]
        late = now_local() + timedelta(minutes=61)
        monkeypatch.setattr(shift_import, "now_local", lambda: late)
        got = error(admin.post(f"{URL}/import/confirm", json={"token": token}), 404, "import_expired")
        assert got["message"] == "Import expired — please upload the file again"

    def test_files_that_are_no_good(self, admin):
        for data in (b"", b"just,some\ncells,here\n", b"\x00\x01\x02\x81\x8d\x90" * 50,
                     b'"' + b"x" * 200_000, "Employee,Date,Clock in\nAna,é\n".encode("cp1252")):
            assert error(upload(admin, data), 400, "validation_failed")["field"] == "file"
        rows = ("Ana Ruiz,0001-01-01,09:00,17:00,Cook,Restaurant,1,0,",
                "Ana Ruiz,2026-11-10,09:00,17:00 (+999999999 days),Cook,Restaurant,1,0,",
                "Ana Ruiz,2026-11-11,09:00,17:00,Cook,Restaurant,nan,0,",
                "Ana Ruiz,2026-11-12,09:00,17:00,Cook,Restaurant,1,inf,")
        got = upload(admin, sheet(*rows)).json()
        assert got["counts"]["error"] == 4 and all(r["reason"] for r in got["rows"])

    def test_the_web_page_says_so_too(self, ana):
        """These stopped it with an error before the rules were shared."""
        web = new_client()
        web.post("/admin/login", data={"password": ADMIN_PASSWORD})
        for data in (b"\x81\x8d" * 50, b'"' + b"x" * 200_000):
            r = web.post("/admin/shifts/import", data={"week_start": WEEK},
                         files={"file": ("a.csv", data, "text/csv")})
            assert r.status_code == 303 and "err=No+itemized+shifts+found" in r.headers["location"]

    def test_too_large(self, admin, monkeypatch):
        big = b"x" * (shift_import.MAX_UPLOAD_BYTES + 1)
        for data in (big, big + b"x" * 100_000):        # by the route, then before it
            got = error(upload(admin, data), 413, "body_too_large")
            assert got["message"] == "That file is too large (5 MB max)"
            assert got["details"] == {"limit_bytes": shift_import.MAX_UPLOAD_BYTES}
        assert upload(admin, big[:-1]).status_code == 400       # allowed in: just no CSV
        assert bodies.IMPORT == f"{URL}/import"

    def test_as_json_or_by_a_manager(self, admin, manager):
        error(admin.post(f"{URL}/import", json={"file": "x"}), 415, "unsupported_media_type")
        error(admin.post(f"{URL}/import", files={"other": ("a.csv", b"x")}), 422, "invalid_request")
        error(upload(manager, sheet(*self.rows)), 403, "admin_only")
        token = upload(admin, sheet(*self.rows)).json()["token"]
        for step in ("add-missing", "confirm"):
            error(manager.post(f"{URL}/import/{step}", json={"token": token}), 403, "admin_only")
        assert admin.post(f"{URL}/import/confirm", json={"token": token}).status_code == 200


def test_a_clock_out_at_the_kiosk_wins(manager, make_shift):
    """The edit was made from the shift as it was before."""
    began = now_local().replace(microsecond=0) - timedelta(hours=3)
    make_shift(to_iso(began), None, shift_id="s1")
    week = week_start_for(began, 6).isoformat()
    before = one(manager, week=week)
    assert before["working"] and read(manager, week)["working_count"] == 1
    repo.clock_out("e1", to_iso(began + timedelta(hours=2)))
    r = manager.patch(f"{URL}/s1", json={"week_key": week, "version": before["version"],
                                         "clock_in": to_offset_iso(began - timedelta(hours=1))})
    assert error(r, 409, "version_conflict")["details"]["current"]["hours"] == 2.0
