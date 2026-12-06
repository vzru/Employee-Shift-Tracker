"""Repository layer: employees, clock in/out, shifts, auto-close, adjustments."""

from __future__ import annotations

import json
from datetime import date, datetime, timedelta

import pytest

from app import repo, timeutil


# --- Employees ---------------------------------------------------------------


@pytest.fixture
def pinned_now(monkeypatch):
    """Pin "now" to just after the fixed 2026-06-29 dates these tests use. The
    open-shift lookup only scans the last few weeks (repo._OPEN_SCAN_WEEKS),
    so against the real clock those dates eventually fall out of range."""
    monkeypatch.setattr(repo, "now_local", lambda: datetime(2026, 7, 2, 12, 0))

class TestEmployees:
    def test_load_empty(self, data_dir):
        assert repo.load_employees() == []

    def test_roundtrip_and_get(self, make_employee):
        make_employee(emp_id="e1", first="Jane", last="Doe")
        emps = repo.load_employees()
        assert len(emps) == 1
        assert emps[0].name == "Jane Doe"
        assert repo.get_employee("e1").name == "Jane Doe"
        assert repo.get_employee("missing") is None

    def test_migrate_legacy_name_field(self, data_dir):
        (data_dir / "employees.json").write_text(json.dumps([
            {"id": "e1", "name": "John Smith", "roles": []},
        ]))
        e = repo.load_employees()[0]
        assert e.first_name == "John"
        assert e.last_name == "Smith"

    def test_migrate_legacy_single_word_name(self, data_dir):
        (data_dir / "employees.json").write_text(json.dumps([
            {"id": "e1", "name": "Cher", "roles": []},
        ]))
        e = repo.load_employees()[0]
        assert e.first_name == "Cher"
        assert e.last_name == ""

    def test_migrate_legacy_flat_rate_to_role(self, data_dir):
        (data_dir / "employees.json").write_text(json.dumps([
            {"id": "e1", "first_name": "A", "last_name": "B", "hourly_rate": 15.0},
        ]))
        e = repo.load_employees()[0]
        assert len(e.roles) == 1
        assert e.roles[0].hourly_rate == 15.0
        assert e.roles[0].department == "General"

    def test_missing_vacation_percent_defaults(self, data_dir):
        (data_dir / "employees.json").write_text(json.dumps([
            {"id": "e1", "first_name": "A", "last_name": "B", "roles": []},
        ]))
        assert repo.load_employees()[0].vacation_pay_percent == 4.0


# --- Clock in / out ----------------------------------------------------------

@pytest.mark.usefixtures("pinned_now")
class TestClockIn:
    def test_creates_snapshotted_shift_in_right_week(self, make_employee, settings_writer):
        settings_writer()
        make_employee(rate=18.5)
        shift = repo.clock_in("e1", "2026-06-29T09:00:00", "r1")
        assert shift.clock_out is None
        assert shift.role_title == "Cook"
        assert shift.department == "Restaurant"
        assert shift.hourly_rate == 18.5
        # Filed under the Sunday-start week of the clock-in.
        ws = timeutil.week_start_for(timeutil.parse_iso("2026-06-29T09:00:00"), 6)
        stored = repo.load_week_shifts(ws)
        assert len(stored) == 1 and stored[0].id == shift.id

    def test_rejects_double_clock_in(self, make_employee, settings_writer):
        settings_writer()
        make_employee()
        repo.clock_in("e1", "2026-06-29T09:00:00", "r1")
        with pytest.raises(ValueError, match="already clocked in"):
            repo.clock_in("e1", "2026-06-29T10:00:00", "r1")

    def test_unknown_employee(self, data_dir, settings_writer):
        settings_writer()
        with pytest.raises(ValueError, match="Unknown employee"):
            repo.clock_in("ghost", "2026-06-29T09:00:00", "r1")

    def test_unknown_role(self, make_employee, settings_writer):
        settings_writer()
        make_employee()
        with pytest.raises(ValueError, match="Unknown role"):
            repo.clock_in("e1", "2026-06-29T09:00:00", "bad-role")


