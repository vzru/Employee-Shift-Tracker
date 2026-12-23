"""Copy, cut and paste on the schedule, selecting a whole day or person, and
"Copy day to..." (app/schedule_copy.py): pasted shifts keep their days apart
and their times, go to the person pasted on when they were one person's, are
left open for someone who can't take them, a cut is a move, and each paste or
day copy is one Undo entry across every week it touched."""

from __future__ import annotations

import html
import json
import re
from datetime import date, timedelta
from urllib.parse import unquote_plus

import pytest

from app import availability, paths, repo, schedule, schedule_undo, security
from app.models import OpenHoursDay, ScheduledShift, TimeOff
from tests import jsutil
from tests.conftest import ADMIN_PASSWORD, _settings_dict

WEEK = date(2026, 11, 8)        # Sunday
NEXT = WEEK + timedelta(weeks=1)
WSW = 6
RET = f"/admin/schedule?week={WEEK.isoformat()}"
DESK = [{"id": "r9", "title": "Desk", "department": "Bowling", "hourly_rate": 18.0}]


@pytest.fixture
def setup(admin_client, settings_writer, make_employee):
    settings_writer()
    s = repo.load_settings()
    for wd in range(7):
        s.open_hours.days[wd] = OpenHoursDay(open="11:00", close="23:00")
    repo.save_settings(s)
    make_employee(emp_id="e1", first="Ana", last="Ruiz")
    make_employee(emp_id="e2", first="Ben", last="Ode")
    make_employee(emp_id="e3", first="Cleo", last="Park", roles=DESK)
    return admin_client


def _s(sid, start, end, emp="e1", dept="Restaurant", role="Cook", **kw) -> ScheduledShift:
    return ScheduledShift(id=sid, employee_id=emp, department=dept, role_title=role,
                          start=start, end=end, **kw)


def _seed(*shifts: ScheduledShift) -> None:
    """Shifts already there (not recorded for Undo)."""
    schedule.add_shifts(list(shifts), WSW)


def _paste(client, ids, day, row="", mode="copy", week=WEEK, return_to=RET):
    items = [i if "|" in i else f"{week.isoformat()}|{i}" for i in ids]
    return client.post("/admin/schedule/paste", data={
        "items": items, "mode": mode, "day": day, "row": row, "return_to": return_to})


def _copy_day(client, day, targets=(), weeks="0", keep=True, mode="add", department="",
              return_to=RET):
    data = {"day": day, "targets": list(targets), "weeks": weeks, "mode": mode,
            "department": department, "return_to": return_to}
    if keep:
        data["keep_employees"] = "1"
    return client.post("/admin/schedule/copy-day", data=data)


def _flash(r) -> str:
    return unquote_plus(r.headers["location"])


def _shifts(week=WEEK) -> list[ScheduledShift]:
    return sorted(schedule.load_week(week).shifts, key=lambda s: s.start)


def _on(day: str, week=WEEK) -> list[tuple]:
    """(start, end, employee_id, role) of the shifts starting on ``day``."""
    return [(s.start[11:16], s.end[11:16], s.employee_id, s.role_title)
            for s in _shifts(week) if s.start.startswith(day)]


def _draft(week=WEEK) -> list[dict]:
    return [s.model_dump() for s in schedule.load_week(week).shifts]


def _labels() -> list[str]:
    f = paths.schedule_undo_file()
    return [e["label"] for e in json.loads(f.read_text(encoding="utf-8"))["undo"]] if f.exists() else []


def _press_undo(client, week=WEEK, return_to=RET):
    t = schedule_undo.undo_target([week])
    assert t is not None and t.ok, t
    return client.post("/admin/schedule/undo", data={
        "weeks": week.isoformat(), "entry_id": t.id, "return_to": return_to})


def _audit(data_dir) -> list[dict]:
    lines = (data_dir / "audit.log").read_text(encoding="utf-8").strip().splitlines()
    return [json.loads(x) for x in lines]


def _set_employee(emp_id, **fields):
    emps = repo.load_employees()
    for e in emps:
        if e.id == emp_id:
            for k, v in fields.items():
                setattr(e, k, v)
    repo.save_employees(emps)


