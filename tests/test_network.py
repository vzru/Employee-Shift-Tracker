"""Other PCs on the network: off by default, every other PC approved once
(admin password on that PC, or its code approved at the main PC), the Cash
tab and network settings at the main PC only, a wrong-password limit for
other PCs, and the kiosk working from the main PC's clock."""

from __future__ import annotations

import json
from datetime import timedelta
from types import SimpleNamespace

import pytest

from app import main, network, security
from app.timeutil import now_local, to_iso

from tests.conftest import ADMIN_PASSWORD, _settings_dict, new_client

OTHER_PC = "192.168.1.50"


@pytest.fixture(autouse=True)
def _fresh(monkeypatch):
    """No wrong-password counts or running state carried between tests."""
    monkeypatch.setattr(security, "_failures", {})
    monkeypatch.setattr(network, "running", None)


@pytest.fixture
def admin_set(data_dir):
    (data_dir / "admin.json").write_text(json.dumps({
        "password_hash": security.hash_password(ADMIN_PASSWORD),
        "settings": _settings_dict(),
    }))


@pytest.fixture
def lan_on(data_dir):
    network.set_access(True, network.DEFAULT_PORT)


@pytest.fixture
def other_pc(data_dir):
    return new_client(OTHER_PC)


def _code(client) -> str:
    """Open /device on that PC; returns the code it's waiting with."""
    r = client.get("/device")
    assert r.status_code == 200
    req = network.request_for(network.load(), client.cookies.get(network.COOKIE))
    assert req is not None and network.show_code(req.code) in r.text
    return req.code


def _approve_here(client, name="Bar PC", password=ADMIN_PASSWORD):
    _code(client)
    return client.post("/device/approve", data={"name": name, "password": password})


def _audit(data_dir) -> list[dict]:
    f = data_dir / "audit.log"
    return [json.loads(line) for line in f.read_text().splitlines()] if f.exists() else []


class TestWhoIsLocal:
    @pytest.mark.parametrize("host", ["127.0.0.1", "127.0.0.2", "::1", "::ffff:127.0.0.1"])
    def test_this_pc(self, host):
        assert network.is_local(host)

    @pytest.mark.parametrize("host", ["192.168.1.50", "10.0.0.2", "0.0.0.0", "", "testclient", "::ffff:10.0.0.1"])
    def test_not_this_pc(self, host):
        assert not network.is_local(host)


class TestOff:
    def test_off_by_default(self, data_dir):
        assert network.load().enabled is False

    def test_other_pc_blocked(self, other_pc):
        r = other_pc.get("/")
        assert r.status_code == 403 and "Not open to other PCs" in r.text
        assert other_pc.get("/device").status_code == 403
        assert other_pc.get("/admin/login").status_code == 403

    def test_main_pc_unaffected(self, client):
        assert client.get("/").status_code == 200

    def test_turning_off_blocks_at_once(self, admin_set, lan_on, other_pc, admin_client):
        _approve_here(other_pc)
        assert other_pc.get("/").status_code == 200
        admin_client.post("/admin/settings/network", data={"port": "8765"})   # box unticked
        assert other_pc.get("/").status_code == 403


class TestNotApprovedYet:
    def test_sent_to_setup(self, lan_on, other_pc):
        for path in ("/", "/schedule", "/admin", "/admin/login"):
            r = other_pc.get(path)
            assert r.status_code == 303 and r.headers["location"] == "/device", path

    def test_setup_page_shows_a_code_and_sets_a_cookie(self, lan_on, other_pc, data_dir):
        r = other_pc.get("/device")
        assert r.status_code == 200 and "Set up this PC" in r.text
        key = other_pc.cookies.get(network.COOKIE)
        assert key
        # Only a hash of the key is saved.
        assert key not in (data_dir / "network.json").read_text()
        assert "httponly" in r.headers["set-cookie"].lower()

    def test_same_pc_keeps_its_code(self, lan_on, other_pc):
        assert _code(other_pc) == _code(other_pc)
        assert len(network.load().requests) == 1

    def test_no_links_on_setup_page(self, lan_on, other_pc):
        html = other_pc.get("/device").text
        assert 'href="/cash"' not in html and 'href="/admin"' not in html

    def test_clock_refused(self, lan_on, other_pc, make_employee, data_dir):
        make_employee()
        r = other_pc.post("/clock", data={"employee_id": "e1", "role_id": "r1",
                                          "timestamp": to_iso(now_local())[:16]})
        assert r.status_code == 403
        assert not list(data_dir.glob("*/week-*/shifts.json"))

    def test_static_files_open(self, lan_on, other_pc):
        assert other_pc.get("/static/css/tailwind.css").status_code == 200

    def test_status(self, lan_on, other_pc):
        other_pc.get("/device")
        assert other_pc.get("/device/status").json() == {"approved": False}

    def test_main_pc_skips_setup(self, client):
        assert client.get("/device").headers["location"] == "/"


