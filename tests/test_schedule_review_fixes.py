"""Fixes from the hands-on review of the new scheduling tools.

- A bulk action that changes nothing says so, and doesn't point to Undo
  (which would take back an earlier, unrelated change).
- Deleting, dragging and the bulk actions on a page opened before someone
  else changed the shift are refused, as a save already was.
- A manager's "Who can work it" list says nothing of a rate below minimum
  wage.
- Undo and Redo keep their places (a missing one is greyed out), so clicking
  Undo again never lands on Redo.
- The schedule pages aren't kept by the browser: Back loads them afresh
  rather than showing a question that was answered since.
- An inactive person's empty cell adds an open shift, and the dialog says
  whose shift it is when editing one of theirs.
- Printable pages say Demo too; an app-written data README is kept up to
  date; make_demo_data doesn't put an out-of-date exe beside a demo.
- The week view's scripts (static/js/schedule.js): Ctrl-drop on a shift
  copies, the department filter outlasts the reload after a change, the
  scroll is kept after a drag, a double click doesn't close the dialog the
  first click opened, and Tab stays inside an open dialog.
"""

from __future__ import annotations

import importlib.util
import json
import os
import re
import stat
from datetime import date, timedelta
from pathlib import Path
from urllib.parse import unquote_plus

import pytest

from app import datainfo, main, paths, repo, schedule, schedule_changes, schedule_undo, versions
from app.models import OpenHoursDay, ScheduledShift
from tests import jsutil
from tests.conftest import ADMIN_PASSWORD, new_client
from tests.test_manager import MANAGER_PASSWORD, _login, _write_admin

WEEK = date(2026, 11, 8)        # Sunday
WSW = 6
RET = f"/admin/schedule?week={WEEK.isoformat()}"
TEMPLATES = Path(__file__).resolve().parents[1] / "app" / "templates"
ROOT = Path(__file__).resolve().parents[1]


def _open_hours() -> None:
    s = repo.load_settings()
    for wd in range(7):
        s.open_hours.days[wd] = OpenHoursDay(open="11:00", close="23:00")
    repo.save_settings(s)


@pytest.fixture
def setup(admin_client, settings_writer, make_employee):
    settings_writer()
    _open_hours()
    make_employee(emp_id="e1", first="Ana", last="Ruiz")
    make_employee(emp_id="e2", first="Ben", last="Ode")
    make_employee(emp_id="e3", first="Cleo", last="Park", roles=[
        {"id": "r1", "title": "Server", "department": "Restaurant", "hourly_rate": 20.0}])
    return admin_client


def _s(sid, day, emp="e1", start="16:00", end="22:00") -> ScheduledShift:
    return ScheduledShift(id=sid, employee_id=emp, department="Restaurant", role_title="Cook",
                          start=f"{day}T{start}", end=f"{day}T{end}")


def _seed(*shifts: ScheduledShift) -> None:
    schedule.add_shifts(list(shifts), WSW)


def _draft() -> list[dict]:
    return [s.model_dump() for s in schedule.load_week(WEEK).shifts]


def _labels() -> list[str]:
    f = paths.schedule_undo_file()
    return [e["label"] for e in json.loads(f.read_text("utf-8"))["undo"]] if f.exists() else []


def _flash(r) -> str:
    return unquote_plus(r.headers["location"])


def _bulk(client, ids, action, versions_sent=(), **extra):
    return client.post("/admin/schedule/bulk", data={
        "week": WEEK.isoformat(), "shift_ids": list(ids), "action": action, "return_to": RET,
        "versions": list(versions_sent), **extra})


def _version(sid: str) -> str:
    return versions.of(schedule.find_shift(WEEK, sid))


# --- A bulk action that changes nothing --------------------------------------

