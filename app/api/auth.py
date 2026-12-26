"""
Who is asking: the device (worked out by the gate, on request.state.device)
and the person signed in on it.

A sign-in belongs to the device it was made on, and lasts 30 minutes from
the signed-in person's own last action (security.use_session). Only
endpoints that need the sign-in count as one, so clocking in and out, an
open cash count or the app refreshing itself never keep anyone signed in.

The checks are ``async def`` so the audit context they set (ContextVars) is
still set when the route runs; a plain function runs in a worker thread,
whose changes are lost.
"""

from __future__ import annotations

from typing import Annotated, Optional

from fastapi import Depends, Header, Request

from .. import audit, network, security
from .access import is_api, sign_in_counts
from .errors import ApiError, device_not_allowed, device_not_approved

# On request.state when a response may carry the session cookie
# (see QuietSessionCookie).
_KEEP_COOKIE = "api_session_cookie"


async def begin(request: Request) -> None:
    """On every /api/v1 request: what's logged says it came through the API,
    and by the kiosk until a sign-in check says who."""
    request.state.role = None
    audit.via.set("api")
    audit.signed_in_as.set("kiosk")


# --- The device ----------------------------------------------------------------

def needs(*permissions: str):
    """A router's own check of the device, besides the gate's: approved, and
    with at least one of ``permissions`` (none named: any approved device)."""
    async def check(request: Request) -> network.Device:
        device = request.state.device
        if device is None:
            raise device_not_approved(network.load(), request.state.device_key)
        if permissions and not any(getattr(device.permissions, p) for p in permissions):
            raise device_not_allowed(permissions[0])
        return device
    return check


# --- The sign-in ---------------------------------------------------------------

def _counts_here(request: Request) -> bool:
    device = request.state.device
    return (device is not None and security.session_on(request.session, device.id)
            and sign_in_counts(device.permissions, request.scope["path"]))


def look(request: Request) -> Optional[str]:
    """Who is signed in, or None. Looking doesn't keep the sign-in alive."""
    return security.session_role(request.session) if _counts_here(request) else None


def keep_cookie(request: Request) -> None:
    setattr(request.state, _KEEP_COOKIE, True)


async def staff(request: Request,
                x_background: Annotated[Optional[str], Header(
                    description="1 on a GET the user didn't directly cause, so it "
                                "doesn't keep them signed in.")] = None) -> str:
    """The admin or a manager; returns which. Counts as using the sign-in,
    except for a background read."""
    if x_background == "1" and request.method == "GET":
        role = look(request)
    else:
        role = security.use_session(request.session) if _counts_here(request) else None
        if role is not None:
            keep_cookie(request)
    if role is None:
        raise ApiError(401, "signed_out", "You're signed out. Sign in again.")
    audit.signed_in_as.set(role)
    request.state.role = role
    return role


async def admin(role: Annotated[str, Depends(staff)]) -> str:
    if role != security.ADMIN:
        raise ApiError(403, "admin_only", "That's for the admin only.")
    return role


Staff = Annotated[str, Depends(staff)]
Admin = Annotated[str, Depends(admin)]


class QuietSessionCookie:
    """Drops the session cookie from /api/ answers, except from signing in,
    signing out and requests that count as using the sign-in.

    SessionMiddleware sends the cookie again on every response while there's
    a session. A request still running when someone signs out (above all a
    held change-feed request) would bring the old cookie back afterwards and
    sign them in again. Added outside SessionMiddleware; web pages' answers
    are left as they are."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or not is_api(scope["path"]):
            await self.app(scope, receive, send)
            return
        state = scope.setdefault("state", {})

        async def send_quietly(message):
            if message["type"] == "http.response.start" and not state.get(_KEEP_COOKIE):
                message = {**message, "headers": [
                    (k, v) for k, v in message.get("headers", [])
                    if not (k.lower() == b"set-cookie" and v.startswith(b"session="))]}
            await send(message)

        await self.app(scope, receive, send_quietly)
