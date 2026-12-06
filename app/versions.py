"""
Edits from more than one PC (or browser tab) at once.

Every edit page carries the version of each record it shows: a short
fingerprint of the record as it was saved. Saving compares it with the
record as it is now. If someone changed (or removed) the record in between,
the save is refused rather than quietly undoing their change, and the page
then shows the latest version to make the edit on. A save without a version
(a page opened before this check existed) goes through as before.

Saves themselves run one at a time (see routes/network.gate), so nothing can
change the record between the check and the save.
"""

from __future__ import annotations

import hashlib
import json
from typing import Any


def _plain(x: Any) -> Any:
    if hasattr(x, "model_dump"):
        return x.model_dump(mode="json")
    if isinstance(x, (list, tuple)):
        return [_plain(i) for i in x]
    if isinstance(x, (set, frozenset)):
        return sorted(_plain(i) for i in x)
    if isinstance(x, dict):
        return {str(k): _plain(v) for k, v in x.items()}
    return x


def of(record: Any) -> str:
    """The version of a record: a model, a list, set or dict of them, or None
    (no record yet)."""
    blob = json.dumps(_plain(record), sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(blob.encode()).hexdigest()[:16]


def stale(sent: str | None, current: Any) -> bool:
    """True when the page sent a version and the record isn't at that
    version any more (``current`` None: it was removed)."""
    sent = (sent or "").strip()
    return bool(sent) and sent != of(current)


def message(what: str) -> str:
    """The refusal shown on the page, ``what`` naming the record."""
    return (f"{what} was changed by someone else after you opened this page, so your changes "
            "weren't saved. This is the latest version: make your changes again.")
