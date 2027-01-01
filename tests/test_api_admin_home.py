"""The admin home over the JSON API, and that nobody but the admin gets pay
from any endpoint."""

from __future__ import annotations

import json
import re
import uuid
from datetime import datetime, time, timedelta

import pytest
from fastapi.dependencies.utils import get_flat_dependant
from fastapi.routing import APIRoute

from app import paths, repo, schedule, staffing, storage, versions
from app.api import pay
from app.models import ScheduledShift, StaffingPlan, StaffingSlot
from app.timeutil import now_local, parse_iso, to_iso, to_offset_iso, week_start_for
from tests.api_client import V1, approved, error, lan, sign_in  # noqa: F401
from tests.conftest import new_client
from tools import export_api_schema

RATE, LOW, VACATION = 23.45, 3.21, 6.54
BUDGET, COST = 4321.5, 12.34


@pytest.fixture
def busy(lan, make_employee, make_shift):
    """People with rates of their own, and something for every list."""
    now = now_local().replace(microsecond=0)
    make_employee("e1", "Ana", "Ruiz", rate=RATE, vacation_pay_percent=VACATION)
    make_employee("e2", "Bo", "Chen", rate=LOW, vacation_pay_percent=VACATION)
    make_employee("e3", "Cy", "Dale", rate=0, vacation_pay_percent=VACATION)
    people = repo.load_employees()
    people[0].hire_date = (now.date() - timedelta(days=365 * 7)).isoformat()
    people[0].end_date = (now.date() - timedelta(days=1)).isoformat()
    people[0].vacation_pay_percent = 4.5
    repo.save_employees(people)
    make_shift(to_iso(now - timedelta(hours=14)), None, emp_id="e1", shift_id="long", rate=RATE)
    make_shift(to_iso(now - timedelta(hours=1)), None, emp_id="e2", shift_id="now", rate=LOW)
    tomorrow = datetime.combine(now.date() + timedelta(days=1), time(9))
    shifts = [ScheduledShift(id=f"p{i}", employee_id=who, department="Restaurant", role_title=role,
                             start=to_iso(tomorrow), end=to_iso(tomorrow + timedelta(hours=8)))
              for i, (who, role) in enumerate([("e2", "Cook"), ("e3", "Host"), (None, "Cook")])]
    ws = week_start_for(tomorrow, 6)
    storage.write_json(paths.schedule_file(ws), {
        "shifts": [s.model_dump() for s in shifts], "published_shifts": [shifts[1].model_dump()],
        "published_at": to_iso(now)})
    return now


class TestHome:
    def test_for_the_admin(self, busy):
        got = sign_in(approved(admin=True)).get(f"{V1}/admin/home").json()
        assert (got["employee_count"], got["clocked_in_count"]) == (3, 2)
        assert got["below_min_wage"] == [{"id": "e2", "name": "Bo Chen"}]
        assert got["no_rate"] == [{"id": "e3", "name": "Cy Dale"}] and got["min_wage"] > 0
        [long] = got["long_open_shifts"]
        began = busy - timedelta(hours=14)
        assert long == {"shift_id": "long", "week_key": week_start_for(began, 6).isoformat(),
                        "employee_id": "e1", "name": "Ana Ruiz", "role_title": "Cook",
                        "department": "Restaurant", "clock_in": to_offset_iso(began),
                        "hours_open": long["hours_open"]}
        assert 14 <= long["hours_open"] < 14.1 and got["long_open_hours"] == 12
        assert [(r["employee_id"], "vacation pay" in r["text"]) for r in got["employment_reminders"]] == [
            ("e1", False), ("e1", True)]
        [conflict] = got["published_conflicts"]
        assert conflict["name"] == "Cy Dale" and conflict["reasons"] == ["no longer holds Host"]
        coming = got["coming"]
        assert coming["shift_count"] == 3 and coming["days"][0]["label"] == "Tomorrow"
        assert coming["days"][0]["open_shifts"] == ["Cook 9a–5p"]
        assert coming["weeks"][-1]["name"] == "Next week"
        assert got["overdue"] == got["review"] == got["misaligned_weeks"] == []

    def test_for_a_manager(self, busy):
        admin, manager = (sign_in(approved(admin=True), r).get(f"{V1}/admin/home").json()
                          for r in ("admin", "manager"))
        assert set(admin) - set(manager) == {"below_min_wage", "no_rate", "min_wage"}
        assert manager["employment_reminders"] == admin["employment_reminders"][:1]
        assert {k: manager[k] for k in ("coming", "published_conflicts", "clocked_in_count")} == {
            k: admin[k] for k in ("coming", "published_conflicts", "clocked_in_count")}

    def test_someone_who_hasnt_clocked_in(self, lan, make_employee, monkeypatch):
        make_employee("e1", "Ana", "Ruiz")
        start = (now_local() - timedelta(minutes=45)).replace(second=0, microsecond=0)
        s = ScheduledShift(id="p1", employee_id="e1", department="Restaurant", role_title="Cook",
                           start=to_iso(start), end=to_iso(start + timedelta(hours=6)))
        storage.write_json(paths.schedule_file(week_start_for(start, 6)), {
            "shifts": [s.model_dump()], "published_shifts": [s.model_dump()],
            "published_at": to_iso(start)})
        [late] = sign_in(approved(admin=True), "manager").get(f"{V1}/admin/home").json()["overdue"]
        assert late == {"employee_id": "e1", "name": "Ana Ruiz", "role_title": "Cook",
                        "department": "Restaurant", "start": to_offset_iso(start),
                        "minutes_late": late["minutes_late"], "no_show": True}
        assert late["minutes_late"] in (45, 46)

    def test_weeks_hidden_by_the_setting(self, busy):
        s = repo.load_settings()
        s.overtime.week_start_weekday = 2
        repo.save_settings(s)
        got = sign_in(approved(admin=True), "manager").get(f"{V1}/admin/home").json()
        assert got["misaligned_weeks"] == repo.find_misaligned_week_folders() != []


