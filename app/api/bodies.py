"""
Reading what a request sends: all of it, within a size cap and a time limit,
before the gate takes the lock that makes saves run one at a time. A device
on bad Wi-Fi then can't hold up everyone else's saves while its request
trickles in. ``read`` is for the API, ``read_page`` for the web pages.
"""

from __future__ import annotations

import asyncio
from typing import Optional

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

# The web pages send DEFAULT at most, except the file of a CSV import.
PAGE_IMPORT = "/admin/shifts/import"
# A Cash backup to restore can be 200 MB and only comes from the main PC (the
# gate lets no other open it), so it isn't held in memory here.
PAGE_RESTORE = "/cash/backups/restore"
# Far more than any page's form has. Reading a form takes longer the more
# fields there are, up to seconds for a small form of nothing but separators,
# and the whole app waits meanwhile (CVE-2026-53539).
MAX_FIELDS = 2000
FORM = "application/x-www-form-urlencoded"

# Sent with a refusal that leaves some of the body unread.
_CLOSE = {"Connection": "close"}


def _too_large(path: str, limit: int) -> ApiError:
    message = "That's too much to send at once."
    if path == IMPORT:
        message, limit = TOO_LARGE, MAX_UPLOAD_BYTES
    return ApiError(413, "body_too_large", message, details={"limit_bytes": limit},
                    headers=_CLOSE)


async def _gather(request: Request, limit: int, to_the_end: bool = False) -> Optional[bytes]:
    """The whole body, or None when it's over ``limit``. ``to_the_end`` still
    lets the rest arrive (without keeping it): a browser may not show an
    answer that comes before it has finished sending."""
    chunks, size = [], 0
    async for chunk in request.stream():
        size += len(chunk)
        if size <= limit:
            chunks.append(chunk)
        elif to_the_end:
            chunks.clear()
        else:
            return None
    return b"".join(chunks) if size <= limit else None


def _sent_as(request: Request) -> str:
    return request.headers.get("content-type", "").partition(";")[0].strip().lower()


async def read(request: Request, path: str) -> None:
    """Read the body and leave it on the request for the route, or raise the
    refusal (413, 408 or 415)."""
    limit, expected = _LIMITS.get(path, (DEFAULT, JSON))
    declared = request.headers.get("content-length", "")
    if declared.isdigit() and int(declared) > limit:
        raise _too_large(path, limit)
    try:
        async with asyncio.timeout(READ_SECONDS):
            body = await _gather(request, limit)
    except (TimeoutError, ClientDisconnect):
        raise ApiError(408, "request_timeout", "The request didn't arrive in time. Try again.",
                       headers=_CLOSE) from None
    if body is None:
        raise _too_large(path, limit)
    if body and _sent_as(request) != expected:
        raise ApiError(415, "unsupported_media_type", f"Send this as {expected}.")
    # Where Starlette keeps a body it has read (Request.body()): the gate's
    # request hands it on to the route from there.
    request._body = body


async def read_page(request: Request, path: str) -> None:
    """The same for what a web page sends: a form, a file or JSON. The
    refusals (413 and 408) have a message for the person at that page."""
    if path == PAGE_RESTORE:
        return
    limit, message = DEFAULT, "That's too much to send at once."
    if path == PAGE_IMPORT and _sent_as(request) == "multipart/form-data":
        limit, message = _LIMITS[IMPORT][0], f"{TOO_LARGE}."
    try:
        async with asyncio.timeout(READ_SECONDS):
            body = await _gather(request, limit, to_the_end=True)
    except (TimeoutError, ClientDisconnect):
        raise ApiError(408, "request_timeout", "It didn't arrive in time. Go back and try again.",
                       headers=_CLOSE) from None
    if body is None or (_sent_as(request) == FORM
                        and body.count(b"&") + body.count(b";") >= MAX_FIELDS):
        raise ApiError(413, "body_too_large", message)
    request._body = body    # see read()
