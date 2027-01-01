"""Clock-ins and clock-outs from the iPad and Mac app: what each does, why it
can be refused, batches saved offline, and undoing (contract section 5)."""

from __future__ import annotations

import json
import re
import threading
import uuid
from datetime import datetime, timedelta
from pathlib import Path

import pytest

from app import audit, board, network, paths, punches, repo, review, storage, timeutil
from app.timeutil import parse_iso, to_iso, to_offset_iso
from tests.api_client import (
    V1, approved, ask, audit_log, device, error, key_of, lan, sign_in,  # noqa: F401
)
from tests.test_dst_and_overnight import toronto  # noqa: F401

PUNCHES = f"{V1}/kiosk/punches"
H, MIN = timedelta(hours=1), timedelta(minutes=1)
MONDAY = datetime(2026, 11, 16)                 # weeks start on Sunday the 15th
ROLES = [{"id": "r1", "title": "Cook", "department": "Restaurant", "hourly_rate": 23.45},
         {"id": "r2", "title": "Server", "department": "Bar", "hourly_rate": 21.0}]


class Clock:
    def __init__(self, now: datetime):
        self.now = now

    def __call__(self) -> datetime:
        return self.now


@pytest.fixture
def clock(monkeypatch):
    """The main PC's clock where clock-ins look at it: Monday, 3 PM."""
    c = Clock(MONDAY + 15 * H)
    for module in (repo, punches, review, board, audit):
        monkeypatch.setattr(module, "now_local", c)
    return c


@pytest.fixture
def ipad(lan, clock, make_employee):
    make_employee(first="Sam", last="Pike", roles=ROLES)
    make_employee("e2", first="Bo", last="Reid", roles=ROLES)
    return approved()


def settings(*, limit=None, closes=None, undo=None):
    """Automatic clock-out after ``limit`` hours, or at ``closes`` every day;
    undo for ``undo`` minutes. Each is off until asked for."""
    def change(admin):
        s = admin.settings
        if limit is not None:
            s.auto_clockout.enabled, s.auto_clockout.threshold_hours = True, limit
        if closes is not None:
            s.auto_clockout.schedule_enabled, s.auto_clockout.schedule = True, [closes] * 7
        if undo is not None:
            s.clock_safety.enabled, s.clock_safety.buffer_minutes = True, undo
    repo.update_admin(change)


def make(action, at, emp="e1", role="r1", offline=False, pid=None):
    body = {"punch_id": pid or str(uuid.uuid4()), "employee_id": emp, "action": action,
            "time": to_offset_iso(at), "recorded_offline": offline}
    if action == "in" and role is not None:
        body["role_id"] = role
    return body


def later(action, at, **kw):
    """One saved while the device was offline."""
    return make(action, at, offline=True, **kw)


def send(client, body):
    return client.post(PUNCHES, json=body)


def done(client, body, status=200):
    r = send(client, body)
    assert r.status_code == status, r.text
    return r.json()


def batch(client, *bodies):
    r = client.post(f"{PUNCHES}/batch", json={"punches": list(bodies)})
    assert r.status_code == 200, r.text
    results = r.json()["results"]
    assert [x["punch_id"] for x in results] == [b["punch_id"] for b in bodies]
    return results


def said(results):
    """Each answer in a word: its result, or its error code."""
    return [x["result"] if "result" in x else x["error"]["code"] for x in results]


def shifts(emp="e1"):
    found = [s for _, s in repo.recent_shifts(6) if s["employee_id"] == emp]
    return sorted(found, key=lambda s: s["clock_in"])


def times(emp="e1"):
    return [(s["clock_in"], s["clock_out"]) for s in shifts(emp)]


def span(start, end=None):
    return (to_iso(start), to_iso(end) if end else None)


def stored(pid):
    return storage.read_json(paths.punches_file(), {})[str(uuid.UUID(pid))]


# --- One punch ------------------------------------------------------------------

