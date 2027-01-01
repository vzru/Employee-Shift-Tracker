"""Employees over the JSON API: reading them with and without pay, adding and
changing them, and the fixed weekly hours of salaried ones."""

from __future__ import annotations

import json
import uuid
from datetime import datetime, time, timedelta

import pytest

from app import audit, employees, paths, repo, salaried, schedule, storage, versions
from app.models import ScheduledShift
from app.timeutil import now_local, to_iso, week_start_for
from tests.api_client import V1, approved, audit_log, error, lan, sign_in  # noqa: F401
from tests.conftest import ADMIN_PASSWORD, new_client

URL = f"{V1}/admin/employees"
ROLES = [{"id": "r1", "title": "Cook", "department": "Restaurant", "hourly_rate": 23.45},
         {"id": "r2", "title": "Server", "department": "Bar", "hourly_rate": 21.15}]


@pytest.fixture
def ana(lan, make_employee):
    return make_employee("e1", "Ana", "Ruiz", roles=[dict(r) for r in ROLES],
                         vacation_pay_percent=6.5)


def saved(emp_id: str = "e1") -> dict:
    return next(e for e in json.loads(paths.employees_file().read_text("utf-8"))
                if e["id"] == emp_id)


def get(client, emp_id: str = "e1") -> dict:
    r = client.get(f"{URL}/{emp_id}")
    assert r.status_code == 200, r.text
    return r.json()


def patch(client, emp_id: str = "e1", **fields):
    return client.patch(f"{URL}/{emp_id}", json={"version": get(client, emp_id)["version"], **fields})


def plan(emp_id: str | None, days: int, title: str = "Cook", department: str = "Restaurant",
         shift_id: str | None = None) -> ScheduledShift:
    """A draft shift 9 to 5, ``days`` from today."""
    start = datetime.combine(now_local().date() + timedelta(days=days), time(9))
    s = ScheduledShift(id=shift_id or f"p{days}", employee_id=emp_id, department=department,
                       role_title=title, start=to_iso(start), end=to_iso(start + timedelta(hours=8)))
    week = schedule.load_week(week_start_for(start, 6))
    storage.write_json(paths.schedule_file(week_start_for(start, 6)),
                       {"shifts": [x.model_dump() for x in [*week.shifts, s]]})
    return s


def draft() -> dict[str, ScheduledShift]:
    return {s.id: s for ws in schedule.schedule_weeks_on_disk() for s in schedule.load_week(ws).shifts}


class TestReading:
    def test_everyone_by_name_with_pay_for_the_admin(self, ana, make_employee):
        make_employee("e2", "Zed", "Abbott", active=False)
        make_employee("e3", "Bo", "Chen", student=True)
        got = sign_in(approved(admin=True)).get(URL).json()
        assert [e["name"] for e in got["employees"]] == ["Ana Ruiz", "Bo Chen", "Zed Abbott"]
        one = got["employees"][0]
        assert one["roles"] == ROLES and one["vacation_pay_percent"] == 6.5
        assert one["min_wage_today"] == got["min_wage"]["general"]
        assert got["employees"][1]["min_wage_today"] == got["min_wage"]["student"]
        assert one["hire_date"] is None and one["fixed_hours"] == [] and one["active"] is True
        assert got["employees"][2]["active"] is False
        assert got["default_fixed_hours"] == 40 and len(got["pay_weeks"]["choices"]) == 17
        assert got["pay_weeks"]["this_week"] in got["pay_weeks"]["choices"]

    def test_no_pay_for_a_manager(self, ana):
        manager = sign_in(approved(admin=True), "manager")
        r = manager.get(URL)
        one = r.json()["employees"][0]
        assert one == get(manager)
        assert one["roles"] == [{k: v for k, v in r.items() if k != "hourly_rate"} for r in ROLES]
        for key in ("vacation_pay_percent", "min_wage_today"):
            assert key not in one
        assert "min_wage" not in r.json() and one["student"] is False
        assert not any(x in r.text for x in ("23.45", "21.15", "6.5", "hourly_rate"))

    def test_reminders_and_length_of_service(self, lan, make_employee):
        today = now_local().date()
        make_employee("e1", "Ana", "Ruiz")
        people = repo.load_employees()
        people[0].hire_date = (today - timedelta(days=365 * 6)).isoformat()
        people[0].end_date = (today - timedelta(days=2)).isoformat()
        repo.save_employees(people)
        admin, manager = (get(sign_in(approved(admin=True), r)) for r in ("admin", "manager"))
        assert admin["service_label"].startswith("5 yrs") or admin["service_label"].startswith("6 yr")
        assert [r["due"] for r in admin["reminders"]] == [True, True]
        assert "vacation pay" in admin["reminders"][1]["text"]
        assert manager["reminders"] == admin["reminders"][:1]

    def test_shifts_that_no_longer_work(self, ana):
        plan("e1", 9)
        bad = plan("e1", 10, "Host", "Restaurant")
        got = get(sign_in(approved(admin=True), "manager"))["schedule_problems"]
        assert [(p["shift_id"], p["role_title"], p["why"]) for p in got] == [
            (bad.id, "Host", "no longer holds Host (Restaurant)")]
        assert got[0]["week_key"] == week_start_for(datetime.fromisoformat(bad.start), 6).isoformat()
        assert got[0]["start"].startswith(bad.start) and len(got[0]["start"]) == 25

    def test_who_may(self, ana):
        error(approved().get(URL), 403, "device_not_allowed")
        full = approved(admin=True)
        error(full.get(URL), 401, "signed_out")
        error(sign_in(full).get(f"{URL}/nobody"), 404, "not_found")


