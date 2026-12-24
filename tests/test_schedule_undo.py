"""Undo and redo for the schedule's draft (app/schedule_undo.py): one entry
per action with a label saying what it did, undo puts back exactly the
shifts from before and redo makes the change again, changes reaching into
other weeks are undone in all of them at once, and undo refuses rather than
throw away a later change to the same week (made on another PC or page)."""

from __future__ import annotations

import html
import json
from datetime import date, datetime, timedelta
from pathlib import Path
from urllib.parse import unquote_plus

import pytest

from app import (
    attendance, audit, datainfo, network, paths, repo, schedule, schedule_undo, security, staffing,
)
from app.models import OpenHoursDay, ScheduledShift, StaffingPlan, StaffingSlot
from app.timeutil import week_start_for
from tests.conftest import ADMIN_PASSWORD, _settings_dict, new_client

WEEK = date(2026, 11, 8)        # Sunday
NEXT = WEEK + timedelta(weeks=1)
WSW = 6
RET = f"/admin/schedule?week={WEEK.isoformat()}"


@pytest.fixture
def setup(admin_client, settings_writer, make_employee):
    settings_writer()
    s = repo.load_settings()
    for wd in range(7):
        s.open_hours.days[wd] = OpenHoursDay(open="11:00", close="23:00")
    repo.save_settings(s)
    make_employee(emp_id="e1", first="Ana", last="Ruiz")
    make_employee(emp_id="e2", first="Ben", last="Ode")
    return admin_client


def _s(sid, start, end, emp="e1", brk=0) -> ScheduledShift:
    return ScheduledShift(id=sid, employee_id=emp, department="Restaurant", role_title="Cook",
                          start=start, end=end, break_minutes=brk)


def _seed(*shifts: ScheduledShift) -> None:
    """Shifts put there without recording (as if the week was built earlier)."""
    schedule.add_shifts(list(shifts), WSW)


def _add(client, **fields):
    data = {"return_to": RET, "employee_id": "e1", "role": "Restaurant||Cook", "day": "2026-11-09",
            "start": "16:00", "end": "22:00", "break_minutes": "0"}
    data.update(fields)
    return client.post("/admin/schedule/shift/save", data=data)


def _draft(week: date = WEEK) -> list[dict]:
    return [s.model_dump() for s in schedule.load_week(week).shifts]


def _file() -> dict:
    return json.loads(paths.schedule_undo_file().read_text(encoding="utf-8"))


def _labels(kind: str = "undo") -> list[str]:
    if not paths.schedule_undo_file().exists():
        return []
    return [e["label"] for e in _file()[kind]]


def _flash(r) -> str:
    return unquote_plus(r.headers["location"])


def _press(client, kind: str = "undo", week: date = WEEK, return_to: str = RET):
    """Click the page's Undo (or Redo) button."""
    t = (schedule_undo.undo_target if kind == "undo" else schedule_undo.redo_target)([week])
    assert t is not None and t.ok, t
    return client.post(f"/admin/schedule/{kind}", data={
        "weeks": week.isoformat(), "entry_id": t.id, "return_to": return_to})


def _bulk(client, ids, action, **extra):
    return client.post("/admin/schedule/bulk", data={
        "week": WEEK.isoformat(), "shift_ids": ids, "action": action, "return_to": RET, **extra})


# --- One entry per action, with what it did ----------------------------------