@pytest.mark.usefixtures("pinned_now")
class TestClockOut:
    def test_closes_and_computes_hours(self, make_employee, settings_writer):
        settings_writer()
        make_employee()
        repo.clock_in("e1", "2026-06-29T09:00:00", "r1")
        shift = repo.clock_out("e1", "2026-06-29T17:30:00")
        assert shift.clock_out == "2026-06-29T17:30:00"
        assert shift.hours == 8.5

    def test_rejects_when_not_clocked_in(self, make_employee, settings_writer):
        settings_writer()
        make_employee()
        with pytest.raises(ValueError, match="not clocked in"):
            repo.clock_out("e1", "2026-06-29T17:00:00")

    def test_rejects_clockout_before_clockin(self, make_employee, settings_writer):
        settings_writer()
        make_employee()
        repo.clock_in("e1", "2026-06-29T09:00:00", "r1")
        with pytest.raises(ValueError, match="before clock-in"):
            repo.clock_out("e1", "2026-06-29T08:00:00")


class TestAddShift:
    def test_creates_completed_shift_in_right_week(self, make_employee, settings_writer):
        settings_writer()
        make_employee(rate=21.0)
        shift = repo.add_shift("e1", "2026-06-29T09:00:00", "2026-06-29T17:00:00", "r1")
        assert shift.clock_in == "2026-06-29T09:00:00"
        assert shift.clock_out == "2026-06-29T17:00:00"
        assert shift.hours == 8.0
        # Snapshots the role like a live clock-in.
        assert shift.role_title == "Cook"
        assert shift.department == "Restaurant"
        assert shift.hourly_rate == 21.0
        ws = timeutil.week_start_for(timeutil.parse_iso("2026-06-29T09:00:00"), 6)
        stored = repo.load_week_shifts(ws)
        assert len(stored) == 1 and stored[0].id == shift.id

    def test_no_past_bound(self, make_employee, settings_writer):
        # Unlike the kiosk, admin entry can back-fill arbitrarily old shifts.
        settings_writer()
        make_employee()
        shift = repo.add_shift("e1", "2024-01-02T09:00:00", "2024-01-02T12:00:00", "r1")
        ws = timeutil.week_start_for(timeutil.parse_iso("2024-01-02T09:00:00"), 6)
        assert next(s for s in repo.load_week_shifts(ws) if s.id == shift.id)

    def test_rejects_out_before_in(self, make_employee, settings_writer):
        settings_writer()
        make_employee()
        with pytest.raises(ValueError, match="before clock-in"):
            repo.add_shift("e1", "2026-06-29T17:00:00", "2026-06-29T09:00:00", "r1")

    def test_unknown_employee(self, data_dir, settings_writer):
        settings_writer()
        with pytest.raises(ValueError, match="Unknown employee"):
            repo.add_shift("ghost", "2026-06-29T09:00:00", "2026-06-29T17:00:00", "r1")

    def test_unknown_role(self, make_employee, settings_writer):
        settings_writer()
        make_employee()
        with pytest.raises(ValueError, match="Unknown role"):
            repo.add_shift("e1", "2026-06-29T09:00:00", "2026-06-29T17:00:00", "bad-role")