NEW = {"first_name": "  Ben ", "last_name": "Finch",
       "roles": [{"title": "Cook", "department": "Restaurant"}]}


class TestAdding:
    def test_by_the_admin(self, lan):
        admin = sign_in(approved(admin=True))
        r = admin.post(URL, json={
            **NEW, "roles": [{"title": " Cook ", "department": "Restaurant", "hourly_rate": 18.25}],
            "vacation_pay_percent": 6, "student": True, "hire_date": "2026-05-04", "phone": "555-0100",
            "email": "ben@example.com", "excess_hours_agreement": True})
        assert r.status_code == 201, r.text
        got = r.json()
        assert got == get(admin, got["id"])
        assert (got["name"], got["hire_date"], got["birth_date"]) == ("Ben Finch", "2026-05-04", None)
        assert saved(got["id"]) == {
            "id": got["id"], "first_name": "Ben", "last_name": "Finch", "preferred_name": "",
            "active": True, "vacation_pay_percent": 6.0, "student": True, "hire_date": "2026-05-04",
            "end_date": "", "birth_date": "", "phone": "555-0100", "email": "ben@example.com",
            "emergency_contact": "", "excess_hours_agreement": True, "fixed_hours": [],
            "roles": [{"id": got["roles"][0]["id"], "title": "Cook", "department": "Restaurant",
                       "hourly_rate": 18.25}]}
        entry = audit_log(lan)[-1]
        assert (entry["action"], entry["actor"], entry["via"]) == ("employee_added", "admin", "api")

    def test_by_a_manager_without_pay(self, lan):
        manager = sign_in(approved(admin=True), "manager")
        got = manager.post(URL, json=NEW).json()
        one = saved(got["id"])
        assert one["roles"][0]["hourly_rate"] == 0 and one["vacation_pay_percent"] == 4.0
        assert "hourly_rate" not in json.dumps(got) and audit_log(lan)[-1]["actor"] == "manager"

    @pytest.mark.parametrize("extra, field", [
        ({"vacation_pay_percent": 4}, "vacation_pay_percent"), ({"student": False}, "student"),
        ({"roles": [*NEW["roles"], {"title": "Host", "department": "Bar", "hourly_rate": None}]},
         "roles.1.hourly_rate")])
    def test_a_manager_sending_pay(self, lan, extra, field):
        manager = sign_in(approved(admin=True), "manager")
        assert error(manager.post(URL, json={**NEW, **extra}), 403, "admin_only")["field"] == field
        assert repo.load_employees() == []

    def test_what_is_refused(self, lan):
        admin = sign_in(approved(admin=True))
        for change, fields in (
                ({"first_name": " ", "last_name": ""}, {"first_name", "last_name"}),
                ({"roles": []}, {"roles"}),
                ({"roles": [{"title": "", "department": " "}]}, {"roles.0.title", "roles.0.department"}),
                ({"roles": [{**NEW["roles"][0], "id": "made-up"}]}, {"roles.0.id"}),
                ({"roles": [{**NEW["roles"][0], "hourly_rate": -1}]}, {"roles.0.hourly_rate"}),
                ({"vacation_pay_percent": -0.5}, {"vacation_pay_percent"}),
                ({"hire_date": "2026-02-30"}, {"hire_date"}),
                ({"end_date": "9999-12-31"}, {"end_date"}),
                ({"hire_date": "2026-05-04", "end_date": "2026-05-03"}, {"end_date"}),
                ({"phone": "5" * 41, "email": "e" * 121, "emergency_contact": "c" * 201},
                 {"phone", "email", "emergency_contact"})):
            r = admin.post(URL, json={**NEW, **change})
            assert set(error(r, 400, "validation_failed")["fields"]) == fields
        body = '{"first_name": "A", "last_name": "B", "roles": [{"title": "C", "department": "D", "hourly_rate": %s}]}'
        for bad in ("NaN", "1e999", '"x"'):
            r = admin.post(URL, content=body % bad, headers={"Content-Type": "application/json"})
            error(r, 422, "invalid_request")
        error(admin.post(URL, json={"first_name": "A"}), 422, "invalid_request")
        assert repo.load_employees() == []

    def test_sent_twice(self, lan):
        admin, key = sign_in(approved(admin=True)), {"Idempotency-Key": str(uuid.uuid4())}
        first = admin.post(URL, json=NEW, headers=key)
        again = admin.post(URL, json=dict(reversed(NEW.items())), headers=key)
        assert (again.status_code, again.json()) == (201, first.json())
        assert again.headers["idempotent-replayed"] == "true" and len(repo.load_employees()) == 1
        error(admin.post(URL, json={**NEW, "last_name": "Other"}, headers=key), 422,
              "idempotency_key_reused")
        # Someone else's request with that key is another one.
        manager = sign_in(approved(admin=True), "manager")
        other = manager.post(URL, json=NEW, headers=key)
        assert other.status_code == 201 and "idempotent-replayed" not in other.headers
        assert len(repo.load_employees()) == 2


