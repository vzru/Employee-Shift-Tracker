"""The board and the staff schedule as the app gets them, the review list,
and shifts closed automatically on a timer."""

from __future__ import annotations

import asyncio
import threading
from datetime import date, timedelta

import pytest

from app import autoclose, main, paths, repo, review, schedule, storage
from app.models import BusinessHours, OpenHoursDay, ScheduledShift, SpecialDay
from app.routes import kiosk as web_kiosk
from app.routes import network as network_routes
from app.timeutil import to_iso, to_offset_iso
from tests.api_client import V1, approved, audit_log, error, lan, sign_in  # noqa: F401
from tests.conftest import ADMIN_PASSWORD
from tests.test_api_punches import (  # noqa: F401
    MONDAY, H, MIN, batch, clock, ipad, later, make, send, settings,
)

BOARD = f"{V1}/kiosk/board"
WEEK = date(2026, 11, 15)


def _planned(sid, start, hours=8, emp="e1", dept="Restaurant", title="Cook", **kw):
    return ScheduledShift(id=sid, employee_id=emp, department=dept, role_title=title,
                          start=to_iso(start), end=to_iso(start + hours * H), **kw)


def draft(week, *shifts):
    """Make these the week's draft."""
    schedule.remove_shifts(week, {s.id for s in schedule.load_week(week).shifts})
    schedule.add_shifts(list(shifts), wsw=6)


def publish(week, *shifts):
    draft(week, *shifts)
    schedule.publish(week)


class TestBoard:
    def test_what_a_card_has(self, ipad, clock, make_shift):
        settings(closes="01:00", undo=15)
        publish(WEEK, _planned("p1", MONDAY + 14 * H, break_minutes=30, break_at=180),
                _planned("p2", MONDAY + 40 * H, hours=5, dept="Bar", title="Server"),
                _planned("gone", MONDAY + 6 * H, hours=2),
                _planned("open", MONDAY + 40 * H, emp=None))
        make_shift(to_iso(MONDAY - 14 * H), to_iso(MONDAY - 9 * H), shift_id="sun")
        make_shift(to_iso(MONDAY + 13 * H), None, shift_id="now")
        make_shift(to_iso(MONDAY + 9 * H), to_iso(MONDAY + 10 * H), voided=True)
        got = ipad.get(BOARD).json()
        assert [(d["name"], d["color_index"]) for d in got["departments"]] == [
            ("Bar", 0), ("Restaurant", 1)]
        bar, cook = got["departments"][0]["cards"][1], got["departments"][1]["cards"][1]
        assert [c["display_name"] for c in got["departments"][1]["cards"]] == ["Bo R.", "Sam P."]

        def at(hours):
            return to_offset_iso(MONDAY + hours * H)
        shift = {"week_key": "2026-11-15", "employee_id": "e1", "role_id": "r1",
                 "role_title": "Cook", "department": "Restaurant", "breaks": []}
        sunday = {**shift, "id": "sun", "clock_in": at(-14), "clock_out": at(-9), "hours": 5.0,
                  "auto_clocked_out": False}
        now = {**shift, "id": "now", "clock_in": at(13), "clock_out": None, "hours": None,
               "auto_clocked_out": False}
        today = {"start": at(14), "end": at(22), "break_start": at(17), "break_end": at(17.5)}
        assert cook == {
            "employee_id": "e1", "role_id": "r1", "display_name": "Sam P.", "role_title": "Cook",
            "department": "Restaurant", "clocked_in": True, "blocked": False, "since": at(13),
            "open_shift": {**now, "scheduled_close": at(25)},
            # "gone" is over, but it was today; next week's list leaves it out.
            "scheduled_today": [{"start": at(6), "end": at(8), "break_start": None,
                                 "break_end": None}, today],
            "week_shifts": [{**sunday, "started_earlier": False}, {**now, "started_earlier": False}],
            "upcoming_shifts": [
                {**today, "department": "Restaurant", "role_title": "Cook"},
                {"start": at(40), "end": at(45), "break_start": None, "break_end": None,
                 "department": "Bar", "role_title": "Server"}]}
        assert (bar["clocked_in"], bar["blocked"], bar["since"], bar["open_shift"]) == (
            False, True, None, None)
        assert bar["scheduled_today"] == [] and bar["week_shifts"] == cook["week_shifts"]
        assert got["dialog_rules"] == {
            "max_future_seconds": 120, "max_past_days": 7, "short_shift_hours": 3,
            "long_shift_hours": 24, "past_warning_hours": 24, "long_running_hours": 12}
        assert got["clock_safety"] == {"enabled": True, "buffer_minutes": 15}

    def test_a_role_removed_while_theyre_in(self, ipad, clock, make_shift):
        make_shift(to_iso(clock.now - H), None, role_id="old", role_title="Host", department="Attic")
        make_shift(to_iso(clock.now - H), None, emp_id="e2", role_id=None, role_title=None,
                   department=None)
        got = ipad.get(BOARD).json()["departments"]
        assert [(d["name"], d["color_index"], len(d["cards"])) for d in got] == [
            ("(no department)", 2, 1), ("Attic", 3, 1), ("Bar", 0, 2), ("Restaurant", 1, 2)]
        card = got[1]["cards"][0]
        assert (card["role_title"], card["clocked_in"], card["blocked"]) == ("Host", True, False)
        assert card["open_shift"]["role_title"] == "Host" and card["open_shift"]["scheduled_close"] is None
        assert got[0]["cards"][0]["role_title"] == "(role removed)" and got[0]["cards"][0]["role_id"] == ""
        assert all(c["blocked"] for d in got[2:] for c in d["cards"])
        # And they can clock out.
        assert send(ipad, make("out", clock.now)).status_code == 200

    def test_started_before_the_pay_week(self, ipad, clock, make_shift):
        clock.now = MONDAY - 22 * H             # Sunday, 2 AM
        make_shift(to_iso(clock.now - 6 * H), None)
        [shift] = ipad.get(BOARD).json()["departments"][0]["cards"][1]["week_shifts"]
        assert (shift["started_earlier"], shift["week_key"]) == (True, "2026-11-08")

    def test_the_version_follows_what_it_shows(self, ipad, clock):
        first = ipad.get(BOARD).json()["version"]
        clock.now += MIN
        assert ipad.get(BOARD).json()["version"] == first and len(first) == 16
        send(ipad, make("in", clock.now))
        assert ipad.get(BOARD).json()["version"] != first

    def test_closes_shifts_left_open(self, ipad, clock, make_shift):
        settings(limit=10)
        make_shift(to_iso(clock.now - 11 * H), None)
        cards = ipad.get(BOARD).json()["departments"][1]["cards"]
        assert not any(c["clocked_in"] for c in cards) and cards[1]["week_shifts"][0]["auto_clocked_out"]

    def test_inactive_people_arent_on_it(self, ipad, clock):
        repo.save_employees([e.model_copy(update={"active": e.id == "e2"})
                             for e in repo.load_employees()])
        cards = [c for d in ipad.get(BOARD).json()["departments"] for c in d["cards"]]
        assert {c["employee_id"] for c in cards} == {"e2"}

    def test_the_web_dialog_uses_the_same_rules(self, lan, client):
        html = client.get("/").text
        assert '"long_shift_hours": 24' in html and "const FUTURE_GRACE_MINUTES = 5;" in html
        assert "RULES.short_shift_hours" in html


