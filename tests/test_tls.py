"""HTTPS for other PCs (app/tls.py): the main PC's own certificate authority,
limited to its own names and private addresses, the server certificate made
from it, and real TLS connections checked the way a browser checks them."""

from __future__ import annotations

import hashlib
import ipaddress
import socket
import ssl
import threading
import time
from datetime import timedelta

import pytest
import uvicorn
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import ExtendedKeyUsageOID
from cryptography.x509.verification import PolicyBuilder, Store, VerificationError

from app import network, tls

NAME = "frontdesk"
IP = "192.168.50.201"


@pytest.fixture
def pc(data_dir, monkeypatch):
    """This PC as the tests see it: a fixed name and address (change
    ``pc.names`` / ``pc.ips`` to move it)."""
    state = type("PC", (), {})()
    state.names = {"localhost", NAME, NAME + ".local"}
    state.ips = [IP]
    monkeypatch.setattr(network, "own_names", lambda: frozenset(state.names))
    monkeypatch.setattr(network, "hostname", lambda: NAME.upper())
    monkeypatch.setattr(network, "lan_ips", lambda: list(state.ips))
    return state


def _server_cert() -> x509.Certificate:
    cert_file, _ = tls.ensure()
    return x509.load_pem_x509_certificate(cert_file.read_bytes())


def _hosts(cert: x509.Certificate) -> set[str]:
    san = cert.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
    return (set(san.get_values_for_type(x509.DNSName))
            | {str(i) for i in san.get_values_for_type(x509.IPAddress)})


def _verify(cert: x509.Certificate, host: str) -> None:
    """Check ``cert`` for ``host`` against the authority alone, as a browser
    that installed it would (raises VerificationError if not)."""
    try:
        subject = x509.IPAddress(ipaddress.ip_address(host))
    except ValueError:
        subject = x509.DNSName(host)
    verifier = PolicyBuilder().store(Store([tls.ca_cert()])).build_server_verifier(subject)
    verifier.verify(cert, [])


def _forged(hosts: list[str]) -> tuple[x509.Certificate, ec.EllipticCurvePrivateKey]:
    """A certificate for other sites, signed with the authority's own key:
    what someone who copied that key could make."""
    ca = tls.ca_cert()
    ca_key = serialization.load_pem_private_key(
        (tls.paths.https_dir() / "ca-key.pem").read_bytes(), password=None)
    key = ec.generate_private_key(ec.SECP256R1())
    sans = []
    for h in hosts:
        try:
            sans.append(x509.IPAddress(ipaddress.ip_address(h)))
        except ValueError:
            sans.append(x509.DNSName(h))
    now = tls._now()
    cert = (x509.CertificateBuilder()
            .subject_name(x509.Name([]))
            .issuer_name(ca.subject)
            .public_key(key.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(now - timedelta(days=1))
            .not_valid_after(now + timedelta(days=30))
            .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
            .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), critical=False)
            .add_extension(x509.SubjectAlternativeName(sans), critical=True)
            .add_extension(x509.AuthorityKeyIdentifier.from_issuer_public_key(ca.public_key()),
                           critical=False)
            .sign(ca_key, hashes.SHA256()))
    return cert, key


class TestAuthority:
    def test_made_once(self, pc, data_dir):
        first = tls.ensure_ca()
        assert tls.ensure_ca().serial_number == first.serial_number
        assert (data_dir / "https" / "ca.pem").exists() and (data_dir / "https" / "ca-key.pem").exists()

    def test_can_only_vouch_for_this_pc(self, pc):
        ca = tls.ensure_ca()
        nc = ca.extensions.get_extension_for_class(x509.NameConstraints)
        assert nc.critical
        assert {s.value for s in nc.value.permitted_subtrees} == {
            NAME, NAME + ".local", ipaddress.ip_network("10.0.0.0/8"),
            ipaddress.ip_network("172.16.0.0/12"), ipaddress.ip_network("192.168.0.0/16")}

    def test_is_an_authority_for_one_level(self, pc):
        ca = tls.ensure_ca()
        bc = ca.extensions.get_extension_for_class(x509.BasicConstraints).value
        assert bc.ca and bc.path_length == 0
        assert ca.extensions.get_extension_for_class(x509.KeyUsage).value.key_cert_sign
        assert ca.subject.rfc4514_string().startswith(f"O=Employee Shift Tracker,CN=Shift Tracker on {NAME.upper()}")

    def test_names_stay_constrained_without_a_usable_name(self, pc):
        pc.names = {"localhost", "bad_name"}
        nc = tls.ensure_ca().extensions.get_extension_for_class(x509.NameConstraints).value
        assert [s.value for s in nc.permitted_subtrees if isinstance(s, x509.DNSName)] == ["invalid"]

    def test_thumbprint_as_windows_shows_it(self, pc):
        ca = tls.ensure_ca()
        sha1 = hashlib.sha1(ca.public_bytes(serialization.Encoding.DER)).hexdigest().upper()
        shown = tls.thumbprint(ca)
        assert shown.replace(" ", "") == sha1 and len(shown.split()) == 5

    def test_remade_near_its_end(self, pc, monkeypatch):
        first = tls.ensure_ca()
        later = first.not_valid_after_utc - timedelta(days=30)
        monkeypatch.setattr(tls, "_now", lambda: later)
        assert tls.ensure_ca().serial_number != first.serial_number