class TestClockSafetyRepo:
    def _seed_closed(self, make_shift, minutes_ago_out, hours_len=3, role_id="r1",
                     auto=False):
        now = timeutil.now_local()
        co = now - timedelta(minutes=minutes_ago_out)
        ci = co - timedelta(hours=hours_len)
        return make_shift(timeutil.to_iso(ci), timeutil.to_iso(co),
                          role_id=role_id, auto_clocked_out=auto), now

    def test_find_recent_closed_within_buffer(self, make_employee, make_shift, settings_writer):
        settings_writer()
        make_employee()
        _sid, now = self._seed_closed(make_shift, minutes_ago_out=5)
        found = repo.find_recent_closed_shift("e1", timeutil.to_iso(now), 15, role_id="r1")
        assert found is not None

    def test_find_recent_closed_outside_buffer(self, make_employee, make_shift, settings_writer):
        settings_writer()
        make_employee()
        _sid, now = self._seed_closed(make_shift, minutes_ago_out=30)
        assert repo.find_recent_closed_shift("e1", timeutil.to_iso(now), 15, role_id="r1") is None

    def test_find_recent_closed_role_mismatch(self, make_employee, make_shift, settings_writer):
        settings_writer()
        make_employee()
        _sid, now = self._seed_closed(make_shift, minutes_ago_out=5, role_id="r1")
        assert repo.find_recent_closed_shift("e1", timeutil.to_iso(now), 15, role_id="r2") is None

    def test_reopen_shift_clears_closeout(self, make_employee, make_shift, settings_writer):
        settings_writer()
        make_employee()
        sid, _now = self._seed_closed(make_shift, minutes_ago_out=5, auto=True)
        ws = timeutil.week_start_for(
            timeutil.parse_iso(_find_shift(sid).clock_in), 6)
        repo.reopen_shift(ws, sid)
        s = _find_shift(sid)
        assert s.clock_out is None and s.hours is None and s.auto_clocked_out is False

    def test_remove_shift_deletes_open_shift(self, make_employee, make_shift, settings_writer):
        settings_writer()
        make_employee()
        now = timeutil.now_local()
        sid = make_shift(timeutil.to_iso(now - timedelta(minutes=3)), None)  # open
        ws = timeutil.week_start_for(timeutil.parse_iso(_find_shift(sid).clock_in), 6)
        repo.remove_shift(ws, sid)
        assert _find_shift(sid) is None

    def test_remove_shift_keeps_closed_shift(self, make_employee, make_shift, settings_writer):
        # SAFETY: a shift that has been closed is a real record — remove_shift
        # must never hard-delete it (guards against a concurrent clock-out).
        settings_writer()
        make_employee()
        sid, _now = self._seed_closed(make_shift, minutes_ago_out=5)
        ws = timeutil.week_start_for(timeutil.parse_iso(_find_shift(sid).clock_in), 6)
        repo.remove_shift(ws, sid)
        assert _find_shift(sid) is not None


def _all_recent_shifts():
    out = []
    for wk in repo._recent_week_keys():
        out.extend(repo.load_week_shifts(wk))
    return out


def _find_shift(shift_id):
    for s in _all_recent_shifts():
        if s.id == shift_id:
            return s
    return None


@pytest.mark.usefixtures("pinned_now")
class TestFindOpenShift:
    def test_finds_and_none(self, make_employee, settings_writer):
        settings_writer()
        make_employee()
        assert repo.find_open_shift("e1") is None
        repo.clock_in("e1", "2026-06-29T09:00:00", "r1")
        found = repo.find_open_shift("e1")
        assert found is not None
        ws, shift = found
        assert shift.clock_out is None

    def test_ignores_voided(self, make_employee, make_shift, settings_writer):
        settings_writer()
        make_employee()
        make_shift("2026-06-29T09:00:00", None, voided=True)
        assert repo.find_open_shift("e1") is None

    def test_open_shifts_by_employee_map(self, make_employee, settings_writer):
        settings_writer()
        make_employee(emp_id="e1")
        make_employee(emp_id="e2", first="Sam", last="Lee")
        repo.clock_in("e1", "2026-06-29T09:00:00", "r1")
        m = repo.open_shifts_by_employee()
        assert set(m.keys()) == {"e1"}


# --- Auto-close --------------------------------------------------------------

class TestAutoClose:
    def _open_shift_hours_ago(self, make_employee, make_shift, hours):
        make_employee()
        ci = timeutil.to_iso(timeutil.now_local() - timedelta(hours=hours))
        return make_shift(ci, None)

    def test_closes_stale_shift(self, make_employee, make_shift, settings_writer):
        settings_writer(auto_enabled=True, auto_threshold=24.0)
        self._open_shift_hours_ago(make_employee, make_shift, 30)
        closed = repo.auto_close_stale_shifts()
        assert len(closed) == 1
        assert closed[0].auto_clocked_out is True
        assert closed[0].clock_out is not None
        assert closed[0].hours is not None
        assert repo.find_open_shift("e1") is None

    def test_leaves_fresh_shift_open(self, make_employee, make_shift, settings_writer):
        settings_writer(auto_enabled=True, auto_threshold=24.0)
        self._open_shift_hours_ago(make_employee, make_shift, 3)
        assert repo.auto_close_stale_shifts() == []
        assert repo.find_open_shift("e1") is not None

    def test_disabled_does_nothing(self, make_employee, make_shift, settings_writer):
        settings_writer(auto_enabled=False)
        self._open_shift_hours_ago(make_employee, make_shift, 100)
        assert repo.auto_close_stale_shifts() == []
        assert repo.find_open_shift("e1") is not None

    def test_skips_voided(self, make_employee, make_shift, settings_writer):
        settings_writer(auto_enabled=True, auto_threshold=1.0)
        make_employee()
        ci = timeutil.to_iso(timeutil.now_local() - timedelta(hours=50))
        make_shift(ci, None, voided=True)
        assert repo.auto_close_stale_shifts() == []

    def test_writes_audit_entry(self, data_dir, make_employee, make_shift, settings_writer):
        settings_writer(auto_enabled=True, auto_threshold=24.0)
        self._open_shift_hours_ago(make_employee, make_shift, 30)
        repo.auto_close_stale_shifts()
        log = (data_dir / "audit.log").read_text()
        assert "shift_auto_clocked_out" in log


