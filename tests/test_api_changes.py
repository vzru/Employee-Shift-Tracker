"""The change feed: which save bumps what, and asking for it, held or not."""

from __future__ import annotations

import asyncio
import json
import socket
import threading
import time
import uuid
from contextlib import asynccontextmanager, contextmanager
from datetime import date, timedelta

import httpx
import pytest

from app import cash, cash_backup, changes, main, network, paths, storage
from app.api import changes as api_changes
from app.cash_models import CashDay
from app.timeutil import now_local, to_iso, to_offset_iso
from tests.api_client import V1, approved, device, error, lan, sign_in  # noqa: F401
from tests.test_api_signin import clock  # noqa: F401

FEED = f"{V1}/changes"
WEEK = date(2026, 12, 20)
DAY = date(2026, 12, 25)

AREAS = {
    paths.employees_file: {"employees", "reference", "board"},
    paths.admin_file: {"settings", "reference", "board"},
    paths.holidays_file: {"holidays"},
    paths.schedule_templates_file: {"templates"},
    paths.business_hours_file: {"schedule_setup", "board"},
    paths.staffing_file: {"schedule_setup"},
    paths.availability_file: {"schedule_setup"},
    paths.time_off_file: {"schedule_setup"},
    paths.cash_settings_file: {"cash_settings"},
    paths.cash_names_file: {"cash_settings"},
    paths.review_file: {"review"},
    lambda: paths.shifts_file(WEEK): {"shifts:2026-12-20", "board"},
    lambda: paths.week_dir(WEEK) / "adjustments.json": {"shifts:2026-12-20"},
    lambda: paths.schedule_file(WEEK): {"schedule:2026-12-20", "board"},
    lambda: paths.cash_day_file(DAY): {"cash:2026-12-25"},
}
# Nothing the app shows, or (the undo list) always saved along with a file
# that is on the list.
NO_AREAS = (paths.idempotency_file, paths.punches_file, paths.schedule_undo_file, paths.demo_file,
            paths.passes_settings_file, paths.passes_file)


def bumped(do) -> set[str] | None:
    """The areas bumped by doing something; None when it started over."""
    before = changes.now()
    do()
    areas = changes.since(*before)[2]
    return None if areas is None else set(areas)


