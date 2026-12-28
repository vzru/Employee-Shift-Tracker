"""Other PCs on the network: off by default, HTTPS only, every other PC
approved once at the main PC (never from the PC itself), the Cash tab and
network settings at the main PC only, a wrong-password limit for other PCs,
and the kiosk working from the main PC's clock."""

from __future__ import annotations

import json
from datetime import timedelta
from types import SimpleNamespace

import pytest

from cryptography import x509

from app import main, network, security, tls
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


def _approve(client, name="Bar PC"):
    """Approve that PC as the admin does at the main PC."""
    pc = network.approve(_code(client), name)
    assert pc is not None
    return pc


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
        _approve(other_pc)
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


class TestNoApprovalOnThatPC:
    def test_setup_page_has_no_password_box(self, admin_set, lan_on, other_pc):
        html = other_pc.get("/device").text
        assert "password" not in html.lower() and "<form" not in html
        assert "Admin &gt; Settings &gt; Other PCs" in html

    def test_old_approval_form_refused(self, admin_set, lan_on, other_pc):
        _code(other_pc)
        r = other_pc.post("/device/approve", data={"name": "Bar PC", "password": ADMIN_PASSWORD})
        assert r.status_code == 403 and network.load().pcs == []
        assert other_pc.get("/").headers["location"] == "/device"

    @pytest.mark.parametrize("path", ["/device", "/device/status", "/admin/login", "/clock"])
    def test_pc_not_approved_cant_send_anything(self, admin_set, lan_on, other_pc, path):
        _code(other_pc)
        r = other_pc.post(path, data={"password": ADMIN_PASSWORD})
        assert r.status_code == 403
        assert network.load().pcs == [] and other_pc.get("/admin").headers["location"] == "/device"

    def test_approved_pc_cant_approve_others(self, admin_set, lan_on, other_pc):
        _approve(other_pc)
        newcomer = new_client("192.168.1.77")
        code = _code(newcomer)
        other_pc.post("/admin/login", data={"password": ADMIN_PASSWORD})
        r = other_pc.post("/admin/settings/network/approve", data={"code": code, "name": "Sneaky"})
        assert r.status_code == 403 and "Main PC only" in r.text
        assert [p.name for p in network.load().pcs] == ["Bar PC"]

    def test_another_pcs_cookie_doesnt_work(self, admin_set, lan_on, other_pc):
        _approve(other_pc)
        stranger = new_client("192.168.1.77")
        stranger.cookies.set(network.COOKIE, "made-up-key")
        assert stranger.get("/").headers["location"] == "/device"

    def test_same_address_isnt_enough(self, admin_set, lan_on, other_pc):
        # Another device taking an approved PC's address gets nothing: a PC is
        # known by the secret key in its cookie, not by where it connects from.
        _approve(other_pc)
        impostor = new_client(OTHER_PC)
        assert impostor.get("/").headers["location"] == "/device"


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
        _approve(other_pc)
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
            network.ask(f"key-{i}", f"10.0.0.{i}")
        assert len(network.load().requests) == network.MAX_REQUESTS


