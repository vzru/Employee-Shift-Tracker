"""
What the web pages and the API both say about a value that isn't allowed.

The rules are shared, but what happens next differs in one place. Some values
the web page quietly brings into range, or only its form keeps in range. The
API refuses those instead, so nothing is saved that wasn't sent. Such a check
gives the corrected values and, by field, what was wrong (Checked).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


class Invalid(ValueError):
    """Values that aren't allowed: {field: why}. As text, the first reason."""

    def __init__(self, fields: dict[str, str]):
        super().__init__(next(iter(fields.values())))
        self.fields = fields


class Gone(Invalid):
    """What it's about isn't there (any more)."""

    def __init__(self, message: str):
        super().__init__({"id": message})


@dataclass
class Checked:
    values: Any
    # {field: why} for what was out of range. ``values`` has what the web
    # page saves for it; the API refuses it.
    wrong: dict[str, str] = field(default_factory=dict)
