"""
Other PCs on the local network.

The main PC runs the server and keeps all the data; other PCs on the same
staff-only network just open it in a browser. Off by default: the server
then listens on 127.0.0.1 only, so nothing else can reach it.

When the admin turns it on (Admin > Settings > Other PCs, at the main PC),
the next start also listens on the network, over HTTPS (app/tls.py), at a
fixed port, so other PCs can bookmark ``https://<this PC's name>:<port>/``.
This PC keeps using plain http on 127.0.0.1. Every request that doesn't come
from this PC itself must then carry an approved PC's cookie (see
routes/network.gate):

* A new PC gets a short code. The admin approves it at the main PC, after
  checking the code matches; there's no way to approve a PC from the PC
  itself.
* The PC is then remembered by a random key in a long-lived cookie (Secure
  and HttpOnly), not by its address, which another device could take. Only
  the key's SHA-256 is stored here. Removing the PC signs it out at once.
* The Cash and Passes tabs and these settings open on the main PC only.

The Apple app (iPad and Mac) is approved the same way, through the JSON API
(app/api). It makes its own key and sends it in a header instead of a cookie
(``Authorization: Device <key>``), and suggests a name for the admin to
approve it under.

What an approved device may do is set at the main PC (DevicePermissions).
Clocking in and out and the staff schedule are always allowed; ``admin``
opens the manager and admin pages to whoever signs in, and ``cash`` the cash
counts in the Apple app.

``data/network.json``::

    {"enabled": false, "port": 8765,
     "pcs":      [{"id", "name", "key_hash", "approved_at", "last_seen", "last_ip",
                   "permissions": {"admin", "cash"} or null}],
     "requests": [{"code", "key_hash", "ip", "created", "source": "web" or "api",
                   "name", "platform"}]}
"""

from __future__ import annotations

import functools
import hashlib
import ipaddress
import re
import secrets
import socket
import threading
import time
import unicodedata
from dataclasses import dataclass
from datetime import timedelta
from typing import Optional

from pydantic import BaseModel, Field

from . import paths, storage
from .timeutil import now_local, parse_iso, to_iso

DEFAULT_PORT = 8765
COOKIE = "est_pc"
# Browsers cap a cookie's life at 400 days; the cookie is re-sent whenever
# last_seen is updated, so a PC in use never reaches it.
COOKIE_MAX_AGE = 400 * 24 * 3600
# How often an approved PC's last_seen (and cookie) is refreshed.
TOUCH_EVERY = timedelta(minutes=5)
# A code waiting for approval lapses after this; at most MAX_REQUESTS wait.
REQUEST_LIFETIME = timedelta(hours=24)
MAX_REQUESTS = 20
NAME_MAX = 40
# The API takes this many requests for approval from one address in this
# many seconds.
MAX_ASKS = 5
ASK_WINDOW = 10 * 60
# What a key sent in the Authorization header looks like: 32 random bytes,
# base64url with no padding.
_HEADER_KEY = re.compile(r"device +([A-Za-z0-9_-]{43})", re.IGNORECASE)
BAD_KEY = "Send this device's key as: Authorization: Device <key>, 43 characters of base64url."
CLOCK_ONLY = "This device is set up for clocking in and out only."
# Codes avoid look-alikes (0/O, 1/I/L).
_CODE_ALPHABET = "ABCDEFGHJKMNPQRSTUVWXYZ23456789"
_CODE_LENGTH = 6


class DevicePermissions(BaseModel):
    admin: bool     # the manager and admin pages, once someone signs in
    cash: bool      # cash counts in the Apple app


# How a device approved before there were permissions reads: what approved
# PCs could always do.
BEFORE_PERMISSIONS = DevicePermissions(admin=True, cash=False)


class ApprovedPC(BaseModel):
    id: str
    name: str
    key_hash: str
    approved_at: str
    last_seen: str = ""
    last_ip: str = ""
    permissions: Optional[DevicePermissions] = None

    @property
    def allowed(self) -> DevicePermissions:
        return self.permissions or BEFORE_PERMISSIONS


