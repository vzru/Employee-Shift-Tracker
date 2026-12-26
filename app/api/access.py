"""
Which paths belong to the API, and which of them a device may use.

A device's permissions (network.DevicePermissions) are an allowlist: a path
not named here needs ``admin``, so one added later is closed to a kiosk iPad
until it's listed. Checked in the gate (routes/network.py) and again by each
router's own dependency (auth.device).
"""

from __future__ import annotations

from typing import Optional

from ..network import DevicePermissions

V1 = "/api/v1"
ADMIN = "admin"
CASH = "cash"

LOGIN = f"{V1}/auth/login"
LOGOUT = f"{V1}/auth/logout"
SESSION = f"{V1}/auth/session"
DEVICE_REQUESTS = f"{V1}/device/requests"
CASH_PATH = f"{V1}/cash"

# All a device that isn't approved yet may call: what it takes to ask for
# approval, and nothing more.
SETUP = (("GET", f"{V1}/info"), ("POST", DEVICE_REQUESTS), ("GET", f"{V1}/device/me"))

# Open to every approved device: (method, or None for any; path).
_EVERY_DEVICE = (
    ("GET", f"{V1}/info"),
    (None, f"{V1}/device"),
    ("GET", f"{V1}/time"),
    ("GET", f"{V1}/reference"),
    (None, f"{V1}/kiosk"),
    ("GET", f"{V1}/changes"),
    ("GET", SESSION),
    ("POST", LOGOUT),
)

# Where a sign-in counts on a device with ``cash`` but not ``admin``.
_CASH_SIGN_IN = (CASH_PATH, SESSION, LOGOUT)


def under(path: str, *prefixes: str) -> bool:
    """``path`` is one of the prefixes, or below it."""
    return any(path == p or path.startswith(p + "/") for p in prefixes)


def is_api(path: str) -> bool:
    return under(path, "/api")


def missing_permission(allowed: DevicePermissions, method: str, path: str) -> Optional[str]:
    """The permission a device lacks for this API request (ADMIN or CASH),
    or None when it may make it."""
    if under(path, CASH_PATH):
        return None if allowed.cash else CASH
    if allowed.admin or any(m in (None, method) and under(path, p) for m, p in _EVERY_DEVICE):
        return None
    if allowed.cash and method == "POST" and under(path, LOGIN):
        return None
    return ADMIN


def sign_in_counts(allowed: DevicePermissions, path: str) -> bool:
    """Whether a sign-in made on a device counts for this path."""
    return allowed.admin or (allowed.cash and under(path, *_CASH_SIGN_IN))