class TestActions:
    def test_add_edit_delete_then_undo_and_redo(self, setup):
        c = setup
        states = [_draft()]
        _add(c, day="2026-11-13")
        states.append(_draft())
        sid = schedule.load_week(WEEK).shifts[0].id
        _add(c, shift_id=sid, week=WEEK.isoformat(), day="2026-11-13", start="17:00", end="23:00")
        states.append(_draft())
        c.post("/admin/schedule/shift/delete", data={
            "shift_id": sid, "week": WEEK.isoformat(), "return_to": RET})
        states.append(_draft())
        assert _labels() == ["Added a shift for Ana on Fri Nov 13", "Edited Ana's Fri shift",
                             "Deleted Ana's Fri shift"]

        r = _press(c)
        assert "ok=Undone: Deleted Ana's Fri shift" in _flash(r)
        assert _draft() == states[2]
        _press(c)
        assert _draft() == states[1]
        _press(c)
        assert _draft() == states[0] == []
        assert schedule_undo.undo_target([WEEK]) is None
        assert _labels("redo") == ["Deleted Ana's Fri shift", "Edited Ana's Fri shift",
                                   "Added a shift for Ana on Fri Nov 13"]

        r = _press(c, "redo")
        assert "ok=Redone: Added a shift for Ana on Fri Nov 13" in _flash(r)
        assert _draft() == states[1]
        _press(c, "redo")
        _press(c, "redo")
        assert _draft() == states[3]
        assert schedule_undo.redo_target([WEEK]) is None
        assert len(_labels()) == 3

    def test_adding_on_several_days_repeating_or_open(self, setup):
        c = setup
        _add(c, also=["2026-11-10", "2026-11-12"])
        _add(c, employee_id="", day="2026-11-14", start="18:00", end="23:00")
        _add(c, day="2026-11-11", repeat_until="2026-11-25")
        assert _labels() == ["Added 3 shifts for Ana", "Added an open Cook shift on Sat Nov 14",
                             "Added 3 shifts for Ana"]
        weeks = [WEEK + timedelta(weeks=k) for k in range(3)]
        assert set(_file()["undo"][-1]["weeks"]) == {w.isoformat() for w in weeks}
        _press(c)        # the repeating shift goes from all three weeks
        assert [len(_draft(w)) for w in weeks] == [4, 0, 0]

    def test_series_edit_and_delete(self, setup):
        c = setup
        _add(c, repeat_until="2026-11-23")
        weeks = [WEEK + timedelta(weeks=k) for k in range(3)]
        before = [_draft(w) for w in weeks]
        first = schedule.load_week(WEEK).shifts[0]
        _add(c, shift_id=first.id, week=WEEK.isoformat(), start="17:00", end="23:00", scope="following")
        assert _labels()[-1] == "Edited 3 repeats of Ana's Mon shift"
        assert [s.start[11:16] for w in weeks for s in schedule.load_week(w).shifts] == ["17:00"] * 3
        _press(c, week=weeks[2], return_to=f"/admin/schedule?week={weeks[2].isoformat()}")
        assert [_draft(w) for w in weeks] == before
        c.post("/admin/schedule/shift/delete", data={
            "shift_id": first.id, "week": WEEK.isoformat(), "scope": "following", "return_to": RET})
        assert _labels()[-1] == "Deleted 3 repeats of Ana's Mon shift"
        _press(c)
        assert [_draft(w) for w in weeks] == before

    def test_timeline_drag(self, setup):
        c = setup
        _seed(_s("a", "2026-11-09T12:00:00", "2026-11-09T16:00:00"))
        before = _draft()
        move = {"shift_id": "a", "week": WEEK.isoformat()}
        c.post("/admin/schedule/shift/move", data={**move, "start": "2026-11-09T13:00", "end": "2026-11-09T17:00"})
        c.post("/admin/schedule/shift/move", data={**move, "start": "2026-11-09T13:00", "end": "2026-11-09T18:00"})
        assert _labels() == ["Moved Ana's Mon shift", "Changed the times of Ana's Mon shift"]
        _press(c)
        assert schedule.find_shift(WEEK, "a").end == "2026-11-09T17:00:00"
        _press(c)
        assert _draft() == before

    def test_week_drag_move_copy_and_make_open(self, setup):
        c = setup
        _seed(_s("a", "2026-11-09T12:00:00", "2026-11-09T16:00:00"))
        before = _draft()
        drag = {"shift_id": "a", "week": WEEK.isoformat()}
        assert c.post("/admin/schedule/shift/move-to", data={
            **drag, "day": "2026-11-10", "employee_id": "e2"}).json() == {"ok": True}
        c.post("/admin/schedule/shift/move-to", data={
            **drag, "day": "2026-11-11", "employee_id": "e2", "duplicate": "1"})
        c.post("/admin/schedule/shift/move-to", data={**drag, "day": "2026-11-10", "employee_id": ""})
        assert _labels() == ["Moved Ana's Mon shift to Ben on Tue", "Copied Ben's Tue shift to Wed",
                             "Made Ben's Tue shift open"]
        for _ in range(3):
            _press(c)
        assert _draft() == before

    def test_week_drag_across_the_week_boundary(self, setup):
        c = setup
        _seed(_s("a", "2026-11-14T12:00:00", "2026-11-14T16:00:00"))          # Saturday
        c.post("/admin/schedule/shift/move-to", data={
            "shift_id": "a", "week": WEEK.isoformat(), "day": "2026-11-15", "employee_id": "e1"})
        assert schedule.find_shift(NEXT, "a") and not _draft()
        assert set(_file()["undo"][-1]["weeks"]) == {WEEK.isoformat(), NEXT.isoformat()}
        _press(c, week=NEXT, return_to=f"/admin/schedule?week={NEXT.isoformat()}")
        assert schedule.find_shift(WEEK, "a").start == "2026-11-14T12:00:00" and not _draft(NEXT)

    def test_swap(self, setup):
        c = setup
        _seed(_s("a", "2026-11-09T12:00:00", "2026-11-09T16:00:00"),
              _s("b", "2026-11-10T12:00:00", "2026-11-10T16:00:00", emp="e2"))
        before = _draft()
        c.post("/admin/schedule/shift/swap", data={"week": WEEK.isoformat(), "a": "a", "b": "b"})
        assert schedule.find_shift(WEEK, "a").employee_id == "e2"
        assert _labels() == ["Swapped Ana and Ben"]
        _press(c)
        assert _draft() == before

    def test_bulk_actions(self, setup):
        c = setup
        _seed(_s("a", "2026-11-09T12:00:00", "2026-11-09T16:00:00"),
              _s("b", "2026-11-10T12:00:00", "2026-11-10T16:00:00"))
        states = [_draft()]
        r = _bulk(c, ["a", "b"], "open")
        assert "Undo puts them back" in _flash(r)
        states.append(_draft())
        _bulk(c, ["a", "b"], "assign", employee_id="e2")
        states.append(_draft())
        _bulk(c, ["a", "b"], "later")
        states.append(_draft())
        r = _bulk(c, ["a", "b"], "copy", copy_days="1")
        assert "Undo takes the copies out again" in _flash(r)
        states.append(_draft())
        _bulk(c, [s["id"] for s in _draft() if s["id"] not in ("a", "b")], "delete")
        assert _labels() == ["Made 2 shifts open", "Assigned 2 shifts to Ben", "Moved 2 shifts a day later",
                             "Duplicated 2 shifts to the next day", "Deleted 2 shifts"]
        for state in reversed(states):
            _press(c)
            assert _draft() == state

    def test_copy_forward_and_templates(self, setup):
        c = setup
        _seed(_s("a", "2026-11-09T12:00:00", "2026-11-09T16:00:00"))
        r = c.post("/admin/schedule/copy", data={"week": WEEK.isoformat(), "count": "3",
                                                  "keep_employees": "1", "mode": "skip",
                                                  "return_to": RET})
        assert "to 3 weeks" in _flash(r)
        entry = _file()["undo"][-1]
        weeks = [WEEK + timedelta(weeks=k) for k in (1, 2, 3)]
        assert entry["label"] == "Copied the week of Nov 8 into 3 weeks"
        assert set(entry["weeks"]) == {w.isoformat() for w in weeks} and entry["pages"] == [WEEK.isoformat()]
        # Offered on the week it was copied from, and on each week it reached.
        assert schedule_undo.undo_target([WEEK]).id == schedule_undo.undo_target([weeks[1]]).id == entry["id"]
        _press(c, week=weeks[1], return_to=f"/admin/schedule?week={weeks[1].isoformat()}")
        assert [len(_draft(w)) for w in weeks] == [0, 0, 0] and len(_draft()) == 1
        _press(c, "redo")
        assert [len(_draft(w)) for w in weeks] == [1, 1, 1]

        t = schedule.save_template_from_week("Regular week", WEEK, True)
        c.post("/admin/schedule/template/apply", data={
            "template_id": t.id, "week": weeks[2].isoformat(), "count": "2", "every": "1",
            "keep_employees": "1", "mode": "add", "return_to": RET})
        entry = _file()["undo"][-1]
        assert entry["label"] == 'Applied template "Regular week"'
        assert set(entry["weeks"]) == {weeks[2].isoformat(), (weeks[2] + timedelta(weeks=1)).isoformat()}
        _press(c)
        assert len(_draft(weeks[2])) == 1 and not _draft(weeks[2] + timedelta(weeks=1))

    def test_auto_fill_breaks_and_staffing_needs(self, setup):
        c = setup
        settings = repo.load_settings()
        settings.break_rules.enabled = True
        repo.save_settings(settings)
        _seed(_s("o", "2026-11-09T12:00:00", "2026-11-09T19:00:00", emp=None, brk=30))
        before = _draft()
        week = {"week": WEEK.isoformat(), "return_to": RET}
        c.post("/admin/schedule/autofill", data=week)
        assert schedule.find_shift(WEEK, "o").employee_id == "e1"
        c.post("/admin/schedule/autofill/undo", data=week)
        assert schedule.find_shift(WEEK, "o").employee_id is None
        c.post("/admin/schedule/breaks/plan", data=week)
        assert schedule.find_shift(WEEK, "o").break_at is not None
        staffing.save(StaffingPlan(slots=[StaffingSlot(
            id="s1", department="Restaurant", role_title="Cook", start="17:00", end="22:00",
            counts=[0, 1, 0, 0, 0, 0, 0])]))
        c.post("/admin/schedule/needs/fill", data=week)
        assert len(_draft()) == 2
        assert _labels() == ["Auto-filled open shifts", "Undid auto-fill", "Planned breaks",
                             "Added open shifts for staffing needs"]
        for _ in range(4):
            _press(c)
        assert _draft() == before

    def test_undo_auto_fill_button_goes_once_undo_took_it_back(self, setup):
        c = setup
        _seed(_s("o", "2026-11-09T12:00:00", "2026-11-09T19:00:00", emp=None))
        c.post("/admin/schedule/autofill", data={"week": WEEK.isoformat(), "return_to": RET})
        quick_fix = "Undo auto-fill</button>"
        assert quick_fix in c.get(RET).text
        _press(c)
        assert schedule.find_shift(WEEK, "o").employee_id is None
        # It would reopen nothing now, so it isn't offered (the record stays).
        assert quick_fix not in c.get(RET).text and schedule.load_week(WEEK).last_autofill
        _press(c, "redo")
        assert quick_fix in c.get(RET).text
        r = c.post("/admin/schedule/autofill/undo", data={"week": WEEK.isoformat(), "return_to": RET})
        assert "1 shift(s) are open again" in _flash(r)

    def test_employee_changes(self, setup):
        c = setup
        day = (datetime.now() + timedelta(days=3)).date()
        ws = week_start_for(day, WSW)
        _seed(_s("x", f"{day}T12:00:00", f"{day}T16:00:00"))
        before = _draft(ws)
        roles = [{"id": "r1", "title": "Line cook", "department": "Kitchen", "hourly_rate": 20.0}]
        c.post("/admin/employees/e1/edit", data={
            "first_name": "Ana", "last_name": "Ruiz", "roles_json": json.dumps(roles), "active": "on"})
        c.post("/admin/employees/e1/set-active", data={"active": "false"})
        c.post("/admin/schedule/employee/release", data={"employee_id": "e1", "return_to": "/admin/employees"})
        assert schedule.find_shift(ws, "x").employee_id is None
        assert _labels() == ["Renamed the role on Ana's shifts", "Made Ana's shifts open"]
        assert "pages" not in _file()["undo"][-1]          # done from the Employees page
        _press(c, week=ws, return_to=f"/admin/schedule?week={ws.isoformat()}")
        assert schedule.find_shift(ws, "x").employee_id == "e1"
        # The rename is named but not undone here: the shifts alone would go
        # back to a role Ana no longer holds. Changing the role back does it.
        t = schedule_undo.undo_target([ws])
        assert t.label == "Renamed the role on Ana's shifts" and not t.ok
        assert "change Ana's role back on the Employees page" in t.why
        r = c.post("/admin/schedule/undo", data={"weeks": ws.isoformat(), "entry_id": t.id,
                                                 "return_to": f"/admin/schedule?week={ws.isoformat()}"})
        assert "change Ana's role back on the Employees page" in _flash(r)
        assert schedule.find_shift(ws, "x").role_title == "Line cook"
        c.post("/admin/employees/e1/set-active", data={"active": "true"})
        roles[0].update(title="Cook", department="Restaurant")
        c.post("/admin/employees/e1/edit", data={
            "first_name": "Ana", "last_name": "Ruiz", "roles_json": json.dumps(roles), "active": "on"})
        assert _draft(ws) == before

    def test_nothing_changed_leaves_no_entry(self, setup):
        c = setup
        _seed(_s("a", "2026-11-09T12:00:00", "2026-11-09T16:00:00"),
              _s("n", "2026-11-16T12:00:00", "2026-11-16T16:00:00"))
        c.post("/admin/schedule/copy", data={"week": WEEK.isoformat(), "count": "1",
                                              "mode": "skip", "return_to": RET})
        c.post("/admin/schedule/shift/move-to", data={
            "shift_id": "a", "week": WEEK.isoformat(), "day": "2026-11-10", "employee_id": "nobody"})
        c.post("/admin/schedule/autofill", data={"week": WEEK.isoformat(), "return_to": RET})
        assert _labels() == []
        assert schedule_undo.undo_target([WEEK]) is None