class TestNothingChanged:
    def test_make_open_on_open_shifts_says_so_without_undo(self, setup):
        c = setup
        _seed(_s("a", "2026-11-09"), _s("o1", "2026-11-10", emp=None), _s("o2", "2026-11-11", emp=None))
        c.post("/admin/schedule/shift/delete", data={"shift_id": "a", "week": WEEK.isoformat(),
                                                     "return_to": RET})
        assert _labels() == ["Deleted Ana's Mon shift"]
        before = _draft()
        r = _bulk(c, ["o1", "o2"], "open")
        msg = _flash(r)
        assert "ok=Nothing changed: 2 shifts were already open." in msg
        assert "Undo" not in msg
        assert _draft() == before and _labels() == ["Deleted Ana's Mon shift"]

    def test_assign_to_whoever_has_them_already(self, setup):
        _seed(_s("a", "2026-11-09"), _s("b", "2026-11-10"))
        msg = _flash(_bulk(setup, ["a", "b"], "assign", employee_id="e1"))
        assert "ok=Nothing changed: 2 shifts were already Ana's." in msg and "Undo" not in msg
        assert _labels() == []

    def test_all_skipped_is_an_error_without_undo(self, setup):
        _seed(_s("a", "2026-11-09"), _s("b", "2026-11-10"))
        msg = _flash(_bulk(setup, ["a", "b"], "assign", employee_id="e3"))
        assert "err=Nothing changed: 2 shifts skipped (they don't hold that role)." in msg
        assert "Undo" not in msg and _labels() == []

    def test_shifts_gone_since_the_page_opened(self, setup):
        _seed(_s("a", "2026-11-09"))
        msg = _flash(_bulk(setup, ["gone1", "gone2"], "delete"))
        assert "err=Nothing changed: 2 shifts were no longer on the schedule" in msg
        assert "Undo" not in msg and len(_draft()) == 1

    def test_counts_only_what_changed(self, setup):
        _seed(_s("a", "2026-11-09"), _s("o1", "2026-11-10", emp=None), _s("o2", "2026-11-11", emp=None))
        msg = _flash(_bulk(setup, ["a", "o1", "o2"], "open"))
        assert "ok=1 shift(s) made open; 2 were already open. Undo puts it back." in msg
        assert _labels() == ["Made 1 shift open"]
        assert all(s["employee_id"] is None for s in _draft())

    def test_bulk_change_counts(self, data_dir, make_employee):
        make_employee(emp_id="e1", first="Ana", last="Ruiz")
        make_employee(emp_id="e3", first="Cleo", last="Park", roles=[
            {"id": "r1", "title": "Server", "department": "Restaurant", "hourly_rate": 20.0}])
        _seed(_s("a", "2026-11-09"), _s("o1", "2026-11-10", emp=None))
        emps = repo.load_employees()
        res = schedule_changes.bulk_change(WEEK, ["a", "o1", "zz"], "open", emps, "", 0, WSW)
        assert (res.done, res.skipped, res.unchanged, res.missing) == (1, 0, 1, 1)
        res = schedule_changes.bulk_change(WEEK, ["a", "o1"], "assign", emps, "e1", 0, WSW)
        assert (res.done, res.unchanged) == (2, 0)
        res = schedule_changes.bulk_change(WEEK, ["a", "o1"], "assign", emps, "e1", 0, WSW)
        assert (res.done, res.unchanged) == (0, 2)
        res = schedule_changes.bulk_change(WEEK, ["a"], "assign", emps, "e3", 0, WSW)
        assert (res.done, res.skipped) == (0, 1)


# --- Changed by someone else after the page was opened -----------------------

