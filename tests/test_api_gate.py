"""The gate and /api/: every refusal in the error envelope, the device key in
a header, and a request's body read before it waits its turn to save."""

from __future__ import annotations

import asyncio
from datetime import timedelta

import httpx
import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from app import network
from app.api import bodies
from app.api.route import open_router
from app.api.schemas import ApiModel
from app.routes import network as network_routes
from app.timeutil import now_local, to_iso
from tests.api_client import (
    IPAD, add_routes, approved, ask, audit_log, device, error, key_of, lan, new_key,  # noqa: F401
)
from tests.conftest import new_client

INFO, TIME = "/api/v1/info", "/api/v1/time"


class Note(ApiModel):
    text: str


def _extra() -> object:
    """Test endpoints open to every approved device (under /kiosk)."""
    router = open_router()

    @router.post("/kiosk/note")
    def note(body: Note):
        return {"text": body.text}

    @router.post("/kiosk/nothing")
    def nothing():
        return {"ok": True}

    @router.get("/kiosk/broken")
    def broken():
        raise RuntimeError("secret detail")

    @router.get("/kiosk/unreadable")
    def unreadable():
        raise HTTPException(400, "There was an error parsing the body")
    return router


class TestRefusals:
    def test_bad_host(self, lan):
        error(approved().get(TIME, headers={"host": "evil.example"}), 400, "bad_host")

    def test_bad_path(self, lan):
        error(approved().get("/api/v1/%5Cx"), 400, "bad_path")

    def test_https_required(self, lan):
        plain = new_client(IPAD, scheme="http")
        error(plain.get(INFO), 400, "https_required")

    @pytest.mark.parametrize("header", [
        "Device short", f"Device {'a' * 44}", f"Device {'a' * 42}=", f"Bearer {'a' * 43}", "Device",
        "a" * 43, f"Device {'a' * 42}+", ""])
    def test_bad_device_key(self, lan, header):
        client = new_client(IPAD)
        error(client.get(INFO, headers={"Authorization": header}), 400, "bad_device_key")

    def test_two_keys_are_no_key(self, lan):
        client = new_client(IPAD)
        two = [("Authorization", f"Device {new_key()}"), ("Authorization", f"Device {new_key()}")]
        error(client.get(INFO, headers=two), 400, "bad_device_key")

    def test_cross_site(self, lan):
        r = ask_from_site(approved())
        error(r, 403, "cross_site")

    def test_network_off(self, lan):
        client = approved(admin=True, cash=True)
        network.set_access(False, network.DEFAULT_PORT)
        for path in (INFO, TIME, "/api/v1/device/me", "/api/v1/nothing"):
            error(client.get(path), 403, "network_off")

    def test_not_approved(self, lan):
        client = device()
        for path in (TIME, "/api/v1/reference", "/api/v1/nothing", "/api/v2"):
            body = error(client.get(path), 403, "device_not_approved")
            assert body["details"] == {"pending": None}
        code = ask(client).json()
        body = error(client.get(TIME), 403, "device_not_approved")
        assert body["details"] == {"pending": code}

    def test_no_key_at_all(self, lan):
        error(new_client(IPAD).get(TIME), 403, "device_not_approved")

    def test_main_pc_only(self, lan, monkeypatch):
        monkeypatch.setattr(network_routes, "MAIN_PC_ONLY", ("/api/v1/kept",))
        error(approved(admin=True).get("/api/v1/kept/x"), 403, "main_pc_only")

    def test_not_found(self, lan, client):
        for c in (approved(admin=True), client):
            for path in ("/api/v1/nothing", "/api/v2", "/api", "/api/"):
                error(c.get(path), 404, "not_found")

    def test_a_trailing_slash_is_no_redirect(self, lan, client):
        error(client.get(INFO + "/"), 404, "not_found")
        error(client.post("/api/v1/auth/logout/"), 404, "not_found")

    def test_method_not_allowed(self, lan, client):
        r = client.delete(TIME)
        error(r, 405, "method_not_allowed")
        assert r.headers["allow"] == "GET"

    def test_invalid_request_doesnt_repeat_what_was_sent(self, lan):
        client = approved(admin=True)
        r = client.post("/api/v1/auth/login", json={"role": "owner", "password": ["hunter2"]})
        body = error(r, 422, "invalid_request")
        assert set(body["fields"]) == {"role", "password"} and "hunter2" not in r.text

    def test_a_body_that_isnt_json(self, lan):
        client = approved(admin=True)
        r = client.post("/api/v1/auth/login", content=b"{nope",
                        headers={"content-type": "application/json"})
        error(r, 422, "invalid_request")

    def test_a_body_that_isnt_text(self, lan):
        client = approved(admin=True)
        r = client.post("/api/v1/auth/login", content=b'{"a": "\xff"}',
                        headers={"content-type": "application/json"})
        error(r, 422, "invalid_request")

    def test_server_error(self, lan):
        client = add_routes(approved(), _extra())
        quiet = TestClient(client.app, base_url="https://127.0.0.1:8765", headers=client.headers,
                           raise_server_exceptions=False)
        body = error(quiet.get("/api/v1/kiosk/broken"), 500, "server_error")
        assert set(body) == {"code", "message"} and "secret detail" not in str(body)

    def test_every_answer_is_never_kept(self, lan):
        assert approved().get(TIME).headers["cache-control"] == "no-store"


