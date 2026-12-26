"""Devices: asking for approval through the API, what each permission opens,
and the Other PCs page that sets them."""

from __future__ import annotations

import re
from datetime import timedelta

import pytest

from app import network, security, tls
from app.api.route import api_router
from app.timeutil import now_local, parse_iso, to_iso
from tests.api_client import (
    IPAD, V1, add_routes, approved, ask, audit_log, device, error, key_of, lan, sign_in,  # noqa: F401
)
from tests.conftest import ADMIN_PASSWORD, new_client

PAGE = "/admin/settings/network"
KIOSK = {"admin": False, "cash": False}


@pytest.fixture
def main_pc(lan):
    client = new_client()
    assert client.post("/admin/login", data={"password": ADMIN_PASSWORD}).status_code == 303
    return client


class TestInfo:
    def test_needs_no_key(self, lan):
        r = new_client(IPAD).get(f"{V1}/info")
        assert r.json() == {"api_version": 1, "app_version": "1.0.0", "ca_sha256": None}
        assert not tls.has_ca()                 # looking never makes one

    def test_shows_the_same_fingerprint_as_the_main_pc(self, main_pc):
        page = main_pc.get(PAGE).text
        shown = new_client(IPAD).get(f"{V1}/info").json()["ca_sha256"]
        assert re.fullmatch(r"([0-9A-F]{8} ){7}[0-9A-F]{8}", shown)
        assert shown in page and tls.thumbprint(tls.ca_cert()) in page

    def test_is_the_sha256_of_what_the_device_downloads(self, main_pc):
        import hashlib
        main_pc.get(PAGE)
        der = new_client(IPAD).get("/device/certificate").content
        shown = new_client(IPAD).get(f"{V1}/info").json()["ca_sha256"]
        assert hashlib.sha256(der).hexdigest().upper() == shown.replace(" ", "")