class TestChangedSince:
    def test_bulk_on_a_stale_page_is_refused(self, setup):
        _seed(_s("a", "2026-11-09"), _s("b", "2026-11-10"))
        seen = [f"a:{_version('a')}", f"b:{_version('b')}"]
        # Someone else gives Ana's Monday shift to Ben.
        _bulk(setup, ["a"], "assign", [seen[0]], employee_id="e2")
        assert schedule.find_shift(WEEK, "a").employee_id == "e2"
        before = _draft()
        for action, extra in (("delete", {}), ("open", {}), ("assign", {"employee_id": "e1"}),
                              ("later", {})):
            msg = _flash(_bulk(setup, ["a", "b"], action, seen, **extra))
            assert "err=Some of those shifts were changed by someone else after you opened " \
                   "this page, so nothing was changed." in msg, action
            assert _draft() == before, action

    def test_fresh_versions_and_duplicates_go_through(self, setup):
        _seed(_s("a", "2026-11-09"))
        old = f"a:{_version('a')}"
        _bulk(setup, ["a"], "assign", [old], employee_id="e2")
        # A copy only adds, so it's never refused.
        msg = _flash(_bulk(setup, ["a"], "copy", [old], copy_days="1"))
        assert "ok=1 shift(s) duplicated to the next day" in msg
        # Sent without versions (a page from before this check): as before.
        assert "ok=" in _flash(_bulk(setup, ["a"], "delete"))

    def test_dialog_delete_on_a_stale_page_is_refused(self, setup):
        c = setup
        _seed(_s("a", "2026-11-09"))
        seen = _version("a")
        _bulk(c, ["a"], "assign", employee_id="e2")
        r = c.post("/admin/schedule/shift/delete", data={
            "shift_id": "a", "week": WEEK.isoformat(), "return_to": RET, "version": seen})
        assert "err=This shift was changed by someone else after you opened this page, so it " \
               "wasn't deleted." in _flash(r)
        assert schedule.find_shift(WEEK, "a") is not None
        r = c.post("/admin/schedule/shift/delete", data={
            "shift_id": "a", "week": WEEK.isoformat(), "return_to": RET, "version": _version("a")})
        assert "ok=" in _flash(r) and schedule.find_shift(WEEK, "a") is None

    def test_drags_on_a_stale_page_are_refused(self, setup):
        c = setup
        _seed(_s("a", "2026-11-09"), _s("b", "2026-11-10", emp="e2"))
        va, vb = _version("a"), _version("b")
        _bulk(c, ["a"], "assign", employee_id="e2")
        before = _draft()
        week = WEEK.isoformat()
        r = c.post("/admin/schedule/shift/move-to", data={
            "shift_id": "a", "week": week, "day": "2026-11-12", "employee_id": "e1", "version": va})
        assert r.status_code == 409 and "changed by someone else" in r.json()["error"]
        r = c.post("/admin/schedule/shift/swap", data={
            "week": week, "a": "a", "b": "b", "version_a": va, "version_b": vb})
        assert r.status_code == 409 and r.json()["error"].startswith("One of those shifts was changed")
        r = c.post("/admin/schedule/shift/move", data={
            "shift_id": "a", "week": week, "start": "2026-11-09T15:00", "end": "2026-11-09T21:00",
            "version": va})
        assert r.status_code == 409
        assert _draft() == before
        # A copy (Ctrl-drag) only adds: it goes through.
        r = c.post("/admin/schedule/shift/move-to", data={
            "shift_id": "a", "week": week, "day": "2026-11-12", "employee_id": "e1",
            "duplicate": "1", "version": va})
        assert r.status_code == 200 and len(_draft()) == 3
        # With the version as it is now, the drag works.
        r = c.post("/admin/schedule/shift/move", data={
            "shift_id": "b", "week": week, "start": "2026-11-10T15:00", "end": "2026-11-10T21:00",
            "version": vb})
        assert r.status_code == 200
        assert schedule.find_shift(WEEK, "b").start.startswith("2026-11-10T15:00")

    def test_the_week_page_sends_versions(self, setup):
        _seed(_s("a", "2026-11-09"))
        html = setup.get(RET).text
        assert 'name="versions" :value="id + \':\' + shiftVersion(id)"' in html
        dialog = (TEMPLATES / "_schedule_shift_dialog.html").read_text("utf-8")
        delete_form = dialog[dialog.index('action="/admin/schedule/shift/delete"'):]
        delete_form = delete_form[:delete_form.index("</form>")]
        assert 'name="version" :value="f.version"' in delete_form


# --- No pay for a manager -----------------------------------------------------

class TestManagerCandidates:
    URL = ("/admin/schedule/candidates?role=Restaurant%7C%7CCook&day=2026-11-09"
           "&start=16:00&end=22:00&break_minutes=0")

    def test_no_word_of_a_rate_below_minimum_wage(self, data_dir, make_employee):
        _write_admin(data_dir)
        make_employee(emp_id="e1", first="Ana", last="Ruiz", rate=15.0)
        manager, admin = new_client(), new_client()
        assert _login(manager, "manager", MANAGER_PASSWORD).headers["location"] == "/admin"
        assert _login(admin, "admin", ADMIN_PASSWORD).headers["location"] == "/admin"
        ana = admin.get(self.URL).json()["candidates"][0]
        assert "Rate below minimum wage" in ana["warnings"] and ana["rate"] == 15.0
        ana = manager.get(self.URL).json()["candidates"][0]
        assert ana["name"] == "Ana Ruiz" and "rate" not in ana
        assert not any("minimum wage" in w.lower() for w in ana["warnings"])


# --- Undo and Redo keep their places ------------------------------------------