class TestApproveOnThatPC:
    def test_admin_password_approves(self, admin_set, lan_on, other_pc, data_dir):
        r = _approve_here(other_pc, name="  Bar   PC ")
        assert r.status_code == 303 and r.headers["location"].startswith("/?ok=")
        assert other_pc.get("/").status_code == 200
        assert other_pc.get("/device/status").json() == {"approved": True}
        cfg = network.load()
        assert [p.name for p in cfg.pcs] == ["Bar PC"] and cfg.pcs[0].last_ip == OTHER_PC
        assert cfg.requests == []
        entry = _audit(data_dir)[-1]
        assert entry["action"] == "network_pc_approved" and entry["name"] == "Bar PC"

    def test_wrong_password(self, admin_set, lan_on, other_pc):
        r = _approve_here(other_pc, password="nope")
        assert "err=Incorrect" in r.headers["location"]
        assert network.load().pcs == []
        assert other_pc.get("/").headers["location"] == "/device"

    def test_name_needed(self, admin_set, lan_on, other_pc):
        r = _approve_here(other_pc, name="   ")
        assert "err=" in r.headers["location"] and network.load().pcs == []

    def test_before_admin_password_is_set(self, lan_on, other_pc):
        assert "isn't set up yet" in other_pc.get("/device").text
        r = other_pc.post("/device/approve", data={"name": "Bar PC", "password": "x"})
        assert "err=" in r.headers["location"] and network.load().pcs == []

    def test_another_pcs_cookie_doesnt_work(self, admin_set, lan_on, other_pc):
        _approve_here(other_pc)
        stranger = new_client("192.168.1.77")
        stranger.cookies.set(network.COOKIE, "made-up-key")
        assert stranger.get("/").headers["location"] == "/device"


class TestApproveAtMainPC:
    def test_code_approved_from_settings(self, lan_on, other_pc, admin_client, data_dir):
        code = _code(other_pc)
        page = admin_client.get("/admin/settings/network").text
        assert network.show_code(code) in page
        r = admin_client.post("/admin/settings/network/approve",
                              data={"code": network.show_code(code).lower(), "name": "Office"})
        assert "ok=" in r.headers["location"]
        assert other_pc.get("/device/status").json() == {"approved": True}
        assert other_pc.get("/").status_code == 200
        assert "Office" in admin_client.get("/admin/settings/network").text
        assert _audit(data_dir)[-1]["where"] == "at the main PC"

    def test_unknown_code(self, lan_on, admin_client):
        r = admin_client.post("/admin/settings/network/approve", data={"code": "ZZZ999", "name": "X"})
        assert "err=" in r.headers["location"] and network.load().pcs == []

    def test_dismiss(self, lan_on, other_pc, admin_client):
        code = _code(other_pc)
        admin_client.post("/admin/settings/network/dismiss", data={"code": code})
        assert network.load().requests == []

    def test_remove_signs_it_out(self, admin_set, lan_on, other_pc, admin_client, data_dir):
        _approve_here(other_pc)
        pc_id = network.load().pcs[0].id
        r = admin_client.post("/admin/settings/network/remove", data={"pc_id": pc_id})
        assert "ok=" in r.headers["location"]
        assert other_pc.get("/").headers["location"] == "/device"
        assert _audit(data_dir)[-1]["action"] == "network_pc_removed"

    def test_requests_lapse(self, lan_on, other_pc):
        _code(other_pc)
        cfg = network.load()
        cfg.requests[0].created = to_iso(now_local() - network.REQUEST_LIFETIME - timedelta(minutes=1))
        network.save(cfg)
        assert network.waiting(network.load()) == []
        assert network.approve(cfg.requests[0].code, "Late") is None

    def test_waiting_list_is_capped(self, data_dir):
        for i in range(network.MAX_REQUESTS + 5):
            network.ask(f"key-{i}", "10.0.0.9")
        assert len(network.load().requests) == network.MAX_REQUESTS