class TestScanWindow:
    def test_routine_scan_is_six_weeks(self):
        assert repo._OPEN_SCAN_WEEKS == 6

    def test_find_open_shift_reaches_five_weeks_back(self, make_employee, make_shift, settings_writer):
        settings_writer()
        make_employee()
        ci = timeutil.to_iso(timeutil.now_local() - timedelta(weeks=5))
        make_shift(ci, None)
        assert repo.find_open_shift("e1") is not None  # within the 6-week window

    def test_find_open_shift_misses_eight_weeks_back(self, make_employee, make_shift, settings_writer):
        settings_writer()
        make_employee()
        ci = timeutil.to_iso(timeutil.now_local() - timedelta(weeks=8))
        make_shift(ci, None)
        # Outside the routine window — the deep scan (below) is what catches it.
        assert repo.find_open_shift("e1") is None


class TestLongOpenShifts:
    def _open(self, emp_id, hours_ago):
        clock_in = timeutil.to_iso(timeutil.now_local() - timedelta(hours=hours_ago))
        from app.models import Shift
        return Shift(id=f"os-{emp_id}", employee_id=emp_id, clock_in=clock_in,
                     role_title="Cook", department="Restaurant", hourly_rate=20.0)

    def test_flags_shift_open_past_threshold(self):
        open_map = {"e1": self._open("e1", 20)}
        found = repo.long_open_shifts(open_map, 12.0)
        assert len(found) == 1
        assert found[0]["employee_id"] == "e1"
        assert found[0]["hours_open"] > 12

    def test_respects_min_hours(self):
        open_map = {"e1": self._open("e1", 5)}
        assert repo.long_open_shifts(open_map, 12.0) == []

    def test_sorted_longest_first(self):
        open_map = {"e1": self._open("e1", 15), "e2": self._open("e2", 30)}
        found = repo.long_open_shifts(open_map, 12.0)
        assert [f["employee_id"] for f in found] == ["e2", "e1"]

    def test_empty_map(self):
        assert repo.long_open_shifts({}, 12.0) == []

    def test_derived_from_sweep_open_map(self, make_employee, make_shift, settings_writer):
        # End-to-end: sweep the recent weeks, then flag the 12h+ ones from its map.
        settings_writer(auto_enabled=False)
        make_employee()
        make_shift(timeutil.to_iso(timeutil.now_local() - timedelta(hours=20)), None)
        _closed, open_map = repo.sweep_and_open_shifts()
        found = repo.long_open_shifts(open_map, 12.0)
        assert [f["employee_id"] for f in found] == ["e1"]

    def test_beyond_scan_window_not_in_map(self, make_employee, make_shift, settings_writer):
        # A shift older than the routine window isn't in the sweep's open map,
        # so it isn't flagged here (by design — routine + alert share 6 weeks).
        settings_writer(auto_enabled=False)
        make_employee()
        make_shift(timeutil.to_iso(timeutil.now_local() - timedelta(weeks=8)), None)
        _closed, open_map = repo.sweep_and_open_shifts()
        assert repo.long_open_shifts(open_map, 12.0) == []