class TestWhatASaveBumps:
    @pytest.mark.parametrize("file, areas", AREAS.items())
    def test_each_file(self, data_dir, file, areas):
        assert bumped(lambda: storage.write_json(file(), [])) == areas

    @pytest.mark.parametrize("file", [
        *NO_AREAS, lambda: paths.data_dir() / "network.json", lambda: paths.data_dir() / "secret.json",
        lambda: paths.https_dir() / "x.json", lambda: paths.cash_backups_dir() / "last-export.json",
        lambda: paths.week_dir(WEEK) / "notes.json", lambda: paths.app_base_dir() / "employees.json"])
    def test_files_that_bump_nothing(self, data_dir, file):
        before = changes.now()
        storage.write_json(file(), {})
        assert changes.now() == before

    def test_every_data_file_is_on_a_list(self):
        """A file added to paths.py needs its areas, or a place in NO_AREAS."""
        of_a_day_or_week = {"shifts_file", "schedule_file", "cash_day_file"}
        files = {name for name in vars(paths) if name.endswith("_file")}
        listed = {f.__name__ for f in (*AREAS, *NO_AREAS)} - {"<lambda>"}
        assert files == listed | of_a_day_or_week

    def test_a_device_being_used_bumps_nothing(self, lan):
        ipad = approved()
        cfg = network.load()
        cfg.pcs[0].last_seen = to_iso(now_local() - network.TOUCH_EVERY - timedelta(minutes=1))
        network.save(cfg)
        before = changes.now()
        assert ipad.get(f"{V1}/kiosk/board").status_code == 200
        assert network.load().pcs[0].last_seen > cfg.pcs[0].last_seen
        assert changes.now() == before

    def test_a_failed_save_bumps_nothing(self, data_dir, monkeypatch):
        def refuse(*_):
            raise PermissionError("in use")
        monkeypatch.setattr(storage, "replace_file", refuse)
        before = changes.now()
        with pytest.raises(PermissionError):
            storage.write_json(paths.employees_file(), [])
        assert changes.now() == before

    def test_an_emptied_cash_day(self, data_dir):
        cash._write_day(DAY, CashDay())             # never was a file: nothing changed
        storage.write_json(paths.cash_day_file(DAY), {})
        assert bumped(lambda: cash._write_day(DAY, CashDay())) == {"cash:2026-12-25"}
        assert not paths.cash_day_file(DAY).exists()
        assert bumped(lambda: cash._write_day(DAY, CashDay())) == set()

    def test_a_cash_restore_starts_over(self, data_dir):
        cash.save_settings(cash.load_settings())
        backup = cash_backup.export_bytes()
        epoch, seq = changes.now()
        cash_backup.restore_bytes(backup, "a test")
        assert changes.now()[0] != epoch
        assert changes.since(epoch, seq)[2] is None
        # And carries on counting from there.
        assert bumped(lambda: storage.write_json(paths.holidays_file(), {})) == {"holidays"}

    def test_a_refused_restore_doesnt(self, data_dir):
        epoch = changes.now()[0]
        with pytest.raises(cash_backup.BackupError):
            cash_backup.restore_bytes(b"not a zip", "a test")
        assert changes.now()[0] == epoch

    def test_saves_from_many_threads_are_all_counted(self, data_dir):
        before = changes.now()

        def save():
            for _ in range(200):
                changes.saved(paths.holidays_file())
        threads = [threading.Thread(target=save) for _ in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        assert changes.now() == (before[0], before[1] + 800)


class TestAsking:
    @pytest.fixture
    def ipad(self, lan):
        return approved()

    def ask(self, client, at=None, **query):
        query = {**({"epoch": at["epoch"], "since": at["seq"]} if at else {}), **query}
        r = client.get(FEED, params=query)
        assert r.status_code == 200, r.text
        return r.json()

    def test_from_the_first_call_on(self, ipad):
        start = time.monotonic()
        first = self.ask(ipad, wait=25)                      # never held
        assert set(first) == {"epoch", "seq", "areas"} and first["areas"] == []
        assert self.ask(ipad, first) == first
        storage.write_json(paths.holidays_file(), {})
        storage.write_json(paths.shifts_file(WEEK), [])
        storage.write_json(paths.schedule_file(WEEK), {})
        got = self.ask(ipad, first, wait=25)                 # nor when there's something to say
        assert got == {"epoch": first["epoch"], "seq": first["seq"] + 3,
                       "areas": ["board", "holidays", "schedule:2026-12-20", "shifts:2026-12-20"]}
        storage.write_json(paths.review_file(), [])
        assert self.ask(ipad, got)["areas"] == ["review"]
        assert time.monotonic() - start < 10

    def test_reload_everything(self, ipad):
        now = self.ask(ipad)
        start = time.monotonic()
        for query in ({"since": now["seq"]}, {"since": now["seq"], "epoch": "0123456789abcdef"},
                      {"since": now["seq"] + 1, "epoch": now["epoch"]}, {"epoch": now["epoch"]}):
            assert self.ask(ipad, **query, wait=25) == {
                "epoch": now["epoch"], "seq": now["seq"], "reset": True}, query
        assert time.monotonic() - start < 10

    def test_too_far_behind(self, ipad):
        first = self.ask(ipad)
        for _ in range(changes.KEEP):
            changes.saved(paths.holidays_file())
        assert self.ask(ipad, first)["areas"] == ["holidays"]
        changes.saved(paths.review_file())
        assert self.ask(ipad, first)["reset"] is True
        assert self.ask(ipad, {**first, "seq": first["seq"] + 1})["areas"] == ["holidays", "review"]

    def test_who_may(self, ipad, client):
        for allowed in (ipad, approved(cash=True), approved(admin=True), client):
            assert allowed.get(FEED).status_code == 200
        error(device().get(FEED), 403, "device_not_approved")

    @pytest.mark.parametrize("query", [{"wait": 26}, {"wait": -1}, {"wait": "long"}, {"since": -1},
                                       {"since": "x"}])
    def test_unreadable(self, ipad, query):
        body = error(ipad.get(FEED, params=query), 422, "invalid_request")
        assert set(body["fields"]) == set(query)

    def test_doesnt_keep_anyone_signed_in(self, lan, clock):
        full = sign_in(approved(admin=True))
        for _ in range(31):
            clock.t += 60
            assert "set-cookie" not in full.get(FEED).headers
        error(full.get(f"{V1}/admin/home"), 401, "signed_out")


# --- Held requests ------------------------------------------------------------------

@asynccontextmanager
async def calling(client):
    """Requests from a device that can run at the same time."""
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=client.app),
                                 base_url="https://127.0.0.1:8765", headers=client.headers,
                                 cookies=client.cookies) as c:
        yield c


