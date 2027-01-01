"""
Types the API's request and response models share.

``LocalTime`` is a date-time. Inside the app it's what the rest of the code
uses, the main PC's own wall time (naive, with ``fold`` in the repeated
hour). On the wire it always carries a UTC offset, and never a fraction of a
second. A value sent without an offset is refused (offset_required).
``ClockTime`` is a time of day on its own, and ``Month`` a month.
"""

from __future__ import annotations

import re
from datetime import date, datetime
from typing import Annotated, Any

from pydantic import (
    BaseModel, ConfigDict, Field, PlainSerializer, PlainValidator, WithJsonSchema,
)
from pydantic_core import PydanticCustomError

from ..timeutil import from_offset, to_offset_iso

_DATE_TIME = re.compile(r"(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}(?::\d{2})?)(?:\.\d+)?(Z|[+-]\d{2}:?\d{2})?")


def _read_time(value: Any) -> datetime:
    if isinstance(value, datetime) and value.tzinfo is None:
        return value                # already local: a response being built
    match = _DATE_TIME.fullmatch(value) if isinstance(value, str) else None
    if match and match.group(2) is None:
        raise PydanticCustomError("offset_required", "This time needs its UTC offset.")
    try:
        if match:
            return from_offset(datetime.fromisoformat(match.group(1) + match.group(2)))
    except ValueError:
        pass
    raise PydanticCustomError("date_time", "Send a date and time like 2026-12-25T15:00:00-05:00.")


LocalTime = Annotated[
    datetime,
    PlainValidator(_read_time),
    PlainSerializer(to_offset_iso, return_type=str, when_used="json"),
    WithJsonSchema({"type": "string", "format": "date-time",
                    "examples": ["2026-12-25T15:00:00-05:00"]}),
]


def _read_clock(value: Any) -> str:
    if isinstance(value, str) and re.fullmatch(r"([01][0-9]|2[0-3]):[0-5][0-9]", value):
        return value
    raise PydanticCustomError("clock_time", "Send a time like 09:30 or 16:00.")


# A time of day without a date, as the app's own forms have it.
ClockTime = Annotated[str, PlainValidator(_read_clock),
                      WithJsonSchema({"type": "string", "pattern": r"^([01]\d|2[0-3]):[0-5]\d$",
                                      "examples": ["16:00"]})]


def _read_month(value: Any) -> date:
    if isinstance(value, date):
        return value
    match = re.fullmatch(r"(2[01][0-9][0-9])-(0[1-9]|1[0-2])", value) if isinstance(value, str) else None
    if match is None:
        raise PydanticCustomError("month", "Send a month like 2026-12.")
    return date(int(match[1]), int(match[2]), 1)


# A month, as its first day.
Month = Annotated[date, PlainValidator(_read_month),
                  PlainSerializer(lambda d: f"{d:%Y-%m}", return_type=str, when_used="json"),
                  WithJsonSchema({"type": "string", "pattern": r"^2[01]\d\d-(0[1-9]|1[0-2])$",
                                  "examples": ["2026-12"]})]


# A date asked for (``?week=``): one whose week can be worked out.
AnyDay = Annotated[date, Field(ge=date(2000, 1, 1), le=date(2199, 12, 31))]


class ApiModel(BaseModel):
    """The base of every request and response model."""
    # JSON has no Infinity or NaN; Python's reader would let them in.
    model_config = ConfigDict(allow_inf_nan=False)
