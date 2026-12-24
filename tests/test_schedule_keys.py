"""Keyboard shortcuts on the schedule's week and day pages (scheduleEditor.onKey
in static/js/schedule.js, the list in templates/_schedule_keys.html): each
page passes what the keys need (where the arrow keys, T and W go, the week
shown and today), lists that page's shortcuts behind ?, and names the key
on the buttons that do the same. The shortcuts post through the pages' own
forms (Undo and Redo, the bulk bar's Delete, the shift dialog), so they
change nothing on the server; the JS itself is checked by reading it."""

from __future__ import annotations

import html
import json
import re
from datetime import date
from urllib.parse import unquote_plus

import pytest

from app import repo, schedule, schedule_undo, security
from app.models import OpenHoursDay, ScheduledShift
from app.timeutil import now_local, week_start_for
from tests import jsutil
from tests.conftest import ADMIN_PASSWORD, _settings_dict

WEEK = date(2026, 11, 8)        # Sunday
WSW = 6
RET = f"/admin/schedule?week={WEEK.isoformat()}"
DAY_URL = "/admin/schedule/day?date=2026-11-13"
MONEY = re.compile(r"\$\s?\d")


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


def _s(sid, start, end, emp="e1") -> ScheduledShift:
    return ScheduledShift(id=sid, employee_id=emp, department="Restaurant", role_title="Cook",
                          start=start, end=end)


def _seed(*shifts: ScheduledShift) -> None:
    schedule.add_shifts(list(shifts), WSW)


def _page(client, url) -> str:
    return html.unescape(client.get(url).text)


def _section(page: str, start: str, end: str) -> str:
    """The part of the page from ``start`` up to the next ``end``."""
    i = page.index(start)
    return page[i:page.index(end, i + len(start))]


def _shortcuts(page: str) -> list[tuple[str, str]]:
    """The ? list: (what it does, its keys as shown) in order."""
    box = _section(page, 'x-show="keysOpen"', "Close</button>")
    rows = re.findall(r'<dt class="text-slate-700">(.*?)</dt>\s*<dd[^>]*>(.*?)</dd>', box, re.S)
    return [(what, re.sub(r"<[^>]+>", "", keys)) for what, keys in rows]


def _groups(page: str) -> list[str]:
    box = _section(page, 'x-show="keysOpen"', "Close</button>")
    return re.findall(r'<h3 class="[^"]*">(.*?)</h3>', box)


def _flash(r) -> str:
    return unquote_plus(r.headers["location"])


# --- The week view ---------------------------------------------------------------

