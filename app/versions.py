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

A version is keyed with this installation's secret (an HMAC): it covers the
whole record, pay included, and managers get it too, so with a plain hash a
manager could test guesses of a hidden pay rate against it.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import secrets
from pathlib import Path
from typing import Any

from . import paths, storage

# The key for each data folder used so far, once its secret.json was there.
_keys: dict[Path, bytes] = {}
# Stands in while there's no secret.json (it's never made here: main.create_app
# makes it before anything else, so the running app always has one).
_NO_SECRET = secrets.token_bytes(32)


def _key() -> bytes:
    folder = paths.data_dir()
    if folder not in _keys:
        secret = (storage.read_json(folder / "secret.json", default=None) or {}).get("secret")
        if not secret:
            return _NO_SECRET
        _keys[folder] = hmac.new(secret.encode(), b"versions-v1", hashlib.sha256).digest()
    return _keys[folder]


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


def _blob(record: Any) -> bytes:
    return json.dumps(_plain(record), sort_keys=True, separators=(",", ":"), default=str).encode()


def of(record: Any) -> str:
    """The version of a record: a model, a list, set or dict of them, or None
    (no record yet)."""
    return hmac.new(_key(), _blob(record), hashlib.sha256).hexdigest()[:16]


def saved_fingerprint(record: Any) -> str:
    """A fingerprint to keep in a data file: unkeyed, so it still matches
    after an update or in a data folder whose secret.json was replaced. Only
    for records without pay, and never sent to a page."""
    return hashlib.sha256(_blob(record)).hexdigest()[:16]


def stale(sent: str | None, current: Any) -> bool:
    """True when the page sent a version and the record isn't at that
    version any more (``current`` None: it was removed)."""
    sent = (sent or "").strip()
    return bool(sent) and sent != of(current)


def message(what: str) -> str:
    """The refusal shown on the page, ``what`` naming the record."""
    return (f"{what} was changed by someone else after you opened this page, so your changes "
            "weren't saved. This is the latest version: make your changes again.")