class TestInAndOut:
    def test_in_then_out(self, ipad, clock):
        first = make("in", clock.now)
        r = send(ipad, first)
        got = r.json()
        assert r.status_code == 201 and got["result"] == "clocked_in" and not got["duplicate"]
        assert got["message"] == "Sam P. clocked in at 3:00 pm"
        shift_id = got["shift"].pop("id")
        assert got["shift"] == {
            "week_key": "2026-11-15", "employee_id": "e1", "role_id": "r1", "role_title": "Cook",
            "department": "Restaurant", "clock_in": to_offset_iso(clock.now), "clock_out": None,
            "hours": None, "auto_clocked_out": False, "breaks": []}
        clock.now += 2.5 * H
        got = done(ipad, make("out", clock.now))
        assert got["result"] == "clocked_out" and got["shift"]["id"] == shift_id
        assert got["shift"]["hours"] == 2.5 and got["message"] == "Sam P. clocked out at 5:30 pm"
        [s] = shifts()
        assert s["in_punch_id"] == first["punch_id"] and s["out_punch_id"]
        assert s["hourly_rate"] == 23.45 and s["edited"] is False

    def test_never_a_toggle(self, ipad, clock):
        """The web board's undo-by-second-tap doesn't apply here."""
        settings(undo=15)
        done(ipad, make("in", clock.now), 201)
        body = error(send(ipad, make("in", clock.now)), 409, "already_clocked_in")
        assert body["details"]["shift"]["clock_out"] is None
        assert body["message"] == "Sam P. is already clocked in, since 3:00 pm."
        done(ipad, make("out", clock.now + MIN))
        clock.now += 2 * MIN
        assert len(shifts()) == 1
        done(ipad, make("in", clock.now), 201)
        assert len(shifts()) == 2

    def test_any_offset(self, ipad, clock, toronto):
        body = {**make("in", clock.now), "time": "2026-11-16T20:00:00.75Z"}
        assert done(ipad, body, 201)["shift"]["clock_in"] == "2026-11-16T15:00:00-05:00"

    def test_one_opened_by_someone_else(self, ipad, clock, make_shift):
        make_shift(to_iso(clock.now - 3 * H), None, shift_id="web")
        got = done(ipad, make("out", clock.now))
        assert got["shift"]["id"] == "web" and got["shift"]["hours"] == 3

    def test_an_inactive_employees_out(self, ipad, clock, make_shift):
        make_shift(to_iso(clock.now - 3 * H), None)
        repo.save_employees([e.model_copy(update={"active": False}) for e in repo.load_employees()])
        assert done(ipad, make("out", clock.now))["result"] == "clocked_out"
        error(send(ipad, make("in", clock.now)), 409, "employee_inactive")

    def test_logged(self, ipad, lan, clock):
        done(ipad, later("in", clock.now - H), 201)
        entry = audit_log(lan)[-1]
        assert (entry["action"], entry["actor"], entry["via"]) == ("clock_in", "kiosk", "api")
        assert entry["pc"] == entry["device"] == "Front desk iPad" and entry["name"] == "Sam Pike"
        assert entry["punch_time"] == to_iso(clock.now - H) and entry["recorded_offline"] is True
        assert entry["received_at"] == to_iso(clock.now)
        send(ipad, make("in", clock.now))
        entry = audit_log(lan)[-1]
        assert (entry["action"], entry["code"]) == ("punch_refused", "already_clocked_in")
        text = (lan / "audit.log").read_text("utf-8") + paths.punches_file().read_text("utf-8")
        assert key_of(ipad) not in text and "23.45" not in text

    def test_a_sweep_during_it_says_the_api_too(self, ipad, lan, clock, make_shift):
        settings(limit=10)
        make_shift(to_iso(clock.now - 11 * H), None, emp_id="e2")
        done(ipad, make("in", clock.now), 201)
        swept = [e for e in audit_log(lan) if e["action"] == "shift_auto_clocked_out"]
        assert [(e["actor"], e["via"]) for e in swept] == [("system", "api")]


class TestBounds:
    def test_a_little_ahead_is_now(self, ipad, clock):
        pid = str(uuid.uuid4())
        got = done(ipad, make("in", clock.now + 2 * MIN, pid=pid), 201)
        assert got["shift"]["clock_in"] == to_offset_iso(clock.now)
        entry = stored(pid)
        assert (entry["time"], entry["wrote"]) == (to_iso(clock.now + 2 * MIN), to_iso(clock.now))
        got = done(ipad, make("out", clock.now + MIN))
        assert got["shift"]["clock_out"] == to_offset_iso(clock.now)

    @pytest.mark.parametrize("action", ["in", "out"])
    def test_refused(self, ipad, clock, action):
        error(send(ipad, make(action, clock.now + 2 * MIN + timedelta(seconds=1))),
              400, "time_in_future")
        error(send(ipad, make(action, clock.now - timedelta(days=7, seconds=1))), 400, "too_old")
        assert shifts() == []

    def test_a_week_back_is_allowed(self, ipad, clock):
        done(ipad, make("in", clock.now - timedelta(days=7)), 201)


class TestClockInRefusals:
    def test_who_and_which_role(self, ipad, clock):
        far = clock.now + 5 * H     # checked last, so each says what's wrong first
        error(send(ipad, make("in", far, emp="nobody", role=None)), 404, "employee_not_found")
        error(send(ipad, make("in", far, role=None)), 400, "role_required")
        error(send(ipad, make("in", far, role="r9")), 409, "role_not_held")
        error(send(ipad, make("in", far)), 400, "time_in_future")
        error(send(ipad, make("out", clock.now, emp="nobody")), 404, "employee_not_found")

    def test_before_a_later_shift(self, ipad, clock, make_shift):
        make_shift(to_iso(clock.now - 4 * H), to_iso(clock.now - 2 * H), shift_id="s1")
        body = error(send(ipad, make("in", clock.now - 5 * H)), 409, "overlaps_shift")
        assert body["details"]["shift"]["id"] == "s1"
        assert "(11:00 am to 1:00 pm)" in body["message"]
        error(send(ipad, make("in", clock.now - 3 * H)), 409, "overlaps_shift")
        # Exactly when it ended is a role change.
        done(ipad, make("in", clock.now - 2 * H, role="r2"), 201)

    def test_a_voided_shift_is_no_obstacle(self, ipad, clock, make_shift):
        make_shift(to_iso(clock.now - 4 * H), to_iso(clock.now - 2 * H), voided=True)
        done(ipad, make("in", clock.now - 3 * H), 201)

    def test_saturday_night_sent_on_monday(self, ipad, clock, make_shift):
        """Another storage week: weeks start on Sunday."""
        sunday = MONDAY - 24 * H
        make_shift(to_iso(sunday + 10 * H), to_iso(sunday + 18 * H))
        error(send(ipad, later("in", sunday - 2 * H)), 409, "overlaps_shift")

    def test_a_shift_edited_out_of_its_week(self, ipad, clock, make_shift):
        """Edited shifts stay in the week file they were in."""
        sid = make_shift("2026-11-04T09:00:00", "2026-11-04T17:00:00")
        repo.update_shift(datetime(2026, 11, 1).date(), sid, to_iso(clock.now - 3 * H),
                          to_iso(clock.now - H))
        error(send(ipad, make("in", clock.now - 2 * H)), 409, "overlaps_shift")