class TestSweepAndOpenShifts:
    def test_returns_open_map_and_closes_stale(self, make_employee, make_shift, settings_writer):
        settings_writer(auto_enabled=True, auto_threshold=24.0)
        make_employee(emp_id="e1")
        make_employee(emp_id="e2", first="Sam", last="Lee")
        make_shift(timeutil.to_iso(timeutil.now_local() - timedelta(hours=30)), None, emp_id="e1")  # stale
        make_shift(timeutil.to_iso(timeutil.now_local() - timedelta(hours=2)), None, emp_id="e2")   # fresh
        closed, open_map = repo.sweep_and_open_shifts()
        assert [c.employee_id for c in closed] == ["e1"]
        assert set(open_map.keys()) == {"e2"}   # e1 got closed, only e2 still open

    def test_no_write_when_nothing_stale(self, data_dir, make_employee, make_shift, settings_writer):
        # With auto-clockout off, an old open shift is left untouched — and the
        # week file must not be rewritten (optimization: only write on change).
        settings_writer(auto_enabled=False)
        make_employee()
        ci = timeutil.now_local() - timedelta(hours=50)
        make_shift(timeutil.to_iso(ci), None)
        ws = timeutil.week_start_for(ci, 6)
        week_file = data_dir / f"{ws.year:04d}" / f"week-{ws.isoformat()}" / "shifts.json"
        before = week_file.read_bytes()
        closed, open_map = repo.sweep_and_open_shifts()
        assert closed == []
        assert "e1" in open_map
        assert week_file.read_bytes() == before  # untouched

    def test_open_map_excludes_voided(self, make_employee, make_shift, settings_writer):
        settings_writer()
        make_employee()
        make_shift(timeutil.to_iso(timeutil.now_local() - timedelta(hours=1)), None, voided=True)
        _closed, open_map = repo.sweep_and_open_shifts()
        assert open_map == {}


# --- Misaligned week folders -------------------------------------------------

class TestMisalignedWeeks:
    def test_clean_when_aligned(self, make_shift, settings_writer):
        settings_writer(week_start_weekday=6)
        make_shift("2026-06-29T09:00:00", "2026-06-29T17:00:00")  # Sunday-start week
        assert repo.find_misaligned_week_folders() == []

    def test_detects_mismatch(self, data_dir, settings_writer):
        settings_writer(week_start_weekday=6)  # Sunday
        # A Monday-dated week folder doesn't match a Sunday scheme.
        bad = data_dir / "2026" / "week-2026-06-29"
        bad.mkdir(parents=True)
        (bad / "shifts.json").write_text("[]")
        assert "2026/week-2026-06-29" in repo.find_misaligned_week_folders()

    def test_ignores_non_week_dirs(self, data_dir, settings_writer):
        settings_writer(week_start_weekday=6)
        (data_dir / "2026" / "notaweek").mkdir(parents=True)
        assert repo.find_misaligned_week_folders() == []


# --- Admin shift edits / voids / overrides -----------------------------------