# --- Paste -----------------------------------------------------------------------

class TestPaste:
    def test_one_persons_shifts_go_to_the_person_pasted_on(self, setup):
        _seed(_s("a", "2026-11-09T12:00:00", "2026-11-09T16:00:00", break_minutes=30,
                 break_at=60, note="Prep", series_id="ser"),
              _s("b", "2026-11-10T17:00:00", "2026-11-10T22:00:00"))
        r = _paste(setup, ["a", "b"], "2026-11-11", row="e2")
        assert "ok=Pasted 2 shifts for Ben on Wed Nov 11. Undo takes them out again." in _flash(r)
        assert _on("2026-11-11") == [("12:00", "16:00", "e2", "Cook")]
        assert _on("2026-11-12") == [("17:00", "22:00", "e2", "Cook")]
        assert [s.id for s in _shifts()][:2] == ["a", "b"]           # the originals stay
        new = [s for s in _shifts() if s.id not in ("a", "b")]
        assert len({s.id for s in new}) == 2 and all(s.series_id is None for s in new)
        wed = next(s for s in new if s.start.startswith("2026-11-11"))
        assert (wed.break_minutes, wed.break_at, wed.note) == (30, 60, "Prep")
        assert _labels() == ["Pasted 2 shifts for Ben on Wed Nov 11"]

    def test_several_peoples_shifts_keep_their_people(self, setup):
        _seed(_s("a", "2026-11-09T12:00:00", "2026-11-09T16:00:00"),
              _s("b", "2026-11-10T12:00:00", "2026-11-10T16:00:00", emp="e2"))
        r = _paste(setup, ["b", "a"], "2026-11-12", row="e1")
        assert "they were for several people, so each kept their own" in _flash(r)
        assert _on("2026-11-12") == [("12:00", "16:00", "e1", "Cook")]
        assert _on("2026-11-13") == [("12:00", "16:00", "e2", "Cook")]
        assert _labels() == ["Pasted 2 shifts on Thu Nov 12"]

    def test_open_row_makes_them_open_and_blank_row_keeps_people(self, setup):
        _seed(_s("a", "2026-11-09T12:00:00", "2026-11-09T16:00:00"))
        r = _paste(setup, ["a"], "2026-11-12", row="open")
        assert "ok=Pasted 1 open shift on Thu Nov 12" in _flash(r)
        assert _on("2026-11-12") == [("12:00", "16:00", None, "Cook")]
        _paste(setup, ["a"], "2026-11-13")
        assert _on("2026-11-13") == [("12:00", "16:00", "e1", "Cook")]
        assert _labels() == ["Pasted 1 open shift on Thu Nov 12", "Pasted 1 shift on Fri Nov 13"]

    def test_open_shifts_pasted_on_a_person_become_theirs(self, setup):
        _seed(_s("o", "2026-11-09T12:00:00", "2026-11-09T16:00:00", emp=None),
              _s("a", "2026-11-10T12:00:00", "2026-11-10T16:00:00"))
        _paste(setup, ["o", "a"], "2026-11-11", row="e2")
        assert _on("2026-11-11") + _on("2026-11-12") == [("12:00", "16:00", "e2", "Cook")] * 2

    def test_cut_moves_and_undo_puts_them_back(self, setup):
        _seed(_s("a", "2026-11-09T12:00:00", "2026-11-09T16:00:00"),
              _s("b", "2026-11-10T12:00:00", "2026-11-10T16:00:00"))
        before = _draft()
        r = _paste(setup, ["a", "b"], "2026-11-12", row="e2", mode="cut")
        assert "ok=Moved 2 shifts to Ben on Thu Nov 12. Undo puts them back." in _flash(r)
        assert [s.id for s in _shifts()] != ["a", "b"] and len(_shifts()) == 2
        assert _on("2026-11-09") == [] and _on("2026-11-12") == [("12:00", "16:00", "e2", "Cook")]
        assert _labels() == ["Moved 2 shifts to Ben on Thu Nov 12"]
        assert "ok=Undone: Moved 2 shifts" in _flash(_press_undo(setup))
        assert _draft() == before

    def test_cut_onto_the_open_row_says_they_became_open(self, setup):
        _seed(_s("a", "2026-11-09T12:00:00", "2026-11-09T16:00:00"),
              _s("b", "2026-11-10T12:00:00", "2026-11-10T16:00:00"))
        r = _paste(setup, ["a", "b"], "2026-11-11", row="open", mode="cut")
        assert "ok=Moved 2 shifts to Wed Nov 11 as open shifts. Undo puts them back." in _flash(r)
        assert _on("2026-11-11") + _on("2026-11-12") == [("12:00", "16:00", None, "Cook")] * 2
        _seed(_s("c", "2026-11-13T12:00:00", "2026-11-13T16:00:00"))
        r = _paste(setup, ["c"], "2026-11-14", row="open", mode="cut")
        assert _labels()[-1] == "Moved 1 shift to Sat Nov 14 as an open shift"
        assert _flash(r).endswith("as an open shift. Undo puts it back.")       # one shift: "it"

    def test_cut_onto_its_own_time_is_not_double_booking(self, setup):
        _seed(_s("a", "2026-11-09T12:00:00", "2026-11-09T16:00:00"))
        r = _paste(setup, ["a"], "2026-11-09", row="e1", mode="cut")
        assert "left open" not in _flash(r)
        assert _on("2026-11-09") == [("12:00", "16:00", "e1", "Cook")]
        # A copy at the same time would double-book Ana, so it's left open.
        r = _paste(setup, [_shifts()[0].id], "2026-11-09", row="e1")
        assert "1 left open (Ana can't work it)" in _flash(r)

    def test_crossing_into_next_week_is_one_undo_entry(self, setup):
        days = ["2026-11-09", "2026-11-10", "2026-11-11", "2026-11-12", "2026-11-13"]
        _seed(*[_s(f"s{i}", f"{d}T12:00:00", f"{d}T16:00:00") for i, d in enumerate(days)])
        before = _draft()
        r = _paste(setup, [f"s{i}" for i in range(5)], "2026-11-11", row="e2")
        # Says where the one not on this page went.
        assert ("ok=Pasted 5 shifts for Ben on Wed Nov 11; 1 of them is in the week of Nov 15. "
                "Undo takes them out again.") in _flash(r)
        for d in ("2026-11-11", "2026-11-12", "2026-11-13", "2026-11-14"):
            assert ("12:00", "16:00", "e2", "Cook") in _on(d), d
        assert _on("2026-11-15", NEXT) == [("12:00", "16:00", "e2", "Cook")]
        entry = json.loads(paths.schedule_undo_file().read_text())["undo"][-1]
        assert set(entry["weeks"]) == {WEEK.isoformat(), NEXT.isoformat()}
        _press_undo(setup)
        assert _draft() == before and _draft(NEXT) == []

    def test_pasted_from_another_week(self, setup):
        _seed(_s("n", "2026-11-17T12:00:00", "2026-11-17T16:00:00"))
        r = _paste(setup, [f"{NEXT.isoformat()}|n"], "2026-11-10", row="e1", mode="cut")
        assert "Moved 1 shift to Ana on Tue Nov 10" in _flash(r)
        assert _on("2026-11-10") == [("12:00", "16:00", "e1", "Cook")] and _draft(NEXT) == []
        # Undo is offered on the page it was pasted on, and puts both weeks back.
        _press_undo(setup)
        assert _draft() == [] and [s["id"] for s in _draft(NEXT)] == ["n"]

    def test_overnight_shift_keeps_its_length(self, setup):
        _seed(_s("a", "2026-11-13T18:00:00", "2026-11-14T01:00:00"))
        _paste(setup, ["a"], "2026-11-14", row="e2")
        sat = next(s for s in _shifts() if s.start.startswith("2026-11-14"))
        assert (sat.start, sat.end, sat.employee_id) == ("2026-11-14T18:00:00", "2026-11-15T01:00:00", "e2")

    def test_items_repeated_count_once(self, setup):
        _seed(_s("a", "2026-11-09T12:00:00", "2026-11-09T16:00:00"))
        r = _paste(setup, ["a", "a"], "2026-11-11", row="e2")
        assert "Pasted 1 shift for Ben" in _flash(r) and len(_shifts()) == 2