class TestUndoRedoPlaces:
    def test_redo_shows_greyed_out_beside_undo(self, setup):
        c = setup
        _seed(_s("a", "2026-11-09"))
        html = c.get(RET).text
        assert 'aria-label="Undo and redo"' not in html      # nothing to undo or redo yet
        c.post("/admin/schedule/shift/delete", data={"shift_id": "a", "week": WEEK.isoformat(),
                                                     "return_to": RET})
        html = c.get(RET).text
        assert 'id="undo-form"' in html and 'id="redo-form"' not in html
        group = html[html.index('aria-label="Undo and redo"'):]
        group = group[:group.index("</div>")]
        assert group.index('id="undo-form"') < group.index("Nothing to redo on this page")
        assert re.search(r'<button type="button" disabled\s+aria-label="Nothing to redo on this page"',
                         group)
        t = schedule_undo.undo_target([WEEK])
        c.post("/admin/schedule/undo", data={"weeks": WEEK.isoformat(), "entry_id": t.id,
                                             "return_to": RET})
        html = c.get(RET).text
        group = html[html.index('aria-label="Undo and redo"'):]
        group = group[:group.index("</div>")]
        assert 'id="redo-form"' in group and "Nothing to undo on this page" in group
        assert group.index("Nothing to undo on this page") < group.index('id="redo-form"')


# --- Back doesn't bring back an answered question -----------------------------

class TestNotKeptByTheBrowser:
    def test_schedule_pages_are_no_store(self, setup):
        for url in (RET, "/admin/schedule/day?date=2026-11-09", "/admin/schedule/month?month=2026-11"):
            r = setup.get(url)
            assert r.status_code == 200 and r.headers["cache-control"] == "no-store", url
        assert main.no_store_path("/admin/schedule/month")
        assert not main.no_store_path("/admin/schedules") and not main.no_store_path("/admin")

    def test_a_page_from_the_back_forward_cache_reloads(self):
        js = jsutil.read()
        init = jsutil.method(js, "init")
        assert jsutil.has(init, "if (!e.persisted) return;")
        handler = init[init.index("'pageshow'"):]
        handler = handler[:handler.index("});")]
        assert jsutil.has(handler, "this.rememberScroll(true);") and jsutil.has(handler, "reloadPage();")


# --- Inactive person's row ---------------------------------------------------

class TestInactiveRow:
    def test_their_empty_cell_adds_an_open_shift(self, setup, make_employee):
        make_employee(emp_id="e9", first="Dora", last="Vale", active=False)
        _seed(_s("d", "2026-11-09", emp="e9"))
        html = setup.get(RET).text
        assert "Add an open shift on Tue Nov 10 (Dora Vale is inactive)" in html
        assert "inactive: [&#34;e9&#34;]" in html or 'inactive: ["e9"]' in html
        assert "Add a shift for Ana Ruiz on Tue Nov 10" in html

    def test_the_dialog_starts_as_an_open_shift_for_them(self):
        js = jsutil.read()
        assert jsutil.has(jsutil.method(js, "openAdd"),
                          "if (this.f.employee_id && !this.employees.some(e => e.id === "
                          "this.f.employee_id)) this.f.employee_id = '';")
        choices = jsutil.method(js, "employeeChoices")
        assert jsutil.has(choices, "this.inactive.includes(f.employee_id) ? 'inactive' : 'no role'")
        assert jsutil.has(jsutil.method(js, "roleChoices"), "this.employeeChoices().find(")
        dialog = (TEMPLATES / "_schedule_shift_dialog.html").read_text("utf-8")
        assert 'x-for="e in employeeChoices()"' in dialog and 'x-text="cantKeep()"' in dialog


# --- Demo marks on printable pages ------------------------------------------

class TestDemoOnPrint:
    def test_print_pages_say_demo(self, setup, data_dir):
        pages = (f"/admin/schedule/print?week={WEEK.isoformat()}",
                 "/admin/payroll/summary?start=2026-11-08T00:00&end=2026-11-15T00:00")
        for url in pages:
            html = setup.get(url).text
            assert "data-demo-mark" not in html and "<title>Demo" not in html, url
        (data_dir / "DEMO.txt").write_text("made up", encoding="utf-8")
        for url in pages:
            html = setup.get(url).text
            assert "<title>Demo · " in html and "data-demo-mark" in html, url
            assert "Demo · made-up data" in html, url

    def test_every_page_outside_base_html_has_the_mark(self):
        for f in sorted(TEMPLATES.glob("*.html")):
            text = f.read_text("utf-8")
            if f.name.startswith("_") or f.name == "base.html" or 'extends "base.html"' in text:
                continue
            assert '{% include "_demo_print.html" %}' in text, f.name
            assert "<title>{% if demo %}Demo · {% endif %}" in text, f.name