def test_every_refusal_is_in_the_schema(data_dir):
    schema = export_api_schema.schema(new_client().app.app)
    # Two models with one name would both be named after their modules.
    assert not [name for name in schema["components"]["schemas"] if "__" in name]
    paths_ = schema["paths"]
    admin_only = ("/admin/settings", "/budgets", "/admin-password", "/manager-password", "/turn-off", "/import",
                  "/add-missing", "/confirm", "/export.csv")
    names_something = ("/add-missing", "/confirm", "/swap", "/apply-rotation", "/admin/schedule/templates")
    seen = 0
    for path, methods in paths_.items():
        if not path.startswith(f"{V1}/admin"):
            continue
        for method, op in methods.items():
            seen += 1
            said = {code: a["description"] for code, a in op["responses"].items()}
            text = " ".join(said.values())
            assert "`signed_out`" in said["401"] and "`device_not_allowed`" in said["403"], path
            assert ("this is for the admin" in said["403"]) == path.endswith(admin_only), path
            # Any date can be given hours of its own, and holiday pay worked
            # out for it, so there's none to miss.
            any_date = "{day}" in path or (method, path[-13:]) in (
                ("patch", "/dates/{date}"), ("get", "oliday/{date}"))
            assert ("404" in said) == (method != "get" and path.endswith(names_something)
                                       or "{" in path and not any_date), (method, path)
            versioned = "{week_start}" in path or path.endswith((
                "/swap", "/move", "/move-to", "/days/{day}/copy-to", "/set-status", "/use-scheduled-end",
                "/holiday/eligibility"))
            if method in ("patch", "delete") or method == "post" and versioned:
                assert "`version_conflict`" in text and "428" in said, path
    assert seen == 92


# --- Nobody else gets pay -----------------------------------------------------------

def _pay_in(answer, fields: frozenset[str], at: str = "") -> list[str]:
    """Where an answer has a pay field, or a text with a dollar amount."""
    if isinstance(answer, dict):
        return [f"{at}.{k}" for k in answer if k in fields] + [
            x for k, v in answer.items() for x in _pay_in(v, fields, f"{at}.{k}")]
    if isinstance(answer, list):
        return [x for i, v in enumerate(answer) for x in _pay_in(v, fields, f"{at}.{i}")]
    return [at] if isinstance(answer, str) and "$" in answer else []


def _clean(path: str, response, model=None) -> None:
    """No pay in an answer, unless it's one about cash."""
    if path.startswith(f"{V1}/cash"):
        return
    assert response.status_code != 500, path
    if "json" in response.headers.get("content-type", ""):
        assert _pay_in(response.json(), pay.names(model)) == [], path
    for amount in (RATE, LOW, VACATION, BUDGET, COST):
        assert str(amount) not in response.text, path


def _gets(client) -> list[APIRoute]:
    return [r for r in client.app.app.routes
            if isinstance(r, APIRoute) and r.path.startswith(V1) and "GET" in r.methods]