class TestWhoCanTakeThem:
    def _one(self, client, row="e2", sid="a"):
        return _flash(_paste(client, [sid], "2026-11-11", row=row))

    def test_not_in_the_role(self, setup):
        _seed(_s("a", "2026-11-09T12:00:00", "2026-11-09T16:00:00"))
        assert "1 left open (Cleo can't work it)" in self._one(setup, row="e3")
        assert _on("2026-11-11") == [("12:00", "16:00", None, "Cook")]

    def test_already_on_shift_then(self, setup):
        _seed(_s("a", "2026-11-09T12:00:00", "2026-11-09T16:00:00"),
              _s("busy", "2026-11-11T15:00:00", "2026-11-11T20:00:00", emp="e2"))
        assert "1 left open (Ben can't work it)" in self._one(setup)

    def test_two_pasted_shifts_overlapping_each_other(self, setup):
        _seed(_s("a", "2026-11-09T12:00:00", "2026-11-09T16:00:00"),
              _s("b", "2026-11-09T14:00:00", "2026-11-09T18:00:00"))
        r = _flash(_paste(setup, ["a", "b"], "2026-11-11", row="e2"))
        assert "Pasted 2 shifts for Ben on Wed Nov 11; 1 left open (Ben can't work it)" in r
        assert _on("2026-11-11") == [("12:00", "16:00", "e2", "Cook"), ("14:00", "18:00", None, "Cook")]

    def test_approved_time_off_but_not_pending(self, setup):
        _seed(_s("a", "2026-11-09T12:00:00", "2026-11-09T16:00:00"))
        availability.save_time_off([
            TimeOff(id="t1", employee_id="e2", start="2026-11-11", end="2026-11-11"),
            TimeOff(id="t2", employee_id="e1", start="2026-11-11", end="2026-11-11", status="pending")])
        assert "1 left open (Ben can't work it)" in self._one(setup)
        assert "left open" not in self._one(setup, row="e1")

    def test_inactive_unknown_or_after_their_last_day(self, setup, make_employee):
        make_employee(emp_id="e4", first="Dee", last="Lam", active=False)
        _seed(_s("x", "2026-11-09T12:00:00", "2026-11-09T16:00:00", emp="e4"),
              _s("y", "2026-11-09T17:00:00", "2026-11-09T20:00:00", emp="ghost"),
              _s("z", "2026-11-09T12:00:00", "2026-11-09T16:00:00", emp="e2"))
        _set_employee("e2", end_date="2026-11-10")
        r = _flash(_paste(setup, ["x", "y", "z"], "2026-11-11"))
        assert "Pasted 3 shifts on Wed Nov 11; 3 left open (Dee, Ben and someone can't work them)" in r
        assert {e for *_, e, _r in _on("2026-11-11")} == {None}

    def test_pasting_on_an_inactive_or_unknown_person_is_refused(self, setup, make_employee):
        make_employee(emp_id="e4", first="Dee", last="Lam", active=False)
        _seed(_s("a", "2026-11-09T12:00:00", "2026-11-09T16:00:00"))
        for row in ("e4", "ghost"):
            assert "err=That employee isn't active." in self._one(setup, row=row)
        assert len(_shifts()) == 1

    def test_copy_forward_shares_the_check(self, setup):
        _seed(_s("a", "2026-11-09T12:00:00", "2026-11-09T16:00:00", emp="e2"))
        _set_employee("e2", end_date="2026-11-12")
        report = schedule.copy_week_forward(WEEK, 1, True, "skip", repo.load_employees())
        assert report.opened == 1 and _shifts(NEXT)[0].employee_id is None