class TestChanging:
    def test_only_what_is_sent(self, ana):
        admin, before = sign_in(approved(admin=True)), saved()
        r = patch(admin, phone="555-0101")
        assert r.status_code == 200 and r.json()["message"] == "Employee updated"
        assert r.json()["result"] == {"schedule_problem_count": 0, "moved_to_renamed_role": 0,
                                      "released": 0}
        assert r.json()["view"] == get(admin) and r.json()["weeks"] == []
        after = saved()
        assert after.pop("phone") == "555-0101"
        assert {k: v for k, v in after.items() if k in before} == before

    def test_versions(self, ana):
        manager = sign_in(approved(admin=True), "manager")
        error(manager.patch(f"{URL}/e1", json={"phone": "1"}), 428, "version_required")
        old = get(manager)["version"]
        assert patch(manager, phone="555-0102").status_code == 200
        r = manager.patch(f"{URL}/e1", json={"version": old, "phone": "555-0103"})
        now = error(r, 409, "version_conflict")
        assert now["details"]["current"] == get(manager) and "Ana Ruiz" in now["message"]
        assert "hourly_rate" not in r.text and "23.45" not in r.text
        assert saved()["phone"] == "555-0102"
        error(manager.patch(f"{URL}/nobody", json={"version": old}), 404, "not_found")

    def test_a_web_page_and_the_app_share_versions(self, ana):
        admin = sign_in(approved(admin=True))
        assert get(admin)["version"] == versions.of(repo.load_employees()[0])

    @pytest.mark.parametrize("who", ["admin", "manager"])
    def test_a_missing_rate_never_becomes_0(self, ana, who):
        client = sign_in(approved(admin=True), who)
        roles = [{"id": "r2", "title": "Server", "department": "Bar"},
                 {"id": "r1", "title": "Chef", "department": "Restaurant"},
                 {"title": "Host", "department": "Bar"}]
        r = patch(client, roles=roles)
        assert r.status_code == 200, r.text
        assert [(x["id"], x["title"], x["hourly_rate"]) for x in saved()["roles"][:2]] == [
            ("r2", "Server", 21.15), ("r1", "Chef", 23.45)]
        assert saved()["roles"][2]["hourly_rate"] == 0 and saved()["roles"][2]["id"] not in ("", None)

    def test_the_admin_changes_a_rate(self, ana):
        admin = sign_in(approved(admin=True))
        patch(admin, roles=[{**ROLES[0], "hourly_rate": 24}, {**ROLES[1], "hourly_rate": None}])
        assert [x["hourly_rate"] for x in saved()["roles"]] == [24, 21.15]

    def test_a_manager_sending_pay(self, ana):
        manager, before = sign_in(approved(admin=True), "manager"), saved()
        for change, field in (({"student": True}, "student"),
                              ({"vacation_pay_percent": 9}, "vacation_pay_percent"),
                              ({"roles": ROLES}, "roles.0.hourly_rate")):
            assert error(patch(manager, **change), 403, "admin_only")["field"] == field
        assert saved() == before

    def test_what_is_refused(self, ana):
        admin, before = sign_in(approved(admin=True)), saved()
        assert error(patch(admin, nickname="x"), 400, "unknown_field")["field"] == "nickname"
        for change, field in (
                ({"first_name": ""}, "first_name"), ({"last_name": " "}, "last_name"),
                ({"roles": []}, "roles"), ({"roles": None}, "roles"), ({"active": None}, "active"),
                ({"roles": [ROLES[0], ROLES[0]]}, "roles.1.id"), ({"birth_date": "May 4"}, "birth_date"),
                ({"roles": [{"id": "r1", "department": "Bar"}]}, "roles.0.title")):
            assert list(error(patch(admin, **change), 400, "validation_failed")["fields"]) == [field]
        error(admin.patch(f"{URL}/e1", json=["x"]), 422, "invalid_request")
        assert saved() == before

    def test_dates(self, ana):
        admin = sign_in(approved(admin=True))
        assert patch(admin, hire_date="2026-05-04").status_code == 200
        # Checked against the one already saved.
        assert error(patch(admin, end_date="2026-05-01"), 400, "validation_failed")["field"] == "end_date"
        assert patch(admin, hire_date=None, end_date="2026-05-01").json()["view"]["hire_date"] is None
        assert (saved()["hire_date"], saved()["end_date"]) == ("", "2026-05-01")

    def test_a_mistyped_year(self, ana):
        """Year 9999 used to be saved, and then the home and employees pages
        couldn't load."""
        admin, web = sign_in(approved(admin=True)), new_client()
        web.post("/admin/login", data={"password": ADMIN_PASSWORD})
        form = {"first_name": "Ana", "last_name": "Ruiz", "active": "true",
                "roles_json": json.dumps(saved()["roles"]), "vacation_pay_percent": "4"}
        for name, label in employees.DATES.items():
            for day in ("9999-12-31", "0202-06-01"):
                assert error(patch(admin, **{name: day}), 400, "validation_failed")["fields"] == \
                    {name: f"{label} isn't a valid date."}
                r = web.post("/admin/employees/e1/edit", data={**form, name: day})
                assert "valid+date" in r.headers["location"]
        assert not any(saved().get(name) for name in employees.DATES)

    def test_a_renamed_role_takes_its_shifts_along(self, ana):
        mine, other = plan("e1", 9), plan("e1", 16, "Server", "Bar")
        r = patch(sign_in(approved(admin=True), "manager"),
                  roles=[{"id": "r1", "title": "Chef", "department": "Kitchen"}])
        got = r.json()
        assert got["result"] == {"schedule_problem_count": 1, "moved_to_renamed_role": 1, "released": 0}
        assert "1 scheduled shift(s) moved to the renamed role" in got["message"]
        assert (draft()[mine.id].role_title, draft()[mine.id].department) == ("Chef", "Kitchen")
        assert [p["shift_id"] for p in got["view"]["schedule_problems"]] == [other.id]
        week = week_start_for(datetime.fromisoformat(mine.start), 6)
        assert got["weeks"] == [{"week_start": week.isoformat(),
                                 "version": schedule.week_version(schedule.load_week(week))}]

    def test_the_same_as_the_web_page(self, ana, make_employee):
        """One change made on each: the same record, message and log entry."""
        make_employee("e2", "Ana", "Ruiz", roles=[dict(r) for r in ROLES], vacation_pay_percent=6.5)
        new = {"first_name": "Anna", "last_name": "Ruiz", "preferred_name": "Annie", "active": False,
               "vacation_pay_percent": 7, "student": True, "hire_date": "2025-01-02",
               "end_date": "", "birth_date": "2009-02-03", "phone": "555-0104",
               "email": "anna@example.com", "emergency_contact": "Mo 555-0105",
               "excess_hours_agreement": True}
        roles = [{**ROLES[0], "title": "Chef"}]
        api = patch(sign_in(approved(admin=True)), **{**new, "end_date": None}, roles=roles).json()
        web = new_client()
        web.post("/admin/login", data={"password": "test-password-123"})
        form = {k: v for k, v in new.items() if k != "active"} | {"roles_json": json.dumps(roles)}
        r = web.post("/admin/employees/e2/edit", data=form)
        assert r.headers["location"].endswith("ok=" + api["message"].replace(" ", "+"))
        a, b = saved("e1"), saved("e2")
        assert {**a, "id": ""} == {**b, "id": ""}
        logged = [e for e in audit_log(paths.data_dir()) if e["action"] == "employee_modified"]
        assert logged[0]["changes"] == logged[1]["changes"] and "via" not in logged[1]


