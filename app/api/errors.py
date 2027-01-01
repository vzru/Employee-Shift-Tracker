"""
The error envelope of every /api/ refusal::

    {"error": {"code": "snake_case", "message": "Plain English the app can show",
               "field": "...", "fields": {"name": "message"}, "details": {...}}}

``field``, ``fields`` and ``details`` are there only when they say something.
Raise ApiError anywhere in a route or a dependency; the gate, which runs
outside the routes, returns ApiError(...).response() itself. Every code is
listed in docs/apple-api/README.md (tests/test_api_docs.py checks).
"""

from __future__ import annotations

from typing import Any, Optional

from fastapi import FastAPI, Request
from fastapi.exception_handlers import (
    http_exception_handler, request_validation_exception_handler,
)
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, PlainTextResponse
from pydantic import BaseModel, ValidationError
from starlette.exceptions import HTTPException

from .. import network
from ..timeutil import parse_iso, to_offset_iso
from .access import is_api

NO_STORE = {"Cache-Control": "no-store"}


class ErrorBody(BaseModel):
    code: str
    message: str
    field: Optional[str] = None
    fields: Optional[dict[str, str]] = None
    details: Optional[dict[str, Any]] = None


class ErrorEnvelope(BaseModel):
    """What every refusal looks like."""
    error: ErrorBody


class ApiError(Exception):
    def __init__(self, status: int, code: str, message: str, *, field: Optional[str] = None,
                 fields: Optional[dict[str, str]] = None, details: Optional[dict] = None,
                 headers: Optional[dict[str, str]] = None):
        super().__init__(code)
        self.status, self.code, self.message = status, code, message
        self.field, self.fields, self.details = field, fields, details
        self.headers = headers or {}

    def inner(self) -> dict:
        """The envelope's inside: a batch gives one of these per item."""
        body = {"code": self.code, "message": self.message, "field": self.field,
                "fields": self.fields, "details": self.details}
        return {k: v for k, v in body.items() if v is not None}

    def response(self) -> JSONResponse:
        return JSONResponse({"error": self.inner()}, status_code=self.status,
                            headers={**NO_STORE, **self.headers})


# --- Refusals made in more than one place -------------------------------------

def device_not_approved(cfg: network.NetworkConfig, key: str) -> ApiError:
    """No key, an unknown one, or a device that was removed. The app then
    goes back to its set-up, showing the code still waiting, if any."""
    waiting = network.request_for(cfg, key)
    pending = None
    if waiting is not None:
        lapses = parse_iso(waiting.created) + network.REQUEST_LIFETIME
        pending = {"code": waiting.code, "expires_at": to_offset_iso(lapses)}
    return ApiError(403, "device_not_approved",
                    "This device isn't approved yet. Approve it at the main PC: "
                    "Admin > Settings > Other PCs.", details={"pending": pending})


def device_not_allowed(permission: str) -> ApiError:
    message = ("This device isn't set up for cash counts." if permission == "cash"
               else network.CLOCK_ONLY)
    return ApiError(403, "device_not_allowed",
                    message + " The admin can change that at the main PC: "
                    "Admin > Settings > Other PCs.", details={"permission": permission})


def not_found() -> ApiError:
    return ApiError(404, "not_found", "There's nothing at that address.")


def invalid(fields: dict[str, str], message: str = "") -> ApiError:
    """400 for values that were read but aren't allowed, one message a field."""
    return ApiError(400, "validation_failed", message or next(iter(fields.values())),
                    field=next(iter(fields)) if len(fields) == 1 else None, fields=fields)


# --- Pydantic's errors, without what was typed --------------------------------

def _name(loc: tuple) -> str:
    """("body", "roles", 0, "title") -> "roles.0.title"."""
    parts = loc[1:] if len(loc) > 1 and loc[0] in ("body", "query", "path", "header") else loc
    return ".".join(str(p) for p in parts)


def _fields(errors: list) -> dict[str, str]:
    """Each field's place and message. Nothing else pydantic gives: its
    ``input`` and ``ctx`` hold what was sent, a password included. And not the
    message that names a class of this code."""
    out: dict[str, str] = {}
    for e in errors:
        text = "Input should be an object" if e["type"] == "model_type" else str(e["msg"])
        out.setdefault(_name(tuple(e["loc"])), text.removeprefix("Value error, "))
    return out


def from_validation(exc: ValidationError) -> ApiError:
    """A domain model's own refusal (400), e.g. after merging a PATCH."""
    return invalid(_fields(exc.errors(include_input=False, include_context=False,
                                      include_url=False)))


def unreadable(errors: list) -> ApiError:
    """422 for a request, or one item of it, that couldn't be read
    (pydantic's ``errors()``)."""
    fields = _fields(errors)
    if any(e["type"] == "offset_required" for e in errors):
        return ApiError(422, "offset_required",
                        "Send times with their UTC offset, like 2026-12-25T15:00:00-05:00.",
                        fields=fields)
    return ApiError(422, "invalid_request", "Something in that request couldn't be read.",
                    fields=fields)


# --- For the app: /api/ answers in JSON, web pages as before ------------------

def install(app: FastAPI) -> None:
    """Handlers for errors no route caught. Paths outside /api/ get exactly
    what FastAPI and Starlette answered before."""

    @app.exception_handler(ApiError)
    async def _api_error(request: Request, exc: ApiError):
        return exc.response()

    @app.exception_handler(HTTPException)
    async def _http(request: Request, exc: HTTPException):
        if not is_api(request.scope["path"]):
            return await http_exception_handler(request, exc)
        if exc.status_code == 404:
            return not_found().response()
        if exc.status_code == 405:
            return ApiError(405, "method_not_allowed",
                            "That address doesn't take this kind of request.",
                            headers=exc.headers).response()
        # FastAPI's own 400: a body that isn't readable text.
        return ApiError(422, "invalid_request", "That request couldn't be read.").response()

    @app.exception_handler(RequestValidationError)
    async def _invalid(request: Request, exc: RequestValidationError):
        if not is_api(request.scope["path"]):
            return await request_validation_exception_handler(request, exc)
        return unreadable(exc.errors()).response()

    @app.exception_handler(Exception)
    async def _unexpected(request: Request, exc: Exception):
        # Starlette raises it again after this, so the console shows it.
        if not is_api(request.scope["path"]):
            return PlainTextResponse("Internal Server Error", status_code=500)
        return ApiError(500, "server_error",
                        "Something went wrong on the main PC. Try again.").response()
