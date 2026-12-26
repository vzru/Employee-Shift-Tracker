"""
Signing in, signing out, and who is signed in. The same passwords, limits
and session cookie as the web pages' sign-in (app/security.py).
"""

from __future__ import annotations

from typing import Literal, Optional

from fastapi import APIRouter, Depends, Request
from pydantic import SecretStr

from .. import security
from .access import ADMIN, CASH
from .auth import keep_cookie, look, needs
from .errors import ApiError
from .route import ApiRoute
from .schemas import ApiModel

router = APIRouter(prefix="/auth", route_class=ApiRoute)

Role = Literal["admin", "manager"]


class SignIn(ApiModel):
    role: Role
    password: SecretStr


class SignedIn(ApiModel):
    role: Role
    idle_timeout_seconds: int


class Session(ApiModel):
    role: Optional[Role]
    expires_in_seconds: Optional[int]


@router.post("/login", operation_id="auth_login", dependencies=[Depends(needs(ADMIN, CASH))])
def login(body: SignIn, request: Request) -> SignedIn:
    if not security.is_admin_configured():
        raise ApiError(409, "admin_not_set_up",
                       "The admin password hasn't been set yet. Set it at the main PC first.")
    if body.role == security.MANAGER and not security.is_manager_configured():
        raise ApiError(409, "manager_disabled", "Manager access is turned off.")
    tried = security.try_password(body.role, body.password.get_secret_value(), request.client.host)
    if tried.wait:
        raise ApiError(429, "too_many_attempts", security.wait_message(tried.wait),
                       details={"retry_after_seconds": tried.wait})
    if not tried.ok:
        raise ApiError(401, "wrong_password", "Incorrect password")
    security.login_session(request.session, body.role, request.state.device.id)
    keep_cookie(request)
    return SignedIn(role=body.role, idle_timeout_seconds=security.SESSION_IDLE_SECONDS)


@router.post("/logout", status_code=204, response_model=None, operation_id="auth_logout",
             dependencies=[Depends(needs())])
def logout(request: Request) -> None:
    security.logout_session(request.session)
    keep_cookie(request)


@router.get("/session", operation_id="auth_session", dependencies=[Depends(needs())])
def session(request: Request) -> Session:
    """Who is signed in on this device. Asking doesn't keep them signed in."""
    role = look(request)
    return Session(role=role,
                   expires_in_seconds=security.seconds_left(request.session) if role else None)
