"""Announcing the Shift Tracker on the network, with the network itself
replaced: nothing here sends a packet."""

from __future__ import annotations

import asyncio
import html
import threading

import pytest
import zeroconf.asyncio
from zeroconf import IPVersion

from app import autoclose, bonjour, main, network, tls

LAN_IPS = ["192.168.1.20", "10.0.0.5"]


@pytest.fixture
def pc(data_dir, monkeypatch):
    """This PC, called MAIN-PC, with a certificate and three addresses,
    one of them public."""
    monkeypatch.setattr(network, "running", None)
    rename(monkeypatch, "MAIN-PC")
    monkeypatch.setattr(network, "lan_ips", lambda: ["203.0.113.7", *LAN_IPS])
    tls.ensure()
    return data_dir


def rename(monkeypatch, name: str) -> None:
    monkeypatch.setattr(network, "hostname", lambda: name)
    monkeypatch.setattr(network, "own_names",
                        lambda: frozenset({"localhost", name.lower(), name.lower() + ".local"}))


class TestNotice:
    def test_what_it_says(self, pc):
        got = bonjour.notice(8765)
        assert got == bonjour.Notice(
            name="Shift Tracker on MAIN-PC", host="main-pc.local.", port=8765,
            ips=tuple(LAN_IPS), ca=tls.sha256_fingerprint(tls.ca_cert()).replace(" ", "")[:16])
        assert len(got.ca) == 16

    def test_a_renamed_pc_goes_by_address(self, pc, monkeypatch):
        rename(monkeypatch, "FRONT-DESK")
        got = bonjour.notice(8765)
        assert (got.name, got.host, got.ips) == ("Shift Tracker on FRONT-DESK", None, tuple(LAN_IPS))
        # The server's certificate doesn't carry the new name either.
        tls.ensure()
        assert tls._hosts_in(tls._load_cert(tls._server_file())) == set(LAN_IPS)

    def test_a_long_name_fits(self, pc, monkeypatch):
        rename(monkeypatch, "é" * 60)
        name = bonjour.notice(8765).name
        assert len(name.encode()) <= 63 and name.startswith("Shift Tracker on é")

    def test_nothing_to_say(self, pc, monkeypatch):
        monkeypatch.setattr(network, "lan_ips", lambda: ["203.0.113.7"])
        assert bonjour.notice(8765) is None

    def test_never_makes_a_certificate(self, data_dir):
        assert bonjour.notice(8765) is None and not tls.has_ca()


class FakeZeroconf:
    made: list["FakeZeroconf"] = []
    fail = False

    def __init__(self, interfaces, ip_version):
        self.interfaces, self.ip_version = interfaces, ip_version
        self.service, self.announced, self.closed = None, False, False
        FakeZeroconf.made.append(self)

    async def async_register_service(self, info):
        if FakeZeroconf.fail:
            raise OSError("no network")
        self.service = info

        async def announce():
            self.announced = True
        return announce()

    async def async_close(self):
        self.closed = True


@pytest.fixture
def fake(pc, monkeypatch):
    monkeypatch.setattr(zeroconf.asyncio, "AsyncZeroconf", FakeZeroconf)
    monkeypatch.setattr(FakeZeroconf, "made", [])
    monkeypatch.setattr(FakeZeroconf, "fail", False)
    monkeypatch.setattr(bonjour, "CHECK_SECONDS", 0.01)
    return FakeZeroconf


def run_until(*steps) -> None:
    """Announce until each step, a (done, then) pair, has come true."""
    async def run():
        task = asyncio.create_task(bonjour.run(8765))
        async with asyncio.timeout(10):
            for done, then in steps:
                while not done():
                    await asyncio.sleep(0.01)
                then()
            await asyncio.sleep(0.1)        # several more checks
        assert not task.done()
        task.cancel()
        await asyncio.wait([task])
        assert task.cancelled()
    asyncio.run(run())


def nothing():
    pass


class TestAnnouncing:
    def test_until_stopped(self, fake):
        run_until((lambda: fake.made and fake.made[0].announced, nothing))
        [only] = fake.made              # once, not at every check
        assert only.closed
        assert (only.interfaces, only.ip_version) == (LAN_IPS, IPVersion.V4Only)
        info = only.service
        assert info.type == "_shifttracker._tcp.local."
        assert info.name == "Shift Tracker on MAIN-PC._shifttracker._tcp.local."
        assert (info.server, info.port, info.parsed_addresses()) == ("main-pc.local.", 8765, LAN_IPS)
        assert info.decoded_properties == {"api": "1", "ca": bonjour.notice(8765).ca}

    def test_without_a_name_the_certificate_has(self, fake, monkeypatch):
        rename(monkeypatch, "FRONT-DESK")
        run_until((lambda: fake.made and fake.made[0].announced, nothing))
        info = fake.made[0].service
        info.set_server_if_missing()    # as registering it does
        assert info.server == info.name and info.parsed_addresses() == LAN_IPS

    def test_again_when_the_addresses_change(self, fake, monkeypatch):
        def move():
            monkeypatch.setattr(network, "lan_ips", lambda: ["192.168.7.7"])

        def unplug():
            monkeypatch.setattr(network, "lan_ips", lambda: [])
        run_until((lambda: fake.made and fake.made[0].announced, move),
                  (lambda: len(fake.made) == 2 and fake.made[1].announced, unplug),
                  (lambda: fake.made[1].closed, nothing))
        first, second = fake.made
        assert first.closed and second.service.parsed_addresses() == ["192.168.7.7"]

    def test_a_failure_is_said_once_and_tried_again(self, fake, monkeypatch, capsys):
        monkeypatch.setattr(fake, "fail", True)
        run_until((lambda: len(fake.made) >= 3, lambda: monkeypatch.setattr(fake, "fail", False)),
                  (lambda: fake.made[-1].announced, nothing))
        assert all(z.closed for z in fake.made)
        out = capsys.readouterr().out
        assert out.count("can't find this PC by itself (no network)") == 1


class TestWithTheServers:
    @pytest.mark.parametrize("lan_port", [8765, None])
    def test_only_while_other_pcs_can_connect(self, monkeypatch, lan_port):
        """main._serve starts it when the app listens on the network, and
        stops it with the servers."""
        events, ticked = [], threading.Event()

        async def announce(port):
            events.append(port)
            try:
                await asyncio.sleep(60)
            finally:
                await asyncio.sleep(0.01)       # saying goodbye takes a moment
                events.append("goodbye")

        async def tick():
            ticked.set()

        class Server:
            def __init__(self, config):
                pass

            async def serve(self):
                while not ticked.is_set():
                    await asyncio.sleep(0.01)
                events.append("served")

        class Config:
            def setup_event_loop(self):
                pass
        monkeypatch.setattr(network, "running", network.Running(port=8766, lan_port=lan_port))
        monkeypatch.setattr(bonjour, "run", announce)
        monkeypatch.setattr(autoclose, "sweep_tick", tick)
        monkeypatch.setattr(main.uvicorn, "Server", Server)
        main._serve([Config()])
        assert events == ([8765, "served", "goodbye"] if lan_port else ["served"])


def test_the_firewall_rule_is_on_the_page(admin_client):
    rule = network.mdns_firewall_command()
    assert "protocol=UDP localport=5353" in rule
    assert "profile=private" in rule and "remoteip=localsubnet" in rule
    admin_client.post("/admin/settings/network", data={"enabled": "on", "port": "8765"})
    page = html.unescape(admin_client.get("/admin/settings/network").text)
    assert rule in page and network.firewall_command(8765) in page
