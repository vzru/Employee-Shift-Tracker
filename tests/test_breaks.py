"""Breaks taken from the kiosk instead of clocking out (app/breaks.py), and
split pieces of a shift counting as one for the three-hour rule."""

from __future__ import annotations

import json
import re
from datetime import date, datetime
from urllib.parse import unquote_plus

import pytest

from app import attendance, breaks, payroll, repo, schedule
from app.models import ScheduledShift, Settings, Shift

DAY = "2026-06-29"                               # a Monday
WEEK = date(2026, 6, 28)
RANGE = (date(2026, 6, 28), date(2026, 7, 4))


@pytest.fixture
def at(monkeypatch):
    """Set the main PC's clock: at("14:30")."""
    from app.routes import admin, kiosk

    def _set(hhmm: str, day: str = DAY):
        now = datetime.fromisoformat(f"{day}T{hhmm}")
        for module in (kiosk, repo, admin):
            monkeypatch.setattr(module, "now_local", lambda: now)
    return _set


@pytest.fixture
def on_shift(settings_writer, make_employee, make_shift, at):
    """Jane Doe, clocked in since noon; it's 2:30 PM."""
    settings_writer()
    make_employee()
    make_shift(f"{DAY}T12:00:20", None, shift_id="s")
    at("14:30")


def _shift(sid="s") -> Shift:
    return next(s for s in repo.load_week_shifts(WEEK) if s.id == sid)


def _spans(sid="s") -> list[tuple[str, str]]:
    return [(f"{b.start:%H:%M}", f"{b.end:%H:%M}") for b in breaks.spans(_shift(sid))]


def _post(client, hhmm="14:30", minutes=30, emp="e1", **form):
    r = client.post("/break", data={"employee_id": emp, "minutes": minutes,
                                    "timestamp": f"{DAY}T{hhmm}", **form})
    assert r.status_code == 303
    return unquote_plus(r.headers["location"])


def _with_breaks(data_dir, sid, *taken):
    """Put breaks (start "HH:MM", minutes) on a shift already in the week's file."""
    f = data_dir / "2026" / f"week-{WEEK}" / "shifts.json"
    shifts = json.loads(f.read_text())
    s = next(s for s in shifts if s["id"] == sid)
    s["breaks"] = [{"id": f"b{i}", "start": f"{DAY}T{at}:00", "minutes": m}
                   for i, (at, m) in enumerate(taken)]
    f.write_text(json.dumps(shifts))


def _audit(data_dir) -> list[dict]:
    return [json.loads(line) for line in (data_dir / "audit.log").read_text().splitlines()]