# --- The data folder's README --------------------------------------------------

class TestDataReadme:
    OLD = ("# Data folder - Employee Shift Tracker\n\n"
           "- `previous_draft` is the draft before the last bulk change, for Restore previous draft.\n")

    def test_an_older_apps_readme_is_brought_up_to_date(self, data_dir):
        readme = data_dir / "README.md"
        readme.write_text(self.OLD, encoding="utf-8")
        datainfo.ensure_data_readme()
        text = readme.read_text("utf-8")
        assert text == datainfo.DATA_README
        assert "schedule_undo.json" in text and "DEMO.txt" in text
        assert "for \"Restore\nprevious draft\"" not in text and "is the draft before the last bulk change" not in text

    def test_a_read_only_old_readme_doesnt_stop_the_app(self, data_dir):
        """The app starts (create_app calls ensure_data_readme) even when
        the out-of-date README can't be replaced; it's left as it was."""
        readme = data_dir / "README.md"
        readme.write_text(self.OLD, encoding="utf-8")
        os.chmod(readme, stat.S_IREAD)
        try:
            datainfo.ensure_data_readme()
            main.create_app()
            assert readme.read_text("utf-8") == self.OLD
        finally:
            os.chmod(readme, stat.S_IREAD | stat.S_IWRITE)

    def test_someone_elses_readme_is_left_alone(self, data_dir):
        readme = data_dir / "README.md"
        readme.write_text("# Notes for Lakeside Lanes\n\nOur own notes.\n", encoding="utf-8")
        datainfo.ensure_data_readme()
        assert readme.read_text("utf-8") == "# Notes for Lakeside Lanes\n\nOur own notes.\n"


# --- make_demo_data and the exe ----------------------------------------------

