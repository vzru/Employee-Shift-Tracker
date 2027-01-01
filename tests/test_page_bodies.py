"""What the web pages send is read before its turn to save, within a size and
a time limit (app/api/bodies.py): a device that stalls, or sends nonsense,
can't stop everyone else from saving."""

from __future__ import annotations

import asyncio
import io
import json

import httpx
import pytest

from app import cash, network, shift_import
from app.api import bodies
from app.routes import network as network_routes
from app.timeutil import now_local, to_iso
from tests.api_client import approved, device, lan  # noqa: F401  (lan is a fixture)

FORM = {"content-type": "application/x-www-form-urlencoded"}


@pytest.fixture
def kiosk(lan, make_employee):  # noqa: F811
    make_employee()
    return approved()


def clock_in() -> dict:
    return {"employee_id": "e1", "role_id": "r1", "timestamp": to_iso(now_local())[:16]}


def clocked_in(data_dir) -> int:
    return sum(len(json.loads(f.read_text())) for f in data_dir.glob("*/week-*/shifts.json"))


def while_one_stalls(slow, then, path="/clock"):
    """``slow`` starts sending a form and stops; ``then(client)`` is run with
    the same app meanwhile. Returns its answer and the stalled one's."""
    async def run():
        stuck = asyncio.Event()

        async def never_finished():
            yield b"employee_id="
            stuck.set()
            await asyncio.sleep(30)
        transport = httpx.ASGITransport(app=slow.app, client=(slow.host, 50000))
        async with httpx.AsyncClient(transport=transport, base_url=str(slow.base_url),
                                     headers=slow.headers) as c:
            stalled = asyncio.create_task(c.post(path, content=never_finished(), headers=FORM))
            await stuck.wait()
            answer = await then(c)
            assert not stalled.done()
            return answer, await stalled
    return asyncio.run(run())


@pytest.fixture
def stalls(kiosk, client, monkeypatch):
    monkeypatch.setattr(bodies, "READ_SECONDS", 1.0)
    kiosk.host, client.host = "192.168.1.60", "127.0.0.1"
    return kiosk, client


class TestAFormThatNeverArrives:
    @pytest.mark.parametrize("which", [0, 1], ids=["another device", "the main PC"])
    def test_others_still_save(self, stalls, which, data_dir):
        async def someone_else(c):
            return await c.post("/clock", data=clock_in())
        quick, slow = while_one_stalls(stalls[which], someone_else)
        assert quick.status_code == 303 and "err" not in quick.headers["location"]
        assert clocked_in(data_dir) == 1
        assert slow.status_code == 408
        assert "Nothing was saved" in slow.text and "in time" in slow.text
        assert slow.headers["x-frame-options"] == "DENY"

    def test_device_removed_meanwhile(self, kiosk, data_dir):
        async def run():
            transport = httpx.ASGITransport(app=kiosk.app, client=("192.168.1.60", 50000))

            async def slowly():
                yield b"employee_id=e1&role_id=r1&timestamp="
                network.remove(network.load().pcs[0].id)
                yield to_iso(now_local())[:16].replace(":", "%3A").encode()
            async with httpx.AsyncClient(transport=transport, base_url=str(kiosk.base_url),
                                         headers=kiosk.headers) as c:
                return await c.post("/clock", content=slowly(), headers=FORM)
        assert asyncio.run(run()).status_code == 403
        assert clocked_in(data_dir) == 0


class TestTooMuch:
    @pytest.mark.parametrize("body", [
        b"note=" + b"x" * bodies.DEFAULT,
        b"a=1;" * 60_000,                    # small, but would take over a second to read
        b"a=1&" * bodies.MAX_FIELDS,
        b";" * bodies.MAX_FIELDS,
    ], ids=["too big", "separators", "fields", "nothing but separators"])
    def test_refused(self, kiosk, body, data_dir):
        r = kiosk.post("/clock", content=body, headers=FORM)
        assert r.status_code == 413
        assert "Nothing was saved" in r.text and "too much to send" in r.text
        assert kiosk.post("/clock", data=clock_in()).status_code == 303
        assert clocked_in(data_dir) == 1

    def test_without_saying_its_size(self, kiosk):
        """The rest is let through, but not kept, before the answer."""
        sent = []

        def pieces():
            for i in range(8):
                sent.append(i)
                yield b"x" * (bodies.DEFAULT // 4)
        assert kiosk.post("/clock", content=pieces(), headers=FORM).status_code == 413
        assert len(sent) == 8

    def test_a_device_not_approved_isnt_read_at_all(self, lan, monkeypatch):  # noqa: F811
        async def read(*_):
            raise AssertionError("read")
        monkeypatch.setattr(bodies, "read_page", read)
        assert device().post("/clock", content=b"a=1;" * 1000, headers=FORM).status_code == 403


class TestGenuineOnes:
    def test_a_long_form(self, admin_client):
        ids = [f"{i:036d}" for i in range(bodies.MAX_FIELDS - 10)]
        r = admin_client.post("/admin/schedule/bulk", data={
            "week": "2026-11-08", "action": "open", "shift_ids": ids})
        assert r.status_code == 303      # it reached the page's own code

    def test_semicolons_in_a_note(self, kiosk):
        """A browser sends them as %3B, so they aren't taken for separators."""
        r = kiosk.post("/clock", data={**clock_in(), "note": ";" * 5000})
        assert r.status_code == 303

    def test_a_large_csv_still_imports(self, admin_client):
        """Up to its own 5 MB, which the page checks itself."""
        def send(size):
            return admin_client.post("/admin/shifts/import", files={
                "file": ("payroll.csv", io.BytesIO(b"x" * size), "text/csv")})
        assert "too+large" not in send(1024 * 1024).headers["location"]
        assert "too+large" in send(shift_import.MAX_UPLOAD_BYTES + 1).headers["location"]
        r = send(2 * shift_import.MAX_UPLOAD_BYTES)
        assert r.status_code == 413 and "That file is too large (5 MB max)." in r.text

    def test_only_a_file_may_be_that_large(self, admin_client):
        r = admin_client.post("/admin/shifts/import", content=b"x" * (bodies.DEFAULT + 1),
                              headers=FORM)
        assert r.status_code == 413

    def test_a_large_cash_backup_is_still_read(self, admin_client):
        settings = cash.load_settings()
        settings.keep_records = True
        cash.save_settings(settings)
        r = admin_client.post(bodies.PAGE_RESTORE, data={"confirm": "RESTORE"}, files={
            "upload": ("cash.zip", io.BytesIO(b"x" * 8 * 1024 * 1024), "application/zip")})
        assert r.status_code == 303 and "err=" in r.headers["location"]

    def test_only_the_main_pc_can_send_one(self, lan):  # noqa: F811
        assert network_routes.main_pc_only(bodies.PAGE_RESTORE)
        r = approved(admin=True, cash=True).post(bodies.PAGE_RESTORE, data={"confirm": "RESTORE"})
        assert r.status_code == 403 and "Main PC only" in r.text