class TestPasteRefused:
    def test_missing_shift_is_skipped_and_mentioned(self, setup):
        _seed(_s("a", "2026-11-09T12:00:00", "2026-11-09T16:00:00"))
        r = _paste(setup, ["a", "gone"], "2026-11-11", row="e2")
        assert "1 copied shift skipped (no longer on the schedule)" in _flash(r)
        assert len(_shifts()) == 2

    def test_nothing_left_to_paste(self, setup):
        r = _paste(setup, ["gone", "also-gone"], "2026-11-11")
        assert "err=Nothing was pasted: the copied shifts are no longer on the schedule" in _flash(r)
        assert _shifts() == [] and _labels() == []

    @pytest.mark.parametrize("items, day, mode, err", [
        ([], "2026-11-11", "copy", "Copy or cut some shifts first."),
        ([f"2026-11-08|s{i}" for i in range(201)], "2026-11-11", "copy", "Paste up to 200 shifts at a time."),
        (["nope"], "2026-11-11", "copy", "The copied shifts couldn't be read."),
        (["2026-11-08|"], "2026-11-11", "copy", "The copied shifts couldn't be read."),
        (["2026-13-08|a"], "2026-11-11", "copy", "The copied shifts couldn't be read."),
        (["2026-11-08|a"], "Wednesday", "copy", "Choose a day to paste on."),
        (["2026-11-08|a"], "2026-11-11", "move", "Choose a day to paste on."),
    ])
    def test_validation(self, setup, items, day, mode, err):
        _seed(_s("a", "2026-11-09T12:00:00", "2026-11-09T16:00:00"))
        r = setup.post("/admin/schedule/paste", data={
            "items": items, "mode": mode, "day": day, "row": "", "return_to": RET})
        assert f"err={err}" in _flash(r) and len(_shifts()) == 1 and _labels() == []

    def test_item_week_may_be_any_day_of_it(self, setup):
        _seed(_s("a", "2026-11-09T12:00:00", "2026-11-09T16:00:00"))
        r = _paste(setup, ["2026-11-12|a"], "2026-11-11")
        assert "ok=Pasted 1 shift on Wed Nov 11" in _flash(r)