# --- Changes reaching into other weeks ---------------------------------------

class TestAcrossWeeks:
    def test_bulk_duplicate_into_next_week(self, setup):
        c = setup
        _seed(_s("a", "2026-11-09T12:00:00", "2026-11-09T16:00:00"))
        r = _bulk(c, ["a"], "copy", copy_days="7")
        assert "duplicated into next week" in _flash(r)
        entry = _file()["undo"][-1]
        assert entry["label"] == "Duplicated 1 shift into next week"
        assert list(entry["weeks"]) == [NEXT.isoformat()]
        # Undo on the week it was done from takes the copy out of next week.
        _press(c)
        assert not _draft(NEXT) and [s["id"] for s in _draft()] == ["a"]

    def test_bulk_move_across_weeks(self, setup):
        c = setup
        _seed(_s("a", "2026-11-14T12:00:00", "2026-11-14T16:00:00"),
              _s("b", "2026-11-13T12:00:00", "2026-11-13T16:00:00"))
        before = _draft()
        _bulk(c, ["a", "b"], "later")
        assert schedule.find_shift(NEXT, "a") and schedule.find_shift(WEEK, "b")
        assert set(_file()["undo"][-1]["weeks"]) == {WEEK.isoformat(), NEXT.isoformat()}
        _press(c)
        assert _draft() == before and not _draft(NEXT)

    def test_blocked_until_the_other_week_is_undone(self, setup):
        c = setup
        _seed(_s("a", "2026-11-14T12:00:00", "2026-11-14T16:00:00"))
        _bulk(c, ["a"], "later")                                   # into next week
        _add(c, day="2026-11-17", return_to=f"/admin/schedule?week={NEXT.isoformat()}")
        t = schedule_undo.undo_target([WEEK])
        assert t.label == "Moved 1 shift a day later" and not t.ok
        assert t.why == ("Can't undo \"Moved 1 shift a day later\": the week of Nov 15 was changed "
                         "after it (on another PC or page).")
        page = html.unescape(c.get(RET).text)
        assert t.why in page and 'id="undo-form"' in page
        r = c.post("/admin/schedule/undo", data={"weeks": WEEK.isoformat(), "entry_id": t.id,
                                                  "return_to": RET})
        assert "err=Can't undo" in _flash(r) and schedule.find_shift(NEXT, "a")
        # Undo the newer change in that week first, and it can go.
        _press(c, week=NEXT, return_to=f"/admin/schedule?week={NEXT.isoformat()}")
        _press(c)
        assert schedule.find_shift(WEEK, "a") and not _draft(NEXT)

    def test_monday_weeks(self, setup):
        c = setup
        s = repo.load_settings()
        s.overtime.week_start_weekday = 0
        repo.save_settings(s)
        mon = date(2026, 11, 9)
        ret = f"/admin/schedule?week={mon.isoformat()}"
        schedule.add_shifts([_s("a", "2026-11-15T12:00:00", "2026-11-15T16:00:00")], 0)   # a Sunday
        assert schedule.find_shift(mon, "a")
        c.post("/admin/schedule/shift/move-to", data={
            "shift_id": "a", "week": mon.isoformat(), "day": "2026-11-16", "employee_id": "e2"})
        assert schedule.find_shift(mon + timedelta(weeks=1), "a").employee_id == "e2"
        for url in (ret, "/admin/schedule/day?date=2026-11-15"):
            assert 'id="undo-form"' in c.get(url).text
        # The page may send any day of its week.
        t = schedule_undo.undo_target([mon])
        r = c.post("/admin/schedule/undo", data={"weeks": "2026-11-12", "entry_id": t.id,
                                                  "return_to": ret})
        assert "ok=Undone: Moved Ana's Sun shift to Ben on Mon" in _flash(r)
        assert schedule.find_shift(mon, "a").employee_id == "e1"