class TestTakingABreak:
    def test_stays_clocked_in(self, client, on_shift, data_dir):
        assert _post(client) == "/?ok=Jane D. on break until 3:00 PM"
        assert _shift().clock_out is None
        assert _spans() == [("14:30", "15:00")]
        entry = _audit(data_dir)[-1]
        assert (entry["action"], entry["actor"], entry["name"], entry["minutes"]) == (
            "break_added", "kiosk", "Jane Doe", 30)

    def test_offered_in_quarter_hours(self):
        assert breaks.OPTIONS == (15, 30, 45, 60, 75, 90)

    @pytest.mark.parametrize("minutes", breaks.OPTIONS)
    def test_every_length_offered_is_taken(self, client, on_shift, minutes):
        assert "ok=" in _post(client, minutes=minutes)
        assert _shift().breaks[0].minutes == minutes

    @pytest.mark.parametrize("minutes", [0, -15, 10, 20, 105])
    def test_other_lengths_refused(self, client, on_shift, minutes):
        assert "err=Choose a break of 15 to 90 minutes" in _post(client, minutes=minutes)
        assert _shift().breaks == []

    def test_needs_an_open_shift(self, client, settings_writer, make_employee, make_shift, at):
        settings_writer()
        make_employee()
        make_shift(f"{DAY}T09:00:00", f"{DAY}T14:00:00", shift_id="s")
        at("14:30")
        assert "err=Not clocked in" in _post(client, "13:00")
        assert _shift().breaks == []
        assert "err=Unknown employee" in _post(client, emp="nobody")

    def test_forgotten_one_added_later(self, client, on_shift):
        assert _post(client, "13:00", 15) == "/?ok=Jane D. break saved: 1:00 PM – 1:15 PM"

    def test_not_before_the_clock_in(self, client, on_shift):
        assert "err=A break can't start before the clock-in" in _post(client, "11:59")
        # The screen has no seconds: noon is when they clocked in (12:00:20).
        assert "ok=" in _post(client, "12:00")
        assert _shift().breaks[0].start == f"{DAY}T12:00:20"

    def test_not_ahead_of_time(self, client, on_shift):
        assert "err=That break hasn't started yet" in _post(client, "14:36")
        assert "ok=" in _post(client, "14:35")       # a clock a little ahead

    def test_bad_time(self, client, on_shift):
        assert "err=Invalid time" in _post(client, "soon")

    def test_breaks_dont_overlap(self, client, on_shift):
        _post(client, "13:00", 30)
        assert "err=That overlaps the break 1:00 PM – 1:30 PM" in _post(client, "13:15", 15)
        assert "err=That overlaps" in _post(client, "12:45", 30)
        assert "ok=" in _post(client, "13:30", 15)   # right after is fine
        assert _spans() == [("13:00", "13:30"), ("13:30", "13:45")]

    def test_shift_past_its_closing_time_is_closed_not_given_a_break(
            self, client, on_shift, settings_writer, at):
        settings_writer(auto_enabled=True, auto_threshold=2.0)
        assert "err=Not clocked in" in _post(client)
        assert _shift().auto_clocked_out and _shift().breaks == []

    def test_other_sites_cant_post(self, client, on_shift):
        r = client.post("/break", data={"employee_id": "e1", "minutes": 30,
                                        "timestamp": f"{DAY}T14:30"},
                        headers={"sec-fetch-site": "cross-site"})
        assert r.status_code == 403 and _shift().breaks == []


class TestChangingABreak:
    def test_change(self, client, on_shift, data_dir):
        _post(client)
        bid = _shift().breaks[0].id
        assert "ok=Jane D. on break until 3:15 PM" in _post(client, minutes=45, break_id=bid)
        assert _spans() == [("14:30", "15:15")] and _shift().breaks[0].id == bid
        entry = _audit(data_dir)[-1]
        assert (entry["action"], entry["old_minutes"], entry["minutes"]) == ("break_changed", 30, 45)

    def test_remove(self, client, on_shift, data_dir):
        _post(client)
        bid = _shift().breaks[0].id
        assert "ok=Jane D. break removed" in _post(client, break_id=bid, action="remove")
        assert _shift().breaks == [] and _shift().clock_out is None
        assert _audit(data_dir)[-1]["action"] == "break_removed"

    def test_one_removed_on_another_pc_isnt_brought_back(self, client, on_shift):
        for action in ("save", "remove"):
            assert "err=That break was changed or removed" in _post(
                client, break_id="gone", action=action)
        assert _shift().breaks == []

    def test_change_checks_the_others_only(self, client, on_shift):
        _post(client, "12:30", 15)
        _post(client, "13:00", 30)
        first = breaks.spans(_shift())[0].id
        assert "err=That overlaps" in _post(client, "12:30", 45, break_id=first)
        assert "ok=" in _post(client, "12:30", 30, break_id=first)