# --- Copy a day ------------------------------------------------------------------

def _friday():
    _seed(_s("a", "2026-11-13T12:00:00", "2026-11-13T16:00:00"),
          _s("o", "2026-11-13T17:00:00", "2026-11-13T22:00:00", emp=None))


class TestCopyDay:
    def test_to_days_of_the_week(self, setup):
        _friday()
        r = _copy_day(setup, "2026-11-13", ["2026-11-14", "2026-11-09"])
        assert "ok=Copied 4 shifts to 2 days. Undo takes them out again." in _flash(r)
        for d in ("2026-11-09", "2026-11-14"):
            assert _on(d) == [("12:00", "16:00", "e1", "Cook"), ("17:00", "22:00", None, "Cook")]
        assert _labels() == ["Copied Fri Nov 13 to 2 days"]
        audit = [a for a in _audit(paths.data_dir()) if a["action"] == "schedule_day_copied"]
        assert audit and audit[-1]["targets"] == ["2026-11-09", "2026-11-14"] and audit[-1]["created"] == 4

    def test_to_later_weeks_and_undo_takes_all_back(self, setup):
        _friday()
        before = _draft()
        r = _copy_day(setup, "2026-11-13", ["2026-11-14"], weeks="2")
        assert "Copied 10 shifts to 5 days" in _flash(r)
        third = WEEK + timedelta(weeks=2)
        assert [len(_on(d, w)) for d, w in [("2026-11-14", WEEK), ("2026-11-20", NEXT), ("2026-11-21", NEXT),
                                            ("2026-11-27", third), ("2026-11-28", third)]] == [2] * 5
        assert _labels() == ["Copied Fri Nov 13 to 5 days"]
        _press_undo(setup)
        assert _draft() == before and _draft(NEXT) == [] and _draft(third) == []

    def test_only_later_weeks(self, setup):
        _friday()
        r = _copy_day(setup, "2026-11-13", weeks="1")
        assert "ok=Copied 2 shifts to 1 day" in _flash(r)
        assert len(_on("2026-11-20", NEXT)) == 2 and len(_shifts()) == 2
        assert _labels() == ["Copied Fri Nov 13 to Fri Nov 20"]
        # Offered on the page it was done from, though that week didn't change.
        assert schedule_undo.undo_target([WEEK]).label == "Copied Fri Nov 13 to Fri Nov 20"

    def test_add_replace_or_skip_a_day_with_shifts(self, setup):
        _friday()
        _seed(_s("sat", "2026-11-14T09:00:00", "2026-11-14T11:00:00", emp="e2"))
        r = _copy_day(setup, "2026-11-13", ["2026-11-14", "2026-11-12"], mode="skip")
        assert "ok=Copied 2 shifts to 1 day; left Sat Nov 14 alone (it already had shifts)" in _flash(r)
        assert len(_on("2026-11-14")) == 1 and len(_on("2026-11-12")) == 2
        r = _copy_day(setup, "2026-11-13", ["2026-11-14"], mode="add")
        assert len(_on("2026-11-14")) == 3
        r = _copy_day(setup, "2026-11-13", ["2026-11-14"], mode="replace")
        assert "replacing 3 shifts already there" in _flash(r) and "Undo puts back what was there." in _flash(r)
        assert _on("2026-11-14") == [("12:00", "16:00", "e1", "Cook"), ("17:00", "22:00", None, "Cook")]
        r = _copy_day(setup, "2026-11-13", ["2026-11-14", "2026-11-12"], mode="skip")
        assert "err=Nothing was copied: every day already had shifts (Thu Nov 12, Sat Nov 14)." in _flash(r)

    def test_department_filter(self, setup):
        _friday()
        _seed(_s("d", "2026-11-13T10:00:00", "2026-11-13T18:00:00", emp="e3", dept="Bowling", role="Desk"),
              _s("sb", "2026-11-14T10:00:00", "2026-11-14T12:00:00", emp=None, dept="Bowling", role="Desk"),
              _s("sr", "2026-11-14T13:00:00", "2026-11-14T15:00:00", emp="e2"))
        r = _copy_day(setup, "2026-11-13", ["2026-11-14"], mode="replace", department="Bowling")
        assert "ok=Copied 1 shift to 1 day; replacing 1 shift already there" in _flash(r)
        assert _on("2026-11-14") == [("10:00", "18:00", "e3", "Desk"), ("13:00", "15:00", "e2", "Cook")]
        assert _labels() == ["Copied Fri Nov 13's Bowling shifts to Sat Nov 14"]
        # Skip looks at that department's shifts only.
        r = _copy_day(setup, "2026-11-13", ["2026-11-15"], mode="skip", department="bowling")
        assert _on("2026-11-15", NEXT) == [("10:00", "18:00", "e3", "Desk")]

    def test_as_open_shifts(self, setup):
        _friday()
        r = _copy_day(setup, "2026-11-13", ["2026-11-14"], keep=False)
        assert "ok=Copied 2 shifts to 1 day as open shifts" in _flash(r)
        assert {e for *_, e, _r in _on("2026-11-14")} == {None}

    def test_someone_who_cant_take_it_gets_an_open_shift(self, setup):
        _friday()
        _seed(_s("busy", "2026-11-14T13:00:00", "2026-11-14T15:00:00"))
        r = _copy_day(setup, "2026-11-13", ["2026-11-14", "2026-11-12"])
        assert "Copied 4 shifts to 2 days; 1 left open (Ana can't work it)" in _flash(r)
        assert ("12:00", "16:00", None, "Cook") in _on("2026-11-14")
        assert ("12:00", "16:00", "e1", "Cook") in _on("2026-11-12")

    def test_overnight_shift_belongs_to_the_day_it_starts(self, setup):
        _seed(_s("late", "2026-11-13T18:00:00", "2026-11-14T01:00:00"),
              _s("thu", "2026-11-12T20:00:00", "2026-11-13T02:00:00", emp="e2"))
        _copy_day(setup, "2026-11-13", ["2026-11-14"], weeks="1")
        sat = [(s.start, s.end) for s in _shifts() if s.start.startswith("2026-11-14")]
        assert sat == [("2026-11-14T18:00:00", "2026-11-15T01:00:00")]          # filed in the week it starts
        assert [(s.start, s.end) for s in _shifts(NEXT)] == [
            ("2026-11-20T18:00:00", "2026-11-21T01:00:00"), ("2026-11-21T18:00:00", "2026-11-22T01:00:00")]

    @pytest.mark.parametrize("fields, err", [
        ({"day": "Friday"}, "Choose the day to copy."),
        ({"targets": ["2026-11-14", "soon"]}, "One of the days isn't a date."),
        ({"targets": ["2026-11-13"]}, "Tick days other than the one you're copying."),
        ({"targets": [(date(2027, 1, 1) + timedelta(days=i)).isoformat() for i in range(92)]},
         "Copy to at most 91 days at a time."),
        ({"weeks": "13"}, "Copy into up to 12 more weeks."),
        ({"weeks": "-1"}, "Copy into up to 12 more weeks."),
        ({"weeks": "two"}, "Copy into up to 12 more weeks."),
        ({"mode": "merge"}, "Choose what to do with days that already have shifts."),
        ({"targets": []}, "Tick at least one day to copy it to, or choose more weeks."),
        ({"day": "2026-11-12"}, "There are no shifts on Thu Nov 12 to copy."),
        ({"department": "Bowling"}, "There are no Bowling shifts on Fri Nov 13 to copy."),
    ])
    def test_validation(self, setup, fields, err):
        _friday()
        data = {"day": "2026-11-13", "targets": ["2026-11-14"], "weeks": "0", "mode": "add",
                "keep_employees": "1", "return_to": RET, **fields}
        r = setup.post("/admin/schedule/copy-day", data=data)
        assert f"err={err}" in _flash(r)
        assert len(_shifts()) == 2 and _labels() == []