# --- Safe with several PCs and pages -----------------------------------------

class TestSafety:
    def test_older_entry_still_undoable_after_change_elsewhere(self, setup):
        c = setup
        _add(c)
        _add(c, day="2026-11-16", return_to=f"/admin/schedule?week={NEXT.isoformat()}")
        t = schedule_undo.undo_target([WEEK])
        assert t.ok and t.label == "Added a shift for Ana on Mon Nov 9"
        _press(c)
        assert not _draft() and len(_draft(NEXT)) == 1
        assert schedule_undo.undo_target([NEXT]).ok

    def test_refused_after_an_unrecorded_change(self, setup):
        c = setup
        _add(c)
        _seed(_s("z", "2026-11-12T12:00:00", "2026-11-12T16:00:00"))    # e.g. another PC, old page
        t = schedule_undo.undo_target([WEEK])
        assert not t.ok and "the week of Nov 8 was changed after it" in t.why
        before = _draft()
        r = c.post("/admin/schedule/undo", data={"weeks": WEEK.isoformat(), "entry_id": t.id,
                                                  "return_to": RET})
        assert "err=Can't undo \"Added a shift for Ana on Mon Nov 9\"" in _flash(r)
        assert _draft() == before

    def test_publishing_and_absences_dont_block_and_stay(self, setup):
        c = setup
        _add(c)
        c.post("/admin/schedule/publish", data={"week": WEEK.isoformat(), "return_to": RET})
        sid = schedule.load_week(WEEK).shifts[0].id
        attendance.set_absence(WEEK, sid, "sick")
        _press(c)
        w = schedule.load_week(WEEK)
        assert w.shifts == [] and [s.id for s in w.published_shifts] == [sid]
        assert w.absences and w.published_at and schedule.week_status(w) == "changed"

    def test_stale_button_is_refused(self, setup):
        c = setup
        _add(c)
        old = schedule_undo.undo_target([WEEK])
        _add(c, day="2026-11-10")
        r = c.post("/admin/schedule/undo", data={"weeks": WEEK.isoformat(), "entry_id": old.id,
                                                  "return_to": RET})
        assert "err=Nothing was undone" in _flash(r) and len(_draft()) == 2
        new = schedule_undo.undo_target([WEEK])
        _press(c)
        # Clicked twice (or on two PCs): the second does nothing.
        r = c.post("/admin/schedule/undo", data={"weeks": WEEK.isoformat(), "entry_id": new.id,
                                                  "return_to": RET})
        assert "err=Nothing was undone" in _flash(r) and len(_draft()) == 1
        r = c.post("/admin/schedule/redo", data={"weeks": WEEK.isoformat(), "entry_id": "nope",
                                                  "return_to": RET})
        assert "err=Nothing was redone" in _flash(r)

    def test_keeps_the_last_30(self, setup):
        _seed(_s("a", "2026-11-09T12:00:00", "2026-11-09T16:00:00"))
        for k in range(35):
            with schedule_undo.recording(f"Change {k}"):
                schedule.replace_shift(WEEK, schedule.find_shift(WEEK, "a").model_copy(
                    update={"note": str(k)}), WSW)
        assert _labels() == [f"Change {k}" for k in range(5, 35)]
        for _ in range(30):
            schedule_undo.apply_undo(schedule_undo.undo_target([WEEK]).id)
        assert schedule.find_shift(WEEK, "a").note == "4"
        assert schedule_undo.undo_target([WEEK]) is None and len(_labels("redo")) == 30

    def test_a_week_keeps_its_own_30_whatever_is_done_elsewhere(self, setup):
        # A week copied forward, then 30 or more changes to another week (by
        # hand, or a manager on another PC): the copy can still be taken back
        # on its own week, as "Restore previous draft" once could.
        c = setup
        _seed(_s("a", "2026-11-09T12:00:00", "2026-11-09T16:00:00"))
        c.post("/admin/schedule/copy", data={"week": WEEK.isoformat(), "count": "1",
                                              "keep_employees": "1", "mode": "skip", "return_to": RET})
        later = WEEK + timedelta(weeks=3)
        for k in range(35):
            _add(c, day=(later + timedelta(days=k % 7)).isoformat(), start=f"{8 + k % 12:02d}:00",
                 end=f"{9 + k % 12:02d}:00", return_to=f"/admin/schedule?week={later.isoformat()}")
        assert len(_draft(later)) == 35
        t = schedule_undo.undo_target([NEXT])
        assert t is not None and t.ok and t.label == "Copied the week of Nov 8 into next week"
        page = html.unescape(c.get(f"/admin/schedule?week={NEXT.isoformat()}").text)
        assert 'id="undo-form"' in page and "Undo (Ctrl+Z): Copied the week of Nov 8 into next week" in page
        _press(c, week=NEXT, return_to=f"/admin/schedule?week={NEXT.isoformat()}")
        assert not _draft(NEXT) and len(_draft(later)) == 35
        # The busy week still keeps only its newest 30.
        assert sum(1 for e in _file()["undo"] if later.isoformat() in e["weeks"]) == 30

    def test_at_most_so_many_in_all(self, setup, monkeypatch):
        monkeypatch.setattr(schedule_undo, "UNDO_LIMIT", 2)
        monkeypatch.setattr(schedule_undo, "MAX_ENTRIES", 5)
        for k in range(8):                      # one change in each of 8 weeks
            ws = WEEK + timedelta(weeks=k)
            with schedule_undo.recording(f"Week {k}"):
                _seed(_s(f"s{k}", f"{ws + timedelta(days=1)}T12:00:00", f"{ws + timedelta(days=1)}T16:00:00"))
        assert _labels() == [f"Week {k}" for k in range(3, 8)]     # the oldest go first
        for k in range(3):                      # 3 more to the newest week: it keeps 2
            with schedule_undo.recording(f"Again {k}"):
                schedule.replace_shift(WEEK + timedelta(weeks=7), schedule.find_shift(
                    WEEK + timedelta(weeks=7), "s7").model_copy(update={"note": str(k)}), WSW)
        # Week 7's own oldest goes (it keeps 2), and the oldest overall (5 in all).
        assert _labels() == ["Week 4", "Week 5", "Week 6", "Again 1", "Again 2"]
        # Each entry holds whole weeks: the file is written on one line.
        assert len(paths.schedule_undo_file().read_text(encoding="utf-8").splitlines()) == 1

    def test_the_docs_say_what_is_kept(self):
        readme = (Path(__file__).resolve().parents[1] / "README.md").read_text(encoding="utf-8")
        readme = " ".join(readme.split())
        kept = (f"the last {schedule_undo.UNDO_LIMIT} changes to each week, and the last "
                f"{schedule_undo.MAX_ENTRIES} changes in all")
        assert kept in readme
        assert kept in " ".join(datainfo.DATA_README.split())

    def test_says_whose_change_it_would_undo(self, data_dir, make_employee):
        # The admin edits on the main PC; a manager adds a shift on the Front
        # desk PC. Undo on the admin's page takes back the manager's change,
        # so it says whose it is, before (the button) and after (the message).
        make_employee(emp_id="e1", first="Ana", last="Ruiz")
        make_employee(emp_id="e2", first="Ben", last="Ode")
        (data_dir / "admin.json").write_text(json.dumps({
            "password_hash": security.hash_password(ADMIN_PASSWORD),
            "manager_password_hash": security.hash_password("manager-pass-456"),
            "settings": _settings_dict()}))
        admin = new_client()
        admin.post("/admin/login", data={"password": ADMIN_PASSWORD})
        network.set_access(True, network.DEFAULT_PORT)
        pc = new_client("192.168.50.30")
        pc.get("/device")
        assert network.approve(network.request_for(network.load(), pc.cookies.get(network.COOKIE)).code,
                               "Front desk") is not None
        pc.post("/admin/login", data={"role": "manager", "password": "manager-pass-456"})
        _add(admin)
        _add(pc, employee_id="e2", day="2026-11-10")
        assert [(e["by"], e.get("pc")) for e in _file()["undo"]] == [("admin", None), ("manager", "Front desk")]
        mine = html.unescape(admin.get(RET).text)
        label = "Added a shift for Ben on Tue Nov 10"
        whose = "(made by the manager on the Front desk PC)"
        assert f'title="Undo (Ctrl+Z): {label} {whose}"' in mine
        assert f'aria-label="Undo: {label} {whose}"' in mine
        assert f'"whose": "{whose}"' in mine                     # the page's undo target too
        # On the manager's own page, on the PC it was made on: theirs, nothing added.
        theirs = html.unescape(pc.get(RET).text)
        assert f'title="Undo (Ctrl+Z): {label}"' in theirs and "(made " not in theirs
        r = _press(admin)
        assert _flash(r).endswith(f"ok=Undone: {label} {whose}")
        # Redo offers it back to the admin, said to be the manager's still.
        assert f'title="Redo (Ctrl+Y): {label} {whose}"' in html.unescape(admin.get(RET).text)
        # The manager now sees the admin's change, made on the main PC.
        assert "Undo (Ctrl+Z): Added a shift for Ana on Mon Nov 9 (made by the admin on the main PC)" \
            in html.unescape(pc.get(RET).text)
        # The admin's own change, undone by the admin on the main PC: nothing added.
        r = _press(admin)
        assert _flash(r).endswith("ok=Undone: Added a shift for Ana on Mon Nov 9")

    @pytest.mark.parametrize("by, pc, here_by, here_pc, said", [
        ("admin", None, "admin", "", ""),                                   # the same person, same PC
        ("manager", "Bar PC", "manager", "Bar PC", ""),
        ("manager", None, "admin", "", "(made by the manager)"),            # both on the main PC
        ("admin", None, "manager", "", "(made by the admin)"),
        ("admin", "Bar PC", "admin", "", "(made on the Bar PC)"),           # the admin, on another PC
        ("manager", "Front desk", "admin", "", "(made by the manager on the Front desk PC)"),
        ("manager", None, "manager", "Office", "(made on the main PC)"),
        ("admin", None, "manager", "Office", "(made by the admin on the main PC)"),
        ("manager", "Office", "manager", "Bar PC", "(made on the Office PC)"),   # two other PCs
        ("manager", "Mike's laptop", "admin", "", "(made by the manager on Mike's laptop)"),
        ("manager", "PC 2", "manager", "", "(made on the PC 2)"),
        (None, None, "admin", "", ""),                                      # no "by" (a hand edit)
    ])
    def test_whose_wording(self, by, pc, here_by, here_pc, said):
        entry = {k: v for k, v in (("by", by), ("pc", pc)) if v is not None}
        tok, tok_pc = audit.signed_in_as.set(here_by), audit.from_pc.set(here_pc)
        try:
            assert schedule_undo.whose(entry) == said
        finally:
            audit.from_pc.reset(tok_pc)
            audit.signed_in_as.reset(tok)

    def test_an_old_restore_button_says_to_use_undo(self, setup):
        # "Restore previous draft" became Undo: a page opened before the
        # update still has the old button. It changes nothing and says so.
        _add(setup)
        before = _draft()
        r = setup.post("/admin/schedule/restore", data={"week": WEEK.isoformat(), "return_to": RET})
        assert r.status_code == 303
        assert _flash(r) == (f"{RET}&err=Restore previous draft is now Undo: use the Undo button "
                             "(Ctrl+Z) on the week.")
        assert _draft() == before and _labels() == ["Added a shift for Ana on Mon Nov 9"]
        assert new_client().post("/admin/schedule/restore", data={"week": WEEK.isoformat()},
                                 follow_redirects=False).status_code in (303, 401, 403)

    def test_a_new_change_clears_redo_for_its_weeks(self, setup):
        c = setup
        _add(c)
        _add(c, day="2026-11-16", return_to=f"/admin/schedule?week={NEXT.isoformat()}")
        _press(c, week=NEXT)
        _press(c)
        assert len(_labels("redo")) == 2
        _add(c, day="2026-11-11")
        assert schedule_undo.redo_target([WEEK]) is None
        assert schedule_undo.redo_target([NEXT]).label == "Added a shift for Ana on Mon Nov 16"

    def test_manager_can_undo(self, data_dir, client, make_employee):
        make_employee(emp_id="e1", first="Ana", last="Ruiz")
        (data_dir / "admin.json").write_text(json.dumps({
            "password_hash": security.hash_password(ADMIN_PASSWORD),
            "manager_password_hash": security.hash_password("manager-pass-456"),
            "settings": _settings_dict()}))
        client.post("/admin/login", data={"role": "manager", "password": "manager-pass-456"})
        _add(client)
        assert _file()["undo"][-1]["by"] == "manager"
        page = html.unescape(client.get(RET).text)
        assert "Undo: Added a shift for Ana on Mon Nov 9" in page
        r = _press(client)
        assert "Undone" in _flash(r) and not _draft()