class TestApprovedPC:
    @pytest.fixture
    def bar_pc(self, admin_set, lan_on, other_pc):
        _approve(other_pc)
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

    def test_break_from_the_kiosk(self, bar_pc, make_employee, data_dir):
        make_employee()
        now, own = to_iso(now_local())[:16], {"sec-fetch-site": "same-origin"}
        bar_pc.post("/clock", data={"employee_id": "e1", "role_id": "r1", "timestamp": now},
                    headers=own)
        r = bar_pc.post("/break", data={"employee_id": "e1", "minutes": 30, "timestamp": now},
                        headers=own)
        assert "ok=" in r.headers["location"]
        entry = _audit(data_dir)[-1]
        assert entry["action"] == "break_added" and entry["pc"] == "Bar PC"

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
        _approve(other_pc)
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
        monkeypatch.setattr(network, "running", network.Running(port=8766, lan_port=8765))
        page = admin_client.get("/admin/settings/network").text
        assert "Restart needed" not in page
        assert f"https://{network.hostname()}:8765/" in page
        assert "http://" not in page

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
    """main.run() with the servers themselves replaced: what listens where."""

    @pytest.fixture
    def started(self, data_dir, monkeypatch):
        configs = []
        monkeypatch.setattr(main.singleton, "acquire", lambda: True)
        monkeypatch.setattr(main.backup, "start_daily_backup_thread", lambda: None)
        monkeypatch.setattr(main.cash_backup, "backup_quietly", lambda *_: None)
        monkeypatch.setattr(main.cash_backup, "install_quit_backup", lambda: None)
        monkeypatch.setattr(main, "_open_browser_when_ready", lambda url: None)
        monkeypatch.setattr(main, "_serve", configs.extend)
        return configs

    def test_this_pc_only_by_default(self, started):
        main.run()
        [local] = started
        assert (local.host, local.ssl_certfile, local.proxy_headers) == ("127.0.0.1", None, False)
        assert network.running == network.Running(port=local.port)
        assert not network.running.lan

    def test_on_the_network_over_https(self, started, monkeypatch, data_dir):
        network.set_access(True, 9234)
        monkeypatch.setattr(main, "_port_is_free", lambda port, host=main.HOST: True)
        main.run()
        local, lan = started
        # This PC: plain http on the loopback only, as before.
        assert local.host == "127.0.0.1" and local.ssl_certfile is None
        # Other PCs: HTTPS on every network card at the fixed port.
        assert (lan.host, lan.port, lan.proxy_headers, lan.lifespan) == ("0.0.0.0", 9234, False, "off")
        assert lan.ssl_certfile == str(data_dir / "https" / "server.pem")
        assert lan.ssl_keyfile == str(data_dir / "https" / "server-key.pem")
        assert lan.ssl_ciphers == tls.CIPHERS
        assert network.running == network.Running(port=local.port, lan_port=9234)

    def test_network_port_kept_off_this_pcs_listener(self, started, monkeypatch):
        network.set_access(True, main.PREFERRED_PORTS[0])
        monkeypatch.setattr(main, "_port_is_free", lambda port, host=main.HOST: True)
        main.run()
        local, lan = started
        assert lan.port == main.PREFERRED_PORTS[0] and local.port == main.PREFERRED_PORTS[1]

    def test_https_settings_load(self, started, monkeypatch):
        import ssl
        network.set_access(True, 9234)
        monkeypatch.setattr(main, "_port_is_free", lambda port, host=main.HOST: True)
        main.run()
        lan = started[1]
        lan.load()   # builds the TLS context from the files, as uvicorn does
        assert lan.ssl.minimum_version >= ssl.TLSVersion.TLSv1_2

    def test_port_taken_falls_back_to_this_pc(self, started, monkeypatch, capsys):
        network.set_access(True, 9234)
        monkeypatch.setattr(main, "_port_is_free",
                            lambda port, host=main.HOST: host != main.LAN_HOST)
        main.run()
        assert [c.host for c in started] == ["127.0.0.1"]
        assert network.running.lan is False
        assert "in use by another program" in capsys.readouterr().out

    def test_no_certificate_no_network(self, started, monkeypatch, capsys):
        # Never plain http on the network instead.
        network.set_access(True, 9234)
        monkeypatch.setattr(main, "_port_is_free", lambda port, host=main.HOST: True)

        def broken():
            raise OSError("disk full")
        monkeypatch.setattr(tls, "ensure", broken)
        main.run()
        assert [c.host for c in started] == ["127.0.0.1"]
        assert "Couldn't set up the secure connection" in capsys.readouterr().out


# --- Security review (2026-12-05) -------------------------------------------