def ask_from_site(client):
    return client.post("/api/v1/auth/logout", headers={"sec-fetch-site": "cross-site"})


class TestWebUnchanged:
    """The same refusals on web paths are what they were."""

    def test_web_refusals(self, lan, client):
        r = client.get("/", headers={"host": "evil.example"})
        assert r.status_code == 400 and r.headers["content-type"].startswith("text/plain")
        assert client.get("/%5Cx").text == "Bad address."
        r = new_client(IPAD, scheme="http").get("/")
        assert r.status_code == 400 and r.headers["content-type"].startswith("text/plain")
        assert new_client(IPAD).get("/").headers["location"] == "/device"

    def test_web_errors(self, lan, client):
        assert client.get("/nothing").json() == {"detail": "Not Found"}
        assert client.delete("/kiosk/state").json() == {"detail": "Method Not Allowed"}
        r = client.post("/clock", data={})
        assert r.status_code == 422 and "detail" in r.json()

    def test_web_server_error(self, lan, client, monkeypatch):
        from app.routes import kiosk
        monkeypatch.setattr(kiosk, "_board", lambda settings: 1 / 0)
        quiet = TestClient(client.app, base_url="http://127.0.0.1:8765",
                           raise_server_exceptions=False)
        r = quiet.get("/kiosk/state")
        assert (r.status_code, r.text) == (500, "Internal Server Error")


class TestHeaderKey:
    def test_opens_the_api_and_the_web_pages(self, lan):
        client = approved(admin=True)
        assert client.get(TIME).status_code == 200
        assert client.get("/").status_code == 200
        assert client.get("/device/status").json() == {"approved": True}

    def test_after_an_address_change(self, lan):
        first = approved()
        moved = device("192.168.1.99", key=key_of(first))
        assert moved.get(TIME).status_code == 200
        assert network.load().pcs[0].last_ip == "192.168.1.99"

    def test_after_the_touch_interval(self, lan):
        # The cookie is sent again then, but there's no cookie to send.
        client = approved()
        cfg = network.load()
        cfg.pcs[0].last_seen = to_iso(now_local() - network.TOUCH_EVERY - timedelta(minutes=1))
        network.save(cfg)
        for path in (TIME, "/"):
            r = client.get(path)
            assert r.status_code == 200 and "set-cookie" not in r.headers
        assert network.load().pcs[0].last_seen > cfg.pcs[0].last_seen

    def test_it_is_the_only_identity(self, lan):
        browser = new_client(IPAD)
        browser.get("/device")
        network.approve(network.load().requests[0].code, "Bar PC")
        assert browser.get("/").status_code == 200
        stranger = {"Authorization": f"Device {new_key()}"}
        assert browser.get("/", headers=stranger).headers["location"] == "/device"
        error(browser.get(TIME, headers=stranger), 403, "device_not_approved")

    def test_the_cookie_works_on_the_api_too(self, lan):
        browser = new_client(IPAD)
        browser.get("/device")
        network.approve(network.load().requests[0].code, "Bar PC")
        assert browser.get(TIME).status_code == 200

    def test_the_setup_page_sets_no_cookie_for_it(self, lan):
        client = device()
        r = client.get("/device")
        assert r.status_code == 200 and "set-cookie" not in r.headers

    def test_the_key_is_written_nowhere(self, lan):
        client = approved(admin=True)
        client.post("/api/v1/auth/login", json={"role": "admin", "password": "wrong"})
        client.get("/api/v1/nothing")
        saved = "".join(p.read_text("utf-8", errors="replace")
                        for p in lan.rglob("*") if p.is_file())
        assert key_of(client) not in saved