class TestAskingForApproval:
    def test_request_approve_me(self, main_pc):
        client = device()
        r = ask(client)
        assert r.status_code == 201 and set(r.json()) == {"code", "expires_at"}
        waiting = network.load().requests[0]
        assert (waiting.source, waiting.name, waiting.platform) == ("api", "Front desk iPad", "ipad")
        assert r.json()["code"] == waiting.code
        assert parse_iso(r.json()["expires_at"]) == parse_iso(waiting.created) + timedelta(hours=24)
        main_pc.post(f"{PAGE}/approve", data={"code": waiting.code, "name": "Front", "access": "full"})
        me = client.get(f"{V1}/device/me").json()
        assert me == {"approved": True, "id": network.load().pcs[0].id, "name": "Front",
                      "permissions": {"admin": True, "cash": False}}

    def test_same_key_same_code(self, lan):
        client = device()
        assert ask(client).json() == ask(client, "Renamed").json()
        assert [r.name for r in network.load().requests] == ["Renamed"]

    def test_already_approved(self, lan, client):
        done = approved()
        error(ask(done), 409, "already_approved")
        error(ask(client), 409, "already_approved")     # the main PC itself
        assert network.load().requests == []

    def test_a_code_of_an_approved_device_is_refused(self, main_pc):
        done = approved()
        cfg = network.load()
        cfg.requests = [network.AccessRequest(code="ABC234", key_hash=cfg.pcs[0].key_hash,
                                              created=to_iso(now_local()))]
        network.save(cfg)
        r = main_pc.post(f"{PAGE}/approve", data={"code": "ABC234", "name": "Twice"})
        assert "err=That+device+is+already+approved" in r.headers["location"]
        assert len(network.load().pcs) == 1 and network.load().requests == []
        assert done.get(f"{V1}/time").status_code == 200

    def test_needs_the_key_in_the_header(self, lan):
        error(ask(new_client(IPAD)), 400, "bad_device_key")

    def test_removed(self, lan):
        client = approved(admin=True)
        network.remove(network.load().pcs[0].id)
        for path in ("time", "device/me", "admin/employees"):
            body = error(client.get(f"{V1}/{path}"), 403, "device_not_approved")
            assert body["details"] == {"pending": None}

    def test_safari_leaves_the_apps_code_alone(self, lan):
        app = device()
        code = ask(app).json()["code"]
        new_client(IPAD).get("/device")
        assert app.get(f"{V1}/device/me").json()["error"]["details"]["pending"]["code"] == code
        # And the app asking again with a new key leaves Safari's alone.
        ask(device())
        assert sorted(r.source for r in network.load().requests) == ["api", "web"]
        assert app.get(f"{V1}/device/me").json()["error"]["details"]["pending"] is None

    def test_five_in_ten_minutes(self, lan, monkeypatch):
        clock = [1000.0]
        monkeypatch.setattr(network.time, "monotonic", lambda: clock[0])
        client = device()
        for _ in range(5):
            assert ask(client).status_code == 201
        body = error(ask(client), 429, "too_many_requests")
        assert body["details"] == {"retry_after_seconds": 600}
        assert ask(device("192.168.1.61")).status_code == 201       # another address isn't held up
        clock[0] += 600
        assert ask(client).status_code == 201

    def test_twenty_waiting(self, lan):
        for i in range(network.MAX_REQUESTS):
            network.ask(f"key-{i}", f"10.0.0.{i}")
        before = network.load().requests
        error(ask(device()), 429, "too_many_requests")
        assert network.load().requests == before
        new_client(IPAD).get("/device")                              # the web page still gets one
        assert len(network.load().requests) == network.MAX_REQUESTS
        assert network.load().requests != before

    def test_nothing_else_is_open(self, lan):
        client = device()
        for method, path in (("POST", "device/me"), ("GET", "device/requests"), ("POST", "info"),
                             ("POST", "auth/login"), ("HEAD", "info")):
            r = client.request(method, f"{V1}/{path}")
            assert r.status_code == 403, path
        assert client.post("/device").status_code == 403


class TestTheSuggestedName:
    NASTY = "'); alert(1); //<b>\u202e"

    def test_escaped_and_cleaned(self, main_pc):
        code = ask(device(), self.NASTY).json()["code"]
        page = main_pc.get(PAGE).text
        assert "Name the device suggests" in page and "iPad" in page and IPAD in page
        assert "<b>" not in page.split("Waiting for approval")[1].split("Approved PCs")[0]
        assert "\u202e" not in page
        assert page.count("&#39;); alert(1); //&lt;b&gt;") == 2     # shown, and filled in
        for attribute in re.findall(r'(?:onsubmit|x-data|onclick)="[^"]*"', page):
            assert "alert" not in attribute
        main_pc.post(f"{PAGE}/approve", data={"code": code, "name": self.NASTY, "access": "kiosk"})
        assert network.load().pcs[0].name == "'); alert(1); //<b>"

    @pytest.mark.parametrize("sent, kept", [
        ("  Front \t desk\niPad ", "Front desk iPad"), ("x" * 60, "x" * 40),
        ("\u2066Bar\u2069 \u200bMac\x07", "Bar Mac"), ("a" * 39 + "  b", "a" * 39)])
    def test_cleaning(self, lan, sent, kept):
        ask(device(), sent)
        assert network.load().requests[0].name == kept

    @pytest.mark.parametrize("name", ["", "   ", "\u202e\u200b", "\x00\x07"])
    def test_nothing_left(self, lan, name):
        body = error(ask(device(), name), 400, "validation_failed")
        assert set(body["fields"]) == {"name"} and network.load().requests == []

    def test_other_platforms(self, lan):
        error(ask(device(), platform="windows"), 422, "invalid_request")