class TestClockOutRefusals:
    def test_not_in(self, ipad, clock):
        body = error(send(ipad, make("out", clock.now)), 409, "not_clocked_in")
        assert body["message"] == "Sam P. isn't clocked in." and "details" not in body

    def test_before_the_clock_in(self, ipad, clock, make_shift):
        make_shift(to_iso(clock.now - 2 * H), None)
        error(send(ipad, make("out", clock.now - 3 * H)), 400, "out_before_in")

    def test_soon_after_a_real_one(self, ipad, clock, make_shift):
        make_shift(to_iso(clock.now - 6 * H), to_iso(clock.now - 2 * H))
        ended = clock.now - 2 * H
        error(send(ipad, make("out", ended - H)), 409, "already_clocked_out")
        error(send(ipad, make("out", ended)), 409, "already_clocked_out")
        body = error(send(ipad, make("out", ended + timedelta(seconds=15))), 409, "already_clocked_out")
        assert body["message"] == "Sam P. already clocked out at 1:00 pm."
        error(send(ipad, make("out", ended + H)), 409, "already_clocked_out")
        error(send(ipad, make("out", ended + 2 * H)), 409, "not_clocked_in")

    def test_would_cover_another_shift(self, ipad, clock, make_shift):
        make_shift(to_iso(clock.now - 8 * H), None, shift_id="open")
        make_shift(to_iso(clock.now - 4 * H), to_iso(clock.now - 3 * H), shift_id="other")
        body = error(send(ipad, make("out", clock.now)), 409, "overlaps_shift")
        assert body["details"]["shift"]["id"] == "other"
        assert done(ipad, make("out", clock.now - 4 * H))["shift"]["hours"] == 4

    def test_other_peoples_shifts_dont_matter(self, ipad, clock, make_shift):
        make_shift(to_iso(clock.now - 4 * H), None, emp_id="e2")
        error(send(ipad, make("out", clock.now)), 409, "not_clocked_in")
        done(ipad, make("in", clock.now), 201)


class TestLateOuts:
    """A clock-out for a shift the app already closed automatically."""

    @pytest.fixture
    def closed(self, ipad, clock, make_shift):
        """Clocked in on Monday at 3 PM, closed at 1 AM."""
        settings(limit=24, closes="01:00")
        done(ipad, make("in", clock.now), 201)
        clock.now = MONDAY + 25.5 * H
        repo.sweep_and_open_shifts()
        assert times() == [span(MONDAY + 15 * H, MONDAY + 25 * H)]
        return ipad

    def test_the_real_time_replaces_it(self, closed, lan, clock):
        pid = str(uuid.uuid4())
        got = done(closed, later("out", MONDAY + 23 * H, pid=pid))
        assert got["result"] == "clocked_out" and got["shift"]["hours"] == 8
        assert got["shift"]["auto_clocked_out"] is False
        [s] = shifts()
        assert s["edited"] is False and s["out_punch_id"] == pid
        assert stored(pid)["late_correction"] is True and review.load() == []
        assert audit_log(lan)[-1]["note"] == "clock-out sent late from Front desk iPad"

    def test_after_an_edit_a_manager_looks(self, closed):
        [s] = shifts()
        repo.update_shift(datetime(2026, 11, 15).date(), s["id"], s["clock_in"], s["clock_out"],
                          edited=True)
        body = later("out", MONDAY + 23 * H)
        error(send(closed, body), 409, "needs_review")
        assert times() == [span(MONDAY + 15 * H, MONDAY + 25 * H)]
        [item] = review.load()
        assert (item["kind"], item["shift_id"], item["week_key"]) == (
            "late_out_after_edit", s["id"], "2026-11-15")
        assert error(send(closed, body), 409, "needs_review")["details"]["duplicate"] is True
        assert len(review.load()) == 1

    def test_past_the_limit_a_manager_looks(self, ipad, clock, make_shift):
        settings(limit=10)
        make_shift(to_iso(clock.now - 14 * H), to_iso(clock.now), auto_clocked_out=True)
        error(send(ipad, make("out", clock.now - 3 * H)), 409, "needs_review")
        assert len(review.load()) == 1      # sent as it happened, but nothing was recorded
        assert done(ipad, make("out", clock.now - 5 * H))["shift"]["hours"] == 9

    @pytest.mark.parametrize("late", [timedelta(0), 5 * MIN, 6 * H])
    def test_after_closing_is_the_usual_tap(self, closed, clock, late):
        clock.now = MONDAY + 40 * H
        pid = str(uuid.uuid4())
        got = done(closed, later("out", MONDAY + 25 * H + late, pid=pid))
        assert got["result"] == "closed_at_closing_time" and got["shift"]["auto_clocked_out"]
        assert got["message"] == ("Sam P. was automatically clocked out at closing time, "
                                  "Tue 1:00 AM. Ask a manager if that's wrong.")
        assert times() == [span(MONDAY + 15 * H, MONDAY + 25 * H)]
        assert stored(pid)["wrote"] is None and review.load() == []

    def test_much_later_is_a_missed_clock_in(self, closed, clock):
        clock.now = MONDAY + 40 * H
        error(send(closed, later("out", MONDAY + 31.1 * H)), 409, "not_clocked_in")
        assert [i["code"] for i in review.load()] == ["not_clocked_in"]

    def test_days_later(self, closed, clock):
        clock.now = MONDAY + 96 * H
        error(send(closed, later("out", MONDAY + 89 * H)), 409, "not_clocked_in")
        assert len(review.load()) == 1

    def test_a_tap_out_at_closing_time_itself(self, ipad, clock):
        """Nothing has swept yet: the punch does, and then finds it closed."""
        settings(closes="16:00")
        done(ipad, make("in", clock.now), 201)
        clock.now += 65 * MIN
        assert done(ipad, make("out", clock.now))["result"] == "closed_at_closing_time"
        assert times() == [span(MONDAY + 15 * H, MONDAY + 16 * H)]


