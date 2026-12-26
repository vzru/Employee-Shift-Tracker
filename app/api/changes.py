"""
The change feed: which areas of the app changed since it last asked, so it
reloads only the screens that show them (app/changes.py keeps count). A
request can be held until something changes, instead of asking again and
again.
"""

from __future__ import annotations

import asyncio
from collections import Counter
from typing import Annotated, Callable, Optional

from fastapi import Query, Request

from .. import changes
from .route import open_router
from .schemas import ApiModel

router = open_router()

MAX_WAIT = 25
# A held request looks for changes this often.
CHECK_SECONDS = 0.5
# Requests held for one device at a time; more than that are answered at once.
MAX_HELD = 2

_held: Counter[str] = Counter()     # by device id; only touched on the event loop
# True once the app is closing, when held requests are answered so they don't
# hold it up. main._serve puts its own in.
closing: Callable[[], bool] = lambda: False


class Changes(ApiModel):
    epoch: str
    seq: int
    # What changed; missing when ``reset`` is there instead.
    areas: list[str] = []
    # True when what changed isn't known any more: reload everything.
    reset: bool = False


@router.get("/changes", operation_id="changes", response_model_exclude_unset=True)
async def feed(
    request: Request,
    epoch: Annotated[Optional[str], Query(description="The epoch that came with since.")] = None,
    since: Annotated[Optional[int], Query(ge=0, description="The seq of the last answer.")] = None,
    wait: Annotated[int, Query(ge=0, le=MAX_WAIT, description="Seconds to hold the request while "
                                                              "nothing has changed.")] = 0,
) -> Changes:
    """What changed after ``since``. The first call sends neither ``epoch``
    nor ``since`` and gets where the count is now."""
    if epoch is None and since is None:
        epoch, seq = changes.now()
        return Changes(epoch=epoch, seq=seq, areas=[])
    now_epoch, seq, areas = changes.since(epoch, since)
    device = request.state.device.id
    if areas == [] and wait and _held[device] < MAX_HELD:
        _held[device] += 1
        try:
            now_epoch, seq, areas = await _hold(request, epoch, since, wait)
        finally:
            _held[device] -= 1
            if not _held[device]:
                del _held[device]
    if areas is None:
        return Changes(epoch=now_epoch, seq=seq, reset=True)
    return Changes(epoch=now_epoch, seq=seq, areas=areas)


async def _hold(request: Request, epoch: str, since: int, wait: int):
    """changes.since once there's something to say, ``wait`` seconds are up,
    the device has hung up or the app is closing. Reads no file and holds no
    lock meanwhile."""
    clock = asyncio.get_running_loop().time
    until = clock() + wait
    gone = asyncio.create_task(_hung_up(request))
    try:
        while True:
            left = until - clock()
            if left > 0:
                await asyncio.wait((gone,), timeout=min(CHECK_SECONDS, left))
            found = changes.since(epoch, since)
            if found[2] != [] or left <= 0 or gone.done() or closing():
                return found
    finally:
        gone.cancel()


async def _hung_up(request: Request) -> None:
    """Returns when the device has closed the connection, so a request it
    gave up on doesn't count towards MAX_HELD."""
    while (await request.receive())["type"] != "http.disconnect":
        pass