class TestSchedule:
    def test_what_it_shows(self, ipad, clock):
        repo.update_admin(lambda a: setattr(
            a.settings.open_hours, "days", [OpenHoursDay(open="10:00", close="17:30")] * 6
            + [OpenHoursDay()]))
        storage.write_json(paths.business_hours_file(), BusinessHours(dates={
            "2026-11-17": SpecialDay(name="Staff party", mode="closed")}).model_dump())
        old = _planned("p1", MONDAY + 14 * H, break_minutes=30, break_at=60, note="Till 2")
        publish(WEEK, old, _planned("p2", MONDAY + 9 * H, emp="e2"), _planned("p3", MONDAY))
        publish(WEEK, old, _planned("p2", MONDAY + 10 * H, emp="e2"),
                _planned("p4", MONDAY + 34 * H, emp=None, dept="Bar", title="Server"))
        got = ipad.get(f"{V1}/kiosk/schedule?week=2026-11-18").json()
        days = got.pop("days")
        assert got == {
            "week_start": "2026-11-15", "week_end": "2026-11-21", "prev": "2026-11-08",
            "next": "2026-11-22", "this_week": "2026-11-15", "published": True, "removed_count": 1,
            "departments": ["Bar", "Restaurant"],
            "people": [{"id": "e2", "name": "Bo R."}, {"id": "e1", "name": "Sam P."}]}
        assert [d["date"] for d in days] == [f"2026-11-{n}" for n in range(15, 22)]
        assert [(d["open_hours_label"], d["special_name"]) for d in days[:3]] == [
            ("Closed", ""), ("10 AM – 5:30 PM", ""), ("Closed", "Staff party")]
        assert [(s["name"], s["badge"]) for s in days[1]["shifts"]] == [
            ("Bo R.", "Changed"), ("Sam P.", None)]
        assert days[1]["shifts"][1] == {
            "employee_id": "e1", "name": "Sam P.", "open": False, "department": "Restaurant",
            "role_title": "Cook", "start": to_offset_iso(MONDAY + 14 * H),
            "end": to_offset_iso(MONDAY + 22 * H), "break_start": to_offset_iso(MONDAY + 15 * H),
            "break_end": to_offset_iso(MONDAY + 15.5 * H), "note": "Till 2", "badge": None}
        [open_shift] = days[2]["shifts"]
        assert (open_shift["employee_id"], open_shift["name"], open_shift["open"],
                open_shift["badge"], open_shift["break_start"]) == (None, "", True, "New", None)

    def test_a_draft_isnt_shown(self, ipad, clock):
        draft(WEEK, _planned("p1", MONDAY))
        got = ipad.get(f"{V1}/kiosk/schedule").json()
        assert (got["week_start"], got["published"], got["people"]) == ("2026-11-15", False, [])
        assert not any(d["shifts"] for d in got["days"])

    @pytest.mark.parametrize("week", ["soon", "0001-01-01", "9999-12-31", "2026-02-30"])
    def test_a_date_it_cant_use(self, ipad, week):
        error(ipad.get(f"{V1}/kiosk/schedule?week={week}"), 422, "invalid_request")


