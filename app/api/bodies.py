"""
Reading an API request's body: all of it, within a size cap and a time
limit, before the gate takes the lock that makes saves run one at a time. A
device on bad Wi-Fi then can't hold up everyone else's saves while its
request trickles in.
"""

from __future__ import annotations

import asyncio

from starlette.requests import ClientDisconnect, Request

from .access import DEVICE_REQUESTS, LOGIN
from .errors import ApiError

SMALL = 4 * 1024
DEFAULT = 256 * 1024
READ_SECONDS = 10.0

# What a body may be sent as, unless _LIMITS says otherwise.
JSON = "application/json"

# path -> (most bytes, content type). The CSV import joins these with its
# own 5 MB (shift_import.MAX_UPLOAD_BYTES) and multipart type.
_LIMITS = {DEVICE_REQUESTS: (SMALL, JSON), LOGIN: (SMALL, JSON)}

# Sent with a refusal that leaves some of the body unread.
_CLOSE = {"Connection": "close"}


def _too_large(limit: int) -> ApiError:
    return ApiError(413, "body_too_large", "That's too much to send at once.",
                    details={"limit_bytes": limit}, headers=_CLOSE)


async def _read(request: Request, limit: int) -> bytes:
    chunks, size = [], 0
    async for chunk in request.stream():
        size += len(chunk)
        if size > limit:
            raise _too_large(limit)
        chunks.append(chunk)
    return b"".join(chunks)


async def read(request: Request, path: str) -> None:
    """Read the body and leave it on the request for the route, or raise the
    refusal (413, 408 or 415)."""
    limit, expected = _LIMITS.get(path, (DEFAULT, JSON))
    declared = request.headers.get("content-length", "")
    if declared.isdigit() and int(declared) > limit:
        raise _too_large(limit)
    try:
        async with asyncio.timeout(READ_SECONDS):
            body = await _read(request, limit)
    except (TimeoutError, ClientDisconnect):
        raise ApiError(408, "request_timeout", "The request didn't arrive in time. Try again.",
                       headers=_CLOSE) from None
    sent_as = request.headers.get("content-type", "").partition(";")[0].strip().lower()
    if body and sent_as != expected:
        raise ApiError(415, "unsupported_media_type", f"Send this as {expected}.")
    # Where Starlette keeps a body it has read (Request.body()): the gate's
    # request hands it on to the route from there.
    request._body = body