class TestBoard:
    def _breaks(self, client) -> dict:
        html = client.get("/").text
        return json.loads(re.search(r"^\s+breaks: (.*),$", html, re.M).group(1))

    def test_shows_who_is_on_break(self, client, on_shift):
        assert self._breaks(client) == {}
        before = client.get("/kiosk/state").json()
        _post(client)
        (b,) = self._breaks(client)["e1"]
        assert (b["start"], b["end"], b["back"]) == (f"{DAY}T14:30:00", f"{DAY}T15:00:00", "3:00 PM")
        # The other PCs' boards reload.
        assert client.get("/kiosk/state").json() != before

    def test_closed_shifts_breaks_arent_current(self, client, on_shift, at):
        _post(client)
        at("17:00")
        client.post("/clock", data={"employee_id": "e1", "role_id": "r1", "clocked_in": "1",
                                    "timestamp": f"{DAY}T17:00"})
        assert self._breaks(client) == {}
        rows = json.loads(re.search(r"weekShifts: (.*),$", client.get("/").text, re.M).group(1))
        assert (rows["e1"][0]["hours"], rows["e1"][0]["break"]) == (4.49, 30)

    def test_dialog_offers_the_lengths(self, client, on_shift):
        html = client.get("/").text
        for m in breaks.OPTIONS:
            assert f"@click=\"breakMinutes = {m}\"" in html

    @pytest.mark.parametrize("usual,first", [(45, 45), (30, 30), (20, 30), (0, 30)])
    def test_length_in_settings_comes_first(self, usual, first):
        settings = Settings()
        settings.break_rules.duration_minutes = usual
        assert breaks.default_minutes(settings) == first


class TestPayroll:
    @pytest.fixture
    def shift(self, make_employee, make_shift, data_dir):
        make_employee()
        make_shift(f"{DAY}T12:00:00", f"{DAY}T18:00:00", shift_id="s")
        return lambda *taken: _with_breaks(data_dir, "s", *taken)

    def _detail(self):
        (row,) = payroll.compute_payroll(*RANGE)
        return row.shift_details[0]

    def test_taken_off_with_the_automatic_rule_off(self, shift, settings_writer):
        settings_writer(break_enabled=False)
        shift(("14:30", 30), ("16:30", 15))
        d = self._detail()
        assert (d.break_minutes, d.paid_hours) == (45, 5.25)

    def test_in_place_of_the_automatic_rule(self, shift, settings_writer):
        settings_writer(break_enabled=True, break_minutes=30)
        assert self._detail().break_minutes == 30
        shift(("14:30", 15))
        assert self._detail().break_minutes == 15

    def test_override_wins(self, shift, settings_writer):
        settings_writer(break_enabled=True)
        shift(("14:30", 60))
        repo.set_break_override(WEEK, "s", 0)
        assert self._detail().break_minutes == 0

    def test_only_the_part_inside_the_shift(self, shift, settings_writer):
        settings_writer()
        shift(("17:45", 60))                 # clocked out during it
        assert self._detail().break_minutes == 15
        shift(("19:00", 30))                 # the shift's times were corrected
        assert self._detail().break_minutes == 0
        shift(("11:45", 30))
        assert self._detail().break_minutes == 15

    def test_rules_line_says_so(self, settings_writer):
        settings_writer(break_enabled=True)
        assert "unpaid breaks as recorded, otherwise 30 min over 5 h" in payroll._rules_text(
            repo.load_settings(), RANGE[1])