class TestLateIns:
    def test_closed_at_a_closing_time_since(self, ipad, clock):
        settings(closes="01:00")
        clock.now = MONDAY + 26 * H
        pid = str(uuid.uuid4())
        got = done(ipad, later("in", MONDAY + 22 * H, pid=pid), 201)
        assert got["result"] == "closed_at_closing_time" and got["shift"]["hours"] == 3
        [s] = shifts()
        assert (s["clock_out"], s["auto_clocked_out"]) == (to_iso(MONDAY + 25 * H), True)
        assert s["opened_at"] == to_iso(MONDAY + 22 * H)
        assert stored(pid)["wrote"] == to_iso(MONDAY + 22 * H)

    def test_one_picked_by_hand_isnt(self, ipad, clock):
        """Backdated while online: only closing times from now on count."""
        settings(closes="01:00")
        clock.now = MONDAY + 26 * H
        got = done(ipad, make("in", MONDAY + 22 * H), 201)
        assert got["result"] == "clocked_in" and got["shift"]["clock_out"] is None
        assert shifts()[0]["opened_at"] == to_iso(clock.now)

    def test_past_the_limit_is_closed_by_the_next_sweep(self, ipad, clock):
        settings(limit=10)
        assert done(ipad, later("in", clock.now - 12 * H), 201)["result"] == "clocked_in"
        repo.sweep_and_open_shifts()
        assert times() == [span(clock.now - 12 * H, clock.now)] and shifts()[0]["auto_clocked_out"]


# --- Sent again -------------------------------------------------------------------

class TestRepeats:
    def test_the_first_answer_with_the_shift_now(self, ipad, clock):
        body = make("in", clock.now)
        first = done(ipad, body, 201)
        done(ipad, make("out", clock.now + MIN))
        # An iPad writes ids in capitals, and may write the same time in UTC.
        clock.now += H
        utc = timeutil.instant(parse_iso(shifts()[0]["clock_in"]))
        again = {**body, "punch_id": body["punch_id"].upper(), "time": utc.isoformat() + "Z"}
        got = done(ipad, again, 201)
        assert got["duplicate"] is True and got["shift"]["clock_out"] is not None
        assert (got["result"], got["message"]) == (first["result"], first["message"])
        assert len(shifts()) == 1 and len(storage.read_json(paths.punches_file(), {})) == 2

    def test_a_refusal(self, ipad, clock):
        body = make("out", clock.now)
        assert "details" not in error(send(ipad, body), 409, "not_clocked_in")
        done(ipad, make("in", clock.now - H), 201)
        assert error(send(ipad, body), 409, "not_clocked_in")["details"] == {"duplicate": True}
        assert shifts()[0]["clock_out"] is None

    def test_reused_for_something_else(self, ipad, clock):
        body = make("in", clock.now)
        done(ipad, body, 201)
        for other in ({"employee_id": "e2"}, {"action": "out"},
                      {"time": to_offset_iso(clock.now - timedelta(seconds=1))}):
            error(send(ipad, {**body, **other}), 409, "punch_id_reused")
        assert done(ipad, body, 201)["duplicate"] is True      # and the first is still known

    def test_from_a_device_removed_and_paired_again(self, ipad, clock):
        body = [later("in", clock.now - 5 * H), later("out", clock.now - 2 * H)]
        batch(ipad, *body)
        network.remove(network.load().pcs[0].id)
        error(send(ipad, body[0]), 403, "device_not_approved")
        code = ask(ipad).json()["code"]
        network.approve(code, "Front desk iPad", permissions=network.DevicePermissions(
            admin=False, cash=False))
        results = batch(ipad, *body)
        assert [r["duplicate"] for r in results] == [True, True]
        assert said(results) == ["clocked_in", "clocked_out"] and len(shifts()) == 1

    @pytest.mark.parametrize("gone", ["entry", "file"])
    def test_known_from_the_shift(self, ipad, clock, gone):
        """The app stopped between saving the shift and punches.json."""
        settings(undo=15)
        first, then = make("in", clock.now - H), make("out", clock.now)
        done(ipad, first, 201), done(ipad, then)
        if gone == "file":
            paths.punches_file().unlink()
        else:
            storage.write_json(paths.punches_file(), {})
        error(send(ipad, {**first, "employee_id": "e2"}), 409, "punch_id_reused")
        got = done(ipad, then)
        assert (got["result"], got["duplicate"]) == ("clocked_out", True)
        assert done(ipad, first, 201)["duplicate"] is True and len(shifts()) == 1
        assert ipad.post(f"{PUNCHES}/{then['punch_id']}/undo").status_code == 200

    def test_after_the_shift_was_removed(self, ipad, clock):
        body = make("in", clock.now)
        shift = done(ipad, body, 201)["shift"]
        repo.set_shift_voided(datetime(2026, 11, 15).date(), shift["id"], True)
        got = done(ipad, body, 201)
        assert got["duplicate"] is True and got["shift"] is None

    def test_forgotten_after_30_days(self, ipad, clock):
        old = make("out", clock.now)
        send(ipad, old)
        clock.now += timedelta(days=30)
        send(ipad, make("out", clock.now))
        assert len(storage.read_json(paths.punches_file(), {})) == 1
        error(send(ipad, old), 400, "too_old")

    def test_what_cant_be_read_is_not_kept(self, ipad, clock):
        good = make("in", clock.now)
        for change in ({"punch_id": "x"}, {"action": "toggle"}, {"time": "noon"},
                       {"recorded_offline": None}, {"employee_id": "e" * 65}):
            error(send(ipad, {**good, **change}), 422, "invalid_request")
        body = error(send(ipad, {**good, "time": "2026-11-16T15:00:00"}), 422, "offset_required")
        assert set(body["fields"]) == {"time"}
        assert not paths.punches_file().exists()
        assert done(ipad, good, 201)["duplicate"] is False