async def _until(done, seconds: float = 10):
    """Wait for something to become true."""
    async with asyncio.timeout(seconds):
        while not done():
            await asyncio.sleep(0.01)


def held(count: int):
    return lambda: api_changes._held.total() == count


def _wait_from(at: tuple[str, int], seconds: int = 25) -> str:
    return f"{FEED}?epoch={at[0]}&since={at[1]}&wait={seconds}"


class TestHeld:
    def test_woken_by_a_clock_in_on_another_device(self, lan, make_employee):
        make_employee()
        watching, tapping = approved(), approved()
        punch = {"punch_id": str(uuid.uuid4()), "employee_id": "e1", "action": "in", "role_id": "r1",
                 "time": to_offset_iso(now_local()), "recorded_offline": False}

        async def run():
            async with calling(watching) as a, calling(tapping) as b:
                before = changes.now()
                waiting = asyncio.create_task(a.get(_wait_from(before)))
                await _until(held(1))
                # It holds nobody up, neither the save nor the reads.
                r = await asyncio.wait_for(b.post(f"{V1}/kiosk/punches", json=punch), 10)
                assert r.status_code == 201, r.text
                return before, r.json()["shift"], (await asyncio.wait_for(waiting, 5)).json()
        before, shift, got = asyncio.run(run())
        assert got["epoch"] == before[0] and got["seq"] > before[1]
        assert got["areas"] == ["board", f"shifts:{shift['week_key']}"]
        assert api_changes._held.total() == 0

    def test_nothing_changed(self, lan):
        ipad, before = approved(), changes.now()
        start = time.monotonic()
        got = ipad.get(_wait_from(before, 1)).json()
        assert 0.9 < time.monotonic() - start < 5
        assert got == {"epoch": before[0], "seq": before[1], "areas": []}

    def test_a_cash_restore_ends_it(self, lan):
        ipad = approved()

        async def run():
            async with calling(ipad) as c:
                waiting = asyncio.create_task(c.get(_wait_from(changes.now())))
                await _until(held(1))
                changes.start_over()
                return (await asyncio.wait_for(waiting, 5)).json()
        got = asyncio.run(run())
        assert got == {"epoch": changes.now()[0], "seq": changes.now()[1], "reset": True}

    def test_reads_no_files_meanwhile(self, lan, monkeypatch):
        ipad, reads = approved(), []
        read = storage.read_json
        monkeypatch.setattr(storage, "read_json",
                            lambda path, default: reads.append(path) or read(path, default))
        monkeypatch.setattr(api_changes, "CHECK_SECONDS", 0.01)

        async def run():
            async with calling(ipad) as c:
                waiting = asyncio.create_task(c.get(_wait_from(changes.now())))
                await _until(held(1))
                before = len(reads)
                # Not even while something else has the data lock.
                locked, let_go = threading.Event(), threading.Event()

                def hold_the_lock():
                    with storage.locked():
                        locked.set()
                        let_go.wait(10)
                holder = threading.Thread(target=hold_the_lock)
                holder.start()
                locked.wait(10)
                await asyncio.sleep(0.2)
                during = len(reads) - before
                let_go.set()
                holder.join()
                changes.saved(paths.holidays_file())
                assert (await asyncio.wait_for(waiting, 5)).json()["areas"] == ["holidays"]
                return during
        assert asyncio.run(run()) == 0

    def test_two_for_each_device(self, lan):
        ipad, mac = approved(), approved()

        async def run():
            async with calling(ipad) as a, calling(mac) as b:
                url = _wait_from(changes.now())
                waiting = [asyncio.create_task(a.get(url)) for _ in range(2)]
                await _until(held(2))
                third = await asyncio.wait_for(a.get(url), 5)         # answered at once
                assert third.json()["areas"] == []
                waiting.append(asyncio.create_task(b.get(url)))       # another device has its own
                await _until(held(3))
                assert not any(w.done() for w in waiting)
                changes.saved(paths.holidays_file())
                for r in await asyncio.wait_for(asyncio.gather(*waiting), 5):
                    assert r.json()["areas"] == ["holidays"]
                again = asyncio.create_task(a.get(_wait_from(changes.now())))
                await _until(held(1))                                 # and there's room again
                changes.saved(paths.review_file())
                await asyncio.wait_for(again, 5)
        asyncio.run(run())
        assert not api_changes._held

    def test_signing_out_meanwhile_sticks(self, lan):
        """The held answer doesn't bring the old session cookie back, even
        when the app sends the feed with its cookies."""
        full = sign_in(approved(admin=True))

        async def run():
            async with calling(full) as c:
                assert (await c.get(f"{V1}/auth/session")).json()["role"] == "admin"
                waiting = asyncio.create_task(c.get(_wait_from(changes.now())))
                await _until(held(1))
                assert (await c.post(f"{V1}/auth/logout")).status_code == 204
                changes.saved(paths.holidays_file())
                late = await asyncio.wait_for(waiting, 5)
                assert late.json()["areas"] == ["holidays"] and "set-cookie" not in late.headers
                return (await c.get(f"{V1}/auth/session")).json()["role"]
        assert asyncio.run(run()) is None