class AccessRequest(BaseModel):
    code: str
    key_hash: str
    ip: str = ""
    created: str
    source: str = "web"         # "web": the /device page; "api": the Apple app
    # What the Apple app says it is. Typed on that device, so not to be trusted.
    name: str = ""
    platform: str = ""          # "ipad" or "mac"


class NetworkConfig(BaseModel):
    enabled: bool = False
    port: int = DEFAULT_PORT
    pcs: list[ApprovedPC] = Field(default_factory=list)
    requests: list[AccessRequest] = Field(default_factory=list)


@dataclass(frozen=True)
class Device:
    """Who a request comes from, worked out once by routes/network.gate and
    kept on request.state.device (None: not approved)."""
    id: str
    name: str
    permissions: DevicePermissions


MAIN_PC = Device("main", "Main PC", DevicePermissions(admin=True, cash=True))


class AlreadyApproved(Exception):
    """The device asking (or being approved) is approved already."""


class WaitingListFull(Exception):
    """MAX_REQUESTS codes are waiting for approval."""


@dataclass
class Running:
    """How this copy of the app was started (set by main.run())."""
    port: int                        # this PC: http://127.0.0.1:<port>/
    lan_port: Optional[int] = None   # other PCs: https://<this PC>:<lan_port>/

    @property
    def lan(self) -> bool:
        """Listening on the network, not just this PC."""
        return self.lan_port is not None


# None when the app wasn't started by main.run() (tests, or imported).
running: Optional[Running] = None


def _file():
    return paths.data_dir() / "network.json"


def load() -> NetworkConfig:
    return NetworkConfig(**storage.read_json(_file(), default={}))


def save(cfg: NetworkConfig) -> None:
    storage.write_json(_file(), cfg.model_dump())


# --- Who is asking -----------------------------------------------------------

def is_local(host: str) -> bool:
    """True for a request from this PC itself (the loopback address)."""
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return False
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped:
        ip = ip.ipv4_mapped
    return ip.is_loopback


def new_key() -> str:
    return secrets.token_urlsafe(32)


def key_hash(key: str) -> str:
    return hashlib.sha256(key.encode()).hexdigest()


def header_key(headers: list[str]) -> Optional[str]:
    """The device key in a request's Authorization headers, or None when
    they're anything but one well-formed key."""
    match = _HEADER_KEY.fullmatch(headers[0]) if len(headers) == 1 else None
    return match.group(1) if match else None


def pc_for(cfg: NetworkConfig, key: str) -> Optional[ApprovedPC]:
    if not key:
        return None
    h = key_hash(key)
    return next((p for p in cfg.pcs if secrets.compare_digest(p.key_hash, h)), None)


def request_for(cfg: NetworkConfig, key: str) -> Optional[AccessRequest]:
    if not key:
        return None
    h = key_hash(key)
    return next((r for r in waiting(cfg) if secrets.compare_digest(r.key_hash, h)), None)


def waiting(cfg: NetworkConfig) -> list[AccessRequest]:
    """Requests still waiting for approval (not yet lapsed)."""
    cutoff = now_local() - REQUEST_LIFETIME
    return [r for r in cfg.requests if parse_iso(r.created) > cutoff]


def clean_name(name: str) -> str:
    """A device's name as it's kept: one line, at most NAME_MAX characters,
    without control characters or the invisible ones that can reorder text
    (the name may have been typed on a device nobody has approved yet)."""
    name = " ".join((name or "").split())
    name = "".join(ch for ch in name if unicodedata.category(ch) not in ("Cc", "Cf", "Cs"))
    return " ".join(name.split())[:NAME_MAX].strip()


def normalize_code(code: str) -> str:
    return "".join(ch for ch in (code or "").upper() if ch.isalnum())


def show_code(code: str) -> str:
    """ABC123 -> "ABC 123", easier to read across a room."""
    return f"{code[:3]} {code[3:]}"


# --- Changes (each one a read-modify-write under the data lock) --------------

