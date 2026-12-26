"""
HTTPS for other PCs on the network (see app/network.py).

Other PCs reach the main PC over the business's network, so everything they
send (passwords, pages, the key that says the PC was approved) has to be
encrypted, and their browser has to know it's really the main PC answering.
For that the main PC makes its own small certificate authority, once, and
from it the certificate its server shows. Each other PC installs the
authority's certificate once (Trusted Root Certification Authorities, for
the current user); from then on its browser checks every connection.

The authority may only vouch for this PC's own names and for private network
addresses (10.x, 172.16-31.x, 192.168.x), a name constraint browsers enforce.
So even if its key were copied off this PC, it couldn't be used to pose as a
bank or any other website on the PCs that installed it.

This PC itself keeps using plain http on 127.0.0.1, which never leaves the
PC (see main.run()).

``data/https/`` (the daily backup leaves it out: it holds private keys)::

    ca.pem, ca-key.pem          the authority: made once, good for 10 years
    server.pem, server-key.pem  remade at start-up when this PC's names or
                                addresses change, or it's near its end date
"""

from __future__ import annotations

import ipaddress
import os
import re
import tempfile
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Optional

from cryptography import x509
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

from . import network, paths, storage

CA_LIFETIME = timedelta(days=3650)
# Under Apple's 825-day cap for any certificate; Chrome and Edge have no cap
# for an authority installed by hand.
SERVER_LIFETIME = timedelta(days=820)
# Start-up remakes a certificate this close to its end date.
RENEW_WITHIN = timedelta(days=60)
PRIVATE_NETWORKS = tuple(ipaddress.ip_network(n)
                         for n in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16"))
# TLS 1.2 ciphers with forward secrecy only (TLS 1.3 has its own, all
# strong). Python already refuses anything older than TLS 1.2.
CIPHERS = "ECDHE+AESGCM:ECDHE+CHACHA20"
DOWNLOAD_NAME = "ShiftTracker-certificate.cer"
ORGANIZATION = "Employee Shift Tracker"
# A DNS name, lower case, as a certificate can carry it.
_DNS_NAME = re.compile(r"^(?!-)[a-z0-9-]{1,63}(?<!-)(\.(?!-)[a-z0-9-]{1,63}(?<!-))*$")
# Stands in when none of this PC's names can go in a certificate, so DNS
# names stay constrained: a name constraint without any DNS entry would
# leave every DNS name open.
_NO_NAME = "invalid"

_lock = threading.Lock()


def _ca_file() -> Path:
    return paths.https_dir() / "ca.pem"


def _ca_key_file() -> Path:
    return paths.https_dir() / "ca-key.pem"


def _server_file() -> Path:
    return paths.https_dir() / "server.pem"


def _server_key_file() -> Path:
    return paths.https_dir() / "server-key.pem"


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _write(path: Path, data: bytes) -> None:
    """Write a file whole or not at all (temp file, then replace)."""
    storage.ensure_dir(path.parent)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=path.name + ".", suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _key_pem(key: ec.EllipticCurvePrivateKey) -> bytes:
    return key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                             serialization.NoEncryption())


def _load_cert(path: Path) -> x509.Certificate:
    return x509.load_pem_x509_certificate(path.read_bytes())


# --- What the certificate names ----------------------------------------------

def private(ip: str) -> bool:
    try:
        addr = ipaddress.ip_address(ip)
    except ValueError:
        return False
    return any(addr in net for net in PRIVATE_NETWORKS)


def wanted_names() -> list[str]:
    """This PC's names that can go in a certificate, lower case."""
    return sorted(n.rstrip(".") for n in network.own_names()
                  if n != "localhost" and _DNS_NAME.match(n.rstrip(".")))


def wanted_ips() -> list[str]:
    """This PC's private network addresses (a certificate from the
    authority can't carry any other kind)."""
    return [ip for ip in network.lan_ips() if private(ip)]


def _permitted_names(ca: x509.Certificate) -> list[str]:
    nc = ca.extensions.get_extension_for_class(x509.NameConstraints).value
    return [s.value for s in nc.permitted_subtrees or [] if isinstance(s, x509.DNSName)]


def _permits(ca: x509.Certificate, name: str) -> bool:
    return any(name == base or name.endswith("." + base) for base in _permitted_names(ca))


# --- The authority -----------------------------------------------------------

def has_ca() -> bool:
    return _ca_file().exists() and _ca_key_file().exists()


def ca_cert() -> Optional[x509.Certificate]:
    return _load_cert(_ca_file()) if has_ca() else None


def ensure_ca() -> x509.Certificate:
    """The authority, made the first time (or near its end date)."""
    with _lock:
        return _ensure_ca()


def _ensure_ca() -> x509.Certificate:
    if has_ca():
        ca = _load_cert(_ca_file())
        if ca.not_valid_after_utc - _now() > RENEW_WITHIN:
            return ca
    return _make_ca()