class TestHostHeader:
    """Only this PC's own names or an IP address: stops DNS rebinding, and a
    malformed Host moving Starlette's request.url (GHSA-86qp-5c8j-p5mr)."""

    @pytest.mark.parametrize("host", ["127.0.0.1:8765", "localhost:8765", "192.168.1.10",
                                      "[::1]:8765", "LOCALHOST"])
    def test_allowed(self, host):
        assert network.host_ok(host)

    def test_own_name_allowed(self):
        name = network.hostname()
        assert network.host_ok(f"{name}:8765") and network.host_ok(f"{name.lower()}.local:8765")
        assert network.host_ok(None)   # HTTP/1.0, not a browser

    @pytest.mark.parametrize("host", ["evil.example", "evil.example:8765", "testserver", "",
                                      "127.0.0.1/static/x?", "127.0.0.1#x", "a b", "[nope]:1"])
    def test_refused(self, host):
        assert not network.host_ok(host)

    def test_rebinding_refused_at_main_pc(self, client):
        r = client.get("/", headers={"host": "attacker.example:8765"})
        assert r.status_code == 400

    def test_forged_host_cant_get_past_the_gate(self, lan_on, other_pc):
        # Before the fix this reached the Cash tab from a PC that wasn't approved.
        for host in ["192.168.1.10:8765/static/x?", "192.168.1.10:8765/device?"]:
            r = other_pc.get("/cash", headers={"host": host})
            assert r.status_code == 400, host


class TestRequestsNoPageSends:
    def test_backslash_path_refused(self, client):
        # A UNC path reaching StaticFiles on Windows leaks the PC's sign-in
        # hash (GHSA-wqp7-x3pw-xc5r).
        for path in ["/static/%5C%5Cattacker%5Cshare%5Cx", "/static/css%5C..%5Cx", "/%5Cx"]:
            assert client.get(path).status_code == 400, path

    @pytest.mark.parametrize("headers", [{"sec-fetch-site": "cross-site"},
                                         {"sec-fetch-site": "same-site"},
                                         {"origin": "http://attacker.example"},
                                         {"origin": "null"}])
    def test_post_from_another_site_refused(self, client, headers):
        r = client.post("/cash/count/calc", json={}, headers=headers)
        assert r.status_code == 403 and "another website" in r.text

    @pytest.mark.parametrize("headers", [{}, {"sec-fetch-site": "same-origin"},
                                         {"sec-fetch-site": "none"},
                                         {"origin": "http://127.0.0.1:8765"}])
    def test_post_from_this_app_allowed(self, client, headers):
        assert client.post("/cash/count/calc", json={}, headers=headers).status_code != 403

    def test_range_header_ignored(self, client):
        r = client.get("/static/css/tailwind.css", headers={"range": "bytes=0-9"})
        assert r.status_code == 200 and len(r.content) > 10

    def test_hardening_headers(self, client, lan_on, other_pc):
        for r in (client.get("/"), other_pc.get("/device"), other_pc.get("/"),
                  client.get("/", headers={"host": "evil.example"})):
            assert r.headers["x-frame-options"] == "DENY"
            assert r.headers["x-content-type-options"] == "nosniff"

    def test_no_api_schema(self, client):
        assert client.get("/openapi.json").status_code == 404


class TestNotApprovedLockedDown:
    def test_only_the_setup_pages_files(self, lan_on, other_pc):
        assert other_pc.get("/static/favicon.ico").status_code == 200
        assert other_pc.get("/static/js/schedule.js").headers["location"] == "/device"

    def test_static_closed_while_off(self, other_pc):
        assert other_pc.get("/static/js/schedule.js").status_code == 403

    def test_certificate_open_to_it(self, lan_on, other_pc, admin_client):
        admin_client.get("/admin/settings/network")      # makes the authority
        assert other_pc.get("/device/certificate").status_code == 200

    def test_one_waiting_code_per_address(self, lan_on, data_dir):
        for _ in range(3):
            new_client(OTHER_PC).get("/device")      # no cookie kept: a new key each time
        new_client("192.168.1.51").get("/device")
        assert sorted(r.ip for r in network.load().requests) == [OTHER_PC, "192.168.1.51"]

    def test_firewall_rule_is_local_network_only(self):
        assert "remoteip=localsubnet" in network.firewall_command(8765)


class TestAdminSessions:
    def test_password_change_signs_other_admins_out(self, admin_client, data_dir):
        other = new_client()
        assert other.post("/admin/login", data={"password": ADMIN_PASSWORD}).headers["location"] == "/admin"
        r = admin_client.post("/admin/password", data={
            "current": ADMIN_PASSWORD, "password": "brand-new-pw", "confirm": "brand-new-pw"})
        assert "ok=" in r.headers["location"]
        assert admin_client.get("/admin").status_code == 200        # the one who changed it stays
        assert other.get("/admin").headers["location"].startswith("/admin/login")

    def test_copied_cookie_dies_with_the_password(self, admin_client):
        stolen = new_client()
        stolen.cookies.update(admin_client.cookies)
        assert stolen.get("/admin").status_code == 200
        security.set_admin_password("changed-elsewhere")
        assert stolen.get("/admin").headers["location"].startswith("/admin/login")