class TestMondayWeeks:
    """Weeks starting on a Monday: Sunday is the week's last day."""
    MON = date(2026, 11, 9)

    def test_paste_and_copy_a_day_file_shifts_in_the_right_weeks(self, setup, settings_writer):
        settings_writer(week_start_weekday=0)
        nxt, ret = self.MON + timedelta(weeks=1), f"/admin/schedule?week={self.MON.isoformat()}"
        days = ["2026-11-09", "2026-11-10", "2026-11-11", "2026-11-12", "2026-11-13"]
        schedule.add_shifts([_s(f"s{i}", f"{d}T12:00:00", f"{d}T16:00:00") for i, d in enumerate(days)], 0)
        # Mon-Fri cut onto Friday lands Fri-Sun in this week and Mon-Tue in the next.
        r = _paste(setup, [f"s{i}" for i in range(5)], "2026-11-13", row="e2", mode="cut",
                   week=self.MON, return_to=ret)
        assert "ok=Moved 5 shifts to Ben on Fri Nov 13" in _flash(r)
        assert [s.start[:10] for s in _shifts(self.MON)] == ["2026-11-13", "2026-11-14", "2026-11-15"]
        assert [s.start[:10] for s in _shifts(nxt)] == ["2026-11-16", "2026-11-17"]
        assert schedule_undo.undo_target([self.MON]).label == "Moved 5 shifts to Ben on Fri Nov 13"
        # Sunday (the last day) to Monday of the same week, and both a week later.
        r = _copy_day(setup, "2026-11-15", ["2026-11-09"], weeks="1", return_to=ret)
        assert "ok=Copied 3 shifts to 3 days; 1 left open (Ben can't work it)" in _flash(r)
        assert _on("2026-11-09", self.MON) == [("12:00", "16:00", "e2", "Cook")]
        assert sorted(_on("2026-11-16", nxt), key=str) == sorted(
            [("12:00", "16:00", "e2", "Cook"), ("12:00", "16:00", None, "Cook")], key=str)
        assert _on("2026-11-22", nxt) == [("12:00", "16:00", "e2", "Cook")]