class TestWeekPage:
    def test_config_for_the_keys(self, setup):
        page = _page(setup, RET)
        today = now_local().date()
        for bit in ('@keydown.window="onKey($event)"', 'page: "week"', 'weekOf: "2026-11-08"',
                    f'today: "{today.isoformat()}"', 'prevUrl: "/admin/schedule?week=2026-11-01"',
                    'nextUrl: "/admin/schedule?week=2026-11-15"', 'todayUrl: "/admin/schedule"'):
            assert bit in page, bit
        # Already on this week, T has nowhere to go.
        assert 'todayUrl: ""' in _page(setup, "/admin/schedule")
        assert "weekUrl" not in page

    def test_shortcut_list(self, setup):
        page = _page(setup, RET)
        assert _groups(page) == ["Moving around", "Adding and editing", "Copy and paste", "Undo"]
        rows = dict(_shortcuts(page))
        assert rows == {
            "Previous or next week": "← or →",
            "This week": "T",
            "Show this list": "?",
            "Add a shift on the day you point at (or today, or the week's first day)": "N",
            "Save the shift you're adding or editing": "Ctrl+Enter",
            "Select every shift showing": "Ctrl+A",
            "Delete the selected shifts (asks first)": "Delete",
            "Close what's open, or clear the selection": "Esc",
            "Copy the selected shifts": "Ctrl+C",
            "Cut the selected shifts": "Ctrl+X",
            "Paste on the day you point at": "Ctrl+V",
            "Undo the last change": "Ctrl+Z",
            "Redo it": "Ctrl+Y or Ctrl+Shift+Z",
        }
        box = _section(page, 'x-show="keysOpen"', "Close</button>")
        assert "x-cloak" in box and '@keydown.escape.window="keysOpen = false"' in box
        assert '@click.outside="keysOpen = false"' in box
        # Found from the help line under the roster.
        help_line = _section(page, "Click an empty cell to add a shift", "</span>\n")
        assert '@click="keysOpen = true"' in help_line and "Keyboard shortcuts (?)" in help_line

    def test_delete_question_and_the_bulk_bar_it_uses(self, setup):
        page = _page(setup, RET)
        confirm = _section(page, 'x-show="delOpen"', "</div>\n</div>")
        for bit in ('x-cloak', '@keydown.escape.window="delOpen = false"', '@click.outside="delOpen = false"',
                    'x-text="deleteQuestion()"', "Undo puts them back.", 'x-text="summarize(selected)"',
                    'id="delete-confirm-yes" @click="deleteSelected()"', '@click="delOpen = false"'):
            assert bit in confirm, bit
        assert "confirm(" not in page        # the app's own dialog, not the browser's
        bulk = _section(page, '<form id="bulk-form"', "</form>")
        assert 'action="/admin/schedule/bulk"' in bulk and '@submit="submitOnce($event)"' in bulk
        assert re.search(r'<button id="bulk-delete" name="action" value="delete"', bulk)

    def test_buttons_name_their_keys(self, setup):
        _seed(_s("a", "2026-11-09T12:00:00", "2026-11-09T16:00:00"))
        page = _page(setup, RET)
        for bit in ('title="Previous week (←)"', 'title="Next week (→)"', 'title="This week (T)"',
                    'title="Copy them (Ctrl+C), then paste on any day of any week"',
                    'title="Cut them (Ctrl+X): they move to where you paste them"',
                    'title="Delete them (or press Delete); Undo puts them back"',
                    'title="Esc" class="ml-auto',
                    "Paste the copied shifts here, starting this day (or point here and press Ctrl+V)",
                    "as open shifts, starting this day (or point here and press Ctrl+V)",
                    "Point at a day and click Paste, or press Ctrl+V"):
            assert bit in page, bit

    def test_shift_dialog_saves_with_ctrl_enter(self, setup):
        page = _page(setup, RET)
        dialog = _section(page, '<form id="shift-form"', "</form>")
        assert 'action="/admin/schedule/shift/save"' in dialog and '@submit="submitOnce($event)"' in dialog
        assert '<button type="submit" id="shift-save" :title="(f.id ? \'Save\' : \'Add\') + \' (Ctrl+Enter)\'"' in dialog
        assert 'title="Esc"' in dialog
        # Every form a shortcut can send goes only once (the copy-day form too).
        assert page.count('@submit="submitOnce($event)"') == 3

    def test_cells_track_the_pointer_for_n_and_ctrl_v(self, setup):
        page = _page(setup, RET)
        assert '@mouseenter=\'pointAt("2026-11-09", "e1")\' @mouseleave="pointAt(null)"' in page
        assert '@mouseenter=\'pointAt("2026-11-09", "open")\' @mouseleave="pointAt(null)"' in page

    def test_short_note_area(self, setup):
        page = _page(setup, RET)
        note = _section(page, 'x-show="hint"', "</div>\n</div>")
        assert 'role="status"' in note and 'x-text="hint"' in note and "x-cloak" in note


# --- The day timeline ------------------------------------------------------------

class TestDayPage:
    def test_config_for_the_keys(self, setup):
        page = _page(setup, DAY_URL)
        for bit in ('@keydown.window="onKey($event)"', 'page: "day"', 'day: "2026-11-13"',
                    'weekOf: "2026-11-08"', 'prevUrl: "/admin/schedule/day?date=2026-11-12"',
                    'nextUrl: "/admin/schedule/day?date=2026-11-14"', 'todayUrl: "/admin/schedule/day"',
                    'weekUrl: "/admin/schedule?week=2026-11-08"'):
            assert bit in page, bit
        today = now_local().date()
        page = _page(setup, "/admin/schedule/day")
        assert 'todayUrl: ""' in page and f'day: "{today.isoformat()}"' in page
        assert f'weekUrl: "/admin/schedule?week={week_start_for(today, WSW).isoformat()}"' in page

    def test_shortcut_list(self, setup):
        page = _page(setup, DAY_URL)
        assert _groups(page) == ["Moving around", "Adding and editing", "Copy and paste", "Undo"]
        assert dict(_shortcuts(page)) == {
            "Previous or next day": "← or →",
            "Today": "T",
            "Back to the week": "W",
            "Show this list": "?",
            "Add a shift on this day": "N",
            "Save the shift you're adding or editing": "Ctrl+Enter",
            "Close what's open": "Esc",
            "Copy this whole day": "Ctrl+C",
            "Paste here, people kept": "Ctrl+V",
            "Undo the last change": "Ctrl+Z",
            "Redo it": "Ctrl+Y or Ctrl+Shift+Z",
        }
        # No selecting or deleting by key here, so no question for it.
        assert 'x-show="delOpen"' not in page and 'id="bulk-delete"' not in page
        help_text = _section(page, "Drag a bar to move a shift", "</p>")
        assert '@click="keysOpen = true"' in help_text and "Keyboard shortcuts (?)" in help_text

    def test_buttons_name_their_keys(self, setup):
        _seed(_s("a", "2026-11-13T12:00:00", "2026-11-13T16:00:00"))
        page = _page(setup, DAY_URL)
        for bit in ('title="Previous day (←)"', 'title="Next day (→)"', 'title="Back to the week (W)"',
                    "title=\"Copy all of this day's shifts (Ctrl+C), then paste them on another day or week\"",
                    "' here, people kept (Ctrl+V)'", 'title="Add a shift on this day (N)"',
                    'id="shift-form"', 'x-show="hint"'):
            assert bit in page, bit
        assert page.count('@submit="submitOnce($event)"') == 2       # the shift dialog, copy a day


