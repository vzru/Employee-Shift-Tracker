"""
Public holiday policy (Settings.holiday_pay): premium pay for hours worked on
a holiday (kept out of overtime), public holiday pay for every eligible
employee in the period containing the holiday, eligibility exceptions, and
how it shows up in exports. Also: a $0 rate isn't "below minimum wage".
"""

from __future__ import annotations

from datetime import date

from app import payroll, repo

RANGE = (date(2026, 6, 28), date(2026, 7, 4))   # Sunday-start week holding Canada Day (Wed Jul 1)


def _row(rows, name="Jane Doe"):
    return next(r for r in rows if r.name == name)


class TestPremiumHours:
    def test_hours_on_holiday_paid_at_premium(self, settings_writer, make_employee, make_shift):
        settings_writer(holiday_enabled=True)
        make_employee(rate=20.0)
        make_shift("2026-07-01T09:00:00", "2026-07-01T17:00:00")
        r = _row(payroll.compute_payroll(*RANGE))
        assert (r.regular_hours, r.premium_hours, r.premium_pay) == (0.0, 8.0, 240.0)
        assert r.total_pay == 240.0

    def test_only_the_part_on_the_holiday_is_premium(self, settings_writer, make_employee, make_shift):
        settings_writer(holiday_enabled=True)
        make_employee(rate=20.0)
        make_shift("2026-06-30T22:00:00", "2026-07-01T02:00:00")    # 2h before midnight, 2h on Canada Day
        r = _row(payroll.compute_payroll(*RANGE))
        assert (r.regular_hours, r.premium_hours) == (2.0, 2.0)
        assert r.total_pay == 2 * 20 + 2 * 30
        [d] = r.shift_details
        assert d.holiday_hours == 2.0

    def test_premium_hours_not_counted_for_overtime(self, settings_writer, make_employee, make_shift):
        # ESA guide: premium-paid holiday hours are left out of the overtime count.
        settings_writer(holiday_enabled=True, ot_enabled=True, ot_threshold=10.0)
        make_employee(rate=20.0)
        make_shift("2026-06-29T09:00:00", "2026-06-29T17:00:00")    # 8h
        make_shift("2026-07-01T09:00:00", "2026-07-01T17:00:00")    # 8h on Canada Day
        r = _row(payroll.compute_payroll(*RANGE))
        assert (r.regular_hours, r.overtime_hours, r.premium_hours) == (8.0, 0.0, 8.0)

    def test_policy_off_pays_holiday_hours_normally(self, settings_writer, make_employee, make_shift):
        settings_writer(holiday_enabled=False)
        make_employee(rate=20.0)
        make_shift("2026-07-01T09:00:00", "2026-07-01T17:00:00")
        r = _row(payroll.compute_payroll(*RANGE))
        assert (r.regular_hours, r.premium_hours, r.holiday_pay, r.total_pay) == (8.0, 0.0, 0.0, 160.0)


class TestHolidayPayInPayroll:
    def test_holiday_pay_added_even_without_shifts_that_week(self, settings_writer, make_employee, make_shift):
        settings_writer(holiday_enabled=True)
        make_employee(rate=20.0, vacation_pay_percent=4.0)
        make_shift("2026-06-15T09:00:00", "2026-06-15T17:00:00")    # in Canada Day's 4-week window
        rows = payroll.compute_payroll(*RANGE)
        r = _row(rows)
        assert r.holiday_pay == 8.32                                 # (160 + 6.40) / 20
        assert r.holiday_details == [("Canada Day", date(2026, 7, 1), 8.32)]
        assert r.has_activity                                        # listed although no shifts this week
        csv_text = payroll.to_csv(rows, *RANGE)
        assert "Public Holiday Pay" in csv_text and "Jane Doe" in csv_text
        assert "Public holiday: Canada Day" in csv_text

    def test_vacation_on_holiday_pay(self, settings_writer, make_employee, make_shift):
        settings_writer(holiday_enabled=True)
        make_employee(rate=20.0, vacation_pay_percent=4.0)
        make_shift("2026-06-15T09:00:00", "2026-06-15T17:00:00")
        make_shift("2026-06-29T09:00:00", "2026-06-29T17:00:00")
        r = _row(payroll.compute_payroll(*RANGE))
        assert r.total_pay == 168.32                                 # 160 + 8.32 holiday pay
        assert r.vacation_pay == 6.73                                # 4% of all of it

    def test_ineligible_gets_no_holiday_pay(self, settings_writer, make_employee, make_shift):
        settings_writer(holiday_enabled=True)
        make_employee(rate=20.0)
        make_shift("2026-06-15T09:00:00", "2026-06-15T17:00:00")
        repo.set_holiday_ineligible(date(2026, 7, 1), {"e1"})
        r = _row(payroll.compute_payroll(*RANGE))
        assert (r.holiday_pay, r.holiday_details) == (0.0, [])

    def test_earlier_holiday_premium_left_out_of_regular_wages(self, settings_writer, make_employee, make_shift):
        settings_writer(holiday_enabled=True)
        make_employee(rate=20.0, vacation_pay_percent=4.0)
        # New Year's Day 2027: window Nov 29 .. Dec 27 2026 holds Christmas.
        make_shift("2026-12-18T09:00:00", "2026-12-18T17:00:00")     # 8h regular
        make_shift("2026-12-25T09:00:00", "2026-12-25T17:00:00")     # 8h on Christmas at premium
        [h] = payroll.compute_holiday_pay(date(2027, 1, 1))[0]
        assert h.regular_wages == 160.0                              # Christmas hours excluded
        # Vacation is on all window wages: 160 + 240 premium + the holiday pay
        # for BOTH Christmas and Boxing Day, which also fall in the window.
        [xmas] = payroll.compute_holiday_pay(date(2026, 12, 25))[0]
        [boxing] = payroll.compute_holiday_pay(date(2026, 12, 26))[0]
        assert h.vacation_pay == round(0.04 * (160 + 240 + xmas.holiday_pay + boxing.holiday_pay), 2)