class TestPay:
    ids = {"employee_id": "e1", "date": "2026-11-09", "drawer": "bowling", "shift_id": "long",
           "id": "x", "code": "x", "week_start": "2026-11-08",
           "department": "Restaurant", "role_title": "Cook", "start_time": "09:00",
           "end_time": "17:00"}

    @pytest.fixture(autouse=True)
    def setup(self, busy, make_shift):
        """Labour budgets, and something for payroll and holiday pay."""
        staffing.save(StaffingPlan(budgets={"Restaurant": BUDGET}, employer_cost_percent=COST, slots=[
            StaffingSlot(id="s1", department="Restaurant", role_title="Cook", start="09:00",
                         end="17:00", counts=[1] * 7)]))
        worked, soon = busy - timedelta(days=10), busy + timedelta(days=14)
        make_shift(to_iso(worked), to_iso(worked + timedelta(hours=8)), emp_id="e1", rate=RATE)
        make_shift(to_iso(worked), to_iso(worked + timedelta(hours=2)), emp_id="e2", rate=LOW)
        self.ids = {**self.ids, "start": to_offset_iso(busy - timedelta(days=20)),
                    "end": to_offset_iso(soon), "date": soon.date().isoformat()}

    def walk(self, client, allowed: bool) -> int:
        answered = 0
        for route in _gets(client):
            path = route.path.format(**{**self.ids, **{p.name: self.ids.get(p.name, "x")
                                                       for p in route.dependant.path_params}})
            asked = {p.alias: self.ids[p.alias] for p in get_flat_dependant(route.dependant).query_params
                     if p.required and p.alias in self.ids}
            r = client.get(path, params=asked)
            _clean(path, r, route.response_model)
            if allowed and re.search("/admin/(schedule|payroll|holiday)", path):
                # The one file is the admin's.
                assert r.status_code == (403 if path.endswith(".csv") else 200), (path, r.text)
            answered += r.status_code == 200
            if not allowed and path.startswith(f"{V1}/admin"):
                error(r, 403, "device_not_allowed")
        return answered

    def test_every_get_as_a_manager(self, busy):
        template = schedule.save_template_from_week("Fall", schedule.schedule_weeks_on_disk()[0], True)
        self.ids = {**self.ids, "template_id": template.id}
        manager = sign_in(approved(admin=True, cash=True), "manager")
        assert self.walk(manager, allowed=True) >= 20

    def test_every_get_from_a_kiosk(self, busy):
        assert self.walk(approved(), allowed=False) >= 4

    def test_the_walk_would_notice(self, busy):
        """The same answers to the admin do have pay."""
        admin = sign_in(approved(admin=True))
        for path in ("employees", "employees/e1", "home", "shifts", "schedule/week", "schedule/month",
                     "schedule/day", "schedule/overview", "schedule/needs", "payroll",
                     "payroll/summary", f"holiday/{self.ids['date']}"):
            r = admin.get(f"{V1}/admin/{path}", params={k: self.ids[k] for k in ("start", "end")
                                                        if path.startswith("payroll")})
            assert _pay_in(r.json(), pay.names(None)), path

    def test_changes_and_conflicts(self, busy):
        manager = sign_in(approved(admin=True), "manager")
        one = manager.get(f"{V1}/admin/employees/e1").json()
        ws = week_start_for(busy - timedelta(hours=14), 6).isoformat()
        shift = next(s for s in manager.get(f"{V1}/admin/shifts", params={"week": ws}).json()["shifts"]
                     if s["id"] == "long")
        began = parse_iso(to_iso(busy - timedelta(days=20)))
        planned = next(s for w in schedule.schedule_weeks_on_disk() for s in schedule.load_week(w).shifts
                       if s.id == "p0")
        on = f"schedule/weeks/{schedule.schedule_weeks_on_disk()[0]}"
        new = {"department": "Restaurant", "role_title": "Cook", "start_time": "09:00",
               "end_time": "17:00"}
        need = {"department": "Restaurant", "role_title": "Cook", "counts": [1] * 7,
                "start": {"kind": "open"}, "end": {"kind": "close"}}
        slot = versions.of(staffing.load().slots[0])
        end = {"week_key": ws, "version": "old", "end": to_offset_iso(busy)}
        holiday = {"holiday": self.ids["date"], "ineligible": ["e1"]}
        for method, path, body, status in (
                ("PATCH", "employees/e1", {"version": "old", "phone": "1"}, 409),
                ("PATCH", "employees/e1", {"version": one["version"], "phone": "1"}, 200),
                ("POST", "employees/e3/release-shifts", None, 200),
                ("POST", "employees", {"first_name": "Di", "last_name": "Eve", "roles": [
                    {"title": "Cook", "department": "Restaurant"}]}, 201),
                ("PATCH", "shifts/long", {"version": "old", "week_key": ws}, 409),
                ("PATCH", "shifts/long", {"version": shift["version"], "week_key": ws,
                                          "break_override_minutes": 5}, 200),
                ("POST", "shifts/long/void", {"version": "old", "week_key": ws}, 409),
                ("POST", "shifts", {"employee_id": "e1", "role_id": "r1", "clock_in": to_offset_iso(began),
                                    "clock_out": to_offset_iso(began + timedelta(hours=4))}, 201),
                ("PATCH", "schedule/shifts/p0", {"version": "old", "week_key": on[-10:], "note": "x"}, 409),
                ("PATCH", "schedule/shifts/p0", {"version": versions.of(planned), "week_key": on[-10:],
                                                 "note": "x"}, 200),
                ("POST", "schedule/shifts", {**new, "employee_id": "e2", "dates": ["2026-11-09"]}, 201),
                ("POST", f"{on}/autofill", {"version": "old"}, 409),
                ("POST", "schedule/paste", {"items": [{"week_key": on[-10:], "shift_id": "p0"}],
                                            "date": "2026-11-10"}, 200),
                ("POST", "schedule/needs/slots", need, 201),
                ("PATCH", "schedule/needs/slots/s1", {"version": "old", "note": "x"}, 409),
                ("PATCH", "schedule/needs/slots/s1", {"version": slot, "note": "x"}, 200),
                ("PATCH", "schedule/needs/budgets", {"version": "old"}, 403),
                ("PATCH", "schedule/hours/regular", {"version": "old"}, 409),
                ("PATCH", "schedule/availability/e1", {"version": "old"}, 409),
                ("PATCH", "schedule/availability/e1", {"version": versions.of(None), "note": "x"}, 200),
                ("POST", "schedule/time-off", {"employee_id": "e2", "start": "2026-11-10"}, 201),
                ("POST", "schedule/attendance/p1/absence", {"week_key": on[-10:], "reason": "sick"}, 200),
                ("PATCH", "schedule/attendance/settings", {"version": "old"}, 409),
                ("POST", "shifts/long/use-scheduled-end", end, 409),
                ("POST", "holiday/eligibility", {**holiday, "version": "old"}, 409),
                ("POST", "holiday/eligibility", {**holiday, "version": versions.of(set())}, 200)):
            r = manager.request(method, f"{V1}/admin/{path}", json=body,
                                headers={"Idempotency-Key": str(uuid.uuid4())})
            assert r.status_code == status, (path, r.text[:300])
            _clean(path, r)
        # What was kept to answer a repeat has none either.
        kept = json.dumps(storage.read_json(paths.idempotency_file(), default={}))
        assert "hourly_rate" not in kept and str(RATE) not in kept

    def test_from_the_kiosk(self, busy):
        s = repo.load_settings()
        s.clock_safety.enabled = True       # so a clock-in can be undone
        repo.save_settings(s)
        kiosk, pid = approved(), str(uuid.uuid4())
        punch = {"punch_id": pid, "employee_id": "e3", "role_id": "r1", "action": "in",
                 "time": to_offset_iso(now_local().replace(microsecond=0)), "recorded_offline": False}
        for path, body, status in (
                ("punches", punch, 201),
                ("punches", {**punch, "punch_id": str(uuid.uuid4())}, 409),
                ("punches/batch", {"punches": [punch]}, 200), (f"punches/{pid}/undo", None, 200)):
            r = kiosk.post(f"{V1}/kiosk/{path}", json=body)
            assert r.status_code == status, (path, r.text)
            _clean(path, r)


def test_the_week_versions_name_the_week_actions(busy):
    """A week's version is made of what step 5's actions change, and nothing
    else: absences and history never cause a conflict."""
    ws = schedule.schedule_weeks_on_disk()[0]
    week = schedule.load_week(ws)
    before = schedule.week_version(week)
    week.absences, week.history = {"p0": {"reason": "sick", "note": ""}}, [{"published_at": "", "shifts": []}]
    assert schedule.week_version(week) == before
    week.shifts = week.shifts[1:]
    assert schedule.week_version(week) != before
