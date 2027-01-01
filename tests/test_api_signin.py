"""Signing in through the API: what refuses it, and what keeps it alive."""

from __future__ import annotations

import asyncio

import httpx
import pytest

from app import repo, security
from app.api.auth import Admin, Staff
from app.api.route import api_router, open_router
from tests.api_client import (
    MANAGER_PASSWORD, V1, add_routes, approved, audit_log, error, lan, sign_in,  # noqa: F401
)
from tests.conftest import ADMIN_PASSWORD, new_client


class Clock:
    def __init__(self):
        self.t = 1_800_000_000.0

    def __call__(self):
        return self.t


@pytest.fixture
def clock(monkeypatch):
    c = Clock()
    monkeypatch.setattr(security, "_now", c)
    return c


def _areas(held: dict | None = None):
    """Endpoints like the ones later steps add: some that need a sign-in,
    some that don't, and one that's held (as the change feed will be)."""
    admin, cash, kiosk = api_router(prefix="/admin"), api_router("cash", prefix="/cash"), open_router()

    @admin.get("/week")
    def _week(role: Staff):
        return {"role": role}

    @admin.post("/week/publish")
    def _publish(role: Staff):
        return {"role": role}

    @admin.get("/pretend-settings")
    def _settings(role: Admin):
        return {"role": role}

    @cash.post("/save")
    def _save():
        return {"saved": True}

    @cash.post("/reopen")
    def _reopen(role: Staff):
        return {"role": role}

    @kiosk.post("/kiosk/punch")
    def _punch():
        return {"ok": True}

    @kiosk.get("/kiosk/held")
    async def _held():
        held["started"].set()
        await held["finish"].wait()
        return {"ok": True}
    return admin, cash, kiosk


@pytest.fixture
def full(lan):
    return add_routes(approved(admin=True), *_areas())


def login(client, role="admin", password=ADMIN_PASSWORD):
    return client.post(f"{V1}/auth/login", json={"role": role, "password": password})


class TestSigningIn:
    def test_in_and_out(self, full, clock):
        assert full.get(f"{V1}/auth/session").json() == {"role": None, "expires_in_seconds": None}
        r = login(full)
        assert r.json() == {"role": "admin", "idle_timeout_seconds": 1800}
        assert "; secure" in r.headers["set-cookie"].lower()
        clock.t += 60
        assert full.get(f"{V1}/auth/session").json() == {"role": "admin", "expires_in_seconds": 1740}
        r = full.post(f"{V1}/auth/logout")
        assert r.status_code == 204 and r.content == b""
        assert full.get(f"{V1}/auth/session").json()["role"] is None
        assert full.post(f"{V1}/auth/logout").status_code == 204

    def test_wrong_password(self, full, lan):
        assert error(login(full, password="nope"), 401, "wrong_password")["message"] == \
            "Incorrect password"
        entry = audit_log(lan)[-1]
        assert (entry["action"], entry["signing_in_as"]) == ("wrong_password", "admin")
        assert "nope" not in str(entry)

    def test_too_many(self, full):
        for _ in range(security.MAX_FAILURES):
            login(full, password="nope")
        body = error(login(full), 429, "too_many_attempts")
        assert 0 < body["details"]["retry_after_seconds"] <= security.FAILURE_WINDOW
        assert body["message"].startswith("Too many wrong passwords.")

    def test_the_web_and_the_api_count_together(self, full):
        for _ in range(security.MAX_FAILURES):
            full.post("/admin/login", data={"password": "nope"})
        error(login(full), 429, "too_many_attempts")

    def test_the_main_pc_is_never_held_up(self, lan, client):
        for _ in range(security.MAX_FAILURES + 1):
            error(login(client, password="nope"), 401, "wrong_password")
        assert login(client).status_code == 200

    def test_before_the_first_password(self, full, lan):
        repo.update_admin(lambda a: setattr(a, "password_hash", None))
        for role in ("admin", "manager"):
            error(login(full, role, MANAGER_PASSWORD), 409, "admin_not_set_up")

    def test_manager_sign_in_off(self, full):
        security.clear_manager_password()
        error(login(full, "manager", MANAGER_PASSWORD), 409, "manager_disabled")

    def test_a_changed_password_signs_out(self, full):
        sign_in(full)
        security.set_admin_password("another-password")
        error(full.get(f"{V1}/admin/week"), 401, "signed_out")


