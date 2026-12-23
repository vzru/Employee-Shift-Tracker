"""Editing from the month view: copying a whole week into chosen weeks (POST
/admin/schedule/copy-week, schedule.copy_week_to: dragging a week onto
another, or its "Copy to..."), with copy forward behaving as before; and the
month page as a schedule editor: what it passes to scheduleEditor (the
draft shifts on each day, the weeks a week can be copied into, Undo and
Redo, where the keys go), its day and week cells' buttons and drag
handlers, the two copy questions, the ? list and the flash. Dragging,
clicking and the keys themselves are checked in a real browser outside
the suite."""

from __future__ import annotations

import html
import json
import re
from datetime import date, timedelta
from urllib.parse import unquote_plus

import pytest

from app import availability, paths, repo, schedule, schedule_undo
from app.models import OpenHoursDay, ScheduledShift, TimeOff
from app.timeutil import now_local, parse_iso, to_iso
from tests import jsutil
from tests.conftest import ADMIN_PASSWORD, new_client
from tests.test_manager import MANAGER_PASSWORD, _login, _write_admin

WEEK = date(2026, 11, 8)        # Sunday
WSW = 6
MONTH_URL = "/admin/schedule/month?month=2026-11"
# The weeks the November 2026 month view shows (Sunday starts).
NOV_WEEKS = [date(2026, 11, 1) + timedelta(weeks=k) for k in range(5)]
MONEY = re.compile(r"\$\s?\d")


def _w(k: int) -> date:
    """The week ``k`` weeks after WEEK."""
    return WEEK + timedelta(weeks=k)


@pytest.fixture
def setup(data_dir, make_employee):
    """Lakeside Lanes, open 11a–11p every day. Ana Ruiz and Ben Ode are
    Cooks; Cleo Park works the Bowling desk. Both passwords are set."""
    _write_admin(data_dir)
    s = repo.load_settings()
    for wd in range(7):
        s.open_hours.days[wd] = OpenHoursDay(open="11:00", close="23:00")
    repo.save_settings(s)
    make_employee(emp_id="e1", first="Ana", last="Ruiz", rate=37.13)
    make_employee(emp_id="e2", first="Ben", last="Ode", rate=37.13)
    make_employee(emp_id="e3", first="Cleo", last="Park", roles=[
        {"id": "r9", "title": "Desk", "department": "Bowling", "hourly_rate": 37.13}])


@pytest.fixture
def admin(setup):
    c = new_client()
    assert _login(c, "admin", ADMIN_PASSWORD).status_code == 303
    return c


@pytest.fixture
def manager(setup):
    c = new_client()
    assert _login(c, "manager", MANAGER_PASSWORD).status_code == 303
    return c


def _s(sid, start, end, emp="e1", dept="Restaurant", role="Cook", **kw) -> ScheduledShift:
    return ScheduledShift(id=sid, employee_id=emp, department=dept, role_title=role,
                          start=start, end=end, **kw)


def _seed(*shifts: ScheduledShift, wsw: int = WSW) -> None:
    """Shifts already there (not recorded for Undo)."""
    schedule.add_shifts(list(shifts), wsw)


def _week_of_nov_8() -> None:
    """Ana Mon 12p–4p (a planned break, a note, a weekly series), Ben Tue
    5p–10p, an open Cook shift Sat 6p–1a."""
    _seed(_s("a", "2026-11-09T12:00:00", "2026-11-09T16:00:00", break_minutes=30, break_at=90,
             note="Prep", series_id="ser"),
          _s("b", "2026-11-10T17:00:00", "2026-11-10T22:00:00", emp="e2"),
          _s("o", "2026-11-14T18:00:00", "2026-11-15T01:00:00", emp=None))


def _copy(client, source=WEEK, targets=(), keep=True, mode="skip", return_to=MONTH_URL):
    data = {"source": str(source), "targets": [str(t) for t in targets], "mode": mode,
            "return_to": return_to}
    if keep:
        data["keep_employees"] = "1"
    return client.post("/admin/schedule/copy-week", data=data)


def _flash(r) -> str:
    return unquote_plus(r.headers["location"])


def _on(week: date) -> list[tuple]:
    """(start, end, employee_id, role, break, break_at, note) of the week's
    draft shifts, by start."""
    return [(s.start, s.end, s.employee_id, s.role_title, s.break_minutes, s.break_at, s.note)
            for s in sorted(schedule.load_week(week).shifts, key=lambda s: s.start)]


def _moved(rows: list[tuple], days: int, people=True) -> list[tuple]:
    """``rows`` (from _on) as they'd be ``days`` later."""
    def later(iso):
        return to_iso(parse_iso(iso) + timedelta(days=days))
    return [(later(a), later(b), e if people else None, *rest) for a, b, e, *rest in rows]


def _labels() -> list[str]:
    f = paths.schedule_undo_file()
    return [e["label"] for e in json.loads(f.read_text(encoding="utf-8"))["undo"]] if f.exists() else []


def _audit(data_dir) -> list[dict]:
    lines = (data_dir / "audit.log").read_text(encoding="utf-8").strip().splitlines()
    return [json.loads(x) for x in lines]


def _page(client, url=MONTH_URL) -> str:
    return html.unescape(client.get(url).text)


def _section(page: str, start: str, end: str) -> str:
    """The part of the page from ``start`` up to the next ``end``."""
    i = page.index(start)
    return page[i:page.index(end, i + len(start))]