def _demo_tool():
    spec = importlib.util.spec_from_file_location("make_demo_data_t", ROOT / "tools" / "make_demo_data.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class TestDemoExe:
    def _tree(self, tmp_path: Path, exe_age: int, code_age: int) -> tuple[Path, Path]:
        root, out = tmp_path / "repo", tmp_path / "demo"
        (root / "app").mkdir(parents=True)
        (root / "dist").mkdir()
        out.mkdir()
        code, exe = root / "app" / "main.py", root / "dist" / "EmployeeShiftTracker.exe"
        code.write_text("x = 1\n")
        exe.write_bytes(b"MZ new build")
        now = 2_000_000_000
        os.utime(code, (now - code_age, now - code_age))
        os.utime(exe, (now - exe_age, now - exe_age))
        return root, out

    def test_an_out_of_date_exe_is_not_copied(self, tmp_path):
        tool = _demo_tool()
        root, out = self._tree(tmp_path, exe_age=86400 * 17, code_age=3600)
        old_copy = out / "EmployeeShiftTracker.exe"
        old_copy.write_bytes(b"MZ older copy")
        os.utime(old_copy, (2_000_000_000 - 86400 * 30,) * 2)
        run, notes = tool.place_exe(out, root)
        assert run is None and not old_copy.exists()
        assert "was NOT copied" in notes[0] and "build.ps1" in notes[0]
        assert "Removed the out-of-date" in notes[1]

    def test_a_current_exe_is_copied(self, tmp_path):
        tool = _demo_tool()
        root, out = self._tree(tmp_path, exe_age=60, code_age=3600)
        run, notes = tool.place_exe(out, root)
        assert run == out / "EmployeeShiftTracker.exe" and notes == []
        assert run.read_bytes() == b"MZ new build"

    def test_no_exe_says_nothing_to_run(self, tmp_path):
        tool = _demo_tool()
        root, out = self._tree(tmp_path, exe_age=60, code_age=3600)
        (root / "dist" / "EmployeeShiftTracker.exe").unlink()
        assert tool.place_exe(out, root) == (None, [])


# --- The week view's scripts -------------------------------------------------

class TestWeekScript:
    def test_ctrl_drop_on_a_shift_copies_and_same_person_moves(self):
        chip = jsutil.method(jsutil.read(), "dropOnChip")
        assert jsutil.has(chip, "ev.ctrlKey || ev.altKey || (s.employee_id || '') === (t.employee_id || '')")
        assert jsutil.has(chip, "await this.dropOnCell(ev, t.date, t.employee_id || '');")
        assert jsutil.has(chip, "version_a: this.shiftVersion(id), version_b: this.shiftVersion(targetId)")
        assert jsutil.has(jsutil.method(jsutil.read(), "dropOnCell"), "version: this.shiftVersion(id)")

    def test_the_department_filter_outlasts_the_reload(self, setup, settings_writer):
        js = jsutil.read()
        init = jsutil.method(js, "init")
        assert init.index("this.restoreDept();") < init.index("this.restoreScroll();")
        assert jsutil.has(init, "this.$watch('dept', () => { this.dropHidden(); this.rememberDept(); });")
        restore = jsutil.method(js, "restoreDept")
        assert jsutil.has(restore, "s.page === this.returnTo && this.departments.includes(s.dept)")
        # Only back after a change, or with F5: a link starts on All departments.
        assert jsutil.has(restore, "if (!(q.has('ok') || q.has('err') || nav.type === 'reload' || reloaded)) {")
        assert jsutil.has(restore, "sessionStorage.removeItem(DEPT_KEY);")
        # The page tells it which departments there are.
        s = repo.load_settings()
        s.role_catalog = {"Restaurant": ["Cook"], "Bowling": ["Desk"]}
        repo.save_settings(s)
        _seed(_s("a", "2026-11-09"),
              ScheduledShift(id="b", employee_id=None, department="Bowling", role_title="Desk",
                             start="2026-11-10T16:00", end="2026-11-10T22:00"))
        html = setup.get(RET).text
        m = re.search(r"departments: (\[[^\]]*\])", html)
        assert m and {"Restaurant", "Bowling"} <= set(json.loads(m.group(1).replace("&#34;", '"')))

    def test_the_scroll_is_kept_after_a_drag(self):
        js = jsutil.read()
        for name in ("post", "endDrag"):
            body = jsutil.method(js, name)
            assert jsutil.has(body, "this.rememberScroll(true); reloadPage();"), name
        assert jsutil.has(jsutil.method(js, "restoreScroll"), "!(msg || s.reload)")

    def test_a_double_click_doesnt_undo_the_first(self):
        js = jsutil.read()
        init = jsutil.method(js, "init")
        assert jsutil.has(init, "window.addEventListener('click', e => this.guardClick(e), true);")
        assert jsutil.has(init, "this.$watch('dialogOpen()', open => this.dialogChanged(open));")
        guard = jsutil.method(js, "guardClick")
        assert jsutil.has(guard, "if (!e.isTrusted || e.detail === 0) return;")
        assert jsutil.has(guard, "e.preventDefault(); e.stopPropagation();")
        assert jsutil.has(jsutil.method(js, "dialogChanged"),
                          "this.clickGuard = { x: c.x, y: c.y, until: c.at + DOUBLE_CLICK_MS };")
        # A day-timeline bar opens its dialog on pointerup, before the click:
        # that counts as the click, so the double click's second half is kept out.
        end = jsutil.method(js, "endDrag")
        assert jsutil.has(end, "if (ev && ev.isTrusted) this.lastClick = { x: ev.clientX, y: ev.clientY, at: Date.now() };")
        assert jsutil.has(jsutil.method(js, "startDrag"), "this.endDrag(e);")

    def test_tab_stays_inside_an_open_dialog(self):
        js = jsutil.read()
        assert jsutil.has(jsutil.method(js, "onKey"),
                          "if (!mod && !e.altKey && !e.defaultPrevented && this.dialogOpen()) this.trapTab(e);")
        trap = jsutil.method(js, "trapTab")
        assert jsutil.has(trap, "items[0].focus();") and jsutil.has(trap, "items[items.length - 1].focus();")
        opened = jsutil.method(js, "dialogChanged")
        assert jsutil.has(opened, "if (box && !box.contains(document.activeElement)) box.focus();")
        assert jsutil.has(opened, "back.focus();")

    def test_every_schedule_dialog_is_marked(self):
        """trapTab and the focus find the open dialog by data-dialog."""
        wanted = {"_schedule_shift_dialog.html": 1, "_schedule_copy_day.html": 1,
                  "_schedule_keys.html": 2, "_schedule_month_copy.html": 2, "admin_schedule.html": 4}
        for name, n in wanted.items():
            text = (TEMPLATES / name).read_text("utf-8")
            assert text.count("data-dialog") >= n, name
        for name in ("_schedule_shift_dialog.html", "_schedule_copy_day.html"):
            text = (TEMPLATES / name).read_text("utf-8")
            assert 'role="dialog"' in text and 'aria-modal="true"' in text, name
