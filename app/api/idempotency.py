"""
The Idempotency-Key header, for creates and actions that aren't safe to
repeat: a request sent again because its answer was lost gets that answer
back instead of being done twice.

A route opts in with ``dependencies=[Depends(idempotency.once)]``. The
lookup is a dependency that itself needs the sign-in, so it runs after the
gate, the permission check and the sign-in check, and an answer is only ever
given back to the same device and role. ApiRoute stores the answer.

data/api/idempotency.json, entries dropped after 24 hours::

    {"<device id>|<role>|<method>|<path>|<key>":
        {"at", "body": "<SHA-256>", "status", "answer"}}
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from datetime import timedelta
from typing import Annotated, Optional
from uuid import UUID

from fastapi import Header, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse, Response

from .. import paths, storage
from ..timeutil import now_local, parse_iso, to_iso
from .auth import Staff
from .errors import NO_STORE, ApiError

KEEP = timedelta(hours=24)
# Besides successes: the action's own answers, which trying again wouldn't
# change. Never a refusal about who is asking, or a failure.
_ALSO_STORED = (400, 404, 409)


@dataclass
class Pending:
    """A keyed request being answered for the first time."""
    scope: str
    body: str


class Replay(Exception):
    """This request was answered before: here is that answer."""

    def __init__(self, stored: dict):
        super().__init__("replayed")
        self.response = JSONResponse(stored["answer"], status_code=stored["status"],
                                     headers={**NO_STORE, "Idempotent-Replayed": "true"})


def _fingerprint(body: bytes) -> str:
    """The same for the same JSON with its keys in another order: Swift
    doesn't promise to write them in the same order twice."""
    try:
        body = json.dumps(json.loads(body), sort_keys=True, separators=(",", ":")).encode()
    except ValueError:
        pass
    return hashlib.sha256(body).hexdigest()


def _load() -> dict:
    return storage.read_json(paths.idempotency_file(), default={})


async def once(request: Request, role: Staff,
               idempotency_key: Annotated[Optional[UUID], Header(
                   description="A new UUID for each thing done; the same one when "
                               "sending it again.")] = None) -> None:
    if idempotency_key is None:
        return
    scope = "|".join((request.state.device.id, role, request.method, request.scope["path"],
                      str(idempotency_key)))
    body = _fingerprint(await request.body())
    stored = (await run_in_threadpool(_load)).get(scope)
    if stored is None or _lapsed(stored):
        request.state.once = Pending(scope, body)
        return
    if stored["body"] != body:
        raise ApiError(422, "idempotency_key_reused",
                       "That request was already used for something else. Try again.")
    raise Replay(stored)


def _lapsed(entry: dict) -> bool:
    return now_local() - parse_iso(entry["at"]) >= KEEP


def _store(pending: Pending, response: Response) -> None:
    def add(entries: dict) -> dict:
        kept = {k: e for k, e in entries.items() if not _lapsed(e)}
        kept[pending.scope] = {"at": to_iso(now_local()), "body": pending.body,
                               "status": response.status_code,
                               "answer": json.loads(response.body)}
        return kept
    storage.update_json(paths.idempotency_file(), {}, add, compact=True)


async def keep(request: Request, response: Response) -> None:
    """Store the answer to a keyed request, if it's one to give back."""
    pending = getattr(request.state, "once", None)
    if pending is not None and (200 <= response.status_code < 300
                                or response.status_code in _ALSO_STORED):
        await run_in_threadpool(_store, pending, response)
