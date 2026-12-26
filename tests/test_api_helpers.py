"""What every endpoint shares: versions, PATCH merging, Idempotency-Key,
leaving pay out, and times with their offset."""

from __future__ import annotations

import json
import uuid
from datetime import date, datetime, timedelta
from typing import Optional

import pytest
from fastapi import Depends, Request
from pydantic import Field

from app import paths, repo, schedule, schedule_undo, storage, timeutil, versions
from app.api import edits, idempotency, pay
from app.api.auth import Staff
from app.api.errors import ApiError
from app.api.route import api_router, open_router
from app.api.schemas import ApiModel, LocalTime
from app.models import Employee, Role, ScheduledShift, Settings
from app.timeutil import from_offset, now_local, to_iso, to_offset_iso
from tests.api_client import V1, add_routes, approved, error, lan, sign_in  # noqa: F401
from tests.conftest import new_client
from tests.test_dst_and_overnight import toronto  # noqa: F401


class TestVersions:
    def test_keyed_to_this_installation(self, data_dir):
        e = Employee(id="e1", first_name="Jane", last_name="Doe")
        storage.write_json(data_dir / "secret.json", {"secret": "a" * 64})
        mine = versions.of(e)
        assert len(mine) == 16 and mine == versions.of(e) and int(mine, 16) >= 0
        assert mine != versions.saved_fingerprint(e)      # a plain hash, anyone can compute
        versions._keys.clear()
        storage.write_json(data_dir / "secret.json", {"secret": "b" * 64})
        assert versions.of(e) != mine

    def test_never_makes_the_secret(self, data_dir):
        assert versions.of({"a": 1}) == versions.of({"a": 1})
        assert not (data_dir / "secret.json").exists()

    def test_uses_the_secret_once_there_is_one(self, data_dir):
        without = versions.of({"a": 1})
        storage.write_json(data_dir / "secret.json", {"secret": "a" * 64})
        assert versions.of({"a": 1}) != without

    def test_undo_saved_before_the_change_still_works(self, data_dir):
        """data/schedule_undo.json keeps fingerprints of the week's draft.
        The ones an earlier version of the app saved (a plain SHA-256) must
        still match, or every saved Undo would be refused after the update."""
        shift = ScheduledShift(id="s1", department="Bar", role_title="Server",
                               start="2026-12-28T09:00:00", end="2026-12-28T17:00:00")
        week = date(2026, 12, 27)
        storage.write_json(paths.schedule_file(week), {"shifts": [shift.model_dump()]})
        assert schedule_undo.fingerprint([shift]) == "b7454a9f7829824c"
        storage.write_json(paths.schedule_undo_file(), {"redo": [], "undo": [{
            "id": "u1", "label": "the new shift", "at": to_iso(now_local()), "by": "admin",
            "weeks": {week.isoformat(): {"shifts": [], "expect": "b7454a9f7829824c"}}}]})
        new_client()        # makes secret.json, as every start does
        assert schedule_undo.undo_target([week]).ok
        assert len(schedule.load_week(week).shifts) == 1


class Pet(ApiModel):
    name: str
    hourly_rate: float = Field(default=0.0, json_schema_extra=pay.MARK)
    version: str = ""


class PetPatch(ApiModel):
    name: Optional[str] = None
    version: Optional[str] = None


def _pets(calls: list):
    """An endpoint of each kind, over one saved employee."""
    router = api_router(prefix="/admin")

    def record() -> dict:
        e = repo.load_employees()[0]
        return {"name": e.first_name, "hourly_rate": e.roles[0].hourly_rate, "version": versions.of(e)}

    @router.get("/pet", response_model=Pet)
    def _get(role: Staff):
        return record()

    @router.patch("/pet", response_model=Pet)
    def _patch(body: PetPatch, role: Staff):
        edits.check_version(body.version, record()["version"], "This pet", record)
        employees = repo.load_employees()
        employees[0].first_name = body.name
        repo.save_employees(employees)
        return record()

    @router.delete("/pet", status_code=204, response_model=None)
    def _delete(request: Request, role: Staff):
        edits.check_version(edits.if_match(request), record()["version"], "This pet", record)

    @router.post("/pets", status_code=201, dependencies=[Depends(idempotency.once)])
    def _add(body: dict, role: Staff):
        calls.append(role)
        if body.get("fail"):
            raise ApiError(int(body["fail"]), "refused", "No.")
        return {"n": len(calls), "hourly_rate": 20.0}
    return router


@pytest.fixture
def calls():
    return []


@pytest.fixture
def full(lan, make_employee, calls):
    make_employee()
    return add_routes(approved(admin=True), _pets(calls))