class TestBodies:
    @pytest.fixture
    def kiosk(self, lan):
        return add_routes(approved(), _extra())

    def test_json_only(self, kiosk):
        assert kiosk.post("/api/v1/kiosk/note", json={"text": "hi"}).json() == {"text": "hi"}
        r = kiosk.post("/api/v1/kiosk/note", content=b'{"text": "hi"}',
                       headers={"content-type": "application/json; charset=utf-8"})
        assert r.status_code == 200
        error(kiosk.post("/api/v1/kiosk/note", data={"text": "hi"}), 415, "unsupported_media_type")
        error(kiosk.post("/api/v1/kiosk/note", content=b'{"text": "hi"}'),
              415, "unsupported_media_type")

    def test_no_body_needs_no_type(self, kiosk):
        assert kiosk.post("/api/v1/kiosk/nothing").status_code == 200

    def test_too_large(self, kiosk):
        body = error(kiosk.post("/api/v1/kiosk/note", json={"text": "x" * bodies.DEFAULT}),
                     413, "body_too_large")
        assert body["details"] == {"limit_bytes": 256 * 1024}

    @pytest.mark.parametrize("path", ["/api/v1/device/requests", "/api/v1/auth/login"])
    def test_small_ones_are_4_kb(self, lan, path):
        body = error(approved(admin=True).post(path, json={"name": "x" * 4096}),
                     413, "body_too_large")
        assert body["details"] == {"limit_bytes": 4096}

    def test_too_large_without_saying_so(self, kiosk):
        def pieces():
            for _ in range(5):
                yield b"x" * (bodies.DEFAULT // 4)
        r = kiosk.post("/api/v1/kiosk/note", content=pieces(),
                       headers={"content-type": "application/json"})
        error(r, 413, "body_too_large")

    def test_a_body_that_never_arrives(self, kiosk, monkeypatch):
        """It's given up on (408), and holds up nobody else's save meanwhile."""
        monkeypatch.setattr(bodies, "READ_SECONDS", 0.5)

        async def run():
            stuck = asyncio.Event()

            async def slowly():
                yield b'{"text": '
                stuck.set()
                await asyncio.sleep(30)
            transport = httpx.ASGITransport(app=kiosk.app)
            async with httpx.AsyncClient(transport=transport, base_url="https://127.0.0.1:8765",
                                         headers=kiosk.headers) as c:
                slow = asyncio.create_task(c.post(
                    "/api/v1/kiosk/note", content=slowly(),
                    headers={"content-type": "application/json"}))
                await stuck.wait()
                quick = await c.post("/api/v1/kiosk/note", json={"text": "me first"})
                assert not slow.done()
                return quick, await slow
        quick, slow = asyncio.run(run())
        assert quick.json() == {"text": "me first"}
        error(slow, 408, "request_timeout")

    def test_saves_wait_their_turn_but_asking_for_approval_doesnt(self, kiosk):
        newcomer = device()

        async def run():
            def on(client):
                return httpx.AsyncClient(transport=httpx.ASGITransport(app=client.app),
                                         base_url="https://127.0.0.1:8765", headers=client.headers)
            async with on(kiosk) as a, on(newcomer) as b:
                async with network_routes._one_save_at_a_time():
                    save = asyncio.create_task(a.post("/api/v1/kiosk/nothing"))
                    asked = await asyncio.wait_for(
                        b.post("/api/v1/device/requests",
                               json={"name": "Back office", "platform": "mac"}), 10)
                    assert not save.done()
                return asked, await save
        asked, save = asyncio.run(run())
        assert asked.status_code == 201 and save.status_code == 200


def test_api_entries_say_so_in_the_audit_log(lan, client):
    approved(admin=True, name="Back office Mac").post(
        "/api/v1/auth/login", json={"role": "manager", "password": "wrong"})
    entry = audit_log(lan)[-1]
    assert (entry["action"], entry["actor"], entry["via"], entry["pc"]) == (
        "wrong_password", "kiosk", "api", "Back office Mac")
    client.post("/admin/login", data={"password": "wrong"})
    web = new_client("192.168.1.77")
    web.get("/device")
    network.approve(network.load().requests[0].code, "Bar PC")
    web.post("/admin/login", data={"password": "wrong"})
    assert "via" not in audit_log(lan)[-1]
