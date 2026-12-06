"""
Editing from more than one PC (or browser tab) at once:

- saves run one at a time, so two at once can't lose one of them;
- every edit page carries the version of what it shows, and a save made
  after someone else changed (or removed) that record is refused instead of
  undoing their change;
- a kiosk board left open reloads itself when the board has changed.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import threading
import time
from datetime import date
from urllib.parse import unquote_plus

import httpx
import pytest

from app import availability, hours, network, repo, schedule, security, staffing, timeutil, versions
from app.routes import admin as admin_routes
from app.routes import network as network_routes
from tests.conftest import ADMIN_PASSWORD, new_client

WEEK = date(2026, 11, 8)          # Sunday
MON = "2026-11-09"
COOK = [{"id": "r1", "title": "Cook", "department": "Restaurant", "hourly_rate": 20.0}]


def _location(r) -> str:
    assert r.status_code == 303, r.text[:300]
    return unquote_plus(r.headers["location"])


def _refused(r) -> bool:
    return "was changed by someone else" in _location(r)


def _saved(r) -> None:
    assert "err=" not in _location(r), _location(r)


def _stale_edit(client, page, version, post, form, meddle, mine):
    """The page shows the record's version. Someone else saves a change (with
    no version, like a page opened before this check existed: that still
    saves). A save at the old version is then refused and changes nothing;
    from a freshly opened page, the same save goes through."""
    v = version()
    assert v in client.get(page).text
    _saved(client.post(post, data=meddle))
    changed = version()
    assert changed != v
    assert _refused(client.post(post, data={**form, "version": v}))
    assert version() == changed
    assert changed in client.get(page).text
    _saved(client.post(post, data={**form, "version": changed}))
    assert mine()


# --- One save at a time -------------------------------------------------------

def _add_two_at_once(client) -> None:
    """Two "add employee" saves sent at the same moment, through the app's
    own middleware (as from two PCs)."""
    roles = json.dumps([{"title": "Cook", "department": "Restaurant", "hourly_rate": 20}])

    async def both():
        transport = httpx.ASGITransport(app=client.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:8765",
                                     cookies=client.cookies) as c:
            return await asyncio.gather(*(
                c.post("/admin/employees/add", data={
                    "first_name": name, "last_name": "Hire", "roles_json": roles, "active": "on"})
                for name in ("Ann", "Bo")))

    for r in asyncio.run(both()):
        assert r.status_code == 303 and "ok=" in r.headers["location"]


class TestOneSaveAtATime:
    @pytest.fixture
    def slow_reads(self, monkeypatch):
        """Reading the employees takes a while, as on a busy PC: long enough
        for a second save to read the same list before the first is written."""
        load = repo.load_employees

        def load_slowly(*a, **kw):
            out = load(*a, **kw)
            time.sleep(0.3)
            return out
        monkeypatch.setattr(repo, "load_employees", load_slowly)

    def test_both_saves_are_kept(self, admin_client, slow_reads):
        _add_two_at_once(admin_client)
        assert sorted(e.first_name for e in repo.load_employees()) == ["Ann", "Bo"]

    def test_without_it_one_would_be_lost(self, admin_client, slow_reads, monkeypatch):
        # What the lock prevents: both saves read the same list, and the
        # second write drops the first one's employee.
        monkeypatch.setattr(network_routes, "_one_save_at_a_time", contextlib.AsyncExitStack)
        _add_two_at_once(admin_client)
        assert len(repo.load_employees()) == 1

    def test_reading_pages_is_not_held_up(self, admin_client):
        # Only saves wait their turn: a page opens while a save is running.
        async def run():
            transport = httpx.ASGITransport(app=admin_client.app)
            async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:8765",
                                         cookies=admin_client.cookies) as c:
                async with network_routes._one_save_at_a_time():
                    return await asyncio.wait_for(c.get("/admin/employees"), 10)
        assert asyncio.run(run()).status_code == 200

    def test_admin_file_changes_dont_overwrite_each_other(self, admin_client, monkeypatch):
        # Settings and passwords live in the same file: saving one while the
        # other is being saved keeps both.
        load = repo.load_admin

        def load_slowly():
            out = load()
            time.sleep(0.2)
            return out
        monkeypatch.setattr(repo, "load_admin", load_slowly)
        settings = repo.load_settings()
        settings.business_name = "Lakeside Lanes"
        threads = [threading.Thread(target=repo.save_settings, args=(settings,)),
                   threading.Thread(target=security.set_manager_password, args=("manager-pass-1",))]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        admin = load()
        assert admin.settings.business_name == "Lakeside Lanes"
        assert admin.manager_password_hash and security.verify_password("manager-pass-1",
                                                                        admin.manager_password_hash)
        assert security.verify_password(ADMIN_PASSWORD, admin.password_hash)


# --- Versions -------------------------------------------------------------------

class TestVersions:
    def test_same_record_same_version(self):
        a = staffing.StaffingSlot(id="s1", department="D", role_title="T", start="open",
                                  end="close", counts=[1] * 7)
        assert versions.of(a) == versions.of(a.model_copy())
        assert versions.of(a) != versions.of(a.model_copy(update={"note": "x"}))
        assert versions.of({"b": 1, "a": 2}) == versions.of({"a": 2, "b": 1})
        assert versions.of({"x", "y"}) == versions.of({"y", "x"})

    def test_stale(self):
        assert not versions.stale("", None) and not versions.stale(None, {"a": 1})
        assert not versions.stale(versions.of({"a": 1}), {"a": 1})
        assert versions.stale(versions.of({"a": 1}), {"a": 2})
        assert versions.stale(versions.of({"a": 1}), None)       # removed meanwhile


@pytest.fixture
def staff(admin_client, make_employee):
    make_employee(emp_id="e1", first="Jane", last="Doe", roles=COOK)
    make_employee(emp_id="e2", first="Sam", last="Lee", roles=[{**COOK[0], "id": "r2"}])
    return admin_client


class TestStaleEditsRefused:
    def test_employee(self, staff):
        roles = json.dumps(COOK)
        form = {"first_name": "Janet", "last_name": "Doe", "roles_json": roles, "active": "on",
                "vacation_pay_percent": "4"}
        _stale_edit(
            staff, "/admin/employees", lambda: versions.of(repo.get_employee("e1")),
            "/admin/employees/e1/edit", form,
            meddle={**form, "first_name": "Jane", "phone": "705-555-0100"},
            mine=lambda: repo.get_employee("e1").first_name == "Janet")

    def test_refusal_is_shown_on_the_page(self, staff):
        v = versions.of(repo.get_employee("e1"))
        form = {"first_name": "Janet", "last_name": "Doe", "roles_json": json.dumps(COOK),
                "active": "on"}
        _saved(staff.post("/admin/employees/e1/edit", data={**form, "first_name": "Jane",
                                                            "last_name": "Dow"}))
        r = staff.post("/admin/employees/e1/edit", data={**form, "version": v})
        page = staff.get(r.headers["location"]).text
        assert "Jane Dow was changed by someone else after you opened this page" in page
        assert "make your changes again" in page

    def test_removed_meanwhile(self, staff):
        # Deleted on another PC: an old page's save doesn't bring it back.
        staff.post("/admin/schedule/needs/save", data={
            "kind": "slot", "role": "Restaurant||Cook", "start_kind": "time", "start_time": "18:00",
            "end_kind": "close", "end_offset": "0", "count_4": "2"})
        slot = staffing.load().slots[0]
        v = versions.of(slot)
        staff.post("/admin/schedule/needs/delete", data={"kind": "slot", "id": slot.id})
        r = staff.post("/admin/schedule/needs/save", data={
            "kind": "slot", "id": slot.id, "version": v, "role": "Restaurant||Cook",
            "start_kind": "time", "start_time": "18:00", "end_kind": "close", "end_offset": "0",
            "count_4": "3"})
        assert _refused(r) and staffing.load().slots == []

    def test_recorded_shift(self, staff, make_shift):
        sid = make_shift("2026-06-29T09:00:00", "2026-06-29T17:00:00")
        ws = date(2026, 6, 28)

        def version():
            s = next(s for s in repo.load_week_shifts(ws) if s.id == sid)
            return versions.of(admin_routes._shift_record(
                s, repo.load_adjustments(ws).get(sid, {}).get("minutes")))
        form = {"week_start": ws.isoformat(), "shift_id": sid,
                "clock_in": "2026-06-29T09:00", "clock_out": "2026-06-29T12:00"}
        _stale_edit(
            staff, f"/admin/shifts?week_start={ws.isoformat()}", version, "/admin/shifts/edit", form,
            meddle={**form, "clock_out": "2026-06-29T16:00"},
            mine=lambda: repo.load_week_shifts(ws)[0].clock_out == "2026-06-29T12:00:00")

    def test_settings(self, staff):
        form = {"business_name": "Mine", "auto_schedule": [""] * 7}
        _stale_edit(
            staff, "/admin/settings",
            lambda: versions.of(admin_routes._settings_page_part(repo.load_settings())),
            "/admin/settings", form, meddle={**form, "business_name": "Theirs"},
            mine=lambda: repo.load_settings().business_name == "Mine")

    def test_settings_page_ignores_other_pages_parts(self, staff):
        # The attendance thresholds and open hours have their own pages: a
        # change there doesn't make the Settings page out of date.
        v = versions.of(admin_routes._settings_page_part(repo.load_settings()))
        _saved(staff.post("/admin/schedule/attendance/settings", data={
            "late_grace_minutes": "10", "no_show_minutes": "60", "stayed_late_minutes": "45"}))
        _saved(staff.post("/admin/schedule/hours/regular", data={
            **{f"open_{i}": "11:00" for i in range(7)}, **{f"close_{i}": "23:00" for i in range(7)}}))
        _saved(staff.post("/admin/settings", data={"business_name": "Mine", "auto_schedule": [""] * 7,
                                                   "version": v}))

    def test_holiday_eligibility(self, staff):
        day = date(2026, 7, 1)
        form = {"holiday": day.isoformat(), "employee_ids": ["e1", "e2"], "eligible": ["e1", "e2"]}
        _stale_edit(
            staff, f"/admin/holiday?holiday={day.isoformat()}",
            lambda: versions.of(repo.load_holiday_ineligible(day)),
            "/admin/holiday/eligibility", form, meddle={**form, "eligible": ["e1"]},
            mine=lambda: repo.load_holiday_ineligible(day) == set())

    def test_scheduled_shift(self, staff):
        form = {"return_to": f"/admin/schedule?week={WEEK}", "employee_id": "e1",
                "role": "Restaurant||Cook", "day": MON, "start": "16:00", "end": "22:00",
                "break_minutes": "30"}
        _saved(staff.post("/admin/schedule/shift/save", data=form))
        sid = schedule.load_week(WEEK).shifts[0].id
        form = {**form, "shift_id": sid, "week": WEEK.isoformat()}
        _stale_edit(
            staff, f"/admin/schedule?week={WEEK}",
            lambda: versions.of(schedule.find_shift(WEEK, sid)),
            "/admin/schedule/shift/save", {**form, "end": "23:00"}, meddle={**form, "end": "21:00"},
            mine=lambda: schedule.find_shift(WEEK, sid).end.endswith("23:00:00"))

    def test_week_template(self, staff):
        staff.post("/admin/schedule/shift/save", data={
            "return_to": "/admin/schedule", "employee_id": "e1", "role": "Restaurant||Cook",
            "day": MON, "start": "16:00", "end": "22:00", "break_minutes": "0"})
        t = schedule.save_template_from_week("Week A", WEEK, True)
        shifts = json.dumps([{"day": 1, "start": "16:00", "end": "22:00", "role": "Restaurant||Cook",
                              "employee_id": "e1", "break_minutes": 0, "note": ""}])
        form = {"template_id": t.id, "name": "Mine", "shifts_json": shifts}
        _stale_edit(
            staff, f"/admin/schedule/templates?id={t.id}",
            lambda: versions.of(schedule.get_template(t.id)),
            "/admin/schedule/template/update", form, meddle={**form, "name": "Theirs"},
            mine=lambda: schedule.get_template(t.id).name == "Mine")

    def test_attendance_thresholds(self, staff):
        form = {"late_grace_minutes": "10", "no_show_minutes": "60", "stayed_late_minutes": "45"}
        _stale_edit(
            staff, "/admin/schedule/attendance", lambda: versions.of(repo.load_settings().scheduling),
            "/admin/schedule/attendance/settings", form, meddle={**form, "no_show_minutes": "90"},
            mine=lambda: repo.load_settings().scheduling.no_show_minutes == 60)

    def test_staffing_need(self, staff):
        form = {"kind": "slot", "role": "Restaurant||Cook", "start_kind": "time", "start_time": "18:00",
                "end_kind": "close", "end_offset": "30", "count_4": "2"}
        _saved(staff.post("/admin/schedule/needs/save", data=form))
        form["id"] = staffing.load().slots[0].id
        _stale_edit(
            staff, "/admin/schedule/needs", lambda: versions.of(staffing.load().slots[0]),
            "/admin/schedule/needs/save", {**form, "count_5": "3"}, meddle={**form, "note": "Rush"},
            mine=lambda: staffing.load().slots[0].counts[5] == 3)

    def test_labour_budgets(self, staff):
        def version():
            plan = staffing.load()
            return versions.of({"budgets": plan.budgets,
                                "employer_cost_percent": plan.employer_cost_percent})
        form = {"department": ["Restaurant"], "amount": ["1000"], "employer_cost_percent": "10"}
        _stale_edit(
            staff, "/admin/schedule/needs", version, "/admin/schedule/needs/budgets", form,
            meddle={**form, "amount": ["2000"]},
            mine=lambda: staffing.load().budgets == {"Restaurant": 1000.0})

    def test_regular_open_hours(self, staff):
        def week(at):
            return {**{f"open_{i}": at for i in range(7)}, **{f"close_{i}": "23:00" for i in range(7)}}
        _stale_edit(
            staff, "/admin/schedule/hours", lambda: versions.of(repo.load_settings().open_hours),
            "/admin/schedule/hours/regular", week("11:00"), meddle=week("12:00"),
            mine=lambda: repo.load_settings().open_hours.days[2].open == "11:00")

    def test_season(self, staff):
        form = {"name": "Summer", "start": "2027-06-15", "end": "2027-09-06",
                **{f"open_{i}": "10:00" for i in range(7)}, **{f"close_{i}": "01:00" for i in range(7)}}
        _saved(staff.post("/admin/schedule/hours/season/save", data=form))
        form["id"] = hours.load().seasons[0].id
        _stale_edit(
            staff, "/admin/schedule/hours", lambda: versions.of(hours.load().seasons[0]),
            "/admin/schedule/hours/season/save", {**form, "name": "Mine"},
            meddle={**form, "end": "2027-09-01"},
            mine=lambda: hours.load().seasons[0].name == "Mine")

    def test_special_date(self, staff):
        form = {"day": "2026-12-24", "name": "Christmas Eve", "mode": "closed", "staff_like": ""}
        _stale_edit(
            staff, "/admin/schedule/hours?year=2026&month=12",
            lambda: versions.of(hours.load().dates.get("2026-12-24")),
            "/admin/schedule/hours/date/save", form,
            meddle={**form, "mode": "custom", "open": "10:00", "close": "17:00"},
            mine=lambda: hours.load().dates["2026-12-24"].mode == "closed")

    def test_availability(self, staff):
        form = {"employee_id": "e1", "mode_4": "off"}
        _stale_edit(
            staff, "/admin/schedule/availability",
            lambda: versions.of(availability.load_availability().get("e1")),
            "/admin/schedule/availability/save", form, meddle={**form, "max_hours": "30"},
            mine=lambda: availability.load_availability()["e1"].max_hours is None)

    def test_time_off(self, staff):
        form = {"employee_id": "e1", "start": "2026-12-01", "end": "2026-12-03", "status": "approved",
                "reason": "Trip"}
        _saved(staff.post("/admin/schedule/time-off/save", data=form))
        form["id"] = availability.load_time_off()[0].id
        _stale_edit(
            staff, "/admin/schedule/availability", lambda: versions.of(availability.load_time_off()[0]),
            "/admin/schedule/time-off/save", {**form, "reason": "Mine"},
            meddle={**form, "status": "pending"},
            mine=lambda: availability.load_time_off()[0].reason == "Mine")

    def test_adding_is_never_refused(self, staff):
        # A new record has nothing to be out of date with.
        _saved(staff.post("/admin/schedule/time-off/save", data={
            "employee_id": "e1", "start": "2026-12-01", "version": "0123456789abcdef"}))
        _saved(staff.post("/admin/schedule/needs/save", data={
            "kind": "minimum", "role": "Restaurant||Cook", "start_kind": "open", "end_kind": "close",
            "start_offset": "0", "end_offset": "0", "count_0": "1", "version": "0123456789abcdef"}))


# --- Kiosk boards on several PCs -------------------------------------------------

def _state(client) -> str:
    r = client.get("/kiosk/state")
    assert r.status_code == 200
    return r.json()["state"]


class TestKioskRefresh:
    def test_board_knows_its_state(self, client, make_employee):
        make_employee(roles=COOK)
        page = client.get("/").text
        state = _state(client)
        assert f"const BOARD_STATE = {json.dumps(state)};" in page
        assert "/kiosk/state" in page
        assert _state(client) == state             # nothing changed, nothing to reload

    def test_state_changes_when_someone_clocks_in(self, client, make_employee):
        make_employee(roles=COOK)
        before = _state(client)
        stamp = timeutil.now_local().strftime(timeutil.TS_FORMAT_MINUTE)
        r = client.post("/clock", data={"employee_id": "e1", "role_id": "r1", "timestamp": stamp})
        assert r.status_code == 303
        assert _state(client) != before

    def test_state_changes_with_the_employee_list(self, client, make_employee):
        make_employee(roles=COOK)
        before = _state(client)
        make_employee(emp_id="e2", first="Sam", last="Lee", roles=COOK)
        assert _state(client) != before

    def test_on_another_pc(self, data_dir, make_employee):
        make_employee(roles=COOK)
        network.set_access(True, network.DEFAULT_PORT)
        pc = new_client("192.168.50.30")
        # Not approved (or signed out since): the board's check is sent to
        # set-up, so the board reloads into the set-up page.
        r = pc.get("/kiosk/state")
        assert r.status_code == 303 and r.headers["location"] == "/device"
        pc.get("/device")
        req = network.request_for(network.load(), pc.cookies.get(network.COOKIE))
        assert network.approve(req.code, "Bar PC") is not None
        assert _state(pc) == _state(new_client())
