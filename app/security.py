"""
Admin and manager authentication.

Two sign-ins share the /admin pages: the admin (everything, including pay
rates and dollar amounts) and managers (one shared password; hours only, no
pay — see deps.require_staff). Passwords are hashed with bcrypt via passlib's
CryptContext (never stored in plaintext); both hashes live in admin.json. A
signed session cookie (Starlette SessionMiddleware, backed by itsdangerous)
records which of the two a browser is signed in as; the signing secret is
generated per-machine and stored in /data so sessions survive restarts but are
not shared between installs.
"""

from __future__ import annotations

import hashlib
import secrets
import threading
import time
from dataclasses import dataclass

from passlib.context import CryptContext

from . import audit, network, paths, repo, storage
from .checks import Invalid

# bcrypt only; auto-deprecation left off since we have a single scheme.
_pwd = CryptContext(schemes=["bcrypt"], deprecated="auto")

ADMIN = "admin"
MANAGER = "manager"

MIN_PASSWORD = 6

_ROLE_KEY = "role"
# A session also carries a stamp of the password it signed in with, so
# changing the admin password signs every admin session out (a copied
# session cookie included), and changing or turning off the manager password
# signs every manager out.
_ADMIN_STAMP_KEY = "admin_stamp"
_MANAGER_STAMP_KEY = "manager_stamp"
_SECRET_FILE_KEY = "secret"

# A sign-in ends after this long without a page that needs it (see use_session).
# The session cookie's own max_age (main.py) can't do this alone: Starlette
# sends the cookie again on every response while a session exists, and the
# kiosk board checks /kiosk/state every 15 seconds in the same browser on the
# main PC, so the cookie would never get old enough to expire there. The time
# the sign-in was last used is kept in the session instead, and only pages
# that need the sign-in move it on. Clocking in and out, the kiosk's checks
# and the open Cash and Passes pages don't keep anyone signed in.
SESSION_IDLE_SECONDS = 30 * 60
_USED_KEY = "used"
# The device a sign-in was made on (network.Device.id). It counts there only,
# so a session cookie copied to another device is no use to it.
_DEVICE_KEY = "device"


def _now() -> float:
    """Wall-clock seconds (the session cookie outlives an app restart, so a
    monotonic clock wouldn't do). Tests replace this."""
    return time.time()


def hash_password(plain: str) -> str:
    return _pwd.hash(plain)


def verify_password(plain: str, hashed: str) -> bool:
    try:
        return _pwd.verify(plain, hashed)
    except ValueError:
        # Malformed/empty hash — treat as no match rather than raising.
        return False


def is_admin_configured() -> bool:
    """True once a password has been set (i.e. not first run)."""
    return repo.load_admin().password_hash is not None


def set_admin_password(plain: str) -> None:
    hashed = hash_password(plain)
    repo.update_admin(lambda admin: setattr(admin, "password_hash", hashed))


def check_admin_password(plain: str) -> bool:
    admin = repo.load_admin()
    if not admin.password_hash:
        return False
    return verify_password(plain, admin.password_hash)


# --- Manager password --------------------------------------------------------

def is_manager_configured() -> bool:
    """True when manager access is on (a manager password is set)."""
    return repo.load_admin().manager_password_hash is not None


def set_manager_password(plain: str) -> None:
    hashed = hash_password(plain)
    repo.update_admin(lambda admin: setattr(admin, "manager_password_hash", hashed))


def clear_manager_password() -> None:
    """Turn manager access off (signs out any manager sessions)."""
    repo.update_admin(lambda admin: setattr(admin, "manager_password_hash", None))


def check_manager_password(plain: str) -> bool:
    admin = repo.load_admin()
    if not admin.manager_password_hash:
        return False
    return verify_password(plain, admin.manager_password_hash)


# --- Changing them, for the signed-in admin -----------------------------------

# ``again`` is the password typed a second time, for the web page's form. The
# iPad and Mac app compares the two itself and leaves it out.

