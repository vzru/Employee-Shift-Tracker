"""
Shifts whose times were corrected into another week. They stay in the file of
the week they were recorded in, and payroll counts them by their clock-in all
the same (repo.shifts_of_weeks).
"""

from __future__ import annotations

import json
import os
from datetime import date, datetime, timedelta

import pytest

from app import attendance, payroll, repo, schedule, shift_import, shift_records
from tests.api_client import approved, lan, sign_in  # noqa: F401
from tests.test_api_payroll import URL, at, at_main_pc, good
from tests.test_api_schedule import planned
from tests.test_shift_import import HEADER

WEEKS = [date(2026, 11, 1) + timedelta(weeks=k) for k in range(5)]     # Sundays


@pytest.fixture(autouse=True)
def someone(settings_writer, make_employee):
    settings_writer()
    make_employee()


def run(start: date, weeks: int = 1):
    """Jane's payroll for whole weeks."""
    rows = payroll.compute_payroll(datetime(start.year, start.month, start.day),
                                   datetime(start.year, start.month, start.day) + timedelta(weeks=weeks))
    return next(r for r in rows if r.employee_id == "e1")


def hours(start: date, weeks: int = 1) -> float:
    return run(start, weeks).regular_hours


def correct(shift_id: str, filed: date, day: str, start="09:00", end="17:00", override=None):
    shift_records.edit(filed, shift_id, f"{day}T{start}:00", f"{day}T{end}:00", override)


class TestPayroll:
    @pytest.mark.parametrize("day, week", [
        ("2026-11-15", 2), ("2026-11-01", 0), ("2026-11-30", 4)])
    def test_counts_in_the_week_it_was_corrected_to(self, make_shift, day, week):
        make_shift("2026-11-11T09:00:00", "2026-11-11T17:00:00", shift_id="s")
        correct("s", WEEKS[1], day)
        assert [hours(w) for w in WEEKS] == [8.0 if i == week else 0 for i in range(5)]
        assert hours(WEEKS[0], 5) == 8.0        # and once in a period with both
        assert [s.id for s in repo.load_week_shifts(WEEKS[1])] == ["s"]    # still filed there

    def test_seen_however_soon_it_was_corrected(self, data_dir, make_shift):
        make_shift("2026-11-11T09:00:00", "2026-11-11T17:00:00", shift_id="s")
        file = data_dir / "2026/week-2026-11-08/shifts.json"
        os.utime(file, (1_700_000_000,) * 2)        # long ago, so what's in it is remembered
        assert hours(WEEKS[2]) == hours(WEEKS[3]) == 0
        for day, there in (("2026-11-18", (8.0, 0)), ("2026-11-25", (0, 8.0)), ("2026-11-10", (0, 0))):
            correct("s", WEEKS[1], day)
            assert (hours(WEEKS[2]), hours(WEEKS[3])) == there

    def test_its_break_and_overtime(self, settings_writer, make_shift):
        settings_writer(ot_enabled=True, ot_threshold=10.0)
        make_shift("2026-11-09T09:00:00", "2026-11-09T17:00:00", shift_id="s")
        make_shift("2026-11-17T09:00:00", "2026-11-17T17:00:00")
        correct("s", WEEKS[1], "2026-11-16", override=60)
        row = run(WEEKS[2])
        assert (row.regular_hours, row.overtime_hours) == (10.0, 5.0)      # 7 + 8
        assert [d.break_minutes for d in row.shift_details] == [60, 0]

    def test_flags_and_where_to_open_it(self, make_shift):
        make_shift("2026-11-11T09:00:00", "2026-11-11T17:00:00", shift_id="s")
        make_shift("2026-11-24T11:00:00", "2026-11-24T23:00:00")
        correct("s", WEEKS[1], "2026-11-25", "05:00", "07:30")
        row = run(WEEKS[3])
        (flagged,) = row.flagged_shifts
        assert (flagged.shift_id, flagged.week_key) == ("s", WEEKS[1])
        (shown,) = payroll.row_to_dict(row)["flagged_shifts"]
        assert shown["week_start"] == "2026-11-08"      # the web's "Open week"
        assert flagged.reasons[0] == "Under 3h" and len(flagged.reasons) == 2      # and too little rest

    def test_holiday_pay_has_it(self, make_shift):
        make_shift("2026-10-07T09:00:00", "2026-10-07T17:00:00", shift_id="s")
        christmas = date(2026, 12, 25)
        assert payroll.compute_holiday_pay(christmas)[0] == []
        correct("s", date(2026, 10, 4), "2026-12-02")
        (row,) = payroll.compute_holiday_pay(christmas)[0]
        assert row.regular_hours == 8.0

    def test_voided_ones_stay_out(self, make_shift):
        make_shift("2026-11-11T09:00:00", "2026-11-11T17:00:00", shift_id="s")
        correct("s", WEEKS[1], "2026-11-18")
        shift_records.set_voided(WEEKS[1], "s", True)
        assert hours(WEEKS[0], 5) == 0