class TestActive:
    def set(self, client, active: bool, **more):
        return client.post(f"{URL}/e1/set-active", json={
            "active": active, "version": get(client)["version"], **more})

    def test_off_and_on(self, ana, lan):
        manager = sign_in(approved(admin=True), "manager")
        shift = plan("e1", 9)
        got = self.set(manager, False).json()
        assert got["result"] == {"schedule_problem_count": 1, "moved_to_renamed_role": 0, "released": 0}
        assert got["message"].startswith("Employee deactivated. 1 future scheduled shift(s)")
        assert got["view"]["active"] is False and got["weeks"] == []
        assert draft()[shift.id].employee_id == "e1"
        got = self.set(manager, True).json()
        assert got["message"] == "Employee reactivated" and saved()["active"] is True
        assert [e["action"] for e in audit_log(lan)[-2:]] == ["employee_deactivated",
                                                              "employee_activated"]

    def test_releasing_their_shifts(self, ana):
        manager = sign_in(approved(admin=True), "manager")
        shift = plan("e1", 9)
        got = self.set(manager, False, release_shifts=True).json()
        assert got["result"] == {"schedule_problem_count": 0, "moved_to_renamed_role": 0, "released": 1}
        assert "1 of Ana Ruiz's future shift(s) are now open shifts" in got["message"]
        assert draft()[shift.id].employee_id is None and len(got["weeks"]) == 1

    def test_refused(self, ana):
        manager = sign_in(approved(admin=True), "manager")
        r = self.set(manager, True, release_shifts=True)
        assert error(r, 400, "validation_failed")["field"] == "release_shifts"
        error(manager.post(f"{URL}/e1/set-active", json={"active": False}), 428, "version_required")
        error(manager.post(f"{URL}/e1/set-active", json={"active": False, "version": "x"}), 409,
              "version_conflict")
        error(manager.post(f"{URL}/no/set-active", json={"active": False}), 404, "not_found")
        assert saved()["active"] is True

    def test_release_on_its_own(self, ana):
        manager = sign_in(approved(admin=True), "manager")
        keep, gone = plan("e1", 9), plan("e1", 10, "Host")
        got = manager.post(f"{URL}/e1/release-shifts").json()
        assert got["result"] == {"count": 1} and got["view"]["schedule_problems"] == []
        assert got["message"] == "1 of Ana Ruiz's future shift(s) are now open shifts"
        assert (draft()[keep.id].employee_id, draft()[gone.id].employee_id) == ("e1", None)
        assert len(got["weeks"]) == 1
        assert manager.post(f"{URL}/e1/release-shifts").json()["weeks"] == []
        error(manager.post(f"{URL}/no/release-shifts"), 404, "not_found")


