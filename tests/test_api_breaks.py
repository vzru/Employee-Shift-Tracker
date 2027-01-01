"""Breaks from the app's kiosk, which go through the same code as the web
kiosk's "Take a break" (app/breaks.py)."""

from __future__ import annotations

import uuid
from datetime import timedelta

import pytest

from app import breaks, changes, repo
from app.models import Shift
from app.timeutil import to_iso, to_offset_iso
from tests.api_client import V1, approved, audit_log, error, lan, sign_in  # noqa: F401
from tests.conftest import new_client
from tests.test_api_punches import H, MIN, clock, done, ipad, make, shifts  # noqa: F401
from tests.test_dst_and_overnight import toronto  # noqa: F401

URL = f"{V1}/kiosk/breaks"


@pytest.fixture
def on_shift(ipad, clock, monkeypatch):
    """Sam, clocked in since noon; it's 3 PM."""
    monkeypatch.setattr(breaks, "now_local", lambda: clock.now)
    monkeypatch.setattr("app.api.kiosk.now_local", lambda: clock.now)
    clock.now -= 3 * H
    done(ipad, make("in", clock.now), 201)
    clock.now += 3 * H
    return ipad


def kept() -> list:
    """The breaks stored on the first shift."""
    return Shift(**shifts()[0]).breaks


def add(client, at, minutes=30, emp="e1", break_id=None):
    return client.post(URL, json={"break_id": break_id or str(uuid.uuid4()), "employee_id": emp,
                                  "start": to_offset_iso(at), "minutes": minutes})


def change(client, break_id, emp="e1", **fields):
    return client.patch(f"{URL}/{break_id}", json={"employee_id": emp, **fields})


def remove(client, break_id, emp="e1"):
    return client.delete(f"{URL}/{break_id}", params={"employee_id": emp})


def test_taking_one(on_shift, clock, lan):
    made = str(uuid.uuid4())
    r = add(on_shift, clock.now, break_id=made)
    got = r.json()
    assert r.status_code == 201 and set(got) == {"result", "duplicate", "break", "shift", "message"}
    span = {"id": made, "start": to_offset_iso(clock.now), "end": to_offset_iso(clock.now + 30 * MIN),
            "minutes": 30}
    assert got["break"] == span and got["shift"]["breaks"] == [span]
    assert got["result"] == "break_added" and not got["duplicate"]
    assert got["message"] == "Sam P. on break until 3:30 PM" and got["shift"]["clock_out"] is None
    entry = audit_log(lan)[-1]
    assert (entry["action"], entry["actor"], entry["name"], entry["minutes"], entry["via"]) == (
        "break_added", "kiosk", "Sam Pike", 30, "api")
    # Sent again, the same answer, and still one break.
    r = add(on_shift, clock.now, break_id=made)
    assert r.status_code == 200 and r.json() == {**got, "duplicate": True}
    assert len(kept()) == 1


def test_the_same_as_the_webs(on_shift, clock):
    """Stored alike, and each can change the other's."""
    web = new_client()
    web.post("/break", data={"employee_id": "e1", "minutes": 15,
                             "timestamp": to_iso(clock.now - H)[:16]})
    [by_web] = kept()
    assert remove(on_shift, by_web.id).status_code == 200 and kept() == []
    got = add(on_shift, clock.now - H, 15).json()
    [by_app] = kept()
    assert by_app.model_dump(exclude={"id"}) == by_web.model_dump(exclude={"id"})
    assert got["message"] == "Sam P. break saved: 2:00 PM – 2:15 PM"
    web.post("/break", data={"employee_id": "e1", "break_id": by_app.id, "action": "remove"})
    assert kept() == []


def test_changing_and_removing(on_shift, clock, lan):
    one = add(on_shift, clock.now).json()["break"]["id"]
    got = change(on_shift, one, minutes=15).json()
    assert got["result"] == "break_changed" and got["break"]["end"] == to_offset_iso(clock.now + 15 * MIN)
    got = change(on_shift, one, start=to_offset_iso(clock.now - H)).json()
    assert (got["break"]["id"], got["break"]["minutes"]) == (one, 15)
    assert [(b.id, b.start, b.minutes) for b in kept()] == [(one, to_iso(clock.now - H), 15)]
    assert audit_log(lan)[-1]["action"] == "break_changed"
    got = remove(on_shift, one).json()
    assert got["break"] is None and got["shift"]["breaks"] == [] and got["result"] == "break_removed"
    assert got["message"] == "Sam P. break removed"
    for r in (change(on_shift, one, minutes=15), remove(on_shift, one)):
        assert error(r, 404, "not_found")["message"] == (
            "That break was changed or removed since. Try again.")