# --- On a real server ---------------------------------------------------------------

@contextmanager
def running(monkeypatch):
    """The app served as main.run() does, on this PC only. Gives the port
    and what stops it (and waits for it to)."""
    monkeypatch.setattr(network, "running", None)
    servers = []

    class Server(main.uvicorn.Server):
        def __init__(self, config):
            super().__init__(config)
            servers.append(self)
    monkeypatch.setattr(main.uvicorn, "Server", Server)
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    config = main.uvicorn.Config(main.create_app(), host="127.0.0.1", port=port,
                                 log_level="warning", proxy_headers=False)
    thread = threading.Thread(target=main._serve, args=([config],))
    thread.start()

    def stop() -> float:
        start = time.monotonic()
        for server in servers:
            server.should_exit = True
        thread.join(30)
        assert not thread.is_alive()
        return time.monotonic() - start
    try:
        _soon(lambda: servers and servers[0].started)
        yield port, stop
    finally:
        stop()


def _soon(done, seconds: float = 10) -> None:
    until = time.monotonic() + seconds
    while not done():
        assert time.monotonic() < until, "it never happened"
        time.sleep(0.02)


def _hold_open(port: int) -> socket.socket:
    s = socket.create_connection(("127.0.0.1", port), timeout=10)
    s.sendall(f"GET {_wait_from(changes.now())} HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\n\r\n".encode())
    return s


class TestOnAServer:
    def test_hanging_up_makes_room(self, data_dir, monkeypatch):
        with running(monkeypatch) as (port, _):
            phones = [_hold_open(port) for _ in range(2)]
            _soon(held(2))
            phones[0].close()
            _soon(held(1), 5)
            phones[1].close()
            _soon(held(0), 5)

    def test_closing_the_app_isnt_held_up(self, data_dir, monkeypatch):
        with running(monkeypatch) as (port, stop):
            with _hold_open(port) as waiting:
                _soon(held(1))
                assert stop() < 5
                head, _, body = waiting.recv(65536).partition(b"\r\n\r\n")
                assert head.startswith(b"HTTP/1.1 200") and json.loads(body)["areas"] == []
        assert api_changes.closing() is False