class TestEnteredAgain:
    """Before payroll found corrected shifts, the way around it was to enter
    the shift again in its right week."""

    @pytest.fixture(autouse=True)
    def corrected(self, someone, make_shift):
        make_shift("2026-11-11T09:00:00", "2026-11-11T17:00:00", shift_id="s")
        correct("s", WEEKS[1], "2026-11-18")

    def test_counts_once(self, make_shift):
        make_shift("2026-11-18T09:00:00", "2026-11-18T17:00:00", role_id="r2", role_title="Host")
        assert (hours(WEEKS[1]), hours(WEEKS[2]), hours(WEEKS[1], 2)) == (0, 8.0, 8.0)
        assert [d.role_title for d in run(WEEKS[1], 2).shift_details] == ["Host"]   # the later entry

    def test_unless_that_one_was_voided(self, make_shift):
        make_shift("2026-11-18T09:00:00", "2026-11-18T17:00:00", voided=True)
        assert hours(WEEKS[2]) == 8.0

    def test_other_times_or_people_are_other_shifts(self, make_employee, make_shift):
        make_employee("e2", "Bo", "Chen")
        make_shift("2026-11-18T18:00:00", "2026-11-18T20:00:00")
        make_shift("2026-11-18T09:00:00", "2026-11-18T17:00:00", emp_id="e2")
        assert hours(WEEKS[2]) == 10.0

    def test_two_in_the_right_week_are_left_to_the_admin(self, make_shift):
        for _ in range(2):
            make_shift("2026-11-18T09:00:00", "2026-11-18T17:00:00")
        assert hours(WEEKS[2]) == 16.0


class TestNotEnteredAgain:
    """Places that would have someone enter a corrected shift a second time."""

    @pytest.fixture(autouse=True)
    def corrected(self, someone, make_shift):
        make_shift("2026-11-04T09:00:00", "2026-11-04T17:00:00", shift_id="s")
        correct("s", WEEKS[0], "2026-11-25")

    def test_it_isnt_a_no_show(self):
        schedule.add_shifts([planned("p", "e1", "2026-11-25T09:00", "2026-11-25T17:00")], 6)
        (item,) = attendance.week_attendance(WEEKS[3])
        assert (item.status, item.worked.id, item.worked_week) == ("on_time", "s", WEEKS[0])

    def test_importing_it_is_a_duplicate(self):
        plan = shift_import.plan_import(HEADER + "Jane Doe,2026-11-25,09:00,17:00,Restaurant,Cook,,0,,20.00,\n")
        assert [r.status for r in plan.rows] == ["duplicate"]


class TestOtherFiles:
    def test_a_damaged_week_doesnt_stop_the_others(self, data_dir, make_shift):
        make_shift("2026-11-11T09:00:00", "2026-11-11T17:00:00")
        for week, text in (("2026-12-06", "[{"), ("2026-12-13", '[{"id": "x"}]'), ("2026-12-20", "5")):
            (data_dir / f"2026/week-{week}").mkdir()
            (data_dir / f"2026/week-{week}/shifts.json").write_text(text)
        assert hours(WEEKS[1]) == 8.0

    def test_folders_of_another_week_start_still_wait_for_the_tool(self, data_dir, make_shift):
        """The admin home says payroll doesn't have them."""
        make_shift("2026-11-11T09:00:00", "2026-11-11T17:00:00", week_start_weekday=0)
        assert repo.find_misaligned_week_folders() == ["2026/week-2026-11-09"]
        assert hours(WEEKS[0], 5) == 0

    def test_only_reads_weeks_it_needs(self, data_dir, make_shift, monkeypatch):
        for week in WEEKS:
            make_shift(f"{week}T09:00:00", f"{week}T17:00:00")
        for file in data_dir.glob("2026/*/shifts.json"):
            os.utime(file, (1_700_000_000,) * 2)
        hours(WEEKS[2])
        read, real = [], repo.storage.read_json
        monkeypatch.setattr(repo.storage, "read_json",
                            lambda path, default: read.append(path.parent.name) or real(path, default))
        assert list(repo.shifts_of_weeks([WEEKS[2]], 6)) == [WEEKS[2]]
        assert read == ["week-2026-11-15"]


def test_the_same_in_the_app_and_on_the_web(lan, make_shift):
    make_shift("2026-11-11T09:00:00", "2026-11-11T17:00:00", shift_id="s")
    correct("s", WEEKS[1], "2026-11-18")
    got = good(sign_in(approved(admin=True)).get(
        URL, params={"start": at("2026-11-15T00:00"), "end": at("2026-11-22T00:00")}))
    assert got["totals"]["total_hours"] == 8.0
    page = at_main_pc().get("/admin/payroll/summary",
                            params={"start": "2026-11-15T00:00", "end": "2026-11-22T00:00"})
    assert "Jane Doe" in page.text