# --- A batch ------------------------------------------------------------------------

class TestBatch:
    def test_a_pair_is_one_closed_shift(self, ipad, lan, clock):
        results = batch(ipad, later("in", clock.now - 30 * H), later("out", clock.now - 22 * H),
                        later("in", clock.now - 5 * H, emp="e2"))
        assert [r["status"] for r in results] == [201, 200, 201]
        assert said(results) == ["clocked_in", "clocked_out", "clocked_in"]
        assert set(results[0]) == {"punch_id", "status", "duplicate", "result", "shift", "message"}
        assert results[0]["shift"] == results[1]["shift"] and results[1]["shift"]["hours"] == 8
        [s] = shifts()
        assert (s["in_punch_id"], s["out_punch_id"]) == (results[0]["punch_id"], results[1]["punch_id"])
        assert s["opened_at"] == s["clock_in"] and times("e2") == [span(clock.now - 5 * H)]
        # An entry for each punch, in the order they happened.
        assert [e["action"] for e in audit_log(lan)[-3:]] == ["clock_in", "clock_out", "clock_in"]

    def test_sorted_first(self, ipad, clock):
        results = batch(ipad, later("out", clock.now - 1 * H), later("in", clock.now - 4 * H),
                        later("out", clock.now - 5 * H), later("in", clock.now - 9 * H))
        assert said(results) == ["clocked_out", "clocked_in", "clocked_out", "clocked_in"]
        assert times() == [span(clock.now - 9 * H, clock.now - 5 * H),
                           span(clock.now - 4 * H, clock.now - 1 * H)]

    def test_a_role_change_at_one_moment(self, ipad, clock):
        at = clock.now - 3 * H
        results = batch(ipad, later("in", clock.now - 6 * H), later("in", at, role="r2"),
                        later("out", at), later("out", clock.now))
        assert set(said(results)) == {"clocked_in", "clocked_out"}
        assert [(s["role_id"], s["hours"]) for s in shifts()] == [("r1", 3), ("r2", 3)]

    def test_the_whole_shift_while_theyre_in_on_the_main_pc(self, ipad, clock, make_shift):
        clock.now = MONDAY + 35 * H
        make_shift(to_iso(MONDAY + 33 * H), None, shift_id="tuesday")
        results = batch(ipad, later("in", MONDAY + 9 * H), later("out", MONDAY + 17 * H))
        assert said(results) == ["clocked_in", "clocked_out"]
        assert times() == [span(MONDAY + 9 * H, MONDAY + 17 * H), span(MONDAY + 33 * H)]

    def test_inside_a_shift_open_on_the_main_pc(self, ipad, clock, make_shift):
        make_shift(to_iso(clock.now - 6 * H), None, shift_id="web")
        results = batch(ipad, later("in", clock.now - 5 * H), later("out", clock.now - H))
        assert said(results) == ["already_clocked_in", "clocked_out"]
        assert results[0]["error"]["details"]["shift"]["id"] == "web"
        assert results[1]["shift"]["id"] == "web" and results[1]["shift"]["hours"] == 5
        assert [i["code"] for i in review.load()] == ["already_clocked_in"]

    def test_over_a_closed_shift(self, ipad, clock, make_shift):
        make_shift(to_iso(clock.now - 6 * H), to_iso(clock.now - 4 * H))
        results = batch(ipad, later("in", clock.now - 5 * H), later("out", clock.now - 2.5 * H))
        assert said(results) == ["overlaps_shift", "not_clocked_in"]
        results = batch(ipad, later("in", clock.now - 4 * H), later("out", clock.now - 3 * H))
        assert said(results) == ["clocked_in", "clocked_out"]

    def test_a_lone_in_before_another_shift(self, ipad, clock, make_shift):
        make_shift(to_iso(clock.now - 4 * H), to_iso(clock.now - 2 * H))
        assert said(batch(ipad, later("in", clock.now - 6 * H))) == ["overlaps_shift"]
        assert said(batch(ipad, later("in", clock.now - 6 * H), later("out", clock.now - 4 * H)
                          )) == ["clocked_in", "clocked_out"]

    def test_the_in_again_with_its_out(self, ipad, clock):
        """The everyday case: a clock-in whose answer was lost."""
        first = make("in", clock.now - 4 * H)
        shift = done(ipad, first, 201)["shift"]
        results = batch(ipad, first, later("out", clock.now))
        assert [r["duplicate"] for r in results] == [True, False]
        assert said(results) == ["clocked_in", "clocked_out"]
        assert results[1]["shift"]["id"] == shift["id"] and len(shifts()) == 1

    def test_twice_in_one_batch(self, ipad, clock):
        first, then = later("in", clock.now - 4 * H), later("out", clock.now)
        results = batch(ipad, first, first, then, {**then, "punch_id": then["punch_id"].upper()},
                        {**first, "employee_id": "e2"})
        assert [r["duplicate"] for r in results] == [False, True, False, True, False]
        assert said(results)[:4] == ["clocked_in"] * 2 + ["clocked_out"] * 2
        assert said(results)[4] == "punch_id_reused" and results[4]["status"] == 409
        assert len(shifts()) == 1 and shifts("e2") == []

    def test_one_that_cant_be_read_stops_nobody(self, ipad, clock):
        good = later("in", clock.now - H)
        bad = [{**later("in", clock.now), "time": "2026-11-16T15:00:00"}, {"punch_id": "x"},
               later("in", clock.now, emp="nobody"), "what", None]
        r = ipad.post(f"{PUNCHES}/batch", json={"punches": [*bad, good]})
        results = r.json()["results"]
        assert said(results) == ["offset_required", "invalid_request", "employee_not_found",
                                 "invalid_request", "invalid_request", "clocked_in"]
        assert [x["status"] for x in results] == [422, 422, 404, 422, 422, 201]
        assert set(results[0]["error"]["fields"]) == {"time"}
        assert [x["punch_id"] for x in results[1:]] == [
            "x", bad[2]["punch_id"], None, None, good["punch_id"]]

    def test_how_many(self, ipad, clock):
        assert batch(ipad) == []
        r = ipad.post(f"{PUNCHES}/batch", json={"punches": [{}] * 101})
        error(r, 400, "too_many_punches")
        error(ipad.post(f"{PUNCHES}/batch", json={}), 422, "invalid_request")

    def test_a_failure_stays_with_its_employee(self, ipad, clock, monkeypatch, capsys):
        whole = repo.add_shift

        def broken(employee_id, *a, **kw):
            if employee_id == "e1":
                raise OSError("disk trouble")
            return whole(employee_id, *a, **kw)
        monkeypatch.setattr(repo, "add_shift", broken)
        mine = [later("in", clock.now - 9 * H), later("out", clock.now - 5 * H),
                later("in", clock.now - 4 * H)]
        theirs = [later("in", clock.now - 9 * H, emp="e2"), later("out", clock.now - H, emp="e2")]
        results = batch(ipad, mine[0], theirs[0], *mine[1:], theirs[1], mine[0])
        assert said(results) == ["server_error", "clocked_in", "server_error", "server_error",
                                 "clocked_out", "server_error"]
        assert results[0]["status"] == 500 and "disk" not in json.dumps(results)
        assert "disk trouble" in capsys.readouterr().err
        assert shifts() == [] and len(shifts("e2")) == 1 and review.load() == []
        monkeypatch.setattr(repo, "add_shift", whole)
        assert said(batch(ipad, *mine)) == ["clocked_in", "clocked_out", "clocked_in"]

    def test_saved_once(self, ipad, clock, monkeypatch):
        written = []
        write = storage.write_json
        monkeypatch.setattr(storage, "write_json",
                            lambda path, *a, **kw: (written.append(path.name), write(path, *a, **kw)))
        batch(ipad, *(later("out", clock.now - n * H) for n in range(1, 6)))
        assert written.count("punches.json") == written.count("review.json") == 1