# --- Managers, and the pages ------------------------------------------------------

MONEY = re.compile(r"\$\s?\d")


class TestManagerAndPages:
    def test_manager_can_paste_and_copy_a_day_without_seeing_pay(self, data_dir, client, make_employee):
        make_employee(emp_id="e1", first="Ana", last="Ruiz", rate=37.13)
        make_employee(emp_id="e2", first="Ben", last="Ode", rate=37.13)
        (data_dir / "admin.json").write_text(json.dumps({
            "password_hash": security.hash_password(ADMIN_PASSWORD),
            "manager_password_hash": security.hash_password("manager-pass-456"),
            "settings": _settings_dict()}))
        client.post("/admin/login", data={"role": "manager", "password": "manager-pass-456"})
        _seed(_s("a", "2026-11-09T12:00:00", "2026-11-09T16:00:00"))
        r1 = _paste(client, ["a"], "2026-11-11", row="e2")
        r2 = _copy_day(client, "2026-11-11", ["2026-11-12"])
        for r in (r1, r2):
            assert r.status_code == 303 and "ok=" in _flash(r)
            assert "37.13" not in _flash(r) and not MONEY.search(_flash(r))
        assert len(_shifts()) == 3
        assert [a["actor"] for a in _audit(data_dir) if a["action"] in ("schedule_pasted", "schedule_day_copied")] \
            == ["manager", "manager"]
        for url in (RET, "/admin/schedule/day?date=2026-11-11"):
            page = client.get(url).text
            assert "37.13" not in page and not MONEY.search(page), url
            assert "copy-day" in page

    def test_week_page_controls(self, setup):
        _seed(_s("a", "2026-11-09T12:00:00", "2026-11-09T16:00:00"),
              _s("o", "2026-11-10T12:00:00", "2026-11-10T16:00:00", emp=None))
        page = html.unescape(setup.get(RET).text)
        for bit in ('toggleMany(dayIds("2026-11-09"))', "Select this day's shifts",
                    "toggleMany(personIds(\"e1\"))", "Select Ana Ruiz's shifts this week",
                    "toggleMany(openIds())", "Select the open shifts this week",
                    'pasteAt("2026-11-09", "e1")', 'pasteAt("2026-11-10", "open")',
                    'pointAt("2026-11-09", "e1")', "copySelected()", "cutSelected()", "clearClipboard()",
                    'openCopyDay("2026-11-13")', 'action="/admin/schedule/copy-day"',
                    '@submit="submitOnce($event)"', "Point at a day and click Paste", 'page: "week"',
                    'returnTo: "/admin/schedule?week=2026-11-08"', "isCut('a')"):
            assert bit in page, bit
        assert '"e1": ["Restaurant"]' in page and '"e3": ["Bowling"]' in page      # rowDepts
        # Paste stops the click, so the cell's add dialog doesn't open too:
        # one in each cell of the three people's rows and the open shifts row.
        assert page.count("@click.stop='pasteAt(") == 4 * 7
        # Nothing that looks clickable does nothing: a name with no shifts
        # this week isn't a button, and a day's Copy… and Unassigned grey out
        # with nothing to take.
        assert "Select Ben Ode's shifts this week" not in page and 'title="No shifts for Ben Ode this week"' in page
        assert ':disabled=\'!copyDayIdsOf("2026-11-11").length\'' in page
        assert ':disabled="!openIds().length"' in page and "No open shifts showing this week" in page

    def test_day_page_controls(self, setup):
        _friday()
        page = html.unescape(setup.get("/admin/schedule/day?date=2026-11-13").text)
        for bit in ('@click="copyDay()"', '@click="pasteHere()"', 'openCopyDay("2026-11-13")',
                    "Copy day to…", 'action="/admin/schedule/copy-day"', 'page: "day"',
                    'day: "2026-11-13"', 'returnTo: "/admin/schedule/day?date=2026-11-13"',
                    "Click Paste here"):
            assert bit in page, bit
        empty = setup.get("/admin/schedule/day?date=2026-11-12").text
        assert re.search(r'@click="copyDay\(\)" disabled', empty)

    def test_script_has_the_clipboard(self, setup):
        js = setup.get("/static/js/schedule.js").text
        for bit in ("'schedule.clipboard'", "copySelected()", "cutSelected()", "pasteAt(day, row)",
                    "clearClipboard()", "copyDay()", "pasteHere()", "pastePointed()", "submitOnce(ev)",
                    "'/admin/schedule/paste'"):
            assert jsutil.has(js, bit), bit
