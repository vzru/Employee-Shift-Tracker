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

from passlib.context import CryptContext

from . import paths, repo, storage

# bcrypt only; auto-deprecation left off since we have a single scheme.
_pwd = CryptContext(schemes=["bcrypt"], deprecated="auto")

ADMIN = "admin"
MANAGER = "manager"

_ROLE_KEY = "role"
# A session also carries a stamp of the password it signed in with, so
# changing the admin password signs every admin session out (a copied
# session cookie included), and changing or turning off the manager password
# signs every manager out.
_ADMIN_STAMP_KEY = "admin_stamp"
_MANAGER_STAMP_KEY = "manager_stamp"
_SECRET_FILE_KEY = "secret"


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


def login_session(session: dict, role: str = ADMIN) -> None:
    logout_session(session)
    session[_ROLE_KEY] = role
    admin = repo.load_admin()
    if role == MANAGER:
        session[_MANAGER_STAMP_KEY] = _stamp(admin.manager_password_hash or "")
    else:
        session[_ADMIN_STAMP_KEY] = _stamp(admin.password_hash or "")


def logout_session(session: dict) -> None:
    session.pop(_ROLE_KEY, None)
    session.pop(_ADMIN_STAMP_KEY, None)
    session.pop(_MANAGER_STAMP_KEY, None)


def session_role(session: dict) -> str | None:
    """ADMIN, MANAGER, or None when not signed in. A session ends as soon as
    the password it signed in with is changed (or, for managers, turned off)."""
    role = session.get(_ROLE_KEY)
    if role not in (ADMIN, MANAGER):
        return None
    admin = repo.load_admin()
    current = admin.password_hash if role == ADMIN else admin.manager_password_hash
    key = _ADMIN_STAMP_KEY if role == ADMIN else _MANAGER_STAMP_KEY
    if current and secrets.compare_digest(str(session.get(key, "")), _stamp(current)):
        return role
    return None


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


def wait_message(seconds: int) -> str:
    minutes = (seconds + 59) // 60
    return (f"Too many wrong passwords. Try again in {minutes} minute"
            f"{'' if minutes == 1 else 's'}.")