class TestApprovedPC:
    @pytest.fixture
    def bar_pc(self, admin_set, lan_on, other_pc):
        _approve_here(other_pc)
        return other_pc

    def test_kiosk_and_schedule_open(self, bar_pc):
        assert bar_pc.get("/").status_code == 200
        assert bar_pc.get("/schedule").status_code == 200

    @pytest.mark.parametrize("path", ["/cash", "/cash/count", "/cash/history", "/admin/settings/cash",
                                      "/admin/settings/network"])
    def test_main_pc_only_pages(self, bar_pc, path):
        r = bar_pc.get(path)
        assert r.status_code == 403 and "Main PC only" in r.text

    def test_main_pc_only_posts(self, bar_pc):
        assert bar_pc.post("/cash/count/calc", json={}).status_code == 403
        assert bar_pc.post("/admin/settings/network", data={"enabled": "on", "port": "9000"}).status_code == 403
        assert network.load().port == network.DEFAULT_PORT

    def test_no_cash_link(self, bar_pc, client):
        assert 'href="/cash"' not in bar_pc.get("/").text
        assert 'href="/cash"' in client.get("/").text

    def test_admin_signs_in(self, bar_pc):
        r = bar_pc.post("/admin/login", data={"password": ADMIN_PASSWORD})
        assert r.headers["location"] == "/admin"
        settings = bar_pc.get("/admin/settings")
        assert settings.status_code == 200
        assert "/admin/settings/network" not in settings.text
        assert "set up on the main PC" in settings.text

    def test_clock_in_records_the_pc(self, bar_pc, make_employee, data_dir):
        make_employee()
        r = bar_pc.post("/clock", data={"employee_id": "e1", "role_id": "r1",
                                        "timestamp": to_iso(now_local())[:16]},
                        headers={"sec-fetch-site": "same-origin"})
        assert r.status_code == 303 and "err=" not in r.headers["location"]
        entry = _audit(data_dir)[-1]
        assert entry["action"] == "clock_in" and entry["pc"] == "Bar PC"

    def test_main_pc_actions_have_no_pc(self, client, make_employee, data_dir):
        make_employee()
        client.post("/clock", data={"employee_id": "e1", "role_id": "r1",
                                    "timestamp": to_iso(now_local())[:16]})
        assert "pc" not in _audit(data_dir)[-1]

    def test_last_seen_refreshes_the_cookie(self, bar_pc):
        cfg = network.load()
        cfg.pcs[0].last_seen = to_iso(now_local() - network.TOUCH_EVERY - timedelta(minutes=1))
        network.save(cfg)
        r = bar_pc.get("/")
        assert network.COOKIE in r.headers.get("set-cookie", "")
        assert network.load().pcs[0].last_seen > cfg.pcs[0].last_seen
        # Within TOUCH_EVERY nothing is written.
        assert network.COOKIE not in bar_pc.get("/").headers.get("set-cookie", "")


class TestWrongPasswordLimit:
    @pytest.fixture
    def bar_pc(self, admin_set, lan_on, other_pc):
        _approve_here(other_pc)
        return other_pc

    def test_other_pc_waits_after_five(self, bar_pc):
        for _ in range(security.MAX_FAILURES):
            r = bar_pc.post("/admin/login", data={"password": "wrong"})
            assert "Incorrect" in r.headers["location"]
        r = bar_pc.post("/admin/login", data={"password": ADMIN_PASSWORD})
        assert "Too+many" in r.headers["location"]
        assert bar_pc.get("/admin").headers["location"].startswith("/admin/login")   # not signed in

    def test_manager_tries_count_too(self, bar_pc):
        for _ in range(security.MAX_FAILURES):
            bar_pc.post("/admin/login", data={"role": "manager", "password": "wrong"})
        r = bar_pc.post("/admin/login", data={"role": "manager", "password": "wrong"})
        assert "as=manager" in r.headers["location"] and "Too+many" in r.headers["location"]

    def test_success_clears_the_count(self, bar_pc):
        for _ in range(security.MAX_FAILURES - 1):
            bar_pc.post("/admin/login", data={"password": "wrong"})
        assert bar_pc.post("/admin/login", data={"password": ADMIN_PASSWORD}).headers["location"] == "/admin"
        assert security.wait_seconds(OTHER_PC) == 0

    def test_approving_a_pc_is_limited(self, admin_set, lan_on, other_pc):
        for _ in range(security.MAX_FAILURES):
            _approve_here(other_pc, password="wrong")
        r = _approve_here(other_pc)
        assert "Too+many" in r.headers["location"] and network.load().pcs == []

    def test_main_pc_not_limited(self, admin_client):
        for _ in range(security.MAX_FAILURES + 2):
            admin_client.post("/admin/login", data={"password": "wrong"})
        assert admin_client.post("/admin/login", data={"password": ADMIN_PASSWORD}).headers["location"] == "/admin"

    def test_wait_lapses(self, monkeypatch):
        clock = [1000.0]
        monkeypatch.setattr(security, "time", SimpleNamespace(monotonic=lambda: clock[0]))
        for _ in range(security.MAX_FAILURES):
            security.note_failure("10.0.0.5")
        assert security.wait_seconds("10.0.0.5") == security.FAILURE_WINDOW
        clock[0] += security.FAILURE_WINDOW
        assert security.wait_seconds("10.0.0.5") == 0


