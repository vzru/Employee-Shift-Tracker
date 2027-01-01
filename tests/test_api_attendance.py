"""Attendance over the JSON API: a week's scheduled shifts beside what was
worked, and the fixes, which the web page makes too
(app/attendance_actions.py)."""

from __future__ import annotations

import uuid
from datetime import date

import pytest

from app import attendance, changes, payroll, repo, schedule, shift_records, versions
from app.timeutil import parse_iso, to_offset_iso
from tests.api_client import V1, approved, audit_log, error, lan, sign_in  # noqa: F401
from tests.conftest import ADMIN_PASSWORD, new_client
from tests.test_api_cash_integrity import together
from tests.test_api_schedule import planned

URL = f"{V1}/admin/schedule/attendance"
WEEK = "2026-11-08"                                     # a past Sunday: nothing changes by itself
MON, TUE, WED, THU, SAT = ("2026-11-09", "2026-11-10", "2026-11-11", "2026-11-12", "2026-11-14")


def at(text: str) -> str:
    """A local time as the app sends it."""
    return to_offset_iso(parse_iso(text))


@pytest.fixture
def setup(lan, make_employee, make_shift, monkeypatch):
    """Ana was late on Monday and never came on Tuesday; Bo's Wednesday was
    closed automatically, and his Thursday wasn't planned."""
    monkeypatch.setattr(repo, "auto_close_stale_shifts", lambda *a, **k: [])
    make_employee("e1", "Ana", "Ruiz", rate=20)
    make_employee("e2", "Bo", "Chen", rate=20)
    schedule.add_shifts([
        planned("late", "e1", f"{MON}T09:00", f"{MON}T17:00", break_minutes=30),
        planned("none", "e1", f"{TUE}T09:00", f"{TUE}T17:00"),
        planned("auto", "e2", f"{WED}T16:00", f"{WED}T22:00"),
        planned("open", None, f"{THU}T16:00", f"{THU}T22:00"),
    ], 6)
    schedule.publish(date.fromisoformat(WEEK))
    make_shift(f"{MON}T09:14:00", f"{MON}T17:00:00", emp_id="e1", shift_id="w1")
    make_shift(f"{WED}T16:00:00", f"{THU}T01:00:00", emp_id="e2", shift_id="w2",
               auto_clocked_out=True)
    make_shift(f"{THU}T10:00:00", f"{THU}T12:00:00", emp_id="e2", shift_id="w3")
    return lan


@pytest.fixture
def manager(setup):
    return sign_in(approved(admin=True), "manager")


@pytest.fixture
def web(setup):
    client = new_client()
    client.post("/admin/login", data={"password": ADMIN_PASSWORD})
    return client


def read(client, **query) -> dict:
    r = client.get(URL, params={"week": WEEK, **query})
    assert r.status_code == 200, r.text
    return r.json()


def good(r) -> dict:
    assert r.status_code == 200, r.text
    return r.json()


def recorded(shift_id: str | None = None):
    found = {s.id: s for s in repo.load_week_shifts(date.fromisoformat(WEEK))}
    return found[shift_id] if shift_id else found


def version(shift_id: str) -> str:
    return versions.of(shift_records.record(*shift_records.find(date.fromisoformat(WEEK), shift_id)))


def entry(got: dict, shift_id: str) -> dict:
    return next(e for e in got["entries"]
                if shift_id in [(e[k] or {}).get("shift_id") for k in ("scheduled", "worked")])