class TestBatchAndAutomaticClockOut:
    def test_older_than_the_limit_keeps_its_times(self, ipad, clock, monkeypatch):
        """Even while a board is being loaded: its sweep waits for the batch."""
        settings(limit=20)
        swept, whole = [], repo.add_shift

        def meanwhile(*a, **kw):
            t = threading.Thread(target=lambda: swept.append(repo.sweep_and_open_shifts()))
            t.start()
            t.join(0.3)
            assert t.is_alive() and swept == []
            return whole(*a, **kw)
        monkeypatch.setattr(repo, "add_shift", meanwhile)
        results = batch(ipad, later("in", clock.now - 40 * H), later("out", clock.now - 32 * H))
        assert said(results) == ["clocked_in", "clocked_out"]
        assert times() == [span(clock.now - 40 * H, clock.now - 32 * H)]
        assert shifts()[0]["auto_clocked_out"] is False and review.load() == []

    def test_after_closing(self, ipad, clock):
        settings(closes="01:00")
        clock.now = MONDAY + 34 * H
        results = batch(ipad, later("in", MONDAY + 17 * H), later("out", MONDAY + 25.2 * H))
        assert said(results) == ["clocked_in", "closed_at_closing_time"]
        [s] = shifts()
        assert (s["clock_out"], s["auto_clocked_out"], s["hours"]) == (
            to_iso(MONDAY + 25 * H), True, 8)
        assert s["out_punch_id"] == results[1]["punch_id"] and review.load() == []

    def test_at_closing_time_exactly(self, ipad, clock):
        settings(closes="01:00")
        clock.now = MONDAY + 34 * H
        batch(ipad, later("in", MONDAY + 17 * H), later("out", MONDAY + 25 * H))
        assert shifts()[0]["auto_clocked_out"] is False

    def test_days_after_closing(self, ipad, clock):
        settings(closes="01:00")
        clock.now = MONDAY + 80 * H
        results = batch(ipad, make("in", MONDAY + 17 * H), later("out", MONDAY + 75 * H))
        assert said(results) == ["closed_at_closing_time", "not_clocked_in"]
        assert results[0]["status"] == 201
        assert times() == [span(MONDAY + 17 * H, MONDAY + 25 * H)]
        assert stored(results[0]["punch_id"])["recorded_offline"] is False      # as it was sent
        assert [i["code"] for i in review.load()] == ["not_clocked_in"]

    def test_longer_than_the_limit_is_looked_at(self, ipad, clock):
        settings(limit=10)
        results = batch(ipad, later("in", clock.now - 40 * H), later("out", clock.now - 28 * H))
        assert said(results) == ["clocked_in", "clocked_out"] and shifts()[0]["hours"] == 12
        [item] = review.load()
        assert (item["kind"], item["code"]) == ("long_offline_pair", "long_offline_pair")
        assert (item["punch_id"], item["action"]) == (results[1]["punch_id"], "out")
        assert item["shift_id"] == shifts()[0]["id"]
        batch(ipad, *[{**later("in", clock.now - 40 * H), "punch_id": results[0]["punch_id"]},
                      {**later("out", clock.now - 28 * H), "punch_id": results[1]["punch_id"]}])
        assert len(review.load()) == 1

    def test_a_clock_out_in_the_future(self, ipad, clock):
        results = batch(ipad, later("in", clock.now - H), later("out", clock.now + H))
        assert said(results) == ["clocked_in", "time_in_future"]
        assert times() == [span(clock.now - H)]