# --- The review list ------------------------------------------------------------------

class TestReview:
    @pytest.fixture
    def listed(self, ipad, clock):
        """A clock-out from this morning that wasn't in, and a long pair."""
        settings(limit=10)
        batch(ipad, later("out", MONDAY + 9 * H), later("in", MONDAY - 9 * H, emp="e2"),
              later("out", MONDAY + 2 * H, emp="e2"))
        return ipad

    def test_in_the_app(self, listed, lan, clock):
        manager = sign_in(approved(admin=True), "manager")
        items = manager.get(f"{V1}/admin/home").json()["review"]
        assert [i["kind"] for i in items] == ["long_offline_pair", "offline_punch_refused"]
        long, refused = items
        assert refused["text"] == ("The clock-out at Mon Nov 16, 9:00 AM, saved on Front desk iPad "
                                   "while it was offline, wasn't recorded: they weren't clocked in then.")
        assert {k: refused[k] for k in ("employee_id", "name", "shift_id", "week_key", "action",
                                        "time", "device", "code")} == {
            "employee_id": "e1", "name": "Sam Pike", "shift_id": None, "week_key": None,
            "action": "out", "time": to_offset_iso(MONDAY + 9 * H), "device": "Front desk iPad",
            "code": "not_clocked_in"}
        assert long["week_key"] == "2026-11-15" and "longer than the automatic" in long["text"]

        got = manager.post(f"{V1}/admin/review/{long['id']}/dismiss").json()
        assert got == {"result": {"id": long["id"]}, "message": "Taken off the list",
                       "view": {"review": [refused]}}
        entry = audit_log(lan)[-1]
        assert (entry["action"], entry["actor"], entry["punch_id"]) == (
            "punch_review_dismissed", "manager", long["punch_id"])
        error(manager.post(f"{V1}/admin/review/{long['id']}/dismiss"), 404, "not_found")
        assert len(repo.load_week_shifts(WEEK)) == 1         # no shift was touched

    def test_needs_a_sign_in(self, listed):
        error(listed.get(f"{V1}/admin/home"), 403, "device_not_allowed")
        full = approved(admin=True)
        error(full.get(f"{V1}/admin/home"), 401, "signed_out")
        error(full.post(f"{V1}/admin/review/x/dismiss"), 401, "signed_out")

    def test_on_the_web(self, listed, lan, client):
        dismiss = {"item": review.load()[0]["id"]}
        assert client.post("/admin/review/dismiss", data=dismiss).headers["location"] == "/admin/login"
        client.post("/admin/login", data={"password": ADMIN_PASSWORD})
        page = client.get("/admin").text
        assert "Clock-ins and clock-outs to check" in page and "/admin/shifts?week_start=2026-11-1" in page
        assert "they weren&#39;t clocked in then" in page
        r = client.post("/admin/review/dismiss", data=dismiss)
        assert r.headers["location"] == "/admin?ok=Taken+off+the+list" and len(review.load()) == 1
        assert audit_log(lan)[-1]["action"] == "punch_review_dismissed"
        assert "err=" in client.post("/admin/review/dismiss", data=dismiss).headers["location"]
        client.post("/admin/review/dismiss", data={"item": review.load()[0]["id"]})
        assert "Clock-ins and clock-outs to check" not in client.get("/admin").text

    def test_dropped_after_60_days(self, listed, clock):
        clock.now += timedelta(days=60)
        assert review.load() == []
        review.add([review.item("offline_punch_refused", punch_id="p", employee_id="e1", action="in",
                                time=to_iso(clock.now), device="iPad", code="too_old")])
        assert len(storage.read_json(paths.review_file(), [])) == 1


# --- The timer ------------------------------------------------------------------------

