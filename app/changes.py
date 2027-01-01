"""
What changed, and when: the counter behind the API's change feed
(GET /api/v1/changes, app/api/changes.py), so the iPad and Mac app reloads a
screen only when something on it may have changed.

Every save of a data file counts one up and notes which areas of the app the
file belongs to (storage.write_json calls ``saved``). An app asks for what
came after the count it last saw. It's all kept in memory: each start of the
server is a new ``epoch``, and an app that comes back with an older one
reloads everything.

Nothing here reads a file or takes the data lock, so asking is always quick,
and safe from the event loop.
"""

from __future__ import annotations

import re
import secrets
import threading
from collections import deque
from pathlib import Path
from typing import Iterable, Optional

from . import paths

# How many saves back the feed can say what changed. An app further behind
# reloads everything.
KEEP = 1000

# Which areas each file belongs to. docs/apple-api/README.md lists them for
# the app's developer.
_FILES = (
    (paths.employees_file, ("employees", "reference", "board")),
    (paths.admin_file, ("settings", "reference", "board")),
    (paths.holidays_file, ("holidays",)),
    (paths.schedule_templates_file, ("templates",)),
    (paths.business_hours_file, ("schedule_setup", "board")),
    (paths.staffing_file, ("schedule_setup",)),
    (paths.availability_file, ("schedule_setup",)),
    (paths.time_off_file, ("schedule_setup",)),
    (paths.cash_settings_file, ("cash_settings",)),
    (paths.cash_names_file, ("cash_settings",)),
    (paths.review_file, ("review",)),
)
# The files of one week, "{}" being the week's start date.
_WEEK_FILES = {
    "shifts": ("shifts:{}", "board"),
    "adjustments": ("shifts:{}",),
    "schedule": ("schedule:{}", "board"),
}
_WEEK = re.compile(r"\d{4}/week-(\d{4}-\d{2}-\d{2})/(\w+)\.json")
_CASH_DAY = re.compile(r"cash/\d{4}/(\d{4}-\d{2}-\d{2})\.json")

_lock = threading.Lock()
_epoch = secrets.token_hex(8)
_seq = 0
_log: deque[tuple[str, ...]] = deque(maxlen=KEEP)     # the areas of the last saves, newest last


def areas_of(file: Path) -> tuple[str, ...]:
    """The areas a data file belongs to. None for one the app shows nothing
    of: the approved devices, the API's own notes, the passes, backups."""
    for known, areas in _FILES:
        if file == known():
            return areas
    try:
        name = file.relative_to(paths.data_dir()).as_posix()
    except ValueError:
        return ()
    if week := _WEEK.fullmatch(name):
        return tuple(area.format(week[1]) for area in _WEEK_FILES.get(week[2], ()))
    if day := _CASH_DAY.fullmatch(name):
        return (f"cash:{day[1]}",)
    return ()


def saved(file: Path) -> None:
    """Note that a data file was just written (or removed)."""
    areas = areas_of(file)
    if areas:
        _note(areas)


def _note(areas: tuple[str, ...]) -> None:
    global _seq
    with _lock:
        _seq += 1
        _log.append(areas)


def undo_changed(weeks: Iterable[str]) -> None:
    """Note that what Undo or Redo offers on these schedule weeks may have
    changed. That's saved after the weeks themselves (app/schedule_undo.py),
    and can be offered on a week that didn't change."""
    areas = tuple(f"schedule:{week}" for week in sorted(set(weeks)))
    if areas:
        _note(areas)


def start_over() -> None:
    """A new epoch, so every app reloads everything: for a change that
    didn't go through ``saved`` file by file (a cash backup restored)."""
    global _epoch
    with _lock:
        _epoch = secrets.token_hex(8)
        _log.clear()


def now() -> tuple[str, int]:
    """The epoch and the count as they are."""
    with _lock:
        return _epoch, _seq


def since(epoch: Optional[str], seq: Optional[int]) -> tuple[str, int, Optional[list[str]]]:
    """The epoch and the count now, and the areas that changed after ``seq``
    in ``epoch``; None instead of the areas when that can't be said, and
    everything has to be reloaded."""
    with _lock:
        behind = None if seq is None or epoch != _epoch else _seq - seq
        if behind is None or not 0 <= behind <= len(_log):
            return _epoch, _seq, None
        recent = list(_log)[len(_log) - behind:]
        return _epoch, _seq, sorted({area for areas in recent for area in areas})