class TestReading:
    def test_a_week(self, manager):
        got = read(manager, week="2026-11-11")          # any date in the week
        assert (got["week_start"], got["week_end"], got["published"]) == (WEEK, SAT, True)
        assert [(e["date"], e["status"]) for e in got["entries"]] == [
            (MON, "late"), (TUE, "no_show"), (WED, "on_time"), (THU, "unscheduled")]
        assert entry(got, "late") == {
            "date": MON, "employee_id": "e1", "name": "Ana Ruiz", "status": "late",
            "flags": ["Late 14m"], "absence_note": "",
            "scheduled": {"shift_id": "late", "week_key": WEEK, "department": "Restaurant",
                          "role_title": "Cook", "start": at(f"{MON}T09:00"), "end": at(f"{MON}T17:00")},
            "worked": {"shift_id": "w1", "week_key": WEEK, "version": version("w1"),
                       "department": "Restaurant", "role_title": "Cook",
                       "clock_in": at(f"{MON}T09:14"), "clock_out": at(f"{MON}T17:00"),
                       "auto_clocked_out": False},
            "scheduled_hours": 7.5, "worked_hours": 7.77, "can_add_worked": False,
            "can_mark_absent": False, "can_clear_absence": False, "can_use_scheduled_end": False}
        none = entry(got, "none")
        assert none["worked"] is None and none["can_add_worked"] and none["can_mark_absent"]
        auto = entry(got, "auto")
        assert auto["can_use_scheduled_end"] and "Auto clock-out" in auto["flags"]
        assert entry(got, "w3")["scheduled"] is None
        assert got["summary"][0] == {
            "employee_id": "e1", "name": "Ana Ruiz", "scheduled_hours": 15.5, "worked_hours": 7.77,
            "late": 1, "no_show": 1, "absent": 0, "left_early": 0, "unscheduled": 0}
        assert got["thresholds"] == {
            "late_grace_minutes": 5, "no_show_minutes": 30, "stayed_late_minutes": 30,
            "version": versions.of(repo.load_settings().scheduling)}

    def test_the_versions_are_the_shifts(self, manager):
        """What's given for a worked shift is good for changing it."""
        shifts = manager.get(f"{V1}/admin/shifts", params={"week": WEEK}).json()["shifts"]
        repo.set_break_override(date.fromisoformat(WEEK), "w1", 15)
        got = read(manager)
        for s in shifts:
            assert (entry(got, s["id"])["worked"]["version"] == s["version"]) == (s["id"] != "w1")
        r = manager.patch(f"{V1}/admin/shifts/w1", json={
            "week_key": WEEK, "version": entry(got, "w1")["worked"]["version"],
            "break_override_minutes": None})
        assert r.status_code == 200

    def test_a_week_with_nothing(self, manager):
        got = read(manager, week="2026-10-01")
        assert got["entries"] == got["summary"] == [] and not got["published"]

    def test_still_in_and_still_to_come(self, manager, make_shift, monkeypatch):
        """Someone on shift now, and a clock-in just before the week's first day."""
        now = parse_iso("2026-11-15T01:00:00")
        monkeypatch.setattr(attendance, "now_local", lambda: now)
        schedule.add_shifts([planned("sun", "e2", "2026-11-15T00:30", "2026-11-15T08:00"),
                             planned("next", "e1", "2026-11-15T09:00", "2026-11-15T17:00")], 6)
        make_shift(f"{SAT}T23:50:00", None, emp_id="e2", shift_id="w4")
        got = read(manager, week="2026-11-15")
        sun = entry(got, "sun")
        assert sun["worked"]["week_key"] == WEEK and sun["worked"]["clock_out"] is None
        assert sun["worked_hours"] == 0 and sun["flags"] == ["Still clocked in"]
        assert entry(got, "next")["status"] == "upcoming"