class TestShiftEdits:
    def test_update_shift_recomputes_hours(self, make_employee, make_shift, settings_writer):
        settings_writer()
        make_employee()
        sid = make_shift("2026-06-29T09:00:00", "2026-06-29T17:00:00")
        ws = date(2026, 6, 28)
        repo.update_shift(ws, sid, "2026-06-29T09:00:00", "2026-06-29T12:00:00")
        s = next(s for s in repo.load_week_shifts(ws) if s.id == sid)
        assert s.hours == 3.0

    def test_update_shift_rejects_negative(self, make_employee, make_shift, settings_writer):
        settings_writer()
        make_employee()
        sid = make_shift("2026-06-29T09:00:00", "2026-06-29T17:00:00")
        with pytest.raises(ValueError):
            repo.update_shift(date(2026, 6, 28), sid,
                              "2026-06-29T09:00:00", "2026-06-29T08:00:00")

    def test_update_shift_reopen(self, make_employee, make_shift, settings_writer):
        settings_writer()
        make_employee()
        sid = make_shift("2026-06-29T09:00:00", "2026-06-29T17:00:00")
        ws = date(2026, 6, 28)
        repo.update_shift(ws, sid, "2026-06-29T09:00:00", None)
        s = next(s for s in repo.load_week_shifts(ws) if s.id == sid)
        assert s.clock_out is None and s.hours is None

    def test_void_and_restore(self, make_employee, make_shift, settings_writer):
        settings_writer()
        make_employee()
        sid = make_shift("2026-06-29T09:00:00", "2026-06-29T17:00:00")
        ws = date(2026, 6, 28)
        repo.set_shift_voided(ws, sid, True)
        assert next(s for s in repo.load_week_shifts(ws) if s.id == sid).voided is True
        repo.set_shift_voided(ws, sid, False)
        assert next(s for s in repo.load_week_shifts(ws) if s.id == sid).voided is False

    def test_edited_mark_is_set_and_never_cleared(self, make_employee, make_shift, settings_writer):
        settings_writer()
        make_employee()
        sid = make_shift("2026-06-29T09:00:00", "2026-06-29T17:00:00")
        ws = date(2026, 6, 28)
        assert next(s for s in repo.load_week_shifts(ws) if s.id == sid).edited is False
        repo.update_shift(ws, sid, "2026-06-29T09:00:00", "2026-06-29T12:00:00", edited=True)
        assert next(s for s in repo.load_week_shifts(ws) if s.id == sid).edited is True
        repo.update_shift(ws, sid, "2026-06-29T09:00:00", "2026-06-29T12:00:00")
        assert next(s for s in repo.load_week_shifts(ws) if s.id == sid).edited is True

    def test_mark_edited_from_audit(self, data_dir, make_employee, make_shift, settings_writer):
        # Shifts edited before shifts kept their own mark: the audit log says.
        settings_writer()
        make_employee()
        a = make_shift("2026-06-29T09:00:00", "2026-06-29T17:00:00")
        b = make_shift("2026-07-07T09:00:00", "2026-07-07T17:00:00")   # the next week
        c = make_shift("2026-06-30T09:00:00", "2026-06-30T17:00:00")   # never edited
        lines = [
            {"ts": "2026-07-01T10:00:00", "action": "shift_edited", "actor": "admin",
             "shift_id": a, "changes": {"clock_out": ["x", "y"]}},
            {"ts": "2026-07-08T10:00:00", "action": "shift_edited", "actor": "admin",
             "shift_id": b, "changes": {"break_override": [None, 0]}},
            {"ts": "2026-07-08T10:00:00", "action": "shift_voided", "actor": "admin",
             "shift_id": c},
        ]
        (data_dir / "audit.log").write_text(
            "\n".join(json.dumps(x) for x in lines) + "\nnot json \"shift_edited\"\n",
            encoding="utf-8")
        assert repo.mark_edited_from_audit() == 2
        edited = {s.id: s.edited for ws in (date(2026, 6, 28), date(2026, 7, 5))
                  for s in repo.load_week_shifts(ws)}
        assert edited == {a: True, b: True, c: False}
        assert repo.mark_edited_from_audit() == 0   # nothing left on the next start

    def test_mark_edited_from_audit_without_a_log(self, data_dir):
        assert repo.mark_edited_from_audit() == 0


class TestBreakOverrides:
    def test_set_and_load(self, make_employee, make_shift, settings_writer):
        settings_writer()
        make_employee()
        sid = make_shift("2026-06-29T09:00:00", "2026-06-29T17:00:00")
        ws = date(2026, 6, 28)
        repo.set_break_override(ws, sid, 0)
        assert repo.load_adjustments(ws)[sid]["minutes"] == 0

    def test_clear_with_none(self, make_employee, make_shift, settings_writer):
        settings_writer()
        make_employee()
        sid = make_shift("2026-06-29T09:00:00", "2026-06-29T17:00:00")
        ws = date(2026, 6, 28)
        repo.set_break_override(ws, sid, 15)
        repo.set_break_override(ws, sid, None)
        assert sid not in repo.load_adjustments(ws)


# --- Settings / admin persistence --------------------------------------------

class TestSettingsPersistence:
    def test_first_run_defaults(self, data_dir):
        admin = repo.load_admin()
        assert admin.password_hash is None
        assert admin.settings.overtime.week_start_weekday == 6

    def test_save_and_load_settings(self, data_dir):
        s = repo.load_settings()
        s.min_wage.rates[0].general = 19.25
        repo.save_settings(s)
        assert repo.load_settings().min_wage.rates[0].general == 19.25

    def test_new_id_is_unique_hex(self):
        ids = {repo.new_id() for _ in range(200)}
        assert len(ids) == 200
        assert all(len(i) == 12 for i in ids)