class TestTheRepeatedHour:
    """Nov 1, 2026: 1 to 2 AM happens twice."""

    def test_pairs_and_sorts_by_the_real_time(self, ipad, clock, toronto):
        clock.now = datetime(2026, 11, 1, 9)
        first, second = datetime(2026, 11, 1, 1, 40), datetime(2026, 11, 1, 1, 10, fold=1)
        results = batch(ipad, later("out", second), later("in", first))
        assert said(results) == ["clocked_out", "clocked_in"]
        assert results[0]["shift"]["clock_out"] == "2026-11-01T01:10:00-05:00"
        assert results[0]["shift"]["hours"] == 0.5
        assert times() == [("2026-11-01T01:40:00", "2026-11-01T01:10:00-05:00")]
        # By the wall clock 1:20 is during that shift, and before the 1:40.
        error(send(ipad, later("in", datetime(2026, 11, 1, 1, 50))), 409, "overlaps_shift")
        got = done(ipad, later("in", datetime(2026, 11, 1, 1, 20, fold=1)), 201)
        assert got["shift"]["clock_in"] == "2026-11-01T01:20:00-05:00"


# --- Undo ---------------------------------------------------------------------------

def undo(client, body):
    return client.post(f"{PUNCHES}/{body['punch_id']}/undo")


def cant(client, body, reason):
    assert error(undo(client, body), 409, "undo_unavailable")["details"] == {"reason": reason}