def _cfg(page: str, key: str):
    """A JSON value passed to scheduleEditor on the page (``key: value``)."""
    i = page.index(f"\n       {key}: ") + len(f"\n       {key}: ")
    return json.JSONDecoder().raw_decode(page, i)[0]


def _cell(page: str, kind: str, iso: str) -> str:
    """A month cell: kind "day" or "week"."""
    return _section(page, f'<td data-month-{kind}="{iso}"', "</td>")


def _shortcuts(page: str) -> list[tuple[str, str]]:
    box = _section(page, 'x-show="keysOpen"', "Close</button>")
    rows = re.findall(r'<dt class="text-slate-700">(.*?)</dt>\s*<dd[^>]*>(.*?)</dd>', box, re.S)
    return [(what, re.sub(r"<[^>]+>", "", keys)) for what, keys in rows]


# --- Copying a week into chosen weeks -------------------------------------------

class TestCopyWeek:
    def test_keeps_the_people_and_everything_else(self, admin):
        _week_of_nov_8()
        before = _on(WEEK)
        r = _copy(admin, targets=[_w(3)])
        assert _flash(r) == (f"{MONTH_URL}&ok=Added 3 shifts to 1 week. Undo takes them out again.")
        assert _on(_w(3)) == _moved(before, 21)
        assert _on(WEEK) == before                              # the source is untouched
        new = schedule.load_week(_w(3)).shifts
        assert not {s.id for s in new} & {"a", "b", "o"} and all(s.series_id is None for s in new)
        # The weeks between are left alone.
        assert not _on(_w(1)) and not _on(_w(2))

    def test_as_open_shifts(self, admin):
        _week_of_nov_8()
        _copy(admin, targets=[_w(1)], keep=False)
        assert _on(_w(1)) == _moved(_on(WEEK), 7, people=False)

    def test_any_day_of_either_week_will_do(self, admin):
        _week_of_nov_8()
        r = _copy(admin, source="2026-11-11", targets=["2026-12-04"])     # a Wed, a Fri
        assert "ok=Added 3 shifts to 1 week." in _flash(r)
        assert _on(date(2026, 11, 29)) == _moved(_on(WEEK), 21)

    def test_into_several_weeks_in_any_order(self, admin):
        _week_of_nov_8()
        r = _copy(admin, targets=[_w(4), _w(1), "2026-12-09", _w(1)])    # _w(4) twice, _w(1) twice
        assert "ok=Added 6 shifts to 2 weeks. Undo takes them out again." in _flash(r)
        assert _on(_w(1)) == _moved(_on(WEEK), 7) and _on(_w(4)) == _moved(_on(WEEK), 28)
        assert _labels()[-1] == "Copied the week of Nov 8 into 2 weeks"

    def test_into_an_earlier_week(self, admin):
        _week_of_nov_8()
        r = _copy(admin, targets=[_w(-1)])
        assert "ok=Added 3 shifts to 1 week." in _flash(r)
        assert _on(_w(-1)) == _moved(_on(WEEK), -7)
        assert _labels()[-1] == "Copied the week of Nov 8 to the week of Nov 1"

    def test_a_week_that_has_shifts_is_left_alone_by_default(self, admin):
        _week_of_nov_8()
        _seed(_s("x", "2026-11-17T12:00:00", "2026-11-17T16:00:00", emp="e2"))
        r = _copy(admin, targets=[_w(1), _w(2)])
        assert ("ok=Added 3 shifts to 1 week; skipped weeks that already had shifts: Nov 15. "
                "Undo takes them out again.") in _flash(r)
        assert [x[0] for x in _on(_w(1))] == ["2026-11-17T12:00:00"]
        assert _on(_w(2)) == _moved(_on(WEEK), 14)
        assert _labels()[-1] == "Copied the week of Nov 8 to the week of Nov 22"

    def test_every_week_left_alone_is_an_error(self, admin, data_dir):
        _week_of_nov_8()
        _seed(_s("x", "2026-11-17T12:00:00", "2026-11-17T16:00:00", emp="e2"),
              _s("y", "2026-11-24T12:00:00", "2026-11-24T16:00:00", emp="e2"))
        r = _copy(admin, targets=[_w(1), _w(2)])
        assert _flash(r) == (f"{MONTH_URL}&err=Nothing was copied: every week already had shifts "
                             "(Nov 15 – Nov 21, Nov 22 – Nov 28).")
        assert not _labels()                                    # nothing to undo
        assert [a["skipped"] for a in _audit(data_dir) if a["action"] == "schedule_week_copied"] \
            == [[_w(1).isoformat(), _w(2).isoformat()]]

    def test_add_alongside(self, admin):
        _week_of_nov_8()
        _seed(_s("x", "2026-11-17T08:00:00", "2026-11-17T11:00:00", emp="e2"))
        r = _copy(admin, targets=[_w(1)], mode="add")
        assert "ok=Added 3 shifts to 1 week. Undo takes them out again." in _flash(r)
        assert len(_on(_w(1))) == 4 and "2026-11-17T08:00:00" in [x[0] for x in _on(_w(1))]

    def test_replace_the_draft(self, admin):
        _week_of_nov_8()
        _seed(_s("x", "2026-11-17T08:00:00", "2026-11-17T11:00:00", emp="e2"))
        schedule.publish(_w(1))
        r = _copy(admin, targets=[_w(1)], mode="replace")
        assert "ok=Added 3 shifts to 1 week. Undo puts back what was there." in _flash(r)
        assert _on(_w(1)) == _moved(_on(WEEK), 7)
        # Only the draft: the kiosk keeps the published week until it's published again.
        assert [s.id for s in schedule.load_week(_w(1)).published_shifts] == ["x"]

    def test_replace_into_an_empty_week_says_what_undo_does(self, admin):
        # Nothing was there to put back: Undo takes the copies out.
        _week_of_nov_8()
        r = _copy(admin, targets=[_w(2)], mode="replace")
        assert "ok=Added 3 shifts to 1 week. Undo takes them out again." in _flash(r)

    def test_someone_busy_or_on_time_off_is_left_open(self, admin):
        _week_of_nov_8()
        # Ben already works Tue Nov 17 evening; Ana is off Mon Nov 16.
        _seed(_s("x", "2026-11-17T16:00:00", "2026-11-17T20:00:00", emp="e2"))
        availability.save_time_off([TimeOff(id="t1", employee_id="e1", start="2026-11-16",
                                            end="2026-11-16")])
        r = _copy(admin, targets=[_w(1), _w(2)], mode="add")
        assert ("ok=Added 6 shifts to 2 weeks; 2 left open (Ana and Ben can't work them). "
                "Undo takes them out again.") in _flash(r)
        assert [x[2] for x in _on(_w(1))] == [None, "e2", None, None]       # Ana, Ben's own, Ben, open
        assert [x[2] for x in _on(_w(2))] == ["e1", "e2", None]

    def test_someone_no_longer_in_the_role_is_left_open(self, admin):
        _seed(_s("d", "2026-11-09T12:00:00", "2026-11-09T16:00:00", emp="e3", role="Cook"))
        r = _copy(admin, targets=[_w(1)])
        assert "; 1 left open (Cleo can't work it). Undo takes it out again." in _flash(r)
        assert [x[2] for x in _on(_w(1))] == [None]

    def test_a_monday_week_start(self, admin, data_dir):
        s = repo.load_settings()
        s.overtime.week_start_weekday = 0
        repo.save_settings(s)
        # Mon Nov 9 to Sun Nov 15 is one week; Sun's shift runs past midnight.
        _seed(_s("m", "2026-11-09T12:00:00", "2026-11-09T16:00:00"),
              _s("u", "2026-11-15T20:00:00", "2026-11-16T01:00:00", emp="e2"), wsw=0)
        mon = date(2026, 11, 9)
        r = _copy(admin, source="2026-11-15", targets=["2026-11-25"],
                  return_to="/admin/schedule/month?month=2026-11")
        assert "ok=Added 2 shifts to 1 week." in _flash(r)
        assert _on(date(2026, 11, 23)) == _moved(_on(mon), 14)
        assert [a["week"] for a in _audit(data_dir) if a["action"] == "schedule_week_copied"] == ["2026-11-09"]
        # The same week, by another of its days, isn't a target.
        r = _copy(admin, source="2026-11-09", targets=["2026-11-15"])
        assert "err=Choose weeks other than the one you're copying." in _flash(r)

    @pytest.mark.parametrize("fields, err", [
        ({"targets": []}, "Choose at least one week to copy it to."),
        ({"targets": ["2026-11-12"]}, "Choose weeks other than the one you're copying."),
        ({"targets": ["2026-11-22", "2026-11-14"]}, "Choose weeks other than the one you're copying."),
        ({"targets": ["2026-11-22", "next week"]}, "One of the weeks isn't a date."),
        ({"targets": [(WEEK + timedelta(weeks=k)).isoformat() for k in range(1, 28)]},
         "Copy into at most 26 weeks at a time."),
        ({"targets": ["2026-11-22"], "mode": "merge"}, "Choose what to do with weeks that already have shifts."),
        ({"targets": ["2026-11-22"], "source": "nope"}, "Choose the week to copy."),
        ({"targets": ["2026-11-22"], "source": ""}, "Choose the week to copy."),
        ({"targets": ["2026-11-22"], "source": "2026-12-01"}, "There are no shifts in the week of Nov 29 to copy."),
    ])
    def test_refuses(self, admin, fields, err):
        _week_of_nov_8()
        data = {"source": WEEK.isoformat(), "mode": "skip", "keep_employees": "1",
                "return_to": MONTH_URL, **fields}
        r = admin.post("/admin/schedule/copy-week", data=data)
        assert _flash(r) == f"{MONTH_URL}&err={err}"
        assert all(not schedule.load_week(_w(k)).shifts for k in range(1, 28))
        assert not _labels()

    def test_26_weeks_is_allowed(self, admin):
        _seed(_s("a", "2026-11-09T12:00:00", "2026-11-09T16:00:00"))
        r = _copy(admin, targets=[_w(k) for k in range(1, 27)])
        assert "ok=Added 26 shifts to 26 weeks." in _flash(r)

    def test_audit_entry(self, admin, data_dir):
        _week_of_nov_8()
        _seed(_s("x", "2026-11-24T12:00:00", "2026-11-24T16:00:00", emp="e2"))
        _copy(admin, targets=[_w(2), _w(1)], keep=False)
        entry = [a for a in _audit(data_dir) if a["action"] == "schedule_week_copied"][-1]
        assert {k: entry[k] for k in ("actor", "week", "targets", "keep_employees", "mode", "created",
                                      "opened", "skipped")} == {
            "actor": "admin", "week": "2026-11-08", "targets": ["2026-11-15", "2026-11-22"],
            "keep_employees": False, "mode": "skip", "created": 3, "opened": 0,
            "skipped": ["2026-11-22"]}

    def test_a_manager_can_copy_a_week(self, manager, data_dir):
        _week_of_nov_8()
        r = _copy(manager, targets=[_w(1)])
        assert "ok=Added 3 shifts to 1 week." in _flash(r)
        assert [a["actor"] for a in _audit(data_dir) if a["action"] == "schedule_week_copied"] == ["manager"]

    def test_needs_a_login(self, setup):
        _week_of_nov_8()
        r = _copy(new_client(), targets=[_w(1)])
        assert "/admin/login" in r.headers["location"] and not _on(_w(1))