# --- Pages, storage and recording --------------------------------------------

class TestPagesAndRecording:
    def test_buttons_on_the_week_and_day_pages(self, setup):
        c = setup
        page = c.get(RET).text
        assert 'id="undo-form"' not in page and "undo: null" in page and "redo: null" in page
        assert "Restore previous draft" not in page
        _add(c)
        t = schedule_undo.undo_target([WEEK])
        for url in (RET, "/admin/schedule/day?date=2026-11-12"):
            page = c.get(url).text
            assert 'id="undo-form"' in page and 'id="redo-form"' not in page
            assert f'undo: {{"id": "{t.id}", "label": "Added a shift for Ana on Mon Nov 9", ' \
                   f'"ok": true, "why": "", "whose": ""}}' in page
            assert f'name="entry_id" value="{t.id}"' in page
            assert f'name="weeks" value="{WEEK.isoformat()}"' in page
        _press(c, return_to="/admin/schedule/day?date=2026-11-12")
        page = c.get("/admin/schedule/day?date=2026-11-12").text
        assert 'id="redo-form"' in page and 'id="undo-form"' not in page

    def test_old_files_with_a_previous_draft_still_load(self, setup):
        c = setup
        f = paths.schedule_file(WEEK)
        f.parent.mkdir(parents=True, exist_ok=True)
        shift = _s("a", "2026-11-09T12:00:00", "2026-11-09T16:00:00").model_dump()
        f.write_text(json.dumps({"shifts": [shift], "previous_draft": [], "previous_label": "the bulk open"}))
        assert [s.id for s in schedule.load_week(WEEK).shifts] == ["a"]
        assert c.get(RET).status_code == 200
        _add(c)
        saved = json.loads(f.read_text())
        assert "previous_draft" not in saved and len(saved["shifts"]) == 2
        _press(c)
        assert [s.id for s in schedule.load_week(WEEK).shifts] == ["a"]

    def test_fingerprint_reads_saved_dicts_through_the_model(self):
        s = _s("a", "2026-11-09T12:00:00", "2026-11-09T16:00:00")
        bare = {"id": "a", "employee_id": "e1", "department": "Restaurant", "role_title": "Cook",
                "start": "2026-11-09T12:00:00", "end": "2026-11-09T16:00:00"}
        assert schedule_undo.fingerprint([s]) == schedule_undo.fingerprint([bare]) \
            == schedule_undo.fingerprint([s.model_dump()])
        assert schedule_undo.fingerprint([s]) != schedule_undo.fingerprint([])

    def test_nested_recordings_make_one_entry(self, setup):
        with schedule_undo.recording("Outer", shown=[NEXT]):
            with schedule_undo.recording("Inner"):
                _seed(_s("a", "2026-11-09T12:00:00", "2026-11-09T16:00:00"))
            _seed(_s("b", "2026-11-10T12:00:00", "2026-11-10T16:00:00"))
        assert _labels() == ["Outer"] and _file()["undo"][0]["pages"] == [NEXT.isoformat()]
        assert schedule_undo.active() is None

    def test_an_error_after_some_writes_still_records_them(self, setup):
        with pytest.raises(RuntimeError):
            with schedule_undo.recording("Half done"):
                _seed(_s("a", "2026-11-09T12:00:00", "2026-11-09T16:00:00"))
                raise RuntimeError("disk full")
        assert schedule_undo.active() is None and _labels() == ["Half done"]
        schedule_undo.apply_undo(schedule_undo.undo_target([WEEK]).id)
        assert not _draft()

    def test_only_draft_shifts_count(self, setup):
        _seed(_s("a", "2026-11-09T12:00:00", "2026-11-09T16:00:00"))
        with schedule_undo.recording("Publish"):
            schedule.publish(WEEK)
            attendance.set_absence(WEEK, "a", "excused")
        assert _labels() == []

    def test_damaged_file_is_ignored(self, setup):
        paths.schedule_undo_file().write_text('["not", "the", "lists"]')
        assert schedule_undo.undo_target([WEEK]) is None
        _add(setup)
        assert _labels() == ["Added a shift for Ana on Mon Nov 9"]

    @pytest.mark.parametrize("content", [
        '{"undo": 5}', '{"undo": [{"weeks": {}, "pages": 3}]}', '{"redo": [{"weeks": {}, "pages": 3}]}',
        '{"undo": "abc", "redo": {"x": 1}}', '{"undo": [{"weeks": {"2026-11-08": 7}, "pages": ["x", 4]}]}',
        '{"undo": [', ''])
    def test_wrong_kinds_of_value_are_ignored_too(self, setup, content):
        # JSON with the wrong kinds of value, or not JSON at all (a hand
        # edit): the pages still open, and an action is saved and recorded
        # rather than saved and then failing.
        paths.schedule_undo_file().write_text(content)
        assert setup.get(RET).status_code == 200
        r = _add(setup)
        assert r.status_code == 303 and "ok=" in _flash(r) and len(_draft()) == 1
        # (A damaged entry that has weeks is kept, label or not: only the new
        # one is offered, and it undoes.)
        assert _file()["undo"][-1]["label"] == "Added a shift for Ana on Mon Nov 9"
        assert "ok=Undone: Added a shift for Ana on Mon Nov 9" in _flash(_press(setup))
        assert _draft() == []

    def test_labels_tell_people_apart(self, setup, make_employee):
        make_employee(emp_id="e3", first="Ana", last="Park")
        names = schedule_undo.Names(repo.load_employees())
        assert (names.person("e1"), names.person("e3"), names.person("e2")) == ("Ana R.", "Ana P.", "Ben")
        assert names.person(None) == names.person("gone") == "someone"
        open_shift = _s("o", "2026-11-13T12:00:00", "2026-11-13T16:00:00", emp=None)
        assert names.shift(open_shift) == "the open Cook shift on Fri"