# --- Undo and Redo buttons, and what the keys send --------------------------------

class TestUndoKeys:
    def _add(self, client):
        return client.post("/admin/schedule/shift/save", data={
            "return_to": RET, "employee_id": "e1", "role": "Restaurant||Cook", "day": "2026-11-09",
            "start": "16:00", "end": "22:00", "break_minutes": "0"})

    def test_buttons_name_ctrl_z_and_ctrl_y(self, setup):
        self._add(setup)
        label = "Added a shift for Ana on Mon Nov 9"
        for url in (RET, "/admin/schedule/day?date=2026-11-12"):
            page = _page(setup, url)
            undo = _section(page, '<form id="undo-form"', "</form>")
            assert f'title="Undo (Ctrl+Z): {label}"' in undo
            assert f'aria-label="Undo: {label}" aria-keyshortcuts="Control+Z"' in undo
            assert '@submit="submitOnce($event)"' in undo        # a double click undoes once
        t = schedule_undo.undo_target([WEEK])
        setup.post("/admin/schedule/undo", data={"weeks": WEEK.isoformat(), "entry_id": t.id, "return_to": RET})
        redo = _section(_page(setup, RET), '<form id="redo-form"', "</form>")
        assert f'title="Redo (Ctrl+Y): {label}"' in redo and 'aria-keyshortcuts="Control+Y"' in redo
        assert '@submit="submitOnce($event)"' in redo

    def test_a_blocked_undo_shows_why_for_ctrl_z_to_say(self, setup):
        self._add(setup)
        _seed(_s("x", "2026-11-10T12:00:00", "2026-11-10T16:00:00", emp="e2"))     # changed elsewhere
        page = _page(setup, RET)
        t = schedule_undo.undo_target([WEEK])
        assert not t.ok and t.why
        undo = _section(page, '<form id="undo-form"', "</form>")
        assert f'title="{t.why}"' in undo and "(Ctrl+Z)" not in undo and "disabled" in undo
        cfg_undo = _section(page, "undo: {", "},")                                 # what Ctrl+Z says
        assert '"ok": false' in cfg_undo and "the week of Nov 8 was changed after it" in cfg_undo

    def test_delete_key_sends_the_bulk_delete(self, setup):
        """What the Delete key's question sends (#bulk-delete in #bulk-form)."""
        _seed(_s("a", "2026-11-09T12:00:00", "2026-11-09T16:00:00"),
              _s("b", "2026-11-10T12:00:00", "2026-11-10T16:00:00", emp="e2"))
        r = setup.post("/admin/schedule/bulk", data={
            "week": WEEK.isoformat(), "shift_ids": ["a", "b"], "action": "delete", "return_to": RET})
        assert "ok=2 shift(s) deleted. Undo puts them back." in _flash(r)
        assert not schedule.load_week(WEEK).shifts
        assert schedule_undo.undo_target([WEEK]).label == "Deleted 2 shifts"


# --- Managers, and the script ----------------------------------------------------