class TestCopyWeekUndo:
    def test_one_undo_on_the_month_page_takes_it_back(self, admin):
        _week_of_nov_8()
        r = _copy(admin, targets=[_w(3), _w(6)])                # Nov 29 is shown, Dec 20 isn't
        assert r.headers["location"].startswith(MONTH_URL + "&ok=")
        label = "Copied the week of Nov 8 into 2 weeks"
        assert _labels() == [label]
        page = _page(admin)
        undo = _section(page, '<form id="undo-form"', "</form>")
        assert f'title="Undo (Ctrl+Z): {label}"' in undo
        assert [m for m in re.findall(r'name="weeks" value="([\d-]+)"', undo)] == \
            [w.isoformat() for w in NOV_WEEKS]
        assert f'name="return_to" value="{MONTH_URL}"' in undo
        assert _cfg(page, "undo")["label"] == label and _cfg(page, "undo")["ok"] is True

        t = schedule_undo.undo_target(NOV_WEEKS)
        r = admin.post("/admin/schedule/undo", data={
            "weeks": [w.isoformat() for w in NOV_WEEKS], "entry_id": t.id, "return_to": MONTH_URL})
        assert _flash(r) == f"{MONTH_URL}&ok=Undone: {label}"
        assert not _on(_w(3)) and not _on(_w(6)) and len(_on(WEEK)) == 3
        # And Redo, from the same page.
        redo = _section(_page(admin), '<form id="redo-form"', "</form>")
        assert f'title="Redo (Ctrl+Y): {label}"' in redo
        t = schedule_undo.redo_target(NOV_WEEKS)
        admin.post("/admin/schedule/redo", data={
            "weeks": [w.isoformat() for w in NOV_WEEKS], "entry_id": t.id, "return_to": MONTH_URL})
        assert len(_on(_w(3))) == len(_on(_w(6))) == 3

    def test_replace_is_undone_back_to_what_was_there(self, admin):
        _week_of_nov_8()
        _seed(_s("x", "2026-11-17T08:00:00", "2026-11-17T11:00:00", emp="e2"))
        before = _on(_w(1))
        _copy(admin, targets=[_w(1)], mode="replace")
        assert _labels() == ["Copied the week of Nov 8 into next week"]
        t = schedule_undo.undo_target(NOV_WEEKS)
        admin.post("/admin/schedule/undo", data={
            "weeks": [w.isoformat() for w in NOV_WEEKS], "entry_id": t.id, "return_to": MONTH_URL})
        assert _on(_w(1)) == before

    def test_offered_on_the_week_it_was_copied_from(self, admin):
        _week_of_nov_8()
        _copy(admin, targets=[_w(8)], return_to=MONTH_URL)
        assert schedule_undo.undo_target([WEEK]).label == "Copied the week of Nov 8 to the week of Jan 3"
        assert schedule_undo.undo_target([_w(8)]).label == "Copied the week of Nov 8 to the week of Jan 3"

    def test_not_offered_on_the_other_weeks_of_the_month(self, admin):
        """A change made on the month view is offered there and on the weeks
        it changed or was done on, but not on the week (and day) pages of
        every week the month shows: there it would stand in front of that
        week's own last change."""
        _week_of_nov_8()
        nov22 = date(2026, 11, 22)
        r = admin.post("/admin/schedule/shift/save", data={
            "return_to": f"/admin/schedule?week={nov22}", "employee_id": "e1", "role": "Restaurant||Cook",
            "day": "2026-11-24", "start": "12:00", "end": "16:00", "break_minutes": "0"})
        assert "ok=" in r.headers["location"]
        added = "Added a shift for Ana on Tue Nov 24"

        def offered(weeks):
            t = schedule_undo.undo_target(weeks)
            return t.label if t else None

        # A day dropped on another day, a day's Paste, a week dragged onto a
        # week the month doesn't show: each offered on the month view.
        admin.post("/admin/schedule/copy-day", data={
            "day": "2026-11-09", "targets": ["2026-11-11"], "weeks": "0", "keep_employees": "1",
            "mode": "add", "return_to": MONTH_URL})
        assert offered(NOV_WEEKS) == "Copied Mon Nov 9 to Wed Nov 11"
        admin.post("/admin/schedule/paste", data={
            "items": ["2026-11-08|b"], "mode": "copy", "day": "2026-11-12", "row": "", "return_to": MONTH_URL})
        assert offered(NOV_WEEKS) == "Pasted 1 shift on Thu Nov 12"
        _copy(admin, targets=[_w(6)])                           # the week of Dec 20
        week_copy = "Copied the week of Nov 8 to the week of Dec 20"
        assert offered(NOV_WEEKS) == week_copy
        assert offered([WEEK]) == offered([_w(6)]) == week_copy
        # The week of Nov 22 wasn't touched: its pages still offer its own change.
        assert offered([nov22]) == added
        page = _page(admin, f"/admin/schedule?week={nov22}")
        assert f'title="Undo (Ctrl+Z): {added}"' in page
        assert f'title="Undo (Ctrl+Z): {added}"' in _page(admin, "/admin/schedule/day?date=2026-11-24")
        assert "pages" not in json.loads(paths.schedule_undo_file().read_text(encoding="utf-8"))["undo"][1]

    def test_a_day_copied_only_into_weeks_not_shown_is_still_offered_here(self, admin):
        # Thu Dec 3 is in the last row of November; a week later isn't shown.
        _seed(_s("d", "2026-12-03T12:00:00", "2026-12-03T16:00:00"))
        r = admin.post("/admin/schedule/copy-day", data={
            "day": "2026-12-03", "weeks": "1", "keep_employees": "1", "mode": "add",
            "return_to": MONTH_URL})
        assert "ok=" in r.headers["location"] and len(_on(date(2026, 12, 6))) == 1
        assert schedule_undo.undo_target(NOV_WEEKS).label == "Copied Thu Dec 3 to Thu Dec 10"
        assert schedule_undo.undo_target([date(2026, 11, 29)]).label == "Copied Thu Dec 3 to Thu Dec 10"
        assert schedule_undo.undo_target([WEEK]) is None