def _make_ca() -> x509.Certificate:
    key = ec.generate_private_key(ec.SECP256R1())
    now = _now()
    subject = x509.Name([
        x509.NameAttribute(NameOID.COMMON_NAME, f"Shift Tracker on {network.hostname()}"[:64]),
        x509.NameAttribute(NameOID.ORGANIZATION_NAME, ORGANIZATION),
    ])
    permitted = ([x509.DNSName(n) for n in (wanted_names() or [_NO_NAME])]
                 + [x509.IPAddress(net) for net in PRIVATE_NETWORKS])
    cert = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(subject)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(days=1))
        .not_valid_after(now + CA_LIFETIME)
        .add_extension(x509.BasicConstraints(ca=True, path_length=0), critical=True)
        .add_extension(x509.KeyUsage(
            digital_signature=False, content_commitment=False, key_encipherment=False,
            data_encipherment=False, key_agreement=False, key_cert_sign=True, crl_sign=True,
            encipher_only=False, decipher_only=False), critical=True)
        .add_extension(x509.NameConstraints(permitted_subtrees=permitted, excluded_subtrees=None),
                       critical=True)
        .add_extension(x509.SubjectKeyIdentifier.from_public_key(key.public_key()), critical=False)
        .sign(key, hashes.SHA256())
    )
    _write(_ca_key_file(), _key_pem(key))
    _write(_ca_file(), cert.public_bytes(serialization.Encoding.PEM))
    return cert


def ca_der() -> bytes:
    """The authority's certificate as Windows opens it (a .cer file)."""
    return _load_cert(_ca_file()).public_bytes(serialization.Encoding.DER)


def _in_groups(digest: bytes) -> str:
    h = digest.hex().upper()
    return " ".join(h[i:i + 8] for i in range(0, len(h), 8))


def thumbprint(cert: x509.Certificate) -> str:
    """The SHA-1 thumbprint as Windows shows it when installing the
    certificate, in groups of eight."""
    return _in_groups(cert.fingerprint(hashes.SHA1()))


def sha256_fingerprint(cert: x509.Certificate) -> str:
    """The SHA-256 of the certificate's DER bytes, in groups of eight, as
    the Apple app shows it when it's set up."""
    return _in_groups(cert.fingerprint(hashes.SHA256()))


# --- The server's certificate ------------------------------------------------

def ensure() -> tuple[Path, Path]:
    """The server's certificate and key files for this PC's current names
    and addresses, made or remade as needed."""
    with _lock:
        ca = _ensure_ca()
        names = [n for n in wanted_names() if _permits(ca, n)]
        ips = wanted_ips()
        if not names and not ips:
            raise RuntimeError("this PC has no network name or address to put in the certificate")
        if not _server_fits(ca, names, ips):
            _make_server(ca, names, ips)
        return _server_file(), _server_key_file()


def _server_fits(ca: x509.Certificate, names: list[str], ips: list[str]) -> bool:
    if not (_server_file().exists() and _server_key_file().exists()):
        return False
    try:
        cert = _load_cert(_server_file())
        key = serialization.load_pem_private_key(_server_key_file().read_bytes(), password=None)
        cert.verify_directly_issued_by(ca)
    except (ValueError, TypeError, InvalidSignature):
        return False
    pub = serialization.PublicFormat.SubjectPublicKeyInfo
    if (cert.public_key().public_bytes(serialization.Encoding.DER, pub)
            != key.public_key().public_bytes(serialization.Encoding.DER, pub)):
        return False
    if cert.not_valid_after_utc - _now() <= RENEW_WITHIN:
        return False
    return _hosts_in(cert) == set(names) | set(ips)


def _hosts_in(cert: x509.Certificate) -> set[str]:
    try:
        san = cert.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
    except x509.ExtensionNotFound:
        return set()
    return (set(san.get_values_for_type(x509.DNSName))
            | {str(ip) for ip in san.get_values_for_type(x509.IPAddress)})


def _make_server(ca: x509.Certificate, names: list[str], ips: list[str]) -> None:
    ca_key = serialization.load_pem_private_key(_ca_key_file().read_bytes(), password=None)
    key = ec.generate_private_key(ec.SECP256R1())
    now = _now()
    cert = (
        x509.CertificateBuilder()
        # No common name: browsers go by the names below only.
        .subject_name(x509.Name([x509.NameAttribute(NameOID.ORGANIZATION_NAME, ORGANIZATION)]))
        .issuer_name(ca.subject)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(days=1))
        .not_valid_after(min(now + SERVER_LIFETIME, ca.not_valid_after_utc))
        .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
        .add_extension(x509.KeyUsage(
            digital_signature=True, content_commitment=False, key_encipherment=False,
            data_encipherment=False, key_agreement=False, key_cert_sign=False, crl_sign=False,
            encipher_only=False, decipher_only=False), critical=True)
        .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), critical=False)
        .add_extension(x509.SubjectAlternativeName(
            [x509.DNSName(n) for n in names] + [x509.IPAddress(ipaddress.ip_address(i)) for i in ips]),
            critical=False)
        .add_extension(x509.SubjectKeyIdentifier.from_public_key(key.public_key()), critical=False)
        .add_extension(x509.AuthorityKeyIdentifier.from_issuer_public_key(ca.public_key()),
                       critical=False)
        .sign(ca_key, hashes.SHA256())
    )
    _write(_server_key_file(), _key_pem(key))
    _write(_server_file(), cert.public_bytes(serialization.Encoding.PEM))


# --- Addresses for other PCs -------------------------------------------------

def addresses(port: int) -> list[str]:
    """What to type on another PC: this PC's name first (when the
    authority can vouch for it), then its private network addresses."""
    ca = ca_cert()
    name = network.hostname()
    lowered = name.lower()
    usable = _permits(ca, lowered) if ca is not None else lowered in wanted_names()
    hosts = ([name] if usable else []) + wanted_ips()
    return [f"https://{h}:{port}/" for h in hosts]