class TestSplitShifts:
    """Three-hour rule: a shift clocked out for a break is still one shift."""

    @pytest.fixture(autouse=True)
    def _setup(self, settings_writer, make_employee):
        settings_writer()
        make_employee()

    def _short(self):
        (row,) = payroll.compute_payroll(*RANGE)
        return sorted(f.clock_in[11:16] for f in row.flagged_shifts if "Under 3h" in f.reasons)

    def test_pieces_count_together(self, make_shift):
        make_shift(f"{DAY}T12:00:00", f"{DAY}T14:30:00")
        make_shift(f"{DAY}T14:30:00", f"{DAY}T15:30:00", role_id="r2", role_title="Server")
        make_shift(f"{DAY}T16:00:00", f"{DAY}T17:00:00")
        assert self._short() == []

    def test_still_short_together(self, make_shift):
        make_shift(f"{DAY}T12:00:00", f"{DAY}T13:00:00")
        make_shift(f"{DAY}T13:30:00", f"{DAY}T14:30:00")
        assert self._short() == ["12:00", "13:30"]

    def test_apart_for_longer_than_a_break(self, make_shift):
        make_shift(f"{DAY}T09:00:00", f"{DAY}T11:00:00")
        make_shift(f"{DAY}T12:31:00", f"{DAY}T17:00:00")
        assert self._short() == ["09:00"]

    def test_other_people_and_voided_pieces_dont_count(self, make_employee, make_shift):
        make_employee(emp_id="e2", first="Ana", last="Ruiz")
        make_shift(f"{DAY}T12:00:00", f"{DAY}T14:00:00")
        make_shift(f"{DAY}T14:00:00", f"{DAY}T20:00:00", emp_id="e2")
        make_shift(f"{DAY}T14:00:00", f"{DAY}T20:00:00", voided=True)
        shifts = repo.load_week_shifts(WEEK)
        assert payroll.short_shift_ids(shifts) == {shifts[0].id}

    def test_waits_while_a_piece_is_open(self, make_shift):
        make_shift(f"{DAY}T12:00:00", f"{DAY}T13:00:00")
        make_shift(f"{DAY}T13:30:00", None)
        assert self._short() == []

    def test_a_forgotten_clock_out_doesnt_hide_the_next_day(self, make_shift):
        make_shift(f"{DAY}T12:00:00", None)
        make_shift("2026-06-30T12:00:00", "2026-06-30T13:00:00")
        assert self._short() == ["12:00"]

    def test_breaks_arent_work(self, make_shift, data_dir):
        make_shift(f"{DAY}T12:00:00", f"{DAY}T15:15:00", shift_id="s")
        assert self._short() == []
        _with_breaks(data_dir, "s", ("13:00", 30))
        assert self._short() == ["12:00"]


class TestSplitShiftOnThePrintSummary:
    """Its pieces are one total in the day's cell."""

    @pytest.fixture(autouse=True)
    def _setup(self, settings_writer, make_employee):
        settings_writer(holiday_enabled=True)
        make_employee()

    def _cells(self, day=1):
        """{position: [(hours, holiday hours), ...]} for a day (1: Monday)."""
        s = payroll.build_summary(payroll.compute_payroll(*RANGE), *RANGE)
        return {p.label: [(sh.hours, sh.holiday_hours) for sh in p.weeks[0].days[day]]
                for p in s.grid[0].positions}

    def test_one_total(self, make_shift):
        make_shift("2026-07-01T16:30:00", "2026-07-01T20:30:00")       # Canada Day
        make_shift("2026-07-01T21:00:00", "2026-07-02T00:30:00")
        assert self._cells(3) == {"Cook": [(7.5, 7.0)]}

    def test_several_breaks(self, make_shift):
        make_shift(f"{DAY}T08:00:00", f"{DAY}T13:00:00")
        make_shift(f"{DAY}T13:30:00", f"{DAY}T18:30:00")
        make_shift(f"{DAY}T19:00:00", f"{DAY}T21:30:00")
        assert self._cells() == {"Cook": [(12.5, 0.0)]}

    def test_other_position_in_between_keeps_its_own_line(self, make_shift):
        make_shift(f"{DAY}T12:00:00", f"{DAY}T14:30:00")
        make_shift(f"{DAY}T14:30:00", f"{DAY}T16:30:00", role_id="r2", role_title="Server")
        make_shift(f"{DAY}T16:30:00", f"{DAY}T18:00:00")
        assert self._cells() == {"Cook": [(4.0, 0.0)], "Server": [(2.0, 0.0)]}

    def test_separate_shifts_stay_apart(self, make_shift):
        make_shift(f"{DAY}T10:00:00", f"{DAY}T14:00:00")
        make_shift(f"{DAY}T15:31:00", f"{DAY}T20:01:00")
        assert self._cells() == {"Cook": [(4.0, 0.0), (4.5, 0.0)]}

    def test_overlap_isnt_hidden(self, make_shift):
        make_shift(f"{DAY}T09:00:00", f"{DAY}T23:30:00")
        make_shift(f"{DAY}T16:30:00", f"{DAY}T20:30:00")
        assert self._cells() == {"Cook": [(14.5, 0.0), (4.0, 0.0)]}

    def test_open_piece_stays_visible(self, make_shift):
        make_shift(f"{DAY}T10:00:00", f"{DAY}T14:00:00")
        make_shift(f"{DAY}T14:30:00", None)
        assert self._cells() == {"Cook": [(4.0, 0.0), (None, 0.0)]}

    def test_totals_and_csv_unchanged(self, make_shift):
        make_shift(f"{DAY}T10:00:00", f"{DAY}T14:00:00")
        make_shift(f"{DAY}T14:30:00", f"{DAY}T17:00:00")
        rows = payroll.compute_payroll(*RANGE)
        assert rows[0].regular_hours == 6.5
        itemized = payroll.to_csv(rows, *RANGE).split("Itemized shifts")[1]
        assert itemized.count("Jane Doe") == 2       # each clock-in, as recorded