def change_admin_password(current: str, new: str, again: str | None = None) -> None:
    """Every admin session ends with it, the one that changed it too: the
    caller signs that one in again."""
    if not check_admin_password(current):
        raise Invalid({"current_password": "Current password incorrect"})
    if len(new) < MIN_PASSWORD:
        raise Invalid({"new_password": "New password too short"})
    if again is not None and new != again:
        raise Invalid({"new_password": "New passwords do not match"})
    if check_manager_password(new):
        raise Invalid({"new_password": "Use a different password from the manager password"})
    set_admin_password(new)


def change_manager_password(new: str, again: str | None = None) -> str:
    """Turn manager access on, or change its password, which signs every
    manager out. Returns what to say."""
    if len(new) < MIN_PASSWORD:
        raise Invalid({"new_password": f"Manager password must be at least {MIN_PASSWORD} characters"})
    if again is not None and new != again:
        raise Invalid({"new_password": "Manager passwords do not match"})
    if check_admin_password(new):
        raise Invalid({"new_password": "The manager password must be different from the admin password"})
    was_on = is_manager_configured()
    set_manager_password(new)
    audit.log("manager_password_changed" if was_on else "manager_access_turned_on", ADMIN)
    return ("Manager password changed; managers need to sign in again" if was_on
            else "Manager access turned on")


def turn_off_manager() -> str:
    """Turn manager access off, which signs every manager out."""
    if is_manager_configured():
        clear_manager_password()
        audit.log("manager_access_turned_off", ADMIN)
    return "Manager access turned off"


def _stamp(password_hash: str) -> str:
    return hashlib.sha256(password_hash.encode()).hexdigest()[:16]


# --- Session helpers ---------------------------------------------------------

def get_session_secret() -> str:
    """
    Per-machine secret for signing session cookies. Stored in /data/secret.json so
    it persists across restarts. Generated on first use.
    """
    secret_file = paths.data_dir() / "secret.json"
    data = storage.read_json(secret_file, default=None)
    if data and data.get(_SECRET_FILE_KEY):
        return data[_SECRET_FILE_KEY]
    secret = secrets.token_hex(32)
    storage.write_json(secret_file, {_SECRET_FILE_KEY: secret})
    return secret


def login_session(session: dict, role: str = ADMIN, device: str | None = None) -> None:
    logout_session(session)
    session[_ROLE_KEY] = role
    if device is not None:
        session[_DEVICE_KEY] = device
    admin = repo.load_admin()
    if role == MANAGER:
        session[_MANAGER_STAMP_KEY] = _stamp(admin.manager_password_hash or "")
    else:
        session[_ADMIN_STAMP_KEY] = _stamp(admin.password_hash or "")
    session[_USED_KEY] = _now()


def logout_session(session: dict) -> None:
    session.pop(_ROLE_KEY, None)
    session.pop(_ADMIN_STAMP_KEY, None)
    session.pop(_MANAGER_STAMP_KEY, None)
    session.pop(_USED_KEY, None)
    session.pop(_DEVICE_KEY, None)


def session_on(session: dict, device: str) -> bool:
    """Whether the sign-in was made on this device. One that doesn't say
    (from before sessions did) counts on the main PC only."""
    return session.get(_DEVICE_KEY, network.MAIN_PC.id) == device


def seconds_left(session: dict) -> int:
    """How long a sign-in session_role accepts still lasts if it isn't used."""
    return max(0, int(SESSION_IDLE_SECONDS - (_now() - session[_USED_KEY])))


def _idle(session: dict) -> bool:
    """True once the sign-in has gone SESSION_IDLE_SECONDS without a page
    that needs it. A session with no time on it (signed in before this check
    existed, or made by hand) counts as idle."""
    used = session.get(_USED_KEY)
    if not isinstance(used, (int, float)) or isinstance(used, bool):
        return True
    return _now() - used > SESSION_IDLE_SECONDS