class TestServerCertificate:
    def test_names_and_addresses(self, pc):
        cert = _server_cert()
        assert _hosts(cert) == {NAME, NAME + ".local", IP}
        cert.verify_directly_issued_by(tls.ca_cert())
        assert not cert.extensions.get_extension_for_class(x509.BasicConstraints).value.ca
        eku = cert.extensions.get_extension_for_class(x509.ExtendedKeyUsage).value
        assert list(eku) == [ExtendedKeyUsageOID.SERVER_AUTH]

    def test_kept_while_nothing_changes(self, pc):
        assert _server_cert().serial_number == _server_cert().serial_number

    def test_remade_when_the_address_changes(self, pc):
        first, ca = _server_cert(), tls.ca_cert()
        pc.ips = ["192.168.0.40"]
        second = _server_cert()
        assert second.serial_number != first.serial_number
        assert IP not in _hosts(second) and "192.168.0.40" in _hosts(second)
        assert tls.ca_cert().serial_number == ca.serial_number   # no reinstalling on other PCs

    def test_public_addresses_left_out(self, pc):
        pc.ips = [IP, "8.8.8.8", "100.64.1.2"]
        assert _hosts(_server_cert()) == {NAME, NAME + ".local", IP}
        assert tls.addresses(8765) == [f"https://{NAME.upper()}:8765/", f"https://{IP}:8765/"]

    def test_new_name_the_authority_cant_vouch_for(self, pc, monkeypatch):
        # The PC was renamed after the authority was made: its address still works.
        tls.ensure_ca()
        pc.names = {"localhost", "renamed"}
        monkeypatch.setattr(network, "hostname", lambda: "RENAMED")
        assert _hosts(_server_cert()) == {IP}
        assert tls.addresses(8765) == [f"https://{IP}:8765/"]

    def test_renewed_near_its_end(self, pc, monkeypatch):
        first = _server_cert()
        later = first.not_valid_after_utc - timedelta(days=30)
        monkeypatch.setattr(tls, "_now", lambda: later)
        assert _server_cert().serial_number != first.serial_number

    def test_damaged_file_remade(self, pc, data_dir):
        _server_cert()
        (data_dir / "https" / "server.pem").write_text("not a certificate")
        assert _hosts(_server_cert()) == {NAME, NAME + ".local", IP}

    def test_key_must_match(self, pc, data_dir):
        first = _server_cert()
        other = ec.generate_private_key(ec.SECP256R1())
        (data_dir / "https" / "server-key.pem").write_bytes(tls._key_pem(other))
        assert _server_cert().serial_number != first.serial_number

    def test_nothing_to_name(self, pc):
        pc.names, pc.ips = {"localhost"}, []
        with pytest.raises(RuntimeError):
            tls.ensure()


class TestCheckedLikeABrowser:
    def test_good_for_this_pcs_name_and_address(self, pc):
        cert = _server_cert()
        for host in (NAME, NAME + ".local", IP):
            _verify(cert, host)

    def test_not_good_for_another_address(self, pc):
        with pytest.raises(VerificationError):
            _verify(_server_cert(), "192.168.50.202")

    @pytest.mark.parametrize("host", ["bank.example", "www.google.com", "8.8.8.8"])
    def test_authority_cant_vouch_for_other_sites(self, pc, host):
        # Even with the authority's key, a certificate for any other site fails.
        tls.ensure()
        cert, _ = _forged([host])
        with pytest.raises(VerificationError):
            _verify(cert, host)


# --- Real TLS -----------------------------------------------------------------
#
# Handshakes run in memory, between the server settings main.run() gives
# uvicorn and a client that trusts only this PC's authority (what a browser
# on another PC does once the certificate is installed). Not over a socket:
# security software that scans secure connections (Norton does, even on
# 127.0.0.1) would answer with its own certificate instead.

@pytest.fixture
def lan_config(pc, data_dir, monkeypatch):
    """The network listener's uvicorn settings, as main.run() makes them."""
    from app import main
    configs = []
    monkeypatch.setattr(main.singleton, "acquire", lambda: True)
    monkeypatch.setattr(main.backup, "start_daily_backup_thread", lambda: None)
    monkeypatch.setattr(main.cash_backup, "backup_quietly", lambda *_: None)
    monkeypatch.setattr(main.cash_backup, "install_quit_backup", lambda: None)
    monkeypatch.setattr(main, "_open_browser_when_ready", lambda url: None)
    monkeypatch.setattr(main, "_port_is_free", lambda port, host=main.HOST: True)
    monkeypatch.setattr(main, "_serve", configs.extend)
    monkeypatch.setattr(network, "running", None)
    network.set_access(True, 9234)
    main.run()
    config = configs[1]
    assert config.host == "0.0.0.0" and config.ssl_certfile
    config.load()
    return config