class TestWhoMay:
    def test_signed_out_and_admin_only(self, full):
        for method, path in (("GET", "week"), ("POST", "week/publish"), ("GET", "pretend-settings")):
            error(full.request(method, f"{V1}/admin/{path}"), 401, "signed_out")
        sign_in(full, "manager")
        assert full.get(f"{V1}/admin/week").json() == {"role": "manager"}
        error(full.get(f"{V1}/admin/pretend-settings"), 403, "admin_only")
        sign_in(full)
        assert full.get(f"{V1}/admin/pretend-settings").json() == {"role": "admin"}

    def test_kiosk_and_cash(self, lan):
        client = add_routes(approved(cash=True), *_areas())
        error(client.post(f"{V1}/cash/reopen"), 401, "signed_out")
        sign_in(client, "manager")
        assert client.post(f"{V1}/cash/reopen").json() == {"role": "manager"}
        assert client.get(f"{V1}/auth/session").json()["role"] == "manager"
        body = error(client.get(f"{V1}/admin/week"), 403, "device_not_allowed")
        assert body["details"] == {"permission": "admin"}
        # And not on the web pages either: they show nobody signed in.
        assert "Log out" not in client.get("/").text


class TestStayingSignedIn:
    def test_own_actions_do(self, full, clock):
        sign_in(full)
        for _ in range(4):
            clock.t += 25 * 60
            assert full.get(f"{V1}/admin/week").status_code == 200
            clock.t += 25 * 60
            assert full.post(f"{V1}/admin/week/publish").status_code == 200

    def test_background_reads_dont(self, full, clock):
        sign_in(full)
        for _ in range(30):
            clock.t += 60
            r = full.get(f"{V1}/admin/week", headers={"X-Background": "1"})
            assert r.status_code == 200 and "set-cookie" not in r.headers
        clock.t += 60
        error(full.get(f"{V1}/admin/week"), 401, "signed_out")

    def test_the_header_only_excuses_reads(self, full, clock):
        sign_in(full)
        clock.t += 25 * 60
        full.post(f"{V1}/admin/week/publish", headers={"X-Background": "1"})
        clock.t += 25 * 60
        assert full.get(f"{V1}/admin/week").status_code == 200

    def test_open_cash_counts_dont(self, lan, clock):
        client = sign_in(add_routes(approved(cash=True), *_areas()), "manager")
        for _ in range(31):
            clock.t += 60
            assert client.post(f"{V1}/cash/save").status_code == 200
        error(client.post(f"{V1}/cash/reopen"), 401, "signed_out")

    def test_clocking_and_looking_dont(self, full, clock):
        sign_in(full)
        for _ in range(31):
            clock.t += 60
            full.post(f"{V1}/kiosk/punch")
            for path in ("info", "time", "reference", "auth/session", "device/me"):
                assert "set-cookie" not in full.get(f"{V1}/{path}").headers
        error(full.get(f"{V1}/admin/week"), 401, "signed_out")

    def test_signing_out_sticks(self, lan):
        """A request still running when the user signs out doesn't bring the
        old session cookie back. (The change feed's own test is with it.)"""
        held: dict = {}
        client = sign_in(add_routes(approved(admin=True), *_areas(held)))

        async def run():
            held.update(started=asyncio.Event(), finish=asyncio.Event())
            transport = httpx.ASGITransport(app=client.app)
            async with httpx.AsyncClient(transport=transport, base_url="https://127.0.0.1:8765",
                                         headers=client.headers, cookies=client.cookies) as c:
                assert (await c.get(f"{V1}/auth/session")).json()["role"] == "admin"
                waiting = asyncio.create_task(c.get(f"{V1}/kiosk/held"))
                await held["started"].wait()
                assert (await c.post(f"{V1}/auth/logout")).status_code == 204
                held["finish"].set()
                late = await waiting
                assert late.status_code == 200 and "set-cookie" not in late.headers
                return (await c.get(f"{V1}/auth/session")).json()["role"]
        assert asyncio.run(run()) is None

    def test_web_answers_still_send_the_cookie(self, lan):
        client = new_client()
        client.post("/admin/login", data={"password": ADMIN_PASSWORD})
        assert "session=" in client.get("/kiosk/state").headers["set-cookie"]


def test_no_answer_is_a_redirect(full):
    for path in ("admin/week", "admin/settings", "auth/session", "info/", "admin/week/"):
        assert full.get(f"{V1}/{path}").status_code not in range(300, 400)