class TestAddWorked:
    def add(self, client, shift_id="none", week=WEEK, key=None):
        return client.post(f"{URL}/{shift_id}/add-worked", json={"week_key": week},
                           headers={"Idempotency-Key": key} if key else {})

    def test_it(self, manager, setup):
        key = str(uuid.uuid4())
        epoch, seq = changes.now()
        got = good(self.add(manager, key=key))
        assert set(changes.since(epoch, seq)[2]) == {f"shifts:{WEEK}", "board"}
        new = recorded(got["result"]["id"])
        assert (new.employee_id, new.clock_in, new.clock_out, new.hours) == (
            "e1", f"{TUE}T09:00:00", f"{TUE}T17:00:00", 8.0)
        assert got["result"]["week_key"] == WEEK and got["message"].startswith("Added Ana Ruiz's shift")
        assert got["view"] == read(manager) and entry(got["view"], "none")["status"] == "on_time"
        log = audit_log(setup)[-1]
        assert (log["action"], log["source"], log["scheduled_shift_id"]) == (
            "shift_added", "schedule", "none")
        # Sent again because the answer was lost: the same answer, once.
        assert self.add(manager, key=key).json() == got and len(recorded()) == 4

    def test_never_twice(self, manager, web):
        """Two people fixing the same no-show don't get her paid twice."""
        good(self.add(manager))
        body = error(self.add(manager), 400, "validation_failed")
        assert body["message"].startswith("That shift isn't a no-show")
        r = web.post("/admin/schedule/attendance/add-worked", data={"week": WEEK, "shift_id": "none"})
        assert "err=That+shift+isn" in r.headers["location"]
        assert len(recorded()) == 4

    def test_two_devices_at_once(self, manager):
        """Saves run one at a time, so only one of them finds a no-show."""
        other = sign_in(approved(admin=True))
        got = together(*((c, f"{URL}/none/add-worked", {"week_key": WEEK}) for c in (manager, other)))
        assert sorted(r.status_code for r in got) == [200, 400] and len(recorded()) == 4

    def test_not_these(self, manager):
        for shift_id, week in (("zz", WEEK), ("open", WEEK), ("none", "2026-11-15"), ("none", MON)):
            assert error(self.add(manager, shift_id, week), 404, "not_found")["message"] == (
                "That scheduled shift no longer exists.")
        error(self.add(manager, "late"), 400, "validation_failed")      # she was there
        people = repo.load_employees()
        people[0].roles[0].title = "Host"
        repo.save_employees(people)
        body = error(self.add(manager), 400, "validation_failed")
        assert body["field"] == "employee_id" and "no longer holds that role" in body["message"]
        assert len(recorded()) == 3


class TestUseScheduledEnd:
    def use(self, client, shift_id="w2", query="", **body):
        return client.post(f"{V1}/admin/shifts/{shift_id}/use-scheduled-end{query}", json={
            "week_key": WEEK, "version": version(shift_id) if shift_id in recorded() else "x",
            "end": at(f"{WED}T22:00"), **body})

    def test_it(self, manager, setup):
        got = good(self.use(manager))
        now = recorded("w2")
        assert (now.clock_out, now.hours, now.edited, now.auto_clocked_out) == (
            f"{WED}T22:00:00", 6.0, True, True)
        assert got["result"] == {"id": "w2", "week_key": WEEK}
        assert got["message"] == "Clock-out set to the scheduled end"
        assert got["view"] == read(manager)
        assert not entry(got["view"], "w2")["can_use_scheduled_end"]
        assert audit_log(setup)[-1]["changes"] == {"clock_out": [f"{THU}T01:00:00", f"{WED}T22:00:00"]}

    def test_the_week_to_answer_with(self, manager):
        got = good(self.use(manager, query="?week=2026-11-17"))
        assert got["view"]["week_start"] == "2026-11-15"

    def test_not_these(self, manager):
        before = recorded()
        body = error(self.use(manager, version="old"), 409, "version_conflict")
        shifts = manager.get(f"{V1}/admin/shifts", params={"week": WEEK}).json()["shifts"]
        assert body["details"]["current"] == next(s for s in shifts if s["id"] == "w2")
        error(self.use(manager, version=None), 428, "version_required")
        assert error(self.use(manager, "w1"), 400, "validation_failed")["message"] == (
            "That shift can't be changed here; correct it on the Shifts page.")
        error(self.use(manager, week_key="2026-11-15"), 404, "not_found")
        error(self.use(manager, "zz"), 404, "not_found")
        assert error(self.use(manager, end=at(f"{WED}T15:00")), 400, "validation_failed")["field"] == (
            "clock_out")
        error(self.use(manager, end=f"{WED}T22:00:00"), 422, "offset_required")
        assert recorded() == before


