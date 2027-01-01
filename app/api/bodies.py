"""
Reading an API request's body: all of it, within a size cap and a time
limit, before the gate takes the lock that makes saves run one at a time. A
device on bad Wi-Fi then can't hold up everyone else's saves while its
request trickles in.
"""

from __future__ import annotations

import asyncio

from starlette.requests import ClientDisconnect, Request

from ..shift_import import MAX_UPLOAD_BYTES, TOO_LARGE
from .access import DEVICE_REQUESTS, LOGIN, V1
from .errors import ApiError

SMALL = 4 * 1024
DEFAULT = 256 * 1024
READ_SECONDS = 10.0

# What a body may be sent as, unless _LIMITS says otherwise.
JSON = "application/json"

IMPORT = V1 + "/admin/shifts/import"

# path -> (most bytes, content type). What's around the file of a CSV import
# is on top of its own 5 MB, which the route checks.
_LIMITS = {DEVICE_REQUESTS: (SMALL, JSON), LOGIN: (SMALL, JSON),
           IMPORT: (MAX_UPLOAD_BYTES + 16 * 1024, "multipart/form-data")}

# Sent with a refusal that leaves some of the body unread.
_CLOSE = {"Connection": "close"}


def _too_large(path: str, limit: int) -> ApiError:
    message = "That's too much to send at once."
    if path == IMPORT:
        message, limit = TOO_LARGE, MAX_UPLOAD_BYTES
    return ApiError(413, "body_too_large", message, details={"limit_bytes": limit},
                    headers=_CLOSE)


async def _read(request: Request, path: str, limit: int) -> bytes:
    chunks, size = [], 0
    async for chunk in request.stream():
        size += len(chunk)
        if size > limit:
            raise _too_large(path, limit)
        chunks.append(chunk)
    return b"".join(chunks)


async def read(request: Request, path: str) -> None:
    """Read the body and leave it on the request for the route, or raise the
    refusal (413, 408 or 415)."""
    limit, expected = _LIMITS.get(path, (DEFAULT, JSON))
    declared = request.headers.get("content-length", "")
    if declared.isdigit() and int(declared) > limit:
        raise _too_large(path, limit)
    try:
        async with asyncio.timeout(READ_SECONDS):
            body = await _read(request, path, limit)
    except (TimeoutError, ClientDisconnect):
        raise ApiError(408, "request_timeout", "The request didn't arrive in time. Try again.",
                       headers=_CLOSE) from None
    sent_as = request.headers.get("content-type", "").partition(";")[0].strip().lower()
    if body and sent_as != expected:
        raise ApiError(415, "unsupported_media_type", f"Send this as {expected}.")
    # Where Starlette keeps a body it has read (Request.body()): the gate's
    # request hands it on to the route from there.
    request._body = body
