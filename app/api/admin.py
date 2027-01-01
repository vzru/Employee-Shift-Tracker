"""
What the admin endpoints share: weeks and their versions, the domain's own
refusals, and what the schema says about when each endpoint refuses.
"""

from __future__ import annotations

from contextlib import contextmanager
from datetime import date, timedelta
from typing import Annotated, Iterable, Iterator, Optional

from fastapi import Query

from .. import schedule
from ..checks import Gone, Invalid
from ..models import Settings
from ..timeutil import now_local, week_start_for
from .errors import ApiError, ErrorEnvelope, invalid
from .schemas import AnyDay, ApiModel

Week = Annotated[Optional[AnyDay], Query(
    description="Any date in the week; this week unless given.")]


class WeekSpan(ApiModel):
    """Which week an answer is about, and the ones around it."""
    week_start: date
    week_end: date
    prev: date
    next: date
    # The first day of the week today is in.
    this_week: date


def span(week_start: date, settings: Settings) -> dict:
    seven = timedelta(days=7)
    return {"week_start": week_start, "week_end": week_start + timedelta(days=6),
            "prev": week_start - seven, "next": week_start + seven,
            "this_week": week_start_for(now_local(), settings.overtime.week_start_weekday)}


class WeekVersion(ApiModel):
    """A schedule week that was changed, and its version now."""
    week_start: date
    version: str


def touched(weeks: Iterable[date]) -> list[WeekVersion]:
    return [WeekVersion(week_start=ws, version=schedule.week_version(schedule.load_week(ws)))
            for ws in weeks]


@contextmanager
def rules() -> Iterator[None]:
    """The domain's refusals (app/checks.py) as the API's."""
    try:
        yield
    except Gone as exc:
        raise ApiError(404, "not_found", str(exc)) from None
    except Invalid as exc:
        raise invalid(exc.fields) from None


# --- For the schema: when an endpoint refuses -----------------------------------------

_WHEN = {
    "validation": (400, "`validation_failed`: see `fields`."),
    "fields": (400, "`validation_failed` or `unknown_field`: see `fields`."),
    "signed_out": (401, "`signed_out`: needs a manager or the admin signed in."),
    "device": (403, "`device_not_allowed`: the device needs `admin`."),
    "admin_only": (403, "`admin_only`: a manager is signed in, and this is for the admin."),
    "pay": (403, "`admin_only`: a manager sent a pay field, named in `field`."),
    "not_found": (404, "`not_found`: it isn't there (any more)."),
    "expired": (404, "`import_expired`: upload the file again."),
    "stale": (409, "`version_conflict`: changed since. `details.current` is how it is now."),
    "confirm": (409, "`confirm_required`: send it again with `confirm: true` to go ahead."),
    "undo": (409, "`undo_unavailable`: something changed since. Read the screen again."),
    "too_large": (413, "`body_too_large`: over 5 MB."),
    "version": (428, "`version_required`: send `version`."),
    "if_match": (428, "`version_required`: send the version in `If-Match`."),
}


def refused(*when: str) -> dict[int | str, dict]:
    said: dict[int | str, list[str]] = {}
    for name in ("signed_out", "device", *when):
        status, text = _WHEN[name]
        said.setdefault(status, []).append(text)
    return {status: {"model": ErrorEnvelope, "description": " ".join(texts)}
            for status, texts in sorted(said.items())}