class TestFixedHours:
    @pytest.fixture
    def week(self, lan):
        return salaried.pay_week(repo.load_settings())

    def post(self, client, what: str = "", **body):
        return client.post(f"{URL}/e1/fixed-hours{what}",
                           json={"version": get(client)["version"], **body})

    def test_set_stop_and_take_back(self, ana, week, lan):
        admin = sign_in(approved(admin=True))
        later = week + timedelta(days=7)
        # Any day of the pay week will do.
        got = self.post(admin, role_id="r1", hours=40, start=(week + timedelta(days=3)).isoformat()).json()
        assert got["result"] == {"start": week.isoformat()}
        assert got["message"].startswith("Ana Ruiz is paid 40 hours a week as Cook, from the pay week")
        [position] = got["view"]["fixed_hours"]
        entry = {"id": position["current"]["id"], "start": week.isoformat(), "hours": 40,
                 "hourly_rate": 23.45}
        assert position == {"role_id": "r1", "role_title": "Cook", "department": "Restaurant",
                            "current": entry, "coming": [], "held": True, "history": [entry]}
        assert "hourly_rate" not in json.dumps(
            get(sign_in(approved(admin=True), "manager"))["fixed_hours"])

        got = self.post(admin, "/stop", role_id="r1", start=later.isoformat()).json()
        [position] = got["view"]["fixed_hours"]
        assert [(c["start"], c["hours"]) for c in position["coming"]] == [(later.isoformat(), 0)]
        assert [h["hours"] for h in position["history"]] == [0, 40]

        url = f"{URL}/e1/fixed-hours/{entry['id']}"
        error(admin.delete(url), 428, "version_required")
        error(admin.delete(url, headers={"If-Match": '"old"'}), 409, "version_conflict")
        version = got["view"]["version"]
        got = admin.delete(url, headers={"If-Match": f'"{version}"'}).json()
        assert got["message"] == "Removed that entry from Ana Ruiz's fixed weekly hours"
        assert got["result"] == {"start": week.isoformat()}
        error(admin.delete(url, headers={"If-Match": got["view"]["version"]}), 404, "not_found")
        assert [e["action"] for e in audit_log(lan)[-3:]] == ["fixed_hours_changed"] * 3

    def test_refused(self, ana, week):
        manager, now = sign_in(approved(admin=True), "manager"), week.isoformat()
        for body, field in (
                ({"role_id": "r9", "hours": 40, "start": now}, "role_id"),
                ({"role_id": "r1", "hours": 0, "start": now}, "hours"),
                ({"role_id": "r1", "hours": 169, "start": now}, "hours"),
                ({"role_id": "r1", "hours": 40, "start": (week - timedelta(weeks=13)).isoformat()}, "start"),
                ({"role_id": "r1", "hours": 40, "start": (week + timedelta(weeks=5)).isoformat()}, "start")):
            assert error(self.post(manager, **body), 400, "validation_failed")["field"] == field
        r = self.post(manager, "/stop", role_id="r1", start=now)
        assert error(r, 400, "validation_failed")["field"] == "start"
        r = self.post(manager, role_id="r1", hours=40, start="0001-01-01")
        assert list(error(r, 422, "invalid_request")["fields"]) == ["start"]
        error(manager.post(f"{URL}/e1/fixed-hours", json={"role_id": "r1", "hours": 1, "start": now}),
              428, "version_required")
        people = repo.load_employees()
        people[0].active = False
        repo.save_employees(people)
        r = self.post(manager, role_id="r1", hours=40, start=now)
        assert "is inactive" in error(r, 400, "validation_failed")["message"]
        assert saved()["fixed_hours"] == []


def test_actor_is_who_signed_in(ana, lan):
    client = sign_in(approved(admin=True, name="Office iPad"), "manager")
    patch(client, phone="555-0106")
    entry = audit_log(lan)[-1]
    assert (entry["actor"], entry["via"], entry["pc"]) == ("manager", "api", "Office iPad")
    assert audit.via.get() != "api"