class TestSettingsPage:
    def test_save(self, admin_client, data_dir):
        r = admin_client.post("/admin/settings/network", data={"enabled": "on", "port": "9123"})
        assert "ok=" in r.headers["location"]
        cfg = network.load()
        assert cfg.enabled and cfg.port == 9123
        entry = _audit(data_dir)[-1]
        assert (entry["action"], entry["enabled"], entry["port"]) == ("network_settings_saved", True, 9123)

    @pytest.mark.parametrize("port", ["80", "70000", "abc", ""])
    def test_bad_port(self, admin_client, port):
        r = admin_client.post("/admin/settings/network", data={"enabled": "on", "port": port})
        assert "err=" in r.headers["location"] and network.load().enabled is False

    def test_restart_note(self, admin_client, monkeypatch):
        admin_client.post("/admin/settings/network", data={"enabled": "on", "port": "8765"})
        assert "Restart needed" in admin_client.get("/admin/settings/network").text
        monkeypatch.setattr(network, "running", network.Running(lan=True, port=8765))
        page = admin_client.get("/admin/settings/network").text
        assert "Restart needed" not in page
        assert f"http://{network.hostname()}:8765/" in page

    def test_admin_only(self, data_dir, client):
        (data_dir / "admin.json").write_text(json.dumps({
            "password_hash": security.hash_password(ADMIN_PASSWORD),
            "manager_password_hash": security.hash_password("manager-pass"),
            "settings": _settings_dict()}))
        assert client.get("/admin/settings/network").headers["location"].startswith("/admin/login")
        client.post("/admin/login", data={"role": "manager", "password": "manager-pass"})
        assert "err=" in client.get("/admin/settings/network").headers["location"]

    def test_linked_from_settings(self, admin_client):
        assert "/admin/settings/network" in admin_client.get("/admin/settings").text


class TestKioskClock:
    def test_page_carries_the_main_pc_time(self, client):
        html = client.get("/").text
        assert "CLOCK_OFFSET" in html
        assert to_iso(now_local())[:13] in html   # same date and hour


class TestStartup:
    """main.run() with the server itself replaced: which address and port."""

    @pytest.fixture
    def started(self, data_dir, monkeypatch):
        calls = {}
        monkeypatch.setattr(main.singleton, "acquire", lambda: True)
        monkeypatch.setattr(main.backup, "start_daily_backup_thread", lambda: None)
        monkeypatch.setattr(main.cash_backup, "backup_quietly", lambda *_: None)
        monkeypatch.setattr(main.cash_backup, "install_quit_backup", lambda: None)
        monkeypatch.setattr(main, "_open_browser_when_ready", lambda url: None)
        monkeypatch.setattr(main.uvicorn, "run", lambda app, **kw: calls.update(kw))
        return calls

    def test_this_pc_only_by_default(self, started):
        main.run()
        assert started["host"] == "127.0.0.1"
        assert network.running == network.Running(lan=False, port=started["port"])

    def test_on_the_network_at_the_fixed_port(self, started, monkeypatch):
        network.set_access(True, 9234)
        monkeypatch.setattr(main, "_port_is_free", lambda port, host=main.HOST: True)
        main.run()
        assert started["host"] == "0.0.0.0" and started["port"] == 9234
        assert started["proxy_headers"] is False
        assert network.running == network.Running(lan=True, port=9234)

    def test_port_taken_falls_back_to_this_pc(self, started, monkeypatch, capsys):
        network.set_access(True, 9234)
        monkeypatch.setattr(main, "_port_is_free",
                            lambda port, host=main.HOST: host != main.LAN_HOST)
        main.run()
        assert started["host"] == "127.0.0.1"
        assert network.running.lan is False
        assert "in use by another program" in capsys.readouterr().out