class TestVersionCheck:
    @pytest.mark.parametrize("role", ["admin", "manager"])
    def test_required_and_conflict(self, full, role):
        sign_in(full, role)
        error(full.patch(f"{V1}/admin/pet", json={"name": "Ann"}), 428, "version_required")
        error(full.delete(f"{V1}/admin/pet"), 428, "version_required")
        old = full.get(f"{V1}/admin/pet").json()["version"]
        r = full.patch(f"{V1}/admin/pet", json={"name": "Ann", "version": old})
        assert r.json()["name"] == "Ann" and r.json()["version"] != old
        r = full.patch(f"{V1}/admin/pet", json={"name": "Bo", "version": old})
        body = error(r, 409, "version_conflict")
        now = {"name": "Ann", "version": versions.of(repo.load_employees()[0])}
        assert body["details"]["current"] == ({**now, "hourly_rate": 20.0} if role == "admin" else now)
        assert "was changed by someone else" in body["message"]

    def test_if_match_with_or_without_quotes(self, full):
        sign_in(full)
        now = full.get(f"{V1}/admin/pet").json()["version"]
        error(full.delete(f"{V1}/admin/pet", headers={"If-Match": '"abc"'}), 409, "version_conflict")
        for sent in (now, f'"{now}"'):
            assert full.delete(f"{V1}/admin/pet", headers={"If-Match": sent}).status_code == 204


class TestPatchMerge:
    def test_only_what_was_sent(self):
        old = Settings(business_name="Lakeside Lanes", role_catalog={"Bar": ["Server"], "Shop": ["Cashier"]})
        new = edits.patched(Settings, old, {"overtime": {"enabled": False}})
        assert new.overtime.enabled is False
        expected = old.model_dump()
        expected["overtime"]["enabled"] = False
        assert new.model_dump() == expected

    def test_lists_and_maps_are_replaced_whole(self):
        old = Settings(role_catalog={"Bar": ["Server"], "Shop": ["Cashier"]})
        assert edits.patched(Settings, old, {"role_catalog": {"Bar": ["Host"]}}).role_catalog == {
            "Bar": ["Host"]}
        week = ["01:00"] + [""] * 6
        assert edits.patched(Settings, old, {"auto_clockout": {"schedule": week}}
                             ).auto_clockout.schedule == week

    def test_null_is_a_value(self):
        role = ScheduledShift(id="s", employee_id="e1", department="Bar", role_title="Server",
                              start="2026-12-28T09:00:00", end="2026-12-28T17:00:00")
        assert edits.patched(ScheduledShift, role, {"employee_id": None}).employee_id is None
        with pytest.raises(ApiError) as refused:
            edits.patched(Settings, Settings(), {"overtime": None})
        assert (refused.value.status, refused.value.code) == (400, "validation_failed")

    def test_unknown_fields(self):
        with pytest.raises(ApiError) as refused:
            edits.patched(Settings, Settings(), {"overtime": {"enabledd": True}, "nope": 1})
        assert (refused.value.status, refused.value.code) == (400, "unknown_field")
        assert set(refused.value.fields) == {"overtime.enabledd", "nope"}

    def test_the_models_own_checks(self):
        with pytest.raises(ApiError) as refused:
            edits.patched(Settings, Settings(), {"pay_week": {"start_time": "6 am"}})
        assert refused.value.fields == {"pay_week.start_time": "start_time must be HH:MM (24h)"}