def _with_test_areas(client):
    admin, cash = api_router(prefix="/admin"), api_router("cash", prefix="/cash")

    @admin.get("/probe")
    def _a():
        return {"area": "admin"}

    @cash.get("/probe")
    def _c():
        return {"area": "cash"}
    return add_routes(client, admin, cash)


class TestPermissions:
    @pytest.mark.parametrize("admin, cash", [(False, False), (False, True), (True, False), (True, True)])
    def test_the_allowlist(self, lan, admin, cash):
        client = _with_test_areas(approved(admin=admin, cash=cash))
        for path in ("info", "device/me", "time", "reference", "auth/session", "changes"):
            assert client.get(f"{V1}/{path}").status_code == 200, path
        # Allowed through the gate, though nothing is there yet.
        for path in ("kiosk/later", "device/later"):
            error(client.get(f"{V1}/{path}"), 404, "not_found")
        assert client.post(f"{V1}/auth/logout").status_code == 204

        if admin:
            assert client.get(f"{V1}/admin/probe").json() == {"area": "admin"}
            error(client.get(f"{V1}/anything/later"), 404, "not_found")
        else:
            for method, path in (("GET", "admin/probe"), ("GET", "admin"), ("GET", "anything/later"),
                                 ("POST", "time"), ("GET", "kioskx"), ("GET", "auth/login")):
                body = error(client.request(method, f"{V1}/{path}"), 403, "device_not_allowed")
                assert body["details"] == {"permission": "admin"}
        if cash:
            assert client.get(f"{V1}/cash/probe").json() == {"area": "cash"}
        else:
            body = error(client.get(f"{V1}/cash/probe"), 403, "device_not_allowed")
            assert body["details"] == {"permission": "cash"}
        login = client.post(f"{V1}/auth/login", json={"role": "admin", "password": ADMIN_PASSWORD})
        assert login.status_code == (200 if admin or cash else 403)

    def test_checked_again_past_the_gate(self, lan, monkeypatch):
        from app.api import access
        client = _with_test_areas(approved())
        monkeypatch.setattr(access, "missing_permission", lambda *_: None)
        for area in ("admin", "cash"):
            body = error(client.get(f"{V1}/{area}/probe"), 403, "device_not_allowed")
            assert body["details"] == {"permission": area}
        error(client.post(f"{V1}/auth/login", json={"role": "admin", "password": "x"}),
              403, "device_not_allowed")

    def test_the_web_pages(self, lan):
        for cash in (False, True):
            client = approved(cash=cash)
            assert client.get("/").status_code == 200 and client.get("/schedule").status_code == 200
            for path in ("/admin", "/admin/login", "/admin/employees", "/admin/nothing"):
                r = client.get(path)
                assert r.status_code == 403 and network.CLOCK_ONLY in r.text, path
            assert client.post("/admin/login", data={"password": ADMIN_PASSWORD}).status_code == 403
        full = approved(admin=True, cash=True)
        assert full.get("/admin/login").status_code == 200
        for path in ("/cash", "/passes", "/admin/settings/cash", PAGE):
            assert "Main PC only" in full.get(path).text, path

    def test_a_change_counts_from_the_next_request(self, main_pc):
        client = _with_test_areas(approved())
        pc_id = network.load().pcs[0].id

        def change(**form):
            r = main_pc.post(f"{PAGE}/permissions", data={"pc_id": pc_id, **form})
            assert "ok=" in r.headers["location"]
        error(client.get(f"{V1}/admin/probe"), 403, "device_not_allowed")
        change(access="full", cash="on")
        assert client.get(f"{V1}/admin/probe").status_code == 200
        assert client.get(f"{V1}/cash/probe").status_code == 200
        sign_in(client)
        assert client.get("/admin").status_code == 200
        change(access="kiosk")
        error(client.get(f"{V1}/admin/probe"), 403, "device_not_allowed")
        assert client.get("/admin").status_code == 403
        assert client.get(f"{V1}/auth/session").json()["role"] is None

    def test_before_permissions(self, lan):
        """A PC approved by an earlier version keeps what it could do."""
        code = ask(device()).json()["code"]
        pc = network.approve(code, "Bar PC")
        assert pc.permissions is None
        assert pc.allowed == network.DevicePermissions(admin=True, cash=False)