class TestCopyForwardUnchanged:
    """Copy forward now goes through copy_week_to; what it does is the same."""

    def test_the_route_and_its_message(self, admin, data_dir):
        _week_of_nov_8()
        _seed(_s("x", "2026-11-24T12:00:00", "2026-11-24T16:00:00", emp="e2"))
        r = admin.post("/admin/schedule/copy", data={
            "week": WEEK.isoformat(), "count": "3", "keep_employees": "1", "mode": "skip",
            "return_to": f"/admin/schedule?week={WEEK.isoformat()}"})
        assert _flash(r) == ("/admin/schedule?week=2026-11-08&ok=Added 6 shifts to 2 weeks; "
                             "skipped weeks that already had shifts: Nov 22.")
        assert _on(_w(1)) == _moved(_on(WEEK), 7) and _on(_w(3)) == _moved(_on(WEEK), 21)
        # Named by the 2 weeks it filled, not the 3 asked for.
        assert _labels() == ["Copied the week of Nov 8 into 2 weeks"]
        assert [a["action"] for a in _audit(data_dir) if "copied" in a["action"]] == ["schedule_copied"]

    def test_the_same_shifts_as_copy_week_to(self, setup):
        _week_of_nov_8()
        emps = repo.load_employees()
        f = schedule.copy_week_forward(WEEK, 2, True, "add", emps)
        first = [_on(_w(1)), _on(_w(2))]
        t = schedule.copy_week_to(WEEK, [_w(1), _w(2)], True, "replace", emps)
        assert [_on(_w(1)), _on(_w(2))] == first
        assert (f.created, f.weeks, f.skipped_weeks, f.opened) == (6, [_w(1), _w(2)], [], 0)
        assert (t.created, t.weeks) == (6, [_w(1), _w(2)])

    def test_keeps_the_clock_time_across_the_end_of_daylight_time(self, setup):
        # Daylight time ends Sun Nov 1 2026: the copy keeps 12p–4p.
        _seed(_s("a", "2026-10-26T12:00:00", "2026-10-26T16:00:00"))
        schedule.copy_week_forward(date(2026, 10, 25), 1, True, "skip", repo.load_employees())
        assert [x[:2] for x in _on(date(2026, 11, 1))] == [("2026-11-02T12:00:00", "2026-11-02T16:00:00")]

    def test_copy_week_to_skips_repeats_and_the_source(self, setup):
        _week_of_nov_8()
        report = schedule.copy_week_to(WEEK, [_w(1), WEEK, _w(1)], True, "add", repo.load_employees())
        assert report.weeks == [_w(1)] and report.created == 3 and len(_on(WEEK)) == 3