class TestTimer:
    def test_one_tick_closes_a_shift_thats_due(self, ipad, lan, clock, make_shift):
        settings(closes="16:00")
        make_shift(to_iso(clock.now), None)
        asyncio.run(autoclose.sweep_tick())
        assert repo.last_shift("e1").clock_out is None
        clock.now += H
        asyncio.run(autoclose.sweep_tick())
        assert repo.last_shift("e1").clock_out == to_iso(clock.now)
        entry = audit_log(lan)[-1]
        assert (entry["action"], entry["actor"]) == ("shift_auto_clocked_out", "system")
        assert "via" not in entry and "pc" not in entry
        # Then the usual tap on the way out, from an iPad that was offline.
        got = send(ipad, later("out", clock.now)).json()
        assert got["result"] == "closed_at_closing_time" and review.load() == []

    def test_waits_for_a_save(self, lan, monkeypatch):
        swept = []
        monkeypatch.setattr(repo, "sweep_and_open_shifts", lambda: swept.append(1))

        async def run():
            async with network_routes._one_save_at_a_time():
                tick = asyncio.create_task(autoclose.sweep_tick())
                await asyncio.sleep(0.05)
                assert not swept
            await tick
        asyncio.run(run())
        assert swept == [1]

    def test_carries_on_after_a_failure(self, monkeypatch, capsys):
        ticks = []

        async def tick():
            ticks.append(1)
            if len(ticks) == 1:
                raise OSError("disk trouble")
        monkeypatch.setattr(autoclose, "sweep_tick", tick)
        monkeypatch.setattr(autoclose, "EVERY_SECONDS", 0.01)

        async def run():
            task = asyncio.create_task(autoclose.run())
            while len(ticks) < 3:
                await asyncio.sleep(0.01)
            task.cancel()
        asyncio.run(asyncio.wait_for(run(), 5))
        assert "disk trouble" in capsys.readouterr().out

    def test_runs_while_the_servers_do(self, monkeypatch):
        """main._serve starts it at once and stops it with them."""
        ticks, events = threading.Event(), []

        async def tick():
            ticks.set()
        monkeypatch.setattr(autoclose, "sweep_tick", tick)

        class Server:
            def __init__(self, config):
                pass

            async def serve(self):
                while not ticks.is_set():
                    await asyncio.sleep(0.01)
                events.append("served")

        class Config:
            def setup_event_loop(self):
                pass
        monkeypatch.setattr(main.uvicorn, "Server", Server)
        main._serve([Config(), Config()])
        assert events == ["served", "served"]


class TestSweeping:
    def test_one_at_a_time(self, lan):
        done = threading.Event()
        with repo.sweeping():
            t = threading.Thread(target=lambda: (repo.sweep_and_open_shifts(), done.set()))
            t.start()
            assert not done.wait(0.2)
        t.join(5)
        assert done.is_set()

    def test_a_clock_out_never_replaces_an_automatic_one(self, ipad, clock, make_shift):
        settings(limit=10)
        make_shift(to_iso(clock.now - 11 * H), None)
        found = repo.find_open_shift("e1")
        repo.sweep_and_open_shifts()
        with pytest.raises(ValueError, match="not clocked in"):
            repo.clock_out("e1", to_iso(clock.now - 5 * H), located=found)
        assert repo.last_shift("e1").clock_out == to_iso(clock.now)


class TestStaleWebCard:
    """The web board still shows someone in, and the timer has clocked them
    out: their tap to clock out isn't taken for a clock-in."""

    @pytest.fixture
    def tap(self, ipad, clock, client, make_shift, monkeypatch):
        monkeypatch.setattr(web_kiosk, "now_local", clock)
        make_shift(to_iso(clock.now), None)

        def tap(**form):
            r = client.post("/clock", data={"employee_id": "e1", "role_id": "r1",
                                            "timestamp": to_iso(clock.now), **form})
            return r.headers["location"]
        return tap

    def test_closed_at_closing_time(self, tap, clock):
        settings(closes="16:00", undo=15)
        clock.now += H + MIN
        before = tap(clocked_in="1")            # not swept yet, as it always was
        assert "at+closing+time%2C+Mon+4%3A00+PM" in before
        assert tap(clocked_in="1") == before and len(repo.load_week_shifts(WEEK)) == 1
        assert repo.last_shift("e1").clock_out == to_iso(MONDAY + 16 * H)

    def test_closed_after_too_long(self, tap, clock):
        settings(limit=10)
        clock.now += 11 * H
        repo.sweep_and_open_shifts()
        assert "automatically+clocked+out%2C+Tue+2%3A00+AM" in tap(clocked_in="1")
        assert len(repo.load_week_shifts(WEEK)) == 1

    def test_a_real_clock_in_afterwards(self, tap, clock):
        settings(closes="16:00")
        clock.now += H + MIN
        repo.sweep_and_open_shifts()
        assert "clocked+in" in tap() and repo.last_shift("e1").clock_out is None
        assert len(repo.load_week_shifts(WEEK)) == 2