class TestTheOtherPCsPage:
    def test_offers_kiosk_first(self, main_pc):
        ask(device())
        page = main_pc.get(PAGE).text
        assert re.search(r'<option value="kiosk" selected>', page)
        assert "Without Full, this device can count cash, but only a manager or admin who " \
               "signs in on it can reopen sheets or see summaries and history." in " ".join(page.split())

    @pytest.mark.parametrize("form, expected", [
        ({}, KIOSK), ({"access": "owner", "cash": "on"}, KIOSK), ({"cash": "on"}, KIOSK),
        ({"access": "kiosk"}, KIOSK), ({"access": "kiosk", "cash": "on"}, {"admin": False, "cash": True}),
        ({"access": "full"}, {"admin": True, "cash": False}),
        ({"access": "full", "cash": "on"}, {"admin": True, "cash": True})])
    def test_what_the_form_gives(self, main_pc, form, expected):
        code = ask(device()).json()["code"]
        main_pc.post(f"{PAGE}/approve", data={"code": code, "name": "Front", **form})
        assert network.load().pcs[0].permissions.model_dump() == expected
        assert audit_log(network.paths.data_dir())[-1]["permissions"] == expected

    def test_changing_is_logged(self, main_pc, lan):
        approved(name="Front")
        pc_id = network.load().pcs[0].id
        main_pc.post(f"{PAGE}/permissions", data={"pc_id": pc_id, "access": "full"})
        entry = audit_log(lan)[-1]
        assert (entry["action"], entry["name"], entry["old"], entry["new"]) == (
            "network_pc_permissions_changed", "Front", KIOSK, {"admin": True, "cash": False})
        # The row shows what it has now.
        assert re.search(r'<option value="full" selected>', main_pc.get(PAGE).text)

    def test_changing_one_that_is_gone(self, main_pc):
        r = main_pc.post(f"{PAGE}/permissions", data={"pc_id": "nope", "access": "full"})
        assert "err=" in r.headers["location"]

    def test_only_at_the_main_pc_by_the_admin(self, main_pc):
        full = sign_in(approved(admin=True, cash=True))
        pc_id = network.load().pcs[0].id
        r = full.post(f"{PAGE}/permissions", data={"pc_id": pc_id, "access": "kiosk"})
        assert r.status_code == 403 and "Main PC only" in r.text
        r = new_client().post(f"{PAGE}/permissions", data={"pc_id": pc_id, "access": "kiosk"})
        assert r.headers["location"].startswith("/admin/login")
        assert network.load().pcs[0].permissions.admin


class TestSessionsBelongToTheirDevice:
    def test_a_copied_session_is_no_use_elsewhere(self, lan, client):
        one = sign_in(approved(admin=True))
        for other in (approved(admin=True), client):
            other.cookies.set("session", one.cookies["session"])
            assert other.get(f"{V1}/auth/session").json()["role"] is None
            assert other.get("/admin").headers["location"].startswith("/admin/login")
        assert one.get(f"{V1}/auth/session").json()["role"] == "admin"
        assert one.get("/admin").status_code == 200

    def test_the_web_sign_in_counts_on_the_api_and_back(self, lan):
        one = approved(admin=True)
        one.post("/admin/login", data={"password": ADMIN_PASSWORD})
        assert one.get(f"{V1}/auth/session").json()["role"] == "admin"

    def test_one_that_names_no_device_counts_on_the_main_pc_only(self, lan, client):
        session: dict = {}
        security.login_session(session, security.ADMIN)
        assert "device" not in session
        assert security.session_on(session, "main") and not security.session_on(session, "abc")