def test_refused(on_shift, clock):
    add(on_shift, clock.now - H)
    for start, minutes, field, text in (
            (clock.now, 20, "minutes", "Choose a break of 15 to 90 minutes."),
            (clock.now, 0, "minutes", "Choose a break of 15 to 90 minutes."),
            (clock.now + 6 * MIN, 15, "start", "That break hasn't started yet. Check the time."),
            (clock.now - 4 * H, 15, "start", "A break can't start before the clock-in."),
            (clock.now - H - 15 * MIN, 30, "start", "That overlaps the break 2:00 PM – 2:30 PM.")):
        assert error(add(on_shift, start, minutes), 400, "validation_failed")["fields"] == {field: text}
    error(change(on_shift, kept()[0].id, minutes=0), 400, "validation_failed")
    assert len(kept()) == 1
    assert error(add(on_shift, clock.now, emp="e2"), 409, "not_clocked_in")["message"] == (
        "Bo R. isn't clocked in.")
    for r in (add(on_shift, clock.now, emp="nobody"), change(on_shift, "x", emp="nobody"),
              remove(on_shift, "x", emp="nobody")):
        error(r, 404, "employee_not_found")
    error(on_shift.post(URL, json={"break_id": "x", "employee_id": "e1", "minutes": 15,
                                   "start": to_offset_iso(clock.now)}), 422, "invalid_request")
    error(on_shift.post(URL, json={"break_id": str(uuid.uuid4()), "employee_id": "e1",
                                   "minutes": 15, "start": to_iso(clock.now)}), 422, "offset_required")


def test_only_while_clocked_in(on_shift, clock):
    one = add(on_shift, clock.now - H).json()["break"]["id"]
    out = done(on_shift, make("out", clock.now))
    # Hours are without the break, as on the web kiosk.
    assert out["shift"]["hours"] == 2.5 and out["shift"]["breaks"][0]["id"] == one
    for r in (add(on_shift, clock.now), change(on_shift, one, minutes=15), remove(on_shift, one)):
        error(r, 409, "not_clocked_in")
    assert len(kept()) == 1


def test_on_the_board(on_shift, clock):
    before = on_shift.get(f"{V1}/kiosk/board").json()
    assert before["break_choices"] == {"minutes": [15, 30, 45, 60, 75, 90], "default_minutes": 30,
                                       "max_future_seconds": 300}
    at = changes.now()
    add(on_shift, clock.now)
    assert "board" in changes.since(*at)[2]
    board = on_shift.get(f"{V1}/kiosk/board").json()
    card = next(c for d in board["departments"] for c in d["cards"] if c["open_shift"])
    assert [b["minutes"] for b in card["open_shift"]["breaks"]] == [30]
    assert card["week_shifts"][0]["breaks"] == card["open_shift"]["breaks"]
    assert board["version"] != before["version"]
    # A break that outlasts the shift counts only until the clock-out.
    clock.now += 10 * MIN
    assert done(on_shift, make("out", clock.now))["shift"]["hours"] == 3.0


def test_times_in_any_offset(on_shift, clock, toronto):
    got = on_shift.post(URL, json={"break_id": str(uuid.uuid4()), "employee_id": "e1", "minutes": 15,
                                   "start": "2026-11-16T19:30:00Z"}).json()
    assert got["break"]["start"] == "2026-11-16T14:30:00-05:00"


def test_who_may(on_shift, clock):
    """Any approved device, without a sign-in, as on the web kiosk; and no
    other."""
    assert add(approved(), clock.now).status_code == 201
    stranger = new_client("192.168.1.77")
    r = stranger.post(URL, json={})
    assert r.status_code in (401, 403) and "error" in r.json()