class TestManagerAndScript:
    def test_manager_gets_the_shortcuts_without_pay(self, data_dir, client, make_employee):
        make_employee(emp_id="e1", first="Ana", last="Ruiz", rate=37.13)
        (data_dir / "admin.json").write_text(json.dumps({
            "password_hash": security.hash_password(ADMIN_PASSWORD),
            "manager_password_hash": security.hash_password("manager-pass-456"),
            "settings": _settings_dict()}))
        client.post("/admin/login", data={"role": "manager", "password": "manager-pass-456"})
        _seed(_s("a", "2026-11-13T12:00:00", "2026-11-13T16:00:00"))
        for url, first in ((RET, "Previous or next week"), (DAY_URL, "Previous or next day")):
            page = _page(client, url)
            assert '@keydown.window="onKey($event)"' in page and 'x-show="keysOpen"' in page, url
            assert _shortcuts(page)[0] == (first, "← or →")
            assert "37.13" not in page and not MONEY.search(page), url
        assert 'x-show="delOpen"' in _page(client, RET)

    def test_script_has_the_shortcuts(self, setup):
        js = setup.get("/static/js/schedule.js").text
        for bit in ("onKey(e)", "dialogOpen()", "ctrlShortcut(e, key)", "plainShortcut(e, key)",
                    "undoRedo(kind)", "`${kind}-form`", "getElementById('bulk-delete')",
                    "getElementById('shift-form')", "requestSubmit()", "askDelete()", "deleteSelected()",
                    "\"Point at a day in someone's row, then press Ctrl+V.\"", "e.repeat",
                    "e.ctrlKey || e.metaKey", "typingIn(e.target)", "textSelected()"):
            assert jsutil.has(js, bit), bit

    def test_keys_with_nothing_to_act_on_say_what_to_do(self, setup):
        # Week view: Ctrl+C or Ctrl+X with nothing selected (and no text
        # highlighted) says how to select; the day and month pages have
        # nothing to select, so Ctrl+A says how to copy there rather than
        # highlight the page's text.
        js = jsutil.read()
        assert "Select shifts first: Shift-click them, tick a day's box or click a name, then press Ctrl+KEY." in js
        copy, cut = jsutil.method(js, "copyKey"), jsutil.method(js, "cutKey")
        assert jsutil.has(copy, "this.say(SELECT_FIRST.replace('KEY', 'C'));")
        assert jsutil.has(cut, "this.say(SELECT_FIRST.replace('KEY', 'X'));")
        assert jsutil.has(cut, "if (this.page !== 'week' || textSelected()) return false;")
        everything = jsutil.method(js, "selectAllKey")
        assert jsutil.has(everything, "this.say('Ctrl+C copies this whole day; there\\'s nothing to select first.');")
        assert jsutil.has(everything, "Point at a day and press Ctrl+C to copy it")

    def test_another_department_drops_what_it_hides_from_the_selection(self, setup):
        js = jsutil.read()
        assert jsutil.has(jsutil.method(js, "init"),
                          "this.$watch('dept', () => { this.dropHidden(); this.rememberDept(); });")
        assert jsutil.has(jsutil.method(js, "dropHidden"),
                          "this.selected = this.selected.filter(id => this.visible(id));")

    def test_the_message_shows_once_when_its_banner_is_in_view(self, setup):
        """Back from a change (Ctrl+Z, a paste...) the page scrolls back to
        where it was. The message is repeated as a note only when that leaves
        the banner at the top (data-flash) partly out of view. A page scrolled
        by only a little still shows the banner in full, so the note would
        say the same thing twice."""
        for url in (RET, DAY_URL, "/admin/schedule/month?month=2026-11"):
            for kind in ("ok", "err"):
                page = _page(setup, f"{url}&{kind}=Undone: Deleted a shift")
                banner = page[:page.index("Undone: Deleted a shift")]
                assert banner[banner.rindex("<div"):].startswith("<div data-flash "), (url, kind)
        restore = jsutil.method(jsutil.read(), "restoreScroll")
        assert jsutil.has(restore, "const top = document.querySelector('[data-flash]');")
        assert jsutil.has(restore, "if (msg && (top ? top.getBoundingClientRect().top < 0 : window.scrollY > 0)) this.say(msg);")
        assert jsutil.count(restore, "this.say(") == 1

    def test_a_stopped_send_does_not_block_the_page_for_good(self, setup):
        """Sending a form (Save, Undo, a paste, the bulk bar...) ignores repeats
        until the page changes. A page stopped while it loads (Esc or the Stop
        button in the browser) never changes, so the block lets go after
        SUBMIT_WAIT_MS rather than leave every form and key doing nothing."""
        js = setup.get("/static/js/schedule.js").text
        assert re.search(r"const SUBMIT_WAIT_MS = \d+;", js)
        assert jsutil.count(js, "this.submitting = true") == 1     # only in holdSubmits
        hold = jsutil.method(js, "holdSubmits")
        assert jsutil.has(hold, "this.submitting = true") and "setTimeout(" in hold and "SUBMIT_WAIT_MS" in hold
        for caller in ("submitOnce", "pasteAt", "undoRedo"):
            assert jsutil.has(jsutil.method(js, caller), "this.holdSubmits()"), caller
        # Esc while a change is on its way (closing the shift dialog just after
        # saving) doesn't stop the page that shows it.
        esc = jsutil.squash(jsutil.method(js, "onKey"))
        esc = esc[esc.index(jsutil.squash("if (key === 'Escape') {")):]
        assert jsutil.squash("if (this.submitting) e.preventDefault();") in esc[:esc.index("return;")]