class TestUndo:
    @pytest.fixture(autouse=True)
    def on(self, ipad):
        settings(undo=15)

    def test_a_clock_in(self, ipad, lan, clock):
        body = make("in", clock.now)
        done(ipad, body, 201)
        clock.now += 15 * MIN
        r = undo(ipad, body)
        assert r.status_code == 200
        assert r.json() == {"result": "undone", "shift": None, "message": "Sam P. clock-in undone"}
        assert shifts() == [] and audit_log(lan)[-1]["action"] == "clock_in_cancelled"
        assert undo(ipad, body).json() == r.json()

    def test_a_clock_out(self, ipad, lan, clock):
        done(ipad, make("in", clock.now - 3 * H), 201)
        body = make("out", clock.now)
        done(ipad, body)
        clock.now += 5 * MIN
        first = undo(ipad, body).json()
        assert first["shift"]["clock_out"] is None and first["shift"]["hours"] is None
        assert first["message"] == "Sam P. clock-out undone"
        assert times() == [span(MONDAY + 12 * H)]
        assert shifts()[0]["opened_at"] == to_iso(clock.now)
        assert audit_log(lan)[-1]["action"] == "clock_out_undone"
        # Asked again, the first answer, whatever happened since.
        done(ipad, make("out", clock.now))
        assert undo(ipad, body).json() == first and shifts()[0]["clock_out"] is not None

    def test_an_undone_punch_is_never_applied_again(self, ipad, clock):
        body = make("in", clock.now)
        done(ipad, body, 201)
        undo(ipad, body)
        got = done(ipad, body)
        assert (got["result"], got["duplicate"], got["shift"]) == ("undone", True, None)
        assert batch(ipad, body)[0]["result"] == "undone" and shifts() == []
        assert stored(body["punch_id"])["status"] == "undone"

    def test_too_late(self, ipad, clock):
        body = make("in", clock.now)
        done(ipad, body, 201)
        clock.now += 15 * MIN + timedelta(seconds=1)
        cant(ipad, body, "too_late")
        # Measured from the time on the punch, not when it arrived.
        body = make("in", clock.now - 20 * MIN, emp="e2")
        done(ipad, body, 201)
        cant(ipad, body, "too_late")

    def test_turned_off(self, ipad, clock):
        body = make("in", clock.now)
        done(ipad, body, 201)
        repo.update_admin(lambda a: setattr(a.settings.clock_safety, "enabled", False))
        error(undo(ipad, body), 409, "undo_off")
        assert len(shifts()) == 1

    def test_from_another_device(self, ipad, clock):
        body = make("in", clock.now)
        done(ipad, body, 201)
        error(undo(approved(admin=True), body), 403, "not_your_punch")
        assert len(shifts()) == 1

    def test_an_unknown_one(self, ipad, clock):
        error(undo(ipad, make("in", clock.now)), 404, "punch_not_found")
        error(ipad.post(f"{PUNCHES}/abc/undo"), 422, "invalid_request")

    def test_after_the_shift_changed(self, ipad, clock):
        week = datetime(2026, 11, 15).date()
        body = make("in", clock.now)
        sid = done(ipad, body, 201)["shift"]["id"]
        out = make("out", clock.now + MIN)
        done(ipad, out)
        cant(ipad, body, "shift_changed")                               # clocked out since
        repo.update_shift(week, sid, to_iso(clock.now - H), to_iso(clock.now + MIN), edited=True)
        cant(ipad, out, "shift_changed")                                # edited
        repo.set_shift_voided(week, sid, True)
        cant(ipad, out, "shift_changed")
        refused = make("out", clock.now)
        send(ipad, refused)
        cant(ipad, refused, "shift_changed")                            # it wrote nothing
        assert len(shifts()) == 1

    @pytest.mark.parametrize("still_in", [True, False])
    def test_after_a_role_change(self, ipad, clock, still_in):
        done(ipad, make("in", clock.now - 3 * H), 201)
        body = make("out", clock.now)
        done(ipad, body)
        done(ipad, make("in", clock.now, role="r2"), 201)
        if not still_in:
            clock.now += 5 * MIN
            done(ipad, make("out", clock.now))
        cant(ipad, body, "other_shift")

    def test_a_late_correction(self, ipad, clock):
        settings(closes="16:00")
        done(ipad, make("in", clock.now), 201)
        clock.now = MONDAY + 16 * H + 3 * MIN
        repo.sweep_and_open_shifts()
        body = later("out", MONDAY + 16 * H - 2 * MIN)
        assert done(ipad, body)["result"] == "clocked_out"
        cant(ipad, body, "late_correction")


# --- What's sent and documented -------------------------------------------------------

class TestNothingPrivate:
    def test_no_pay_or_personal_details(self, ipad, clock):
        settings(undo=15)
        seen = []
        for client in (ipad, sign_in(approved(admin=True, cash=True), "manager"),
                       sign_in(approved(admin=True))):
            first, then = make("in", clock.now), make("out", clock.now)
            seen += [send(client, first), send(client, make("in", clock.now)), send(client, then),
                     undo(client, then), undo(client, first),
                     client.post(f"{PUNCHES}/batch", json={"punches": [
                         later("in", clock.now - 9 * H, emp="e2"),
                         later("out", clock.now - 8 * H, emp="e2"), first]}),
                     client.get(f"{V1}/kiosk/board"), client.get(f"{V1}/kiosk/schedule")]
            clock.now += H
        assert {r.status_code for r in seen} == {200, 201, 409}
        for r in seen:
            assert not re.search(r"23\.45|\$|rate|wage|Pike|Sam P(?!\.)|phone|birth|hire", r.text), r.text

    def test_punching_never_keeps_anyone_signed_in(self, ipad, clock, monkeypatch):
        from app import security
        t = [1_800_000_000.0]
        monkeypatch.setattr(security, "_now", lambda: t[0])
        client = sign_in(approved(admin=True))
        assert client.get(f"{V1}/admin/home").status_code == 200
        for n in range(31):
            t[0] += 60
            clock.now += MIN
            r = send(client, make("out" if n % 2 else "in", clock.now))
            assert r.is_success and "set-cookie" not in r.headers
        error(client.get(f"{V1}/admin/home"), 401, "signed_out")


def test_every_punch_code_is_in_the_guide_and_has_a_reason():
    root = Path(__file__).resolve().parents[1]
    code = (root / "app" / "punches.py").read_text("utf-8")
    used = set(re.findall(r"_refuse\(\s*\d{3}, \"([a-z_]+)\"", code))
    assert {"already_clocked_in", "needs_review", "undo_off"} < used
    guide = (root / "docs" / "apple-api" / "README.md").read_text("utf-8")
    listed = set(re.findall(r"^\| \d{3} \| `([a-z_]+)`", guide, re.MULTILINE))
    assert used | {"punch_id_reused"} <= listed
    undoing = {"undo_off", "undo_unavailable", "punch_not_found", "not_your_punch"}
    assert set(review._REASONS) == used - undoing - {"needs_review"}