class TestGuessingAcrossAddresses:
    def test_all_other_pcs_share_a_limit(self, monkeypatch):
        for i in range(security.MAX_FAILURES_ALL_PCS // security.MAX_FAILURES):
            for _ in range(security.MAX_FAILURES):
                security.note_failure(f"10.0.0.{i}")
        assert security.wait_seconds("10.0.0.200") > 0

    def test_a_right_password_doesnt_reset_the_shared_count(self):
        for i in range(security.MAX_FAILURES_ALL_PCS):
            security.note_failure(f"10.0.1.{i}")
        security.clear_failures("10.0.1.0")
        assert security.wait_seconds("10.0.1.0") > 0

    def test_wrong_passwords_logged_from_other_pcs(self, admin_set, lan_on, other_pc, data_dir):
        _approve(other_pc)
        other_pc.post("/admin/login", data={"role": "manager", "password": "guess"})
        entry = _audit(data_dir)[-1]
        assert (entry["action"], entry["ip"], entry["signing_in_as"], entry["pc"]) == (
            "wrong_password", OTHER_PC, "manager", "Bar PC")

    def test_not_logged_at_main_pc(self, admin_client, data_dir):
        admin_client.post("/admin/login", data={"password": "guess"})
        assert all(e["action"] != "wrong_password" for e in _audit(data_dir))


# --- HTTPS (2026-12-06) -------------------------------------------------------

class TestHttps:
    def test_other_pc_over_plain_http_refused(self, admin_set, lan_on, other_pc):
        _approve(other_pc)
        plain = new_client(OTHER_PC, scheme="http")
        plain.cookies.update(other_pc.cookies)
        r = plain.get("/")
        assert r.status_code == 400 and "https://" in r.text

    def test_cookies_secure_for_other_pcs(self, admin_set, lan_on, other_pc):
        assert "; secure" in other_pc.get("/device").headers["set-cookie"].lower()
        _approve(other_pc)
        r = other_pc.post("/admin/login", data={"password": ADMIN_PASSWORD})
        cookie = r.headers["set-cookie"].lower()
        assert cookie.startswith("session=") and "; secure" in cookie and "httponly" in cookie

    def test_main_pc_cookies_unchanged(self, admin_set, client):
        # Plain http on 127.0.0.1 can't keep a Secure cookie.
        r = client.post("/admin/login", data={"password": ADMIN_PASSWORD})
        assert "secure" not in r.headers["set-cookie"].lower()

    def test_settings_show_the_certificate(self, admin_client):
        admin_client.post("/admin/settings/network", data={"enabled": "on", "port": "8765"})
        page = admin_client.get("/admin/settings/network").text
        assert tls.thumbprint(tls.ca_cert()) in page
        assert f"https://{network.hostname()}:8765/" in page and "http://" not in page

    def test_no_certificate_while_off(self, admin_client):
        page = admin_client.get("/admin/settings/network").text
        assert "thumbprint" not in page.lower() and not tls.has_ca()
        assert admin_client.get("/device/certificate").status_code == 404

    def test_certificate_download(self, lan_on, admin_client):
        admin_client.get("/admin/settings/network")
        r = admin_client.get("/device/certificate")
        assert r.status_code == 200 and r.headers["content-type"] == "application/pkix-cert"
        assert tls.DOWNLOAD_NAME in r.headers["content-disposition"]
        assert x509.load_der_x509_certificate(r.content) == tls.ca_cert()
        assert b"PRIVATE" not in r.content

    def test_setup_page_explains_the_certificate(self, lan_on, other_pc):
        html = other_pc.get("/device").text
        assert 'href="/device/certificate"' in html
        assert "Trusted Root Certification Authorities" in html and "Thumbprint" in html