class TestAbsence:
    def mark(self, client, shift_id="none", **body):
        return client.post(f"{URL}/{shift_id}/absence", json={"week_key": WEEK, "reason": "sick", **body})

    def test_marking_and_clearing(self, manager, setup):
        before = schedule.week_version(schedule.load_week(date.fromisoformat(WEEK)))
        got = good(self.mark(manager, note=" flu "))
        sick = entry(got["view"], "none")
        assert (sick["status"], sick["absence_note"], sick["can_clear_absence"]) == ("sick", "flu", True)
        assert not sick["can_add_worked"] and got["message"] == "Marked sick"
        assert got["result"] == {"scheduled_shift_id": "none", "week_key": WEEK}
        assert got["view"]["summary"][0]["absent"] == 1 and got["view"] == read(manager)
        assert audit_log(setup)[-1]["reason"] == "sick"
        got = good(self.mark(manager, reason=None))
        assert entry(got["view"], "none")["status"] == "no_show" and "no-show again" in got["message"]
        # It isn't a change to the schedule itself.
        assert schedule.week_version(schedule.load_week(date.fromisoformat(WEEK))) == before

    def test_not_these(self, manager, web):
        error(self.mark(manager, "zz"), 404, "not_found")
        error(self.mark(manager, week_key=MON), 404, "not_found")
        error(self.mark(manager, note="n" * 81), 400, "validation_failed")
        error(self.mark(manager, reason="bored"), 422, "invalid_request")
        error(manager.post(f"{URL}/none/absence", json={"week_key": WEEK}), 422, "invalid_request")
        # Nothing is left behind for a date that isn't a week's first day.
        web.post("/admin/schedule/attendance/absence", data={
            "week": MON, "shift_id": "none", "reason": "sick"})
        assert [w.isoformat() for w in schedule.schedule_weeks_on_disk()] == [WEEK]


class TestThresholds:
    def patch(self, client, **body):
        return client.patch(f"{URL}/settings", json={
            "version": versions.of(repo.load_settings().scheduling), **body})

    def test_changing(self, manager, setup):
        got = good(self.patch(manager, late_grace_minutes=20))
        assert got == read(manager)["thresholds"] and got["no_show_minutes"] == 30
        assert entry(read(manager), "late")["status"] == "on_time"
        assert audit_log(setup)[-1]["action"] == "attendance_settings_saved"
        body = error(self.patch(manager, version="old", late_grace_minutes=1), 409, "version_conflict")
        assert body["details"]["current"] == got

    def test_what_isnt_allowed(self, manager):
        for sent, fields in (({"late_grace_minutes": 30}, ["no_show_minutes"]),
                             ({"late_grace_minutes": -1}, ["late_grace_minutes"]),
                             ({"late_grace_minutes": 121, "no_show_minutes": 200}, ["late_grace_minutes"]),
                             ({"no_show_minutes": 481}, ["no_show_minutes"]),
                             ({"stayed_late_minutes": -1}, ["stayed_late_minutes"])):
            body = error(self.patch(manager, **sent), 400, "validation_failed")
            assert list(body["fields"]) == fields and body["message"].startswith("Late must be under")
        error(self.patch(manager, grace=1), 400, "unknown_field")
        assert repo.load_settings().scheduling.late_grace_minutes == 5


def test_payroll_pays_what_was_fixed(manager):
    """The two fixes that change recorded shifts reach payroll."""
    TestAddWorked().add(manager)
    TestUseScheduledEnd().use(manager)
    rows = payroll.compute_payroll(parse_iso(f"{WEEK}T00:00:00"), parse_iso("2026-11-15T00:00:00"))
    hours = {r.employee_id: round(sum(x.regular_hours + x.overtime_hours for x in rows
                                      if x.employee_id == r.employee_id), 2) for r in rows}
    assert hours == {"e1": 15.77, "e2": 8.0}
