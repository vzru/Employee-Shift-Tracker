"""
The review list: clock-ins and clock-outs from the iPad and Mac app that a
manager should look at (see app/punches.py). Nothing a device saved while it
was offline is lost: what couldn't be recorded ends up here.

Shown on the admin home page until someone dismisses it. Dismissing changes
no shift; those are fixed on the Shifts page.

data/api/review.json, oldest first, items dropped after 60 days::

    [{"id", "kind", "punch_id", "employee_id", "shift_id", "week_key",
      "action", "time", "device", "code", "created"}]
"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any, Optional

from . import audit, paths, repo, storage
from .timeutil import format_ampm, now_local, parse_iso, to_iso

KEEP = timedelta(days=60)

# What an item is about ("kind"):
# a clock-out for a shift that was closed automatically and then changed, or
# that came too long after it (every needs_review answer);
LATE_OUT = "late_out_after_edit"
# a punch saved offline that was refused;
OFFLINE_REFUSED = "offline_punch_refused"
# a clock-in and clock-out saved offline that make a shift longer than the
# automatic clock-out allows. The shift is recorded, with those times.
LONG_PAIR = "long_offline_pair"

DISMISSED = "Taken off the list"
GONE = "That was already taken off the list."

# Why a punch was refused, by its error code (app/punches.py).
_REASONS = {
    "already_clocked_in": "they were already clocked in",
    "already_clocked_out": "they had already clocked out",
    "not_clocked_in": "they weren't clocked in then",
    "out_before_in": "they clocked in after that",
    "overlaps_shift": "they already have a shift then",
    "too_old": "it arrived more than 7 days late",
    "time_in_future": "it was ahead of the main PC's clock",
    "employee_inactive": "they aren't active any more",
    "employee_not_found": "there's no such employee",
    "role_not_held": "they don't have that role any more",
    "role_required": "it didn't say which role",
}


def _kept(items: list[dict], now: datetime) -> list[dict]:
    return [i for i in items if now - parse_iso(i["created"]) < KEEP]


def load() -> list[dict]:
    """The items still to look at, oldest first."""
    return _kept(storage.read_json(paths.review_file(), default=[]), now_local())


def item(kind: str, *, punch_id: str, employee_id: str, action: str, time: str, device: str,
         code: str, shift_id: Optional[str] = None, week_key: Optional[str] = None) -> dict:
    return {"id": repo.new_id(), "kind": kind, "punch_id": punch_id, "employee_id": employee_id,
            "shift_id": shift_id, "week_key": week_key, "action": action, "time": time,
            "device": device, "code": code, "created": to_iso(now_local())}


def add(new: list[dict]) -> None:
    """Put items on the list. A punch is only ever on it once."""
    def change(items: list[dict]) -> list[dict]:
        items = _kept(items, now_local())
        there = {i["punch_id"] for i in items}
        return items + [i for i in new if i["punch_id"] not in there]
    storage.update_json(paths.review_file(), [], change)


def dismiss(item_id: str) -> bool:
    """Take an item off the list, for the signed-in manager or admin. False
    when it isn't there: someone else dismissed it, or it got too old."""
    with storage.locked():
        items = load()
        gone = next((i for i in items if i["id"] == item_id), None)
        if gone is None:
            return False
        storage.write_json(paths.review_file(), [i for i in items if i is not gone])
    audit.log("punch_review_dismissed", "admin", kind=gone["kind"], code=gone["code"],
              employee_id=gone["employee_id"], punch_id=gone["punch_id"], punch=gone["action"],
              punch_time=gone["time"], device=gone["device"], shift_id=gone["shift_id"])
    return True


def _text(i: dict) -> str:
    at = parse_iso(i["time"])
    when = f"{at:%a %b} {at.day}, {format_ampm(at)}"
    what = "clock-in" if i["action"] == "in" else "clock-out"
    if i["kind"] == LONG_PAIR:
        return (f"The shift ending {when} was clocked on {i['device']} while it was offline, and is "
                "longer than the automatic clock-out limit. Its times were kept: check that "
                "they're right.")
    if i["kind"] == LATE_OUT:
        return (f"The {what} at {when} on {i['device']} wasn't recorded: the shift had already "
                "been closed or changed. Check when it really ended.")
    return (f"The {what} at {when}, saved on {i['device']} while it was offline, wasn't recorded: "
            f"{_REASONS.get(i['code'], i['code'])}.")


def rows(names: dict[str, str]) -> list[dict[str, Any]]:
    """The items with what a page or the app shows for each: the employee's
    name (from ``names``) and a plain sentence."""
    return [{**i, "name": names.get(i["employee_id"], f"(unknown {i['employee_id']})"),
             "text": _text(i)} for i in load()]