def session_role(session: dict) -> str | None:
    """ADMIN, MANAGER, or None when not signed in. A session ends as soon as
    the password it signed in with is changed (or, for managers, turned off),
    and after SESSION_IDLE_SECONDS without a page that needs the sign-in
    (then it's cleared, so the page shows the person signed out). Looking
    doesn't count as using it: see use_session."""
    role = session.get(_ROLE_KEY)
    if role not in (ADMIN, MANAGER):
        return None
    admin = repo.load_admin()
    current = admin.password_hash if role == ADMIN else admin.manager_password_hash
    key = _ADMIN_STAMP_KEY if role == ADMIN else _MANAGER_STAMP_KEY
    if not (current and secrets.compare_digest(str(session.get(key, "")), _stamp(current))):
        return None
    if _idle(session):
        logout_session(session)
        return None
    return role


def use_session(session: dict) -> str | None:
    """session_role for a page that needs the sign-in: opening it counts as
    using the sign-in, so the idle time starts again. Only the sign-in
    guards call this (deps.require_admin / require_staff and the Cash and
    Passes tabs' own guards)."""
    role = session_role(session)
    if role is not None:
        session[_USED_KEY] = _now()
    return role


def is_logged_in(session: dict) -> bool:
    return session_role(session) is not None


# --- Wrong-password limit (other PCs) ---------------------------------------
# Another PC on the network gets MAX_FAILURES wrong passwords (admin, manager
# or approving a PC, counted together) in FAILURE_WINDOW seconds, then has to
# wait until the oldest of them is that old. All other PCs together get
# MAX_FAILURES_ALL_PCS, so a device that keeps changing its address can't keep
# guessing either. Kept in memory: a restart clears it. Not applied at the
# main PC itself (see the routes that call these), so this can never lock the
# admin out there.

MAX_FAILURES = 5
MAX_FAILURES_ALL_PCS = 20
FAILURE_WINDOW = 5 * 60
_ALL_PCS = "*"

_failures: dict[str, list[float]] = {}
_failures_lock = threading.Lock()


def _recent(key: str, now: float) -> list[float]:
    times = [t for t in _failures.get(key, []) if now - t < FAILURE_WINDOW]
    if times:
        _failures[key] = times
    else:
        _failures.pop(key, None)
    return times


def _wait(key: str, limit: int, now: float) -> int:
    times = _recent(key, now)
    if len(times) < limit:
        return 0
    return max(1, int(FAILURE_WINDOW - (now - times[-limit]) + 0.999))


def wait_seconds(key: str) -> int:
    """Seconds before ``key`` (an IP address) may try a password again; 0 = now."""
    now = time.monotonic()
    with _failures_lock:
        return max(_wait(key, MAX_FAILURES, now), _wait(_ALL_PCS, MAX_FAILURES_ALL_PCS, now))


def note_failure(key: str) -> None:
    now = time.monotonic()
    with _failures_lock:
        for k in (key, _ALL_PCS):
            _failures[k] = _recent(k, now) + [now]


def clear_failures(key: str) -> None:
    """After a right password: that PC starts afresh (the all-PCs count
    stays, so one PC signing in can't reset someone else's guessing)."""
    with _failures_lock:
        _failures.pop(key, None)


@dataclass(frozen=True)
class Tried:
    ok: bool
    wait: int = 0       # seconds before this device may try again; 0 = it was tried


def try_password(role: str, password: str, ip: str) -> Tried:
    """Check a password typed to sign in as ``role``, for the web and the
    API. Another PC on the network gets a few tries, then has to wait."""
    other_pc = not network.is_local(ip)
    wait = wait_seconds(ip) if other_pc else 0
    if wait:
        return Tried(ok=False, wait=wait)
    if check_manager_password(password) if role == MANAGER else check_admin_password(password):
        clear_failures(ip)
        return Tried(ok=True)
    if other_pc:
        note_failure(ip)
        audit.log("wrong_password", "kiosk", ip=ip,
                  signing_in_as=MANAGER if role == MANAGER else ADMIN)
    return Tried(ok=False)


def wait_message(seconds: int) -> str:
    minutes = (seconds + 59) // 60
    return (f"Too many wrong passwords. Try again in {minutes} minute"
            f"{'' if minutes == 1 else 's'}.")
