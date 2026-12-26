"""
Closing forgotten shifts on time, even when nobody has the board open: the
automatic clock-out (repo.sweep_and_open_shifts), once at start-up and then
every minute while the app runs (main._serve).

An asyncio task rather than a thread, because it waits its turn with the
saves people make (routes/network), and a thread can't take that lock.
"""

from __future__ import annotations

import asyncio

from . import repo
from .routes import network

EVERY_SECONDS = 60.0


async def sweep_tick() -> None:
    """Close every shift that's due, between two saves."""
    async with network._one_save_at_a_time():
        await asyncio.to_thread(repo.sweep_and_open_shifts)


async def run() -> None:
    """Sweep now and every minute until cancelled. Nothing that goes wrong
    stops it; the console says what did."""
    while True:
        try:
            await sweep_tick()
        except Exception as exc:
            print(f"Couldn't check for shifts to clock out automatically: {exc!r}")
        await asyncio.sleep(EVERY_SECONDS)
