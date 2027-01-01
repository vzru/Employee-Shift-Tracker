"""
Changing a saved record: the version check, and merging a PATCH.

Every editable record has an opaque ``version`` (app/versions.py). An update
sends the one it was made from in the body, a delete in If-Match. None sent:
428. Changed since: 409, with the record as it is now.
"""

from __future__ import annotations

from typing import Any, Callable, Optional, TypeVar, get_args

from fastapi import Request
from pydantic import BaseModel, ValidationError

from .. import versions
from .errors import ApiError, from_validation, unreadable

Model = TypeVar("Model", bound=BaseModel)


def if_match(request: Request) -> Optional[str]:
    """The version in If-Match, with or without its double quotes."""
    return request.headers.get("if-match", "").strip().strip('"') or None


def check_version(sent: Optional[str], now: str, what: str, current: Callable[[], dict]) -> None:
    """Refuse a change not made from the version saved ``now``. ``what``
    names the record for people; ``current`` builds it for the app."""
    if not (sent or "").strip():
        raise ApiError(428, "version_required",
                       "Send the version of the record this change was made from.")
    if sent.strip() != now:
        raise ApiError(409, "version_conflict", versions.message(what),
                       details={"current": current()})


# --- PATCH ---------------------------------------------------------------------

def _model_in(annotation: Any) -> Optional[type[BaseModel]]:
    """The model a field holds (also as Optional), or None: a plain value, a
    list or a map, which are replaced whole."""
    if isinstance(annotation, type) and issubclass(annotation, BaseModel):
        return annotation
    inner = [a for a in get_args(annotation) if a is not type(None)]
    return _model_in(inner[0]) if len(inner) == 1 and type(None) in get_args(annotation) else None


def _merge(shape: type[BaseModel], stored: dict, sent: dict, at: str, unknown: list[str]) -> dict:
    out = dict(stored)
    for key, value in sent.items():
        field = shape.model_fields.get(key)
        if field is None:
            unknown.append(at + key)
            continue
        inner = _model_in(field.annotation)
        if inner is not None and isinstance(value, dict):
            value = _merge(inner, stored.get(key) or {}, value, f"{at}{key}.", unknown)
        out[key] = value
    return out


def merge(shape: type[BaseModel], stored: dict, sent: dict) -> dict:
    """``stored`` with only what was ``sent`` changed. Objects merge key by
    key; lists and maps are replaced whole; null is a value, never a removal.
    A key ``shape`` doesn't have is refused, before pydantic sees it."""
    unknown: list[str] = []
    out = _merge(shape, stored, sent, "", unknown)
    if unknown:
        raise ApiError(400, "unknown_field", f"There's no field called {unknown[0]}.",
                       field=unknown[0] if len(unknown) == 1 else None,
                       fields={name: "Unknown field." for name in unknown})
    return out


def patched(shape: type[Model], stored: Model, sent: dict) -> Model:
    """The record with ``sent`` merged in, checked by its own model."""
    try:
        return shape(**merge(shape, stored.model_dump(), sent))
    except ValidationError as exc:
        errors = exc.errors(include_input=False, include_context=False, include_url=False)
        if any(e["type"] == "offset_required" for e in errors):
            raise unreadable(errors) from None
        raise from_validation(exc) from None


def raw(body: Any) -> tuple[dict, Optional[str]]:
    """(what a PATCH sent, its ``version``), from the body of a model made
    by ``patch_body``."""
    sent = body.root
    if not isinstance(sent, dict):
        raise ApiError(422, "invalid_request", "Something in that request couldn't be read.")
    sent = dict(sent)
    version = sent.pop("version", None)
    return sent, version if isinstance(version, str) else None


def only_required(*names: str) -> dict:
    """For a PATCH body's schema: every field may be left out but these."""
    def trim(schema: dict) -> None:
        schema["required"] = list(names)
    return {"json_schema_extra": trim}