def _client_context() -> ssl.SSLContext:
    ctx = ssl.create_default_context(cafile=str(tls.paths.https_dir() / "ca.pem"))
    assert ctx.check_hostname and ctx.verify_mode == ssl.CERT_REQUIRED
    return ctx


def _handshake(server_ctx: ssl.SSLContext, client_ctx: ssl.SSLContext, server_name: str) -> ssl.SSLObject:
    """A TLS handshake between two contexts in memory; raises what either
    side raises. Returns the client's end."""
    c_in, c_out, s_in, s_out = ssl.MemoryBIO(), ssl.MemoryBIO(), ssl.MemoryBIO(), ssl.MemoryBIO()
    client = client_ctx.wrap_bio(c_in, c_out, server_hostname=server_name)
    server = server_ctx.wrap_bio(s_in, s_out, server_side=True)
    done = {"client": False, "server": False}
    for _ in range(10):
        for side, obj, out, peer_in in (("client", client, c_out, s_in), ("server", server, s_out, c_in)):
            if not done[side]:
                try:
                    obj.do_handshake()
                    done[side] = True
                except ssl.SSLWantReadError:
                    pass
            peer_in.write(out.read())
        if all(done.values()):
            return client
    raise AssertionError("handshake didn't finish")


class TestRealTls:
    def test_this_pcs_name_and_address_check_out(self, lan_config):
        for host in (NAME, NAME + ".local", IP):
            client = _handshake(lan_config.ssl, _client_context(), host)
            assert client.version() == "TLSv1.3"
            assert x509.load_der_x509_certificate(client.getpeercert(binary_form=True)) == _server_cert()

    def test_tls_1_2_with_good_ciphers(self, lan_config):
        ctx = _client_context()
        ctx.maximum_version = ssl.TLSVersion.TLSv1_2
        client = _handshake(lan_config.ssl, ctx, NAME)
        assert client.version() == "TLSv1.2" and client.cipher()[0].startswith("ECDHE-")

    def test_old_ciphers_refused(self, lan_config):
        ctx = _client_context()
        ctx.maximum_version = ssl.TLSVersion.TLSv1_2
        ctx.set_ciphers("AES128-SHA:AES256-SHA:AES128-SHA256")   # no forward secrecy
        with pytest.raises(ssl.SSLError):
            _handshake(lan_config.ssl, ctx, NAME)

    def test_old_tls_versions_refused(self, lan_config):
        assert lan_config.ssl.minimum_version >= ssl.TLSVersion.TLSv1_2

    def test_another_name_refused(self, lan_config):
        with pytest.raises(ssl.SSLCertVerificationError):
            _handshake(lan_config.ssl, _client_context(), "192.168.50.202")

    def test_untrusted_until_installed(self, lan_config):
        # Windows' own list of authorities: the browser warns until it's added.
        with pytest.raises(ssl.SSLCertVerificationError):
            _handshake(lan_config.ssl, ssl.create_default_context(), NAME)

    def test_forged_certificate_refused(self, pc, tmp_path):
        # A server showing a certificate for another site signed with this
        # PC's authority: a client trusting the authority still refuses it,
        # because of the name constraint.
        tls.ensure()
        cert, key = _forged(["bank.example"])
        cert_file, key_file = tmp_path / "forged.pem", tmp_path / "forged-key.pem"
        cert_file.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
        key_file.write_bytes(tls._key_pem(key))
        server_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        server_ctx.load_cert_chain(str(cert_file), str(key_file))
        with pytest.raises(ssl.SSLCertVerificationError) as err:
            _handshake(server_ctx, _client_context(), "bank.example")
        assert "subtree" in err.value.verify_message


class TestServedOverHttps:
    """uvicorn with those settings, on 127.0.0.1 (no firewall question)."""

    @pytest.fixture
    def port(self, lan_config):
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            free = s.getsockname()[1]
        lan_config.host, lan_config.port = "127.0.0.1", free
        server = uvicorn.Server(lan_config)
        thread = threading.Thread(target=server.run, daemon=True)
        thread.start()
        deadline = time.monotonic() + 10
        while not server.started and time.monotonic() < deadline:
            time.sleep(0.05)
        assert server.started
        yield free
        server.should_exit = True
        thread.join(10)

    def test_page_comes_back(self, port):
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        ctx.check_hostname, ctx.verify_mode = False, ssl.CERT_NONE   # checked above, in memory
        with ctx.wrap_socket(socket.create_connection(("127.0.0.1", port), timeout=5),
                             server_hostname=NAME) as s:
            s.sendall(b"GET /static/favicon.ico HTTP/1.1\r\nHost: 127.0.0.1\r\nConnection: close\r\n\r\n")
            assert s.recv(64).startswith(b"HTTP/1.1 200")

    def test_plain_http_gets_no_page(self, port):
        with socket.create_connection(("127.0.0.1", port), timeout=5) as s:
            s.sendall(b"GET / HTTP/1.1\r\nHost: 127.0.0.1\r\n\r\n")
            try:
                reply = s.recv(4096)
            except OSError:
                reply = b""
        assert not reply.startswith(b"HTTP/")