class TestManagerPages:
    def _view(self, client):
        html = client.get(f"/admin/shifts?week_start={WEEK}").text
        return html, json.loads(re.search(r"shifts: (\[.*\]),$", html, re.M).group(1))

    def test_shifts_page(self, admin_client, make_employee, make_shift, data_dir):
        make_employee()
        make_shift(f"{DAY}T12:00:00", f"{DAY}T18:00:00", shift_id="s")
        html, (v,) = self._view(admin_client)
        assert (v["paid"], v["break_taken"], v["break_times"]) == (None, 0, "")
        assert ".00 paid" not in html
        _with_breaks(data_dir, "s", ("14:30", 30))
        html, (v,) = self._view(admin_client)
        assert (v["duration"], v["paid"], v["break_taken"]) == (6.0, 5.5, 30)
        assert v["break_times"] == "2:30 PM – 3:00 PM"
        assert "5.50 paid" in html
        repo.set_break_override(WEEK, "s", 60)
        assert self._view(admin_client)[1][0]["paid"] == 5.0

    def test_split_shift_isnt_marked_short(self, admin_client, make_employee, make_shift):
        make_employee()
        make_shift(f"{DAY}T12:00:00", f"{DAY}T14:00:00")
        make_shift(f"{DAY}T14:30:00", f"{DAY}T17:00:00")
        assert [v["short"] for v in self._view(admin_client)[1]] == [False, False]

    def test_correcting_the_times_keeps_the_break(self, admin_client, make_employee,
                                                  make_shift, data_dir):
        make_employee()
        make_shift(f"{DAY}T12:00:00", f"{DAY}T18:00:00", shift_id="s")
        _with_breaks(data_dir, "s", ("14:30", 30))
        r = admin_client.post("/admin/shifts/edit", data={
            "week_start": str(WEEK), "shift_id": "s",
            "clock_in": f"{DAY}T12:00", "clock_out": f"{DAY}T17:00"})
        assert "err=" not in r.headers["location"]
        assert _shift().hours == 5.0 and _spans() == [("14:30", "15:00")]

    def test_attendance(self, settings_writer, make_employee, make_shift, data_dir):
        settings_writer()
        make_employee()
        schedule.add_shifts([ScheduledShift(
            id="p", employee_id="e1", department="Restaurant", role_title="Cook",
            start=f"{DAY}T12:00:00", end=f"{DAY}T18:00:00", break_minutes=30)], 6)
        make_shift(f"{DAY}T12:00:00", f"{DAY}T18:00:00", shift_id="s")
        _with_breaks(data_dir, "s", ("14:30", 30))
        (item,) = attendance.week_attendance(WEEK)
        assert item.worked_hours == item.scheduled_hours == 5.5