# --- The month page --------------------------------------------------------------

class TestMonthPage:
    def test_it_is_a_schedule_editor(self, admin):
        page = _page(admin)
        root = _section(page, "x-data='scheduleEditor({", "})'")
        for bit in ('page: "month"', f'returnTo: "{MONTH_URL}"', 'weekStart: 6', 'weekOf: ""',
                    f'today: "{now_local().date().isoformat()}"',
                    'prevUrl: "/admin/schedule/month?month=2026-10"',
                    'nextUrl: "/admin/schedule/month?month=2026-12"', "copyAhead: 8"):
            assert bit in root, bit
        assert "@keydown.window=\"onKey($event)\"" in page
        assert _cfg(page, "undo") is None and _cfg(page, "redo") is None
        assert page.count('<script src="/static/js/schedule.js"></script>') == 1
        # T goes to this month, unless already on it.
        assert _cfg(page, "todayUrl") == "/admin/schedule/month"
        today = now_local().date()
        here = _page(admin, f"/admin/schedule/month?month={today:%Y-%m}")
        assert _cfg(here, "todayUrl") == "" and 'title="This month (T)"' not in here
        assert _cfg(_page(admin, "/admin/schedule/month"), "todayUrl") == ""
        assert 'title="This month (T)"' in page

    def test_the_draft_shifts_starting_on_each_day(self, admin):
        _week_of_nov_8()
        # Dec 3 is outside November but shown (the last row); Dec 8 isn't shown.
        _seed(_s("d", "2026-12-03T12:00:00", "2026-12-03T16:00:00"),
              _s("late", "2026-11-28T23:00:00", "2026-11-29T02:00:00", emp="e2"),
              _s("far", "2026-12-08T12:00:00", "2026-12-08T16:00:00"))
        schedule.publish(WEEK)
        _seed(_s("new", "2026-11-09T18:00:00", "2026-11-09T22:00:00", emp="e2"))  # draft only
        assert _cfg(_page(admin), "dayShifts") == {
            "2026-11-09": [{"id": "a", "week": "2026-11-08"}, {"id": "new", "week": "2026-11-08"}],
            "2026-11-10": [{"id": "b", "week": "2026-11-08"}],
            "2026-11-14": [{"id": "o", "week": "2026-11-08"}],
            "2026-11-28": [{"id": "late", "week": "2026-11-22"}],
            "2026-12-03": [{"id": "d", "week": "2026-11-29"}],
        }

    def test_the_weeks_a_week_can_be_copied_into(self, admin):
        _week_of_nov_8()
        _seed(_s("x", "2027-01-05T12:00:00", "2027-01-05T16:00:00"))       # week of Jan 3
        weeks = _cfg(_page(admin), "weeks")
        assert [w["iso"] for w in weeks] == [(NOV_WEEKS[0] + timedelta(weeks=k)).isoformat()
                                             for k in range(5 + 8)]
        assert weeks[0] == {"iso": "2026-11-01", "label": "Nov 1 – Nov 7", "short": "Nov 1",
                            "count": 0, "page": True}
        assert weeks[1]["count"] == 3 and weeks[4]["label"] == "Nov 29 – Dec 5" and weeks[4]["page"]
        assert weeks[5]["page"] is False and weeks[9] == {
            "iso": "2027-01-03", "label": "Jan 3 – Jan 9", "short": "Jan 3", "count": 1, "page": False}

    def test_day_cells(self, admin):
        _week_of_nov_8()
        page = _page(admin)
        mon = _cell(page, "day", "2026-11-09")
        assert re.match(r'<td data-month-day="2026-11-09" draggable="true"', mon)
        for bit in ('@dragstart=\'monthDragStart($event, "day", "2026-11-09")\'', '@dragend="monthDragEnd()"',
                    '@dragover=\'monthDragOver($event, "day", "2026-11-09")\'',
                    '@dragleave=\'monthDragLeave($event, "day", "2026-11-09")\'',
                    '@drop=\'monthDrop($event, "day", "2026-11-09")\'',
                    ':class=\'monthCellClass("day", "2026-11-09")\'',
                    '@mouseenter=\'pointAt("2026-11-09", "")\' @mouseleave="pointAt(null)"',
                    '<a href="/admin/schedule/day?date=2026-11-09" draggable="false"',
                    "@click.stop='copyDayAt(\"2026-11-09\")'",
                    "title=\"Copy this day's shifts (Ctrl+C), then paste them on another day\"",
                    "aria-label=\"Copy Mon Nov 9's shifts\">Copy</button>",
                    "@click.stop='pasteAt(\"2026-11-09\", \"\")' class=\"invisible pointer-events-auto ",
                    ':class="{ invisible: !clip }"',
                    ":title=\"clip ? 'Paste ' + clip.summary + ' here, people kept (Ctrl+V)' : ''\"",
                    'aria-label="Paste on Mon Nov 9">Paste</button>',
                    "@click.stop='openCopyDay(\"2026-11-09\")'",
                    'aria-label="Copy Mon Nov 9 to other days">Copy to…</button>',
                    "group-hover:opacity-100 group-has-[:focus-visible]:opacity-100"):
            assert bit in mon, bit
        # Paste comes first and keeps its place while nothing is copied, so a
        # second click on Copy (a double click) lands on Copy again, never on a
        # Paste that just appeared there; the rest of the row lets clicks
        # through to the day's link.
        assert mon.index("pasteAt(") < mon.index("copyDayAt(") < mon.index("openCopyDay(")
        assert 'x-show="clip"' not in mon
        assert re.search(r'<div class="pointer-events-none absolute inset-x-0\.5 bottom-1 ', mon)
        assert mon.count('class="pointer-events-auto ') + mon.count('class="invisible pointer-events-auto ') == 3
        # A day with no shifts: nothing to drag or copy, but it can be pasted on.
        wed = _cell(page, "day", "2026-11-11")
        assert 'draggable="true"' not in wed and 'draggable="false"' in wed
        assert "copyDayAt(" not in wed and "openCopyDay(" not in wed and "pasteAt(\"2026-11-11\", \"\")" in wed
        assert "monthDragStart(" in wed and "monthDrop(" in wed     # still a place to drop
        # The link still opens the day's timeline.
        assert 'title="Open Wed Nov 11\'s timeline"' in wed
        assert "title=\"Open Mon Nov 9's timeline, or drag the day onto another day to copy it there\"" in mon

    def test_week_cells(self, admin):
        _week_of_nov_8()
        page = _page(admin)
        week = _cell(page, "week", "2026-11-08")
        assert re.match(r'<td data-month-week="2026-11-08" draggable="true"', week)
        for bit in ('@dragstart=\'monthDragStart($event, "week", "2026-11-08")\'',
                    '@drop=\'monthDrop($event, "week", "2026-11-08")\'',
                    '<a href="/admin/schedule?week=2026-11-08" draggable="false"',
                    "@click='openCopyWeek(\"2026-11-08\")'",
                    'title="Copy this week\'s shifts to other weeks"',
                    'aria-label="Copy the week of Nov 8 to other weeks"'):
            assert bit in week, bit
        empty = _cell(page, "week", "2026-11-15")
        assert 'draggable="true"' not in empty
        assert re.search(r"@click='openCopyWeek\(\"2026-11-15\"\)' disabled", empty)
        assert 'title="This week has no shifts to copy"' in empty

    def test_the_day_drop_question(self, admin):
        page = _page(admin)
        box = _section(page, 'x-show="dc.open"', "</form>")
        for bit in ('x-cloak', '@keydown.escape.window="dc.open = false"', '@click.outside="dc.open = false"',
                    'x-text="dayDropQuestion()"', 'x-text="dayDropNote()"',
                    'action="/admin/schedule/copy-day" @submit="submitOnce($event)"',
                    'name="day" :value="dc.from"', 'name="targets" :value="dc.to"',
                    '<input type="hidden" name="weeks" value="0">',
                    f'<input type="hidden" name="return_to" value="{MONTH_URL}">',
                    'name="keep_employees" value="1" x-model="dc.keep"', "Keep the same people",
                    "If that day already has shifts",
                    'value="add" x-model="dc.mode"> Add these alongside',
                    'value="replace" x-model="dc.mode"> Replace its draft shifts',
                    'value="skip" x-model="dc.mode"> Leave that day alone',
                    'id="day-drop-yes"'):
            assert bit in box, bit
        # What the chosen mode will do is said under the choices, as for a week
        # ("Thu Nov 12 already has 3 shifts: these are added alongside.").
        assert box.index('value="skip" x-model="dc.mode"') < box.index('x-text="dayDropNote()"')
        note = jsutil.method(jsutil.read(), "dayDropNote")
        for bit in ("this.dc.mode", "add: 'these are added alongside'",
                    "replace: 'its draft shifts are replaced'", "skip: \"it's left alone, so nothing is copied\""):
            assert jsutil.has(note, bit), bit

    def test_the_copy_week_question(self, admin):
        page = _page(admin)
        box = _section(page, 'x-show="cw.open"', "</form>")
        for bit in ('x-cloak', '@keydown.escape.window="cw.open = false"', '@click.outside="cw.open = false"',
                    'x-text="copyWeekTitle()"', 'action="/admin/schedule/copy-week" @submit="submitOnce($event)"',
                    'name="source" :value="cw.source"',
                    '<template x-for="t in cw.targets" :key="t"><input type="hidden" name="targets" :value="t">',
                    f'<input type="hidden" name="return_to" value="{MONTH_URL}">',
                    'x-for="w in copyWeekChoices()" :key="w.iso"', '@change="toggleWeek(w.iso)"',
                    "the others shown here, and the 8 weeks after it.",
                    'name="keep_employees" value="1" x-model="cw.keep"', "Keep the same people",
                    "If a week already has shifts",
                    'value="skip" x-model="cw.mode"> Leave that week alone',
                    'value="add" x-model="cw.mode"> Add these alongside',
                    'value="replace" x-model="cw.mode"> Replace its draft shifts',
                    'x-text="copyWeekSummary()"', 'id="copy-week-yes" :disabled="!cw.targets.length"'):
            assert bit in box, bit
        # The same words, in the same order, as the day's two copy questions.
        modes = lambda html_: re.findall(r'name="mode" value="(\w+)"', html_)
        assert modes(box) == modes(_section(page, 'x-show="dc.open"', "</form>")) == ["add", "replace", "skip"]
        assert "Keep the same employees" not in page
        # The copy-day dialog and the clipboard bar are here too; every form sends once.
        assert 'x-show="cd.open"' in page and 'x-text="copyDayNote()"' in page
        assert "Point at a day and click Paste, or press Ctrl+V: they land on that day with the same people." in page
        assert page.count('@submit="submitOnce($event)"') == 3
        assert 'id="shift-form"' not in page                    # no shift dialog here

    def test_shortcut_list_and_help_line(self, admin):
        page = _page(admin)
        assert re.findall(r'<h3 class="[^"]*">(.*?)</h3>', _section(page, 'x-show="keysOpen"', "Close</button>")) \
            == ["Moving around", "Copy and paste", "Undo"]
        assert dict(_shortcuts(page)) == {
            "Previous or next month": "← or →",
            "This month": "T",
            "Show this list": "?",
            "Close what's open": "Esc",
            "Copy the shifts of the day you point at (or tabbed to)": "Ctrl+C",
            "Paste on the day you point at (or tabbed to), people kept": "Ctrl+V",
            "Undo the last change": "Ctrl+Z",
            "Redo it": "Ctrl+Y or Ctrl+Shift+Z",
        }
        assert 'x-show="delOpen"' not in page and 'x-show="hint"' in page
        help_line = _section(page, "Click a day for its timeline", "</p>")
        for bit in ("Drag a day onto another day to copy its", "or a week onto another week to copy the whole week",
                    "(or press Ctrl+C and Ctrl+V)", "beside a week to copy it into several weeks",
                    '@click="keysOpen = true"', "Keyboard shortcuts (?)"):
            assert bit in help_line, bit
        for bit in ('title="Previous month (←)"', 'title="Next month (→)"'):
            assert bit in page, bit
        # No shift dialog here, so no Ctrl+Enter to mention; the week view has it.
        assert "They wait while you're typing in a box, except Esc." in page and "Ctrl+Enter" not in page
        week = admin.get("/admin/schedule?week=2026-11-08").text
        assert "They wait while you're typing in a box, except Ctrl+Enter and Esc." in week

    def test_copy_clicked_twice_is_not_a_paste(self):
        # A double click on a day's Copy: Paste keeps its place (see
        # test_day_cells), and as well a paste on the day just copied, within
        # COPY_REPEAT_MS, is taken as the same copy, with a short note.
        js = jsutil.read()
        assert re.search(r"const\s+COPY_REPEAT_MS\s*=\s*1500\s*;", js)
        assert jsutil.has(jsutil.method(js, "copyDayAt"), "this.copiedDay = { day: iso, at: Date.now() };")
        paste = jsutil.method(js, "pasteAt")
        for bit in ("const just = this.copiedDay;",
                    "if (this.page === 'month' && just && just.day === day && Date.now() - just.at < COPY_REPEAT_MS)",
                    "this.say('Copied. Point at another day and click Paste, or press Ctrl+V.');"):
            assert jsutil.has(paste, bit), bit
        assert jsutil.squash(paste).index(jsutil.squash("COPY_REPEAT_MS")) \
            < jsutil.squash(paste).index(jsutil.squash("this.holdSubmits()"))

    def test_flash(self, admin):
        assert "Copied 3 shifts" in _page(admin, MONTH_URL + "&ok=Copied 3 shifts")
        assert "That didn't work" in _page(admin, MONTH_URL + "&err=That didn't work")

    def test_a_day_copied_from_here_comes_back_here(self, admin):
        _week_of_nov_8()
        r = admin.post("/admin/schedule/copy-day", data={
            "day": "2026-11-09", "targets": ["2026-11-21"], "weeks": "0", "keep_employees": "1",
            "mode": "add", "return_to": MONTH_URL})
        assert _flash(r) == f"{MONTH_URL}&ok=Copied 1 shift to 1 day. Undo takes it out again."
        assert _labels() == ["Copied Mon Nov 9 to Sat Nov 21"]
        assert _cfg(_page(admin), "undo")["label"] == "Copied Mon Nov 9 to Sat Nov 21"
        # A paste too (the day's Paste button: people kept).
        r = admin.post("/admin/schedule/paste", data={
            "items": ["2026-11-08|b"], "mode": "copy", "day": "2026-12-02", "row": "",
            "return_to": MONTH_URL})
        assert _flash(r).startswith(f"{MONTH_URL}&ok=Pasted 1 shift")
        assert [x[2] for x in _on(date(2026, 11, 29))] == ["e2"]

    def test_a_monday_week_start(self, admin):
        s = repo.load_settings()
        s.overtime.week_start_weekday = 0
        repo.save_settings(s)
        page = _page(admin)
        assert "weekStart: 0" in page
        weeks = _cfg(page, "weeks")
        assert weeks[0]["iso"] == "2026-10-26" and weeks[0]["label"] == "Oct 26 – Nov 1"
        assert sum(w["page"] for w in weeks) == 6 and len(weeks) == 6 + 8

    def test_a_manager_gets_it_all_without_pay(self, manager):
        _week_of_nov_8()
        _copy(manager, targets=[_w(1)])
        page = _page(manager)
        assert 'page: "month"' in page and "monthDragStart(" in page
        assert 'x-show="dc.open"' in page and 'x-show="cw.open"' in page and 'x-show="keysOpen"' in page
        assert _cfg(page, "undo")["label"] == "Copied the week of Nov 8 into next week"
        assert "copyDayAt(\"2026-11-09\")" in page and "openCopyWeek(\"2026-11-08\")" in page
        assert "37.13" not in page and not MONEY.search(page)
        assert "Wages exclude vacation pay" not in page

    def test_the_script_handles_the_month_page(self, admin):
        js = jsutil.read()
        for bit in ("dayShifts: cfg.dayShifts || {}", "monthWeeks: cfg.weeks || []",
                    "shifts: cfg.shifts || {}", "employees: cfg.employees || []", "roles: cfg.roles || []",
                    "monthDragStart(ev, kind, iso) {", "dt.clearData()", "monthDrop(ev, kind, iso) {",
                    "copyDayAt(iso) {", "monthPointed() {", "openDayDrop(from, to) {",
                    "openCopyWeek(source, targets) {", "copyWeekChoices() {",
                    "this.dc.open || this.cw.open",                      # dialogOpen()
                    "'Point at a day, then press Ctrl+C.'", "'Point at a day, then press Ctrl+V.'",
                    "if (key === 'n' && this.page !== 'month')"):
            assert jsutil.has(js, bit), bit
        # The day page's Copy day and the month's Copy write the same clipboard.
        copy = jsutil.method(js, "copyDayAt")
        for bit in ("mode: 'copy'", "writeClipboard(this.clip)", "({ id: i.id, week: i.week })"):
            assert jsutil.has(copy, bit), bit

    def test_the_drop_highlight_shows_on_days_of_other_months_too(self, admin):
        # A day of another month is grey (bg-slate-50, later in the stylesheet
        # than bg-indigo-100), so the highlight's background has to win.
        page = _page(admin)
        assert re.search(r'<td data-month-day="2026-12-01"[^>]*class="[^"]*bg-slate-50', page)
        assert jsutil.has(jsutil.method(jsutil.read(), "monthCellClass"),
                          "return '!bg-indigo-100 ring-2 ring-inset ring-indigo-500';")
        css = (jsutil.JS.parents[1] / "css" / "tailwind.css").read_text(encoding="utf-8")
        assert re.search(r"\.\\!bg-indigo-100\{[^}]*!important", css)
