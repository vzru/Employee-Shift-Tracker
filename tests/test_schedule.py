"""Shift scheduling domain (app/schedule.py): storage, series, publishing,
copy forward, templates, and the week analysis (conflicts, ESA warnings, cost)."""

from __future__ import annotations

from datetime import date, datetime, timedelta

import pytest

from app import repo, schedule
from app.models import ScheduledShift

WEEK = date(2026, 11, 8)        # a Sunday (the default week start)
WSW = 6


def _shift(start: str, end: str, emp: str | None = "e1", sid: str | None = None,
           dept="Restaurant", title="Cook", brk=0, series=None) -> ScheduledShift:
    return ScheduledShift(id=sid or repo.new_id(), employee_id=emp, department=dept,
                          role_title=title, start=start, end=end, break_minutes=brk,
                          series_id=series)


@pytest.fixture
def setup(settings_writer, make_employee):
    settings_writer(ot_enabled=True)
    make_employee(emp_id="e1", first="Ana", last="Ruiz", rate=20.0)
    make_employee(emp_id="e2", first="Ben", last="Ode", rate=18.0)


class TestHelpers:
    def test_build_times_overnight(self):
        s, e = schedule.build_times(date(2026, 11, 13), "16:00", "01:00")
        assert s == datetime(2026, 11, 13, 16) and e == datetime(2026, 11, 14, 1)

    def test_short_time(self):
        assert schedule.short_time(datetime(2026, 1, 1, 16)) == "4p"
        assert schedule.short_time(datetime(2026, 1, 1, 0, 30)) == "12:30a"


class TestStorage:
    def test_files_by_start_week_and_moves(self, setup):
        sh = _shift("2026-11-14T23:00:00", "2026-11-15T03:00:00", sid="a")
        schedule.add_shifts([sh], WSW)
        assert [s.id for s in schedule.load_week(WEEK).shifts] == ["a"]
        moved = sh.model_copy(update={"start": "2026-11-15T23:00:00", "end": "2026-11-16T03:00:00"})
        schedule.replace_shift(WEEK, moved, WSW)
        assert schedule.load_week(WEEK).shifts == []
        assert schedule.find_shift(WEEK + timedelta(weeks=1), "a").start == "2026-11-15T23:00:00"

    def test_series_from(self, setup):
        shifts = [_shift(f"2026-11-{9 + 7 * k:02d}T09:00:00", f"2026-11-{9 + 7 * k:02d}T12:00:00",
                         series="S") for k in range(3)]
        schedule.add_shifts(shifts, WSW)
        found = schedule.series_from("S", datetime(2026, 11, 16, 9), WSW)
        assert [s.id for _, s in found] == [shifts[1].id, shifts[2].id]


class TestPublishing:
    def test_publish_changes_unpublish(self, setup):
        schedule.add_shifts([_shift("2026-11-09T09:00:00", "2026-11-09T13:00:00", sid="a")], WSW)
        assert schedule.week_status(schedule.load_week(WEEK)) == "draft"
        schedule.publish(WEEK)
        assert schedule.week_status(schedule.load_week(WEEK)) == "published"

        schedule.add_shifts([_shift("2026-11-10T09:00:00", "2026-11-10T13:00:00", sid="b")], WSW)
        schedule.remove_shifts(WEEK, {"a"})
        week = schedule.load_week(WEEK)
        assert schedule.changes_since_published(week) == ({"b"}, 1)
        assert schedule.week_status(week) == "changed"
        # The kiosk still sees the published copy.
        assert [s.id for s in schedule.published_on(date(2026, 11, 9), WSW)] == ["a"]

        schedule.unpublish(WEEK)
        week = schedule.load_week(WEEK)
        assert week.published_shifts is None and [s.id for s in week.shifts] == ["b"]


class TestCopyAndTemplates:
    def test_copy_forward_keeps_or_opens(self, setup):
        schedule.add_shifts([_shift("2026-11-09T09:00:00", "2026-11-09T13:00:00")], WSW)
        report = schedule.copy_week_forward(WEEK, 2, True, "skip", repo.load_employees())
        assert report.created == 2 and len(report.weeks) == 2
        nxt = schedule.load_week(WEEK + timedelta(weeks=1)).shifts
        assert nxt[0].employee_id == "e1" and nxt[0].start == "2026-11-16T09:00:00"

        # Second run: those weeks now have shifts and are skipped.
        report = schedule.copy_week_forward(WEEK, 2, True, "skip", repo.load_employees())
        assert report.created == 0 and len(report.skipped_weeks) == 2

        report = schedule.copy_week_forward(WEEK, 1, False, "replace", repo.load_employees())
        assert [s.employee_id for s in schedule.load_week(WEEK + timedelta(weeks=1)).shifts] == [None]

    def test_copy_opens_shift_when_role_not_held(self, setup):
        schedule.add_shifts([_shift("2026-11-09T09:00:00", "2026-11-09T13:00:00", title="Bartender")], WSW)
        report = schedule.copy_week_forward(WEEK, 1, True, "skip", repo.load_employees())
        assert report.opened == 1
        assert schedule.load_week(WEEK + timedelta(weeks=1)).shifts[0].employee_id is None

    def test_template_every_second_week(self, setup):
        schedule.add_shifts([_shift("2026-11-13T16:00:00", "2026-11-14T01:00:00", brk=30)], WSW)
        t = schedule.save_template_from_week("Regular", WEEK, keep_employees=False)
        assert t.shifts[0].day == 5 and t.shifts[0].end == "01:00" and t.shifts[0].employee_id is None
        assert schedule.get_template(t.id).name == "Regular"

        target = WEEK + timedelta(weeks=1)
        report = schedule.apply_template(t, target, 3, 2, True, "skip", repo.load_employees())
        assert report.weeks == [target, target + timedelta(weeks=2), target + timedelta(weeks=4)]
        s = schedule.load_week(target).shifts[0]
        assert (s.start, s.end, s.break_minutes) == ("2026-11-20T16:00:00", "2026-11-21T01:00:00", 30)
        assert schedule.load_week(target + timedelta(weeks=1)).shifts == []

        schedule.delete_template(t.id)
        assert schedule.load_templates() == []


