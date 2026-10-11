"""
Dated minimum wage (general + student), ESA hours-of-rest and eating-period
flags in payroll.
"""

from __future__ import annotations

from datetime import date, datetime

from app import payroll, repo
from app.models import MinWageSettings

WEEK = (date(2026, 6, 28), date(2026, 7, 4))        # Sunday-start pay week
OCT = (date(2026, 9, 27), date(2026, 10, 10))       # two weeks over the Oct 1 increase


def _row(rows, name="Jane Doe"):
    return next(r for r in rows if r.name == name)


def _reasons(row) -> list[str]:
    return [reason for fs in row.flagged_shifts for reason in fs.reasons]


class TestMinWageHistory:
    def test_single_rate_settings_migrate(self):
        old = MinWageSettings.model_validate({"rate": 17.60})
        assert [(r.effective, r.general, r.student) for r in old.rates] == [
            ("2025-10-01", 17.60, 16.60), ("2026-10-01", 17.95, 16.90)]
        # A rate already at/above the newest Ontario rate is kept on its own.
        custom = MinWageSettings.model_validate({"rate": 18.50})
        assert [(r.effective, r.general) for r in custom.rates] == [("2025-10-01", 18.50)]

    def test_rate_on_date(self):
        mw = MinWageSettings()
        assert mw.rate_on(date(2020, 1, 1)) == 17.60          # earliest covers older dates
        assert mw.rate_on(date(2026, 9, 30)) == 17.60
        assert mw.rate_on(date(2026, 10, 1)) == 17.95
        assert mw.rate_on(date(2026, 10, 1), student=True) == 16.90

    def test_shift_checked_against_rate_on_its_day(self, settings_writer, make_employee, make_shift):
        settings_writer(break_enabled=True)
        make_employee(rate=17.60)
        make_shift("2026-09-30T10:00:00", "2026-09-30T14:00:00", rate=17.60)   # before the increase
        make_shift("2026-10-02T10:00:00", "2026-10-02T14:00:00", rate=17.60)   # after
        row = _row(payroll.compute_payroll(*OCT))
        assert row.below_min_wage_count == 1
        [fs] = row.flagged_shifts
        assert fs.clock_in.startswith("2026-10-02")
        assert fs.reasons == ["Below min wage ($17.95)"]

    def test_rules_text_quotes_rate_at_range_end(self, settings_writer):
        settings_writer()
        s = payroll.build_summary([], *OCT)
        assert "minimum wage $17.95 (student $16.90)" in s.rules
        assert "minimum wage $17.60" in payroll.build_summary([], *WEEK).rules


class TestStudentWage:
    def test_student_rate_not_flagged_for_student(self, settings_writer, make_employee, make_shift):
        settings_writer(break_enabled=True)
        make_employee(rate=16.90, student=True)
        make_employee(emp_id="e2", first="Sam", last="Lee", rate=16.90)
        make_shift("2026-10-05T10:00:00", "2026-10-05T14:00:00", rate=16.90)
        make_shift("2026-10-05T10:00:00", "2026-10-05T14:00:00", emp_id="e2", rate=16.90)
        rows = payroll.compute_payroll(*OCT)
        assert not _row(rows).below_min_wage
        assert _row(rows, "Sam Lee").below_min_wage

    def test_student_over_28h_flagged(self, settings_writer, make_employee, make_shift):
        settings_writer(break_enabled=True)
        make_employee(rate=16.90, student=True)
        for day in range(4, 9):                               # Sun Oct 4 .. Thu Oct 8, 6h paid each
            make_shift(f"2026-10-0{day}T10:00:00", f"2026-10-0{day}T16:30:00", rate=16.90)
        row = _row(payroll.compute_payroll(*OCT))
        assert row.student_over_hours_weeks == ["Oct 4"]      # 30 h paid
        s = payroll.build_summary(payroll.compute_payroll(*OCT), *OCT)
        assert any("(student) worked over 28h" in a and "Oct 4" in a for a in s.attention)

    def test_student_paid_general_rate_not_flagged_over_28h(self, settings_writer, make_employee, make_shift):
        settings_writer(break_enabled=True)
        make_employee(rate=18.00, student=True)
        for day in range(4, 9):
            make_shift(f"2026-10-0{day}T10:00:00", f"2026-10-0{day}T16:30:00", rate=18.00)
        assert _row(payroll.compute_payroll(*OCT)).student_over_hours_weeks == []