class TestIdempotency:
    def post(self, client, body, key):
        return client.post(f"{V1}/admin/pets", json=body, headers={"Idempotency-Key": key})

    def test_a_repeat_gets_the_same_answer(self, full, calls, lan):
        sign_in(full)
        key = str(uuid.uuid4())
        first = self.post(full, {"a": 1, "b": {"c": 2, "d": 3}}, key)
        again = full.post(f"{V1}/admin/pets", content=b'{"b": {"d": 3, "c": 2}, "a": 1}',
                          headers={"Idempotency-Key": key.upper(), "content-type": "application/json"})
        assert (first.status_code, first.json()) == (201, {"n": 1, "hourly_rate": 20.0})
        assert "idempotent-replayed" not in first.headers
        assert (again.status_code, again.json()) == (201, first.json())
        assert again.headers["idempotent-replayed"] == "true" and len(calls) == 1
        assert self.post(full, {"a": 1}, str(uuid.uuid4())).json()["n"] == 2
        assert full.post(f"{V1}/admin/pets", json={"a": 1}).json()["n"] == 3     # no key: done each time

    def test_a_key_used_for_something_else(self, full, calls):
        sign_in(full)
        key = str(uuid.uuid4())
        self.post(full, {"a": 1}, key)
        error(self.post(full, {"a": 2}, key), 422, "idempotency_key_reused")
        assert len(calls) == 1

    def test_not_a_uuid(self, full, calls):
        sign_in(full)
        error(self.post(full, {}, "again"), 422, "invalid_request")
        assert calls == []

    def test_another_role_or_device_is_another_request(self, full, calls):
        key = str(uuid.uuid4())
        sign_in(full)
        self.post(full, {}, key)
        sign_in(full, "manager")
        r = self.post(full, {}, key)
        assert r.json() == {"n": 2} and "idempotent-replayed" not in r.headers
        other = sign_in(add_routes(approved(admin=True), _pets(calls)))
        assert self.post(other, {}, key).json()["n"] == 3
        assert calls == ["admin", "manager", "admin"]

    def test_signed_out_gets_nothing_back(self, full, calls):
        sign_in(full)
        key = str(uuid.uuid4())
        self.post(full, {}, key)
        full.post(f"{V1}/auth/logout")
        error(self.post(full, {}, key), 401, "signed_out")

    @pytest.mark.parametrize("status, stored", [(400, True), (404, True), (409, True), (403, False),
                                                (429, False), (500, False)])
    def test_which_refusals_are_kept(self, full, calls, status, stored):
        sign_in(full)
        key = str(uuid.uuid4())
        for _ in range(2):
            assert self.post(full, {"fail": status}, key).status_code == status
        assert len(calls) == (1 if stored else 2)

    def test_dropped_after_a_day(self, full, calls, lan):
        sign_in(full)
        old, new = str(uuid.uuid4()), str(uuid.uuid4())
        self.post(full, {}, old)
        entries = json.loads(paths.idempotency_file().read_text())
        for entry in entries.values():
            entry["at"] = to_iso(now_local() - timedelta(hours=24))
        storage.write_json(paths.idempotency_file(), entries)
        self.post(full, {}, new)
        assert [k.split("|")[-1] for k in json.loads(paths.idempotency_file().read_text())] == [new]
        assert self.post(full, {}, old).json()["n"] == 3


class Inner(ApiModel):
    secret_wage: float = Field(default=1.0, json_schema_extra=pay.MARK)
    warnings: list[str] = []


class Outer(ApiModel):
    items: list[Inner]
    note: str = ""
    extra: Optional[dict[str, float]] = None


class TestPayIsLeftOut:
    def test_marked_named_and_quoted(self):
        data = {"items": [{"secret_wage": 21.0, "warnings": ["Rate $15.00 is below", "Too long",
                                                             "No pay rate entered"]}],
                "note": "Owes $5", "extra": {"hourly_rate": 3.0, "hours": 2.0}}
        assert pay.hide(data, pay.names(Outer)) == {
            "items": [{"warnings": ["Too long"]}], "note": "", "extra": {"hours": 2.0}}

    def test_on_every_answer(self, lan, make_employee):
        make_employee()
        router, kiosk, cash = api_router(prefix="/admin"), open_router(), api_router("cash", prefix="/cash")

        def leaky():
            return Outer(items=[Inner(secret_wage=21.0, warnings=["$21.00 an hour"])], note="$5")

        @router.get("/leaky")
        def _a(role: Staff) -> Outer:
            return leaky()

        @kiosk.get("/kiosk/leaky")
        def _k() -> Outer:
            return leaky()

        @cash.get("/leaky")
        def _c() -> Outer:
            return leaky()
        client = add_routes(approved(admin=True, cash=True), router, kiosk, cash)
        hidden = {"items": [{"warnings": []}], "note": "", "extra": None}
        assert client.get(f"{V1}/kiosk/leaky").json() == hidden
        sign_in(client, "manager")
        assert client.get(f"{V1}/admin/leaky").json() == hidden
        sign_in(client)
        assert client.get(f"{V1}/admin/leaky").json()["items"][0]["secret_wage"] == 21.0
        # The kiosk shows no pay to anyone, and cash amounts aren't pay.
        assert client.get(f"{V1}/kiosk/leaky").json() == hidden
        assert client.get(f"{V1}/cash/leaky").json()["note"] == "$5"

    def test_nothing_open_to_every_device_has_any(self, lan, make_employee, settings_writer):
        make_employee(roles=[Role(id="r1", title="Cook", department="Kitchen",
                                  hourly_rate=23.45).model_dump()])
        manager = sign_in(approved(admin=True, cash=True), "manager")
        for client in (approved(), manager):
            for path in ("info", "device/me", "time", "reference", "auth/session",
                         "changes", "kiosk/board", "kiosk/schedule", "admin/home"):
                text = client.get(f"{V1}/{path}").text
                assert "23.45" not in text and "$" not in text and "rate" not in text, path