class TestAnalysis:
    def test_overlap_and_role_conflicts_block(self, setup):
        schedule.add_shifts([
            _shift("2026-11-09T09:00:00", "2026-11-09T14:00:00", brk=30),
            _shift("2026-11-09T13:00:00", "2026-11-09T17:00:00"),
            _shift("2026-11-10T09:00:00", "2026-11-10T12:00:00", title="Bartender"),
        ], WSW)
        wp = schedule.analyze_week(WEEK)
        assert wp.blocking_count == 3
        assert any("Overlaps" in t for p in wp.shifts for t in p.blocking)
        assert any("doesn't hold" in t for p in wp.shifts for t in p.blocking)

    def test_overtime_and_cost(self, setup):
        # Five 9.2h shifts (no break) = 46h: 2h over 44 at 1.5x.
        days = [9, 10, 11, 12, 13]
        schedule.add_shifts([_shift(f"2026-11-{d}T08:00:00", f"2026-11-{d}T17:12:00")
                             for d in days], WSW)
        wp = schedule.analyze_week(WEEK)
        assert wp.overtime_hours == pytest.approx(2.0)
        assert wp.rows[0].overtime_hours == pytest.approx(2.0)
        assert wp.cost == pytest.approx(44 * 20 + 2 * 20 * 1.5)
        assert "2.0h overtime" in wp.shifts[-1].warnings

    def test_esa_warnings_and_notes(self, setup):
        schedule.add_shifts([
            _shift("2026-11-09T09:00:00", "2026-11-09T15:00:00"),          # >5h, no break
            _shift("2026-11-10T14:00:00", "2026-11-10T23:00:00", brk=30),
            _shift("2026-11-11T05:00:00", "2026-11-11T12:00:00", brk=30),  # 6h off, 16h total
            _shift("2026-11-12T08:00:00", "2026-11-12T10:00:00"),          # under 3h
        ], WSW)
        wp = schedule.analyze_week(WEEK)
        first, second, third, fourth = wp.shifts
        assert "Over 5h with no eating period planned" in first.warnings
        assert not second.warnings
        assert "Only 6.0h off since the previous shift (8h required)" in third.warnings
        assert any("three-hour" in n for n in fourth.notes)

    def test_student_over_28(self, settings_writer, make_employee):
        settings_writer()
        make_employee(emp_id="s1", first="Sky", last="Lu", student=True, rate=17.0)
        schedule.add_shifts([_shift(f"2026-11-{d}T09:00:00", f"2026-11-{d}T15:00:00", emp="s1", brk=30)
                             for d in (9, 10, 11, 12, 13, 14)], WSW)   # 6 x 5.5h = 33h
        wp = schedule.analyze_week(WEEK)
        assert any("over 28h" in w for w in wp.rows[0].warnings)

    def test_open_shift_priced_at_lowest_rate(self, setup):
        schedule.add_shifts([_shift("2026-11-09T09:00:00", "2026-11-09T13:00:00", emp=None)], WSW)
        wp = schedule.analyze_week(WEEK)
        assert wp.open_shifts[0].rate == 18.0 and wp.cost == pytest.approx(72.0)

    def test_holiday_premium(self, settings_writer, make_employee):
        settings_writer(holiday_enabled=True)
        make_employee(emp_id="e1", rate=20.0)
        ws = date(2026, 12, 20)
        schedule.add_shifts([_shift("2026-12-25T10:00:00", "2026-12-25T14:00:00")], WSW)
        wp = schedule.analyze_week(ws)
        p = wp.shifts[0]
        assert p.holiday_hours == pytest.approx(4.0)
        assert p.cost == pytest.approx(4 * 20 * 1.5)
        assert any("Christmas" in n for n in p.notes)
        assert wp.days[5].holiday == "Christmas Day"

    def test_rows_include_unscheduled_active_staff(self, setup):
        wp = schedule.analyze_week(WEEK)
        assert [r.employee.id for r in wp.rows] == ["e1", "e2"]
        assert wp.status == "empty" and wp.hours == 0
