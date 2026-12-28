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


class TestPrintSummary:
    """The printed sheet: the holiday part of a shift, and the stat pay page."""

    def _summary(self, start=RANGE[0], end=RANGE[1], **kw):
        return payroll.build_summary(payroll.compute_payroll(start, end), start, end, **kw)

    def _html(self, client, start="2026-06-28T00:00", end="2026-07-05T00:00"):
        return client.get(f"/admin/payroll/summary?start={start}&end={end}").text

    def _policy_on(self):
        s = repo.load_settings()
        s.holiday_pay.enabled = True
        repo.save_settings(s)

    def test_holiday_part_shown_under_the_shift(self, admin_client, make_employee, make_shift):
        self._policy_on()
        make_employee()
        make_shift("2026-07-01T16:30:00", "2026-07-02T00:16:00")    # 7.50 on Canada Day, 0.27 after
        make_shift("2026-07-03T09:00:00", "2026-07-03T13:00:00")
        days = self._summary().grid[0].positions[0].weeks[0].days
        assert [(sh.hours, sh.holiday_hours) for d in days for sh in d] == [(7.77, 7.5), (4.0, 0.0)]
        html = self._html(admin_client)
        assert '7.77<span class="hol">7.50 H</span></span>' in html
        assert html.count(" H</span></span>") == 1

    def test_stat_pay_page(self, admin_client, make_employee, make_shift):
        self._policy_on()
        make_employee(rate=20.0, vacation_pay_percent=4.0)
        make_employee(emp_id="e2", first="Sam", last="Lee", rate=10.0)
        make_shift("2026-06-22T09:00:00", "2026-06-22T17:00:00")                  # 8 h: 0.40
        make_shift("2026-06-23T09:00:00", "2026-06-23T13:00:00", emp_id="e2", rate=10.0)
        make_shift("2026-06-29T09:00:00", "2026-06-29T13:00:00")
        s = self._summary()
        sp = s.stat_pay
        assert (sp.holidays, sp.windows) == ([("Canada Day", "Wed Jul 1")], ["May 31 – Jun 27"])
        assert [(ln.name, ln.window_hours, ln.hours, ln.hours_with_vacation, ln.pay) for ln in sp.lines] == [
            ("Jane Doe", [8.0], [0.4], 0.42, 8.32), ("Sam Lee", [4.0], [0.2], 0.21, 2.08)]
        # The same money payroll adds.
        assert sp.total.pay == s.holiday_pay == 10.4 and sp.total.hours == [0.6]
        html = self._html(admin_client)
        page = html[html.index('id="stat-pay"'):]
        assert "Public Holiday (Stat) Pay" in page and "$8.32" in page and "$10.40" in page
        assert "Canada Day stat hrs" in page and "listed on the next page" in html

    def test_hours_show_without_pay_rates(self, admin_client, make_employee, make_shift):
        self._policy_on()
        make_employee(rate=0.0)
        make_shift("2026-06-22T09:00:00", "2026-06-22T17:00:00", rate=0.0)
        [line] = self._summary().stat_pay.lines
        assert (line.hours, line.pay) == ([0.4], 0.0)
        html = self._html(admin_client)
        page = html[html.index('id="stat-pay"'):html.index("<script>")]
        assert ">0.40</td>" in page and "$" not in page
        assert "recorded without a pay rate" in page

    def test_some_hours_without_a_rate(self, settings_writer, make_employee, make_shift):
        settings_writer(holiday_enabled=True)
        make_employee()
        make_shift("2026-06-22T09:00:00", "2026-06-22T17:00:00")
        make_shift("2026-06-23T09:00:00", "2026-06-23T17:00:00", rate=0.0)
        make_shift("2026-06-24T09:00:00", None)
        sp = self._summary().stat_pay
        assert (sp.no_rate, sp.open_shifts) == (["Jane Doe"], ["Jane Doe"])

    def test_two_holidays_with_one_not_eligible(self, settings_writer, make_employee, make_shift):
        settings_writer(holiday_enabled=True)
        make_employee()
        make_employee(emp_id="e2", first="Sam", last="Lee")
        for emp in ("e1", "e2"):
            make_shift("2026-12-14T09:00:00", "2026-12-14T17:00:00", emp_id=emp)
        repo.set_holiday_ineligible(date(2026, 12, 26), {"e2"})
        s = self._summary(date(2026, 12, 20), date(2026, 12, 26))
        sp = s.stat_pay
        assert [n for n, _d in sp.holidays] == ["Christmas Day", "Boxing Day"] and len(sp.windows) == 1
        assert [(ln.name, ln.hours, ln.total_hours) for ln in sp.lines] == [
            ("Jane Doe", [0.4, 0.4], 0.8), ("Sam Lee", [0.4, 0.0], 0.4)]
        assert sp.not_eligible == ["Sam Lee (Boxing Day)"]
        assert sp.total.pay == s.holiday_pay

    def test_split_by_position(self, admin_client, make_employee, make_shift):
        # Two positions at different rates: each has its share, and they add up.
        self._policy_on()
        make_employee(rate=20.0, vacation_pay_percent=4.0)
        make_shift("2026-06-22T09:00:00", "2026-06-22T17:00:00")
        make_shift("2026-06-23T09:00:00", "2026-06-23T13:10:00", rate=30.0, role_id="r2",
                   role_title="Technician", department="Lanes")
        s = self._summary()
        [line] = s.stat_pay.lines
        assert [(p.name, p.window_hours, p.hours, p.pay) for p in line.positions] == [
            ("Technician", [4.17], [0.21], 6.5), ("Cook", [8.0], [0.4], 8.32)]
        assert (line.hours, line.pay) == ([0.61], 14.82) and line.pay == s.holiday_pay
        page = self._html(admin_client).split('id="stat-pay"')[1]
        assert ">Technician</td>" in page and ">Cook</td>" in page and "All positions" in page

    def test_shares_add_up(self):
        assert payroll._shares(1.0, [1, 1, 1]) == [0.33, 0.34, 0.33]
        assert payroll._shares(5.0, [0, 0]) == [5.0, 0.0]
        assert sum(payroll._shares(8.33, [3.1, 0.2, 7.7])) == 8.33

    def test_no_page_without_any(self, admin_client, make_employee, make_shift):
        make_employee()
        make_shift("2026-06-22T09:00:00", "2026-06-22T17:00:00")
        make_shift("2026-07-01T09:00:00", "2026-07-01T17:00:00")
        assert 'id="stat-pay"' not in self._html(admin_client)          # policy off
        self._policy_on()
        assert 'id="stat-pay"' in self._html(admin_client)
        # A week with no holiday; and one with nobody in the 4 weeks before it.
        assert 'id="stat-pay"' not in self._html(admin_client, "2026-07-05T00:00", "2026-07-12T00:00")
        assert self._summary(date(2026, 5, 17), date(2026, 5, 23)).stat_pay is None

    def test_manager_gets_the_hours_only(self, admin_client, make_employee, make_shift):
        self._policy_on()
        make_employee(rate=20.0)
        make_shift("2026-06-22T09:00:00", "2026-06-22T17:00:00")
        s = self._summary(show_pay=False)
        from app.deps import templates
        html = templates.env.get_template("admin_payroll_summary.html").render(
            s=s, show_pay=False, start="", end="")
        page = html[html.index('id="stat-pay"'):html.index("<script>")]
        assert "Public Holiday (Stat) Hours" in page and ">0.40</td>" in page
        assert "$" not in page and "pay rate" not in page