class TestRestPeriods:
    def test_normal_week_not_flagged(self, settings_writer, make_employee, make_shift):
        settings_writer(break_enabled=True)
        make_employee()
        for day in range(29, 31):
            make_shift(f"2026-06-{day}T09:00:00", f"2026-06-{day}T17:00:00")
        for day in range(1, 4):
            make_shift(f"2026-07-0{day}T09:00:00", f"2026-07-0{day}T17:00:00")
        assert _row(payroll.compute_payroll(*WEEK)).flagged_shifts == []

    def test_split_shift_not_flagged(self, settings_writer, make_employee, make_shift):
        settings_writer(break_enabled=True)
        make_employee()
        make_shift("2026-06-29T10:00:00", "2026-06-29T15:00:00")
        make_shift("2026-06-29T17:00:00", "2026-06-29T19:30:00")   # 2h gap, 7.5h total
        assert not any("off" in r for r in _reasons(_row(payroll.compute_payroll(*WEEK))))

    def test_under_8h_between_shifts(self, settings_writer, make_employee, make_shift):
        settings_writer(break_enabled=True)
        make_employee()
        make_shift("2026-06-29T14:00:00", "2026-06-29T23:00:00")
        make_shift("2026-06-30T05:00:00", "2026-06-30T12:00:00")   # 6h gap, 16h total
        row = _row(payroll.compute_payroll(*WEEK))
        assert row.rest_period_count == 1
        [fs] = row.flagged_shifts
        assert fs.clock_in == "2026-06-30T05:00:00"
        assert "Only 6.0h off since the previous shift (8h required)" in fs.reasons

    def test_no_11h_off_in_a_day(self, settings_writer, make_employee, make_shift):
        settings_writer(break_enabled=True)
        make_employee()
        make_shift("2026-06-29T06:00:00", "2026-06-29T14:00:00")
        make_shift("2026-06-29T20:00:00", "2026-06-30T02:00:00")
        make_shift("2026-06-30T08:00:00", "2026-06-30T16:00:00")
        make_shift("2026-06-30T22:00:00", "2026-07-01T04:00:00")
        reasons = _reasons(_row(payroll.compute_payroll(*WEEK)))
        assert "No 11h off in a row on Tue Jun 30" in reasons

    def test_no_24h_off_in_week(self, settings_writer, make_employee, make_shift):
        settings_writer(break_enabled=True)
        make_employee()
        # Every day for three weeks, 10 AM - 8 PM: never more than 14h off.
        for d in range(21):
            day = date(2026, 6, 21).toordinal() + d
            iso = date.fromordinal(day).isoformat()
            make_shift(f"{iso}T10:00:00", f"{iso}T20:00:00")
        reasons = _reasons(_row(payroll.compute_payroll(*WEEK)))
        assert any(r.startswith("No 24h off in the week of Sun Jun 28") for r in reasons)

    def test_unfinished_next_week_doesnt_count_as_rest(self, settings_writer, make_employee,
                                                        make_shift, monkeypatch):
        settings_writer(break_enabled=True)
        make_employee()
        monkeypatch.setattr(payroll, "now_local", lambda: datetime(2026, 7, 5, 9, 0))
        for d in range(21):                                        # Jun 21 .. Jul 4 worked daily
            day = date.fromordinal(date(2026, 6, 14).toordinal() + d).isoformat()
            if day <= "2026-07-04":
                make_shift(f"{day}T10:00:00", f"{day}T20:00:00")
        reasons = _reasons(_row(payroll.compute_payroll(*WEEK)))
        assert any(r.startswith("No 24h off in the week of Sun Jun 28") for r in reasons)

    def test_48h_over_two_weeks_satisfies_weekly_rest(self, settings_writer, make_employee, make_shift):
        settings_writer(break_enabled=True)
        make_employee()
        # Week of Jun 28 worked daily; the week before ends with 3 days off.
        for d in range(28, 31):
            make_shift(f"2026-06-{d}T10:00:00", f"2026-06-{d}T20:00:00")
        for d in range(1, 5):
            make_shift(f"2026-07-0{d}T10:00:00", f"2026-07-0{d}T20:00:00")
        make_shift("2026-06-24T10:00:00", "2026-06-24T20:00:00")   # then Thu-Sat off
        reasons = _reasons(_row(payroll.compute_payroll(*WEEK)))
        assert not any(r.startswith("No 24h off") for r in reasons)


class TestEatingPeriod:
    def test_over_5h_without_break_flagged(self, settings_writer, make_employee, make_shift):
        settings_writer()                                          # break deduction off
        make_employee()
        make_shift("2026-06-29T10:00:00", "2026-06-29T15:05:00")   # within the 10-min grace
        make_shift("2026-06-30T10:00:00", "2026-06-30T15:30:00")
        row = _row(payroll.compute_payroll(*WEEK))
        assert row.eating_period_count == 1
        assert row.flagged_shifts[0].clock_in == "2026-06-30T10:00:00"
        assert "Over 5h, no eating period recorded" in row.flagged_shifts[0].reasons

    def test_break_deduction_counts_as_eating_period(self, settings_writer, make_employee, make_shift):
        settings_writer(break_enabled=True, break_trigger=5.0)
        make_employee()
        make_shift("2026-06-30T10:00:00", "2026-06-30T15:30:00")
        assert _row(payroll.compute_payroll(*WEEK)).eating_period_count == 0


class TestRoutes:
    def test_employee_student_flag_saved(self, admin_client):
        r = admin_client.post("/admin/employees/add", data={
            "first_name": "Kid", "last_name": "Worker", "student": "on",
            "roles_json": '[{"title": "Cook", "department": "Restaurant", "hourly_rate": 16.9}]',
        })
        assert "ok=" in r.headers["location"]
        [e] = repo.load_employees()
        assert e.student is True
        page = admin_client.get("/admin/employees").text
        assert "Student" in page and "min)</span>" not in page    # 16.90 is the student minimum

    def test_settings_reject_duplicate_min_wage_dates(self, admin_client):
        r = admin_client.post("/admin/settings", data={
            "min_wage_effective": ["2026-10-01", "2026-10-01"],
            "min_wage_general": ["17.95", "18.00"], "min_wage_student": ["16.90", "17.00"],
        })
        assert "err=Minimum+wage" in r.headers["location"]

    def test_settings_page_shows_rates(self, admin_client):
        page = admin_client.get("/admin/settings").text
        assert '"effective": "2026-10-01"' in page and '"general": "17.95"' in page