class TestMinimumWageFlag:
    def test_zero_rate_is_not_below_minimum(self, settings_writer, make_employee, make_shift):
        settings_writer()
        make_employee(rate=0.0)
        make_employee(emp_id="e2", first="Sam", last="Lee", rate=15.0)
        # The flag comes from shifts actually paid in the range.
        make_shift("2026-06-29T09:00:00", "2026-06-29T13:00:00", rate=0.0)
        make_shift("2026-06-29T09:00:00", "2026-06-29T13:00:00", emp_id="e2", rate=15.0)
        rows = payroll.compute_payroll(*RANGE)
        assert not _row(rows).below_min_wage
        assert _row(rows, "Sam Lee").below_min_wage


class TestHolidayRoutes:
    def test_eligibility_saved_and_used(self, admin_client, make_employee, make_shift):
        s = repo.load_settings()
        s.holiday_pay.enabled = True
        repo.save_settings(s)
        make_employee(rate=20.0)
        make_employee(emp_id="e2", first="Sam", last="Lee", rate=20.0)
        make_shift("2026-06-15T09:00:00", "2026-06-15T17:00:00")
        make_shift("2026-06-16T09:00:00", "2026-06-16T17:00:00", emp_id="e2")
        r = admin_client.get("/admin/holiday?holiday=2026-07-01")
        assert "Save eligibility" in r.text
        r = admin_client.post("/admin/holiday/eligibility", data={
            "holiday": "2026-07-01", "employee_ids": ["e1", "e2"], "eligible": ["e1"]})
        assert "Eligibility+saved" in r.headers["location"]
        assert repo.load_holiday_ineligible(date(2026, 7, 1)) == {"e2"}
        rows = payroll.compute_payroll(*RANGE)
        assert _row(rows).holiday_pay > 0 and _row(rows, "Sam Lee").holiday_pay == 0

    def test_payroll_page_shows_holiday(self, admin_client, make_employee, make_shift):
        s = repo.load_settings()
        s.holiday_pay.enabled = True
        repo.save_settings(s)
        make_employee(rate=20.0)
        make_shift("2026-07-01T09:00:00", "2026-07-01T17:00:00")
        r = admin_client.get("/admin/payroll?start=2026-06-28T00:00&end=2026-07-05T00:00")
        assert "Public holiday in this period" in r.text and "Canada Day" in r.text
        assert "Review eligibility" in r.text
        r = admin_client.get("/admin/payroll/summary?start=2026-06-28T00:00&end=2026-07-05T00:00")
        assert "Public holiday:" in r.text

    def test_settings_save_holiday_policy(self, admin_client):
        admin_client.post("/admin/settings", data={"holiday_enabled": "on", "holiday_premium_multiplier": "2"})
        hp = repo.load_settings().holiday_pay
        assert (hp.enabled, hp.premium_multiplier) == (True, 2.0)
        admin_client.post("/admin/settings", data={})
        assert repo.load_settings().holiday_pay.enabled is False