_asks: dict[str, list[float]] = {}
_asks_lock = threading.Lock()


def note_ask(ip: str) -> int:
    """Count one request for approval through the API from an address. Returns
    0, or, past MAX_ASKS in ASK_WINDOW, the seconds to wait (then it isn't
    counted). Kept in memory: a restart clears it."""
    now = time.monotonic()
    with _asks_lock:
        for address in list(_asks):
            _asks[address] = [t for t in _asks[address] if now - t < ASK_WINDOW]
            if not _asks[address]:
                del _asks[address]
        times = _asks.setdefault(ip, [])
        if len(times) >= MAX_ASKS:
            return max(1, int(ASK_WINDOW - (now - times[0]) + 0.999))
        times.append(now)
        return 0


def ask(key: str, ip: str, source: str = "web", name: str = "", platform: str = "",
        refuse_when_full: bool = False) -> AccessRequest:
    """The waiting request for this device's key, made if there isn't one.
    With ``refuse_when_full`` (the API), raises WaitingListFull rather than
    drop the oldest code when MAX_REQUESTS wait, and AlreadyApproved."""
    with storage.locked():
        cfg = load()
        found = request_for(cfg, key)
        if found:
            if name and (found.name, found.platform) != (name, platform):
                found.name, found.platform = name, platform
                save(cfg)
            return found
        if refuse_when_full:
            if pc_for(cfg, key):
                raise AlreadyApproved
            if len(waiting(cfg)) >= MAX_REQUESTS:
                raise WaitingListFull
        # One waiting code per address and kind: a newer one replaces it, so
        # one device can't push everyone else's codes off the list. Opening
        # /device in an iPad's browser leaves its app's code alone.
        live = [r for r in waiting(cfg) if (r.ip, r.source) != (ip, source)]
        taken = {r.code for r in live}
        code = ""
        while not code or code in taken:
            code = "".join(secrets.choice(_CODE_ALPHABET) for _ in range(_CODE_LENGTH))
        req = AccessRequest(code=code, key_hash=key_hash(key), ip=ip, created=to_iso(now_local()),
                            source=source, name=name, platform=platform)
        cfg.requests = (live + [req])[-MAX_REQUESTS:]
        save(cfg)
        return req


def approve(code: str, name: str, ip: str = "",
            permissions: Optional[DevicePermissions] = None) -> Optional[ApprovedPC]:
    """Approve the PC waiting with ``code``; None if no such code waits.
    Raises AlreadyApproved (and drops the code) when that device is on the
    list already."""
    code = normalize_code(code)
    with storage.locked():
        cfg = load()
        req = next((r for r in waiting(cfg) if r.code == code), None)
        if req is None:
            return None
        cfg.requests = [r for r in waiting(cfg) if r.code != code]
        if any(p.key_hash == req.key_hash for p in cfg.pcs):
            save(cfg)
            raise AlreadyApproved
        now = to_iso(now_local())
        pc = ApprovedPC(id=secrets.token_hex(6), name=clean_name(name), key_hash=req.key_hash,
                        approved_at=now, last_seen=now, last_ip=ip or req.ip,
                        permissions=permissions)
        cfg.pcs.append(pc)
        save(cfg)
        return pc


def set_permissions(pc_id: str, new: DevicePermissions,
                    ) -> Optional[tuple[ApprovedPC, DevicePermissions]]:
    """Change what an approved device may do, from its next request on.
    Returns it with the permissions it had, or None when it's gone."""
    with storage.locked():
        cfg = load()
        pc = next((p for p in cfg.pcs if p.id == pc_id), None)
        if pc is None:
            return None
        old, pc.permissions = pc.allowed, new
        save(cfg)
        return pc, old


def dismiss(code: str) -> None:
    code = normalize_code(code)
    with storage.locked():
        cfg = load()
        cfg.requests = [r for r in waiting(cfg) if r.code != code]
        save(cfg)


