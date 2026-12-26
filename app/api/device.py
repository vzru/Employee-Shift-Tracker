"""
A device getting itself approved: what the server is (``info``), asking for
approval, and whether it has been. Approving, removing and changing devices
happens at the main PC only (Admin > Settings > Other PCs); there's no API
for it.
"""

from __future__ import annotations

from typing import Literal, Optional

from fastapi import APIRouter, Request

from .. import __version__, network, tls
from ..timeutil import parse_iso
from .errors import ApiError, device_not_approved, invalid
from .route import ApiRoute
from .schemas import ApiModel, LocalTime

# No permission check on the router: these are the calls a device that isn't
# approved yet may make (access.SETUP).
router = APIRouter(route_class=ApiRoute)


class Info(ApiModel):
    api_version: int
    app_version: str
    ca_sha256: Optional[str]


class DeviceRequest(ApiModel):
    name: str
    platform: Literal["ipad", "mac"]


class WaitingCode(ApiModel):
    code: str
    expires_at: LocalTime


class Permissions(ApiModel):
    admin: bool
    cash: bool


class ThisDevice(ApiModel):
    approved: Literal[True]
    id: str
    name: str
    permissions: Permissions


@router.get("/info", operation_id="info")
def info() -> Info:
    """What this server is. Needs no device key."""
    ca = tls.ca_cert()
    return Info(api_version=1, app_version=__version__,
                ca_sha256=tls.sha256_fingerprint(ca) if ca else None)


@router.post("/device/requests", status_code=201, operation_id="device_requests_create")
def ask(body: DeviceRequest, request: Request) -> WaitingCode:
    """Ask to be approved. The same key gets the same code while it waits."""
    already = ApiError(409, "already_approved", "This device is already approved.")
    if request.state.device is not None:
        raise already
    if not request.state.key_in_header:
        raise network_key_needed()
    name = network.clean_name(body.name)
    if not name:
        raise invalid({"name": "Give the device a name, like Front desk iPad."})
    ip = request.client.host
    wait = network.note_ask(ip)
    if wait:
        raise ApiError(429, "too_many_requests", "That was asked too many times. Try again later.",
                       details={"retry_after_seconds": wait})
    try:
        waiting = network.ask(request.state.device_key, ip, source="api", name=name,
                              platform=body.platform, refuse_when_full=True)
    except network.AlreadyApproved:
        raise already from None
    except network.WaitingListFull:
        raise ApiError(429, "too_many_requests",
                       "Too many devices are waiting for approval. Ask the admin to approve or "
                       "remove some at the main PC.") from None
    return WaitingCode(code=waiting.code,
                       expires_at=parse_iso(waiting.created) + network.REQUEST_LIFETIME)


def network_key_needed() -> ApiError:
    return ApiError(400, "bad_device_key", network.BAD_KEY)


@router.get("/device/me", operation_id="device_me")
def me(request: Request) -> ThisDevice:
    """This device as approved, or 403 with the code it's waiting with."""
    device = request.state.device
    if device is None:
        raise device_not_approved(network.load(), request.state.device_key)
    return ThisDevice(approved=True, id=device.id, name=device.name,
                      permissions=Permissions(**device.permissions.model_dump()))
