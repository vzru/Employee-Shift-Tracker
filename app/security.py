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
# A manager session also carries a stamp of the manager password it signed in
# with, so changing or turning off that password signs every manager out.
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
    admin = repo.load_admin()
    admin.password_hash = hash_password(plain)
    repo.save_admin(admin)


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
    admin = repo.load_admin()
    admin.manager_password_hash = hash_password(plain)
    repo.save_admin(admin)


def clear_manager_password() -> None:
    """Turn manager access off (signs out any manager sessions)."""
    admin = repo.load_admin()
    admin.manager_password_hash = None
    repo.save_admin(admin)


def check_manager_password(plain: str) -> bool:
    admin = repo.load_admin()
    if not admin.manager_password_hash:
        return False
    return verify_password(plain, admin.manager_password_hash)


def _manager_stamp(password_hash: str) -> str:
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
    if role == MANAGER:
        session[_MANAGER_STAMP_KEY] = _manager_stamp(repo.load_admin().manager_password_hash or "")


def logout_session(session: dict) -> None:
    session.pop(_ROLE_KEY, None)
    session.pop(_MANAGER_STAMP_KEY, None)


def session_role(session: dict) -> str | None:
    """ADMIN, MANAGER, or None when not signed in. A manager session ends as
    soon as the manager password is changed or turned off."""
    role = session.get(_ROLE_KEY)
    if role == ADMIN:
        return ADMIN
    if role == MANAGER:
        current = repo.load_admin().manager_password_hash
        if current and session.get(_MANAGER_STAMP_KEY) == _manager_stamp(current):
            return MANAGER
    return None


def is_logged_in(session: dict) -> bool:
    return session_role(session) is not None


# --- Wrong-password limit (other PCs) ---------------------------------------
# Another PC on the network gets MAX_FAILURES wrong passwords (admin, manager
# or approving a PC, counted together) in FAILURE_WINDOW seconds, then has to
# wait until the oldest of them is that old. Kept in memory: a restart clears
# it. Not applied at the main PC itself (see routes that call these).

MAX_FAILURES = 5
FAILURE_WINDOW = 5 * 60

_failures: dict[str, list[float]] = {}
_failures_lock = threading.Lock()


def _recent(key: str, now: float) -> list[float]:
    times = [t for t in _failures.get(key, []) if now - t < FAILURE_WINDOW]
    if times:
        _failures[key] = times
    else:
        _failures.pop(key, None)
    return times


def wait_seconds(key: str) -> int:
    """Seconds before ``key`` (an IP address) may try a password again; 0 = now."""
    now = time.monotonic()
    with _failures_lock:
        times = _recent(key, now)
        if len(times) < MAX_FAILURES:
            return 0
        return max(1, int(FAILURE_WINDOW - (now - times[-MAX_FAILURES]) + 0.999))


def note_failure(key: str) -> None:
    now = time.monotonic()
    with _failures_lock:
        _failures[key] = _recent(key, now) + [now]


def clear_failures(key: str) -> None:
    with _failures_lock:
        _failures.pop(key, None)


def wait_message(seconds: int) -> str:
    minutes = (seconds + 59) // 60
    return (f"Too many wrong passwords. Try again in {minutes} minute"
            f"{'' if minutes == 1 else 's'}.")