def remove(pc_id: str) -> Optional[ApprovedPC]:
    """Forget an approved PC (it's signed out on its next request)."""
    with storage.locked():
        cfg = load()
        gone = next((p for p in cfg.pcs if p.id == pc_id), None)
        if gone:
            cfg.pcs = [p for p in cfg.pcs if p.id != pc_id]
            save(cfg)
        return gone


def set_access(enabled: bool, port: int) -> None:
    with storage.locked():
        cfg = load()
        cfg.enabled, cfg.port = enabled, port
        save(cfg)


def touch(pc_id: str, ip: str) -> bool:
    """Note that an approved PC was just used. Writes at most every
    TOUCH_EVERY (or when its address changed); True when it did."""
    with storage.locked():
        cfg = load()
        pc = next((p for p in cfg.pcs if p.id == pc_id), None)
        if pc is None:
            return False
        now = now_local()
        if pc.last_ip == ip and pc.last_seen and now - parse_iso(pc.last_seen) < TOUCH_EVERY:
            return False
        pc.last_seen, pc.last_ip = to_iso(now), ip
        save(cfg)
        return True


# --- This PC's addresses -----------------------------------------------------

def hostname() -> str:
    return socket.gethostname()


def lan_ips() -> list[str]:
    """This PC's IPv4 addresses on the network, the one used to reach the
    router first (no packet is sent: connecting a UDP socket only picks the
    route). Link-local 169.254.x.x addresses are left out."""
    ips: list[str] = []
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("10.255.255.255", 1))
            ips.append(s.getsockname()[0])
    except OSError:
        pass
    try:
        ips += socket.gethostbyname_ex(socket.gethostname())[2]
    except OSError:
        pass
    out: list[str] = []
    for ip in ips:
        addr = ipaddress.ip_address(ip)
        if not (addr.is_loopback or addr.is_link_local or addr.is_unspecified) and ip not in out:
            out.append(ip)
    return out


@functools.lru_cache(maxsize=1)
def own_names() -> frozenset[str]:
    """The names this PC answers to, lower case: browsers send one of them
    (or an IP address) as the Host header."""
    host = socket.gethostname().lower()
    names = {"localhost", host, host + ".local"}
    try:
        names.add(socket.getfqdn().lower())
    except OSError:
        pass
    return frozenset(names)


_HOST_HEADER = re.compile(r"^(?:\[([0-9A-Fa-f:.]+)\]|([A-Za-z0-9._-]+))(?::[0-9]{1,5})?$")


def host_ok(host_header: Optional[str]) -> bool:
    """
    True for a Host header naming this PC: an IP address, localhost, or this
    PC's own name. Anything else is refused, which stops two attacks:

    * DNS rebinding: a web page on some site points its own name at this PC,
      then reads the pages that need no login. Its requests carry the site's
      name as the Host, so they're refused.
    * A malformed Host (with "/", "?" or "#") making Starlette's request.url
      disagree with the path actually routed (GHSA-86qp-5c8j-p5mr).

    No Host at all (HTTP/1.0, not a browser) is let through.
    """
    if host_header is None:
        return True
    m = _HOST_HEADER.match(host_header)
    if not m:
        return False
    if m.group(1) is not None:
        try:
            ipaddress.IPv6Address(m.group(1))
            return True
        except ValueError:
            return False
    host = m.group(2).lower().rstrip(".")
    try:
        ipaddress.IPv4Address(host)
        return True
    except ValueError:
        return host in own_names()


def firewall_command(port: int) -> str:
    """Lets PCs on the same network (only) reach the port."""
    return (f'netsh advfirewall firewall add rule name="Employee Shift Tracker" '
            f'dir=in action=allow protocol=TCP localport={port} profile=private '
            f'remoteip=localsubnet')


def mdns_firewall_command() -> str:
    """Lets the iPad and Mac app on the same network (only) find this PC by
    itself (app/bonjour.py)."""
    return ('netsh advfirewall firewall add rule name="Employee Shift Tracker (Bonjour)" '
            'dir=in action=allow protocol=UDP localport=5353 profile=private '
            'remoteip=localsubnet')