class Stamp(ApiModel):
    at: LocalTime


class TestTimes:
    @pytest.mark.parametrize("sent, local, fold", [
        ("2026-12-25T20:00:00Z", datetime(2026, 12, 25, 15), 0),
        ("2026-07-01T12:00:00+05:30", datetime(2026, 7, 1, 2, 30), 0),
        ("2026-11-01T05:30:00Z", datetime(2026, 11, 1, 1, 30), 0),
        ("2026-11-01T06:30:00Z", datetime(2026, 11, 1, 1, 30), 1),
        ("2026-11-01T01:30:00-05:00", datetime(2026, 11, 1, 1, 30), 1),
        ("2026-03-08T07:00:00Z", datetime(2026, 3, 8, 3), 0),
        ("2026-03-08T06:59:59Z", datetime(2026, 3, 8, 1, 59, 59), 0)])
    def test_converted_to_the_pcs_time(self, toronto, sent, local, fold):
        got = from_offset(datetime.fromisoformat(sent))
        assert got == local and got.fold == fold

    def test_sent_with_the_offset_then(self, toronto):
        assert to_offset_iso(datetime(2026, 12, 25, 15)) == "2026-12-25T15:00:00-05:00"
        assert to_offset_iso(datetime(2026, 11, 1, 1, 30)) == "2026-11-01T01:30:00-04:00"
        assert to_offset_iso(datetime(2026, 11, 1, 1, 30, fold=1)) == "2026-11-01T01:30:00-05:00"

    def test_on_the_wire(self, toronto, lan):
        router = open_router()

        @router.post("/kiosk/stamp")
        def _stamp(body: Stamp) -> Stamp:
            assert body.at.tzinfo is None and body.at.microsecond == 0
            return body
        client = add_routes(approved(), router)

        def send(at):
            return client.post(f"{V1}/kiosk/stamp", json={"at": at})
        assert send("2026-11-01T06:30:15.987Z").json() == {"at": "2026-11-01T01:30:15-05:00"}
        assert send("2026-12-25T15:00-05:00").json() == {"at": "2026-12-25T15:00:00-05:00"}
        body = error(send("2026-12-25T15:00:00"), 422, "offset_required")
        assert set(body["fields"]) == {"at"}
        for bad in ("yesterday", "2026-13-01T00:00:00Z", "20261225T150000Z", 1766692800, None,
                    "0001-01-01T00:00:00+14:00", "2026-12-25"):
            error(send(bad), 422, "invalid_request")

    def test_the_time_endpoint(self, toronto, lan, monkeypatch):
        now = datetime(2026, 12, 26, 1, 30)
        monkeypatch.setattr("app.api.reference.now_local", lambda: now)
        got = approved().get(f"{V1}/time").json()
        zone = got.pop("time_zone")
        assert zone is None or "/" in zone
        # Before the Cash day's 06:00 cutoff it's still yesterday there.
        assert got == {"now": "2026-12-26T01:30:00-05:00", "utc_offset_minutes": -300,
                       "today": "2026-12-26", "cash_business_date": "2026-12-25"}

    def test_a_real_clock(self):
        assert from_offset(datetime.fromisoformat(to_offset_iso(now_local()))) <= now_local()
        assert timeutil.utc_offset(now_local()) == datetime.now().astimezone().utcoffset()


class TestReference:
    def test_what_it_gives(self, lan, make_employee):
        make_employee(roles=[{"id": "r1", "title": "Cook", "department": "Kitchen", "hourly_rate": 20}])
        got = approved().get(f"{V1}/reference").json()
        assert got == {
            "business_name": "", "week_start_weekday": 6,
            "pay_week": {"weekday": 6, "start_time": "00:00"},
            "break_rule": {"enabled": False, "trigger_hours": 5.0, "minutes": 30},
            "role_options": [{"department": "Kitchen", "role_title": "Cook"},
                             {"department": "Restaurant", "role_title": "Cook"}],
            "department_colors": {"Kitchen": 0, "Restaurant": 1},
            "open_hours_set": False, "admin_configured": True, "manager_enabled": True}

    def test_the_cash_cutoff_is_for_cash_devices(self, lan):
        assert "cash_day_cutoff" not in approved(admin=True).get(f"{V1}/reference").json()
        assert approved(cash=True).get(f"{V1}/reference").json()["cash_day_cutoff"] == "06:00"
