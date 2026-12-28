"""
Payroll engine tests: break rules, weekly overtime with chronological
allocation across rates, vacation pay, compliance flags, holiday pay, and the
range/voided/open filters.
"""

from __future__ import annotations

from datetime import date, datetime

from app import payroll

RANGE = (date(2026, 6, 28), date(2026, 7, 4))  # one Sunday-start work week


def _row(rows, name="Jane Doe"):
    return next(r for r in rows if r.name == name)


class TestBasics:
    def test_single_shift_no_rules(self, make_employee, make_shift, settings_writer):
        settings_writer()
        make_employee(rate=20.0)
        make_shift("2026-06-29T09:00:00", "2026-06-29T17:00:00")  # 8h
        r = _row(payroll.compute_payroll(*RANGE))
        assert r.regular_hours == 8.0
        assert r.regular_pay == 160.0
        assert r.overtime_pay == 0.0
        assert r.total_pay == 160.0

    def test_open_shift_excluded_but_flagged(self, make_employee, make_shift, settings_writer):
        settings_writer()
        make_employee()
        make_shift("2026-06-29T09:00:00", None)
        r = _row(payroll.compute_payroll(*RANGE))
        assert r.total_pay == 0.0
        assert r.open_shift_count == 1

    def test_voided_shift_fully_ignored(self, make_employee, make_shift, settings_writer):
        settings_writer()
        make_employee()
        make_shift("2026-06-29T09:00:00", "2026-06-29T17:00:00", voided=True)
        r = _row(payroll.compute_payroll(*RANGE))
        assert r.total_pay == 0.0
        assert r.short_shift_count == 0

    def test_range_filters_by_clock_in_date(self, make_employee, make_shift, settings_writer):
        settings_writer()
        make_employee(rate=20.0)
        make_shift("2026-06-27T09:00:00", "2026-06-27T17:00:00")  # day before range
        make_shift("2026-06-28T09:00:00", "2026-06-28T17:00:00")  # first day of range
        r = _row(payroll.compute_payroll(*RANGE))
        assert r.regular_hours == 8.0

    def test_money_is_exact_cents(self, make_employee, make_shift, settings_writer):
        # 3 x (0.1h at $19.99) — float summing would drift; Decimal must not.
        settings_writer()
        make_employee(rate=19.99)
        for day in (29, 30, 1):
            month = 6 if day > 20 else 7
            make_shift(f"2026-{month:02d}-{day:02d}T09:00:00",
                       f"2026-{month:02d}-{day:02d}T09:06:00", rate=19.99)
        r = _row(payroll.compute_payroll(*RANGE))
        assert r.total_pay == 6.0  # 0.3h * 19.99 = 5.997 -> 6.00


class TestBreakRules:
    def test_break_deducted_over_trigger(self, make_employee, make_shift, settings_writer):
        settings_writer(break_enabled=True, break_minutes=30, break_trigger=5.0)
        make_employee(rate=20.0)
        make_shift("2026-06-29T09:00:00", "2026-06-29T17:00:00")  # 8h > 5h trigger
        r = _row(payroll.compute_payroll(*RANGE))
        assert r.regular_hours == 7.5
        assert r.regular_pay == 150.0

    def test_no_break_under_trigger(self, make_employee, make_shift, settings_writer):
        settings_writer(break_enabled=True)
        make_employee(rate=20.0)
        make_shift("2026-06-29T09:00:00", "2026-06-29T13:00:00")  # 4h < 5h trigger
        r = _row(payroll.compute_payroll(*RANGE))
        assert r.regular_hours == 4.0

    def test_override_wins(self, data_dir, make_employee, make_shift, settings_writer):
        import json
        settings_writer(break_enabled=True, break_minutes=30, break_trigger=5.0)
        make_employee(rate=20.0)
        sid = make_shift("2026-06-29T09:00:00", "2026-06-29T17:00:00")
        week_dir = data_dir / "2026" / "week-2026-06-28"
        (week_dir / "adjustments.json").write_text(json.dumps({sid: {"minutes": 0}}))
        r = _row(payroll.compute_payroll(*RANGE))
        assert r.regular_hours == 8.0  # override says no break was taken


class TestOvertime:
    def test_shift_straddling_threshold_splits(self, make_employee, make_shift, settings_writer):
        settings_writer(ot_enabled=True, ot_threshold=44.0, ot_multiplier=1.5)
        make_employee(rate=20.0)
        # 5 x 8h = 40h regular, then a 6h shift: 4h regular + 2h OT.
        for day in (28, 29, 30):
            make_shift(f"2026-06-{day}T08:00:00", f"2026-06-{day}T16:00:00")
        for day in (1, 2):
            make_shift(f"2026-07-{day:02d}T08:00:00", f"2026-07-{day:02d}T16:00:00")
        make_shift("2026-07-03T08:00:00", "2026-07-03T14:00:00")
        r = _row(payroll.compute_payroll(*RANGE))
        assert r.regular_hours == 44.0
        assert r.overtime_hours == 2.0
        assert r.regular_pay == 880.0
        assert r.overtime_pay == 60.0   # 2h * $20 * 1.5

    def test_ot_priced_at_rate_actually_worked(self, make_employee, make_shift, settings_writer):
        # Chronological allocation: the LATER (higher-rate) shift is the OT one.
        settings_writer(ot_enabled=True, ot_threshold=10.0)
        make_employee(roles=[
            {"id": "r1", "title": "Cook", "department": "Restaurant", "hourly_rate": 20.0},
            {"id": "r2", "title": "Manager", "department": "Bowling", "hourly_rate": 30.0},
        ])
        make_shift("2026-06-29T08:00:00", "2026-06-29T18:00:00", rate=20.0)  # 10h -> all regular
        make_shift("2026-06-30T08:00:00", "2026-06-30T12:00:00", rate=30.0,
                   role_id="r2", role_title="Manager", department="Bowling")  # 4h -> all OT
        r = _row(payroll.compute_payroll(*RANGE))
        assert r.regular_pay == 200.0          # 10h * $20
        assert r.overtime_pay == 180.0         # 4h * $30 * 1.5
        assert r.overtime_hours == 4.0

    def test_ot_disabled(self, make_employee, make_shift, settings_writer):
        settings_writer(ot_enabled=False)
        make_employee(rate=20.0)
        for day in range(28, 31):
            make_shift(f"2026-06-{day}T00:00:00", f"2026-06-{day}T20:00:00")  # 60h total
        r = _row(payroll.compute_payroll(*RANGE))
        assert r.overtime_hours == 0.0
        assert r.regular_hours == 60.0


class TestVacationAndFlags:
    def test_vacation_pay_percent(self, make_employee, make_shift, settings_writer):
        settings_writer()
        make_employee(rate=20.0, vacation_pay_percent=4.0)
        make_shift("2026-06-29T09:00:00", "2026-06-29T17:00:00")  # $160
        r = _row(payroll.compute_payroll(*RANGE))
        assert r.vacation_pay == 6.40          # 4% of $160
        assert r.total_pay == 160.0            # wages exclude vacation

    def test_auto_clocked_out_flagged(self, make_employee, make_shift, settings_writer):
        settings_writer()
        make_employee()
        make_shift("2026-06-29T09:00:00", "2026-06-30T09:30:00", auto_clocked_out=True)
        r = _row(payroll.compute_payroll(*RANGE))
        assert r.auto_clocked_out_count == 1

    def test_short_shift_flagged(self, make_employee, make_shift, settings_writer):
        settings_writer()
        make_employee()
        make_shift("2026-06-29T09:00:00", "2026-06-29T11:00:00")  # 2h < 3h
        make_shift("2026-06-30T09:00:00", "2026-06-30T12:00:00")  # exactly 3h: not short
        r = _row(payroll.compute_payroll(*RANGE))
        assert r.short_shift_count == 1

    def test_flags_reach_csv(self, make_employee, make_shift, settings_writer):
        settings_writer()
        make_employee(rate=20.0)
        make_shift("2026-06-29T09:00:00", "2026-06-29T11:00:00")
        make_shift("2026-06-30T09:00:00", "2026-07-01T09:30:00", auto_clocked_out=True)
        rows = payroll.compute_payroll(*RANGE)
        csv_text = payroll.to_csv(rows, *RANGE)
        assert "AUTO-CLOSED" in csv_text
        assert "3-HOUR RULE" in csv_text
        assert "Vacation Pay" in csv_text

    def test_csv_has_new_sections_and_totals(self, make_employee, make_shift, settings_writer):
        settings_writer()
        make_employee(rate=20.0)
        make_shift("2026-06-29T09:00:00", "2026-06-29T13:00:00")  # 4h paid, $80
        csv_text = payroll.to_csv(payroll.compute_payroll(*RANGE), *RANGE)
        # New header/metadata + columns.
        assert "Generated " in csv_text
        assert "Total Payable" in csv_text and "Total Hours" in csv_text
        # Grand-totals row.
        assert "TOTAL" in csv_text
        # Itemized timesheet section with the shift's date and times.
        assert "Itemized shifts" in csv_text
        assert "2026-06-29" in csv_text and "09:00" in csv_text and "13:00" in csv_text

    def test_shift_details_populated_and_sorted(self, make_employee, make_shift, settings_writer):
        settings_writer()
        make_employee()
        make_shift("2026-06-30T09:00:00", "2026-06-30T17:00:00")
        make_shift("2026-06-29T09:00:00", "2026-06-29T12:00:00")
        r = _row(payroll.compute_payroll(*RANGE))
        assert [d.date for d in r.shift_details] == ["2026-06-29", "2026-06-30"]
        assert r.shift_details[0].paid_hours == 3.0
        assert r.shift_details[0].clock_out == "12:00"


    def test_overnight_clock_out_marked_next_day(self, make_employee, make_shift, settings_writer):
        settings_writer()
        make_employee()
        make_shift("2026-06-29T18:00:00", "2026-06-30T02:30:00")
        make_shift("2026-07-01T09:00:00", "2026-07-03T09:00:00")
        r = _row(payroll.compute_payroll(*RANGE))
        assert [d.clock_out for d in r.shift_details] == ["02:30 (+1 day)", "09:00 (+2 days)"]
        assert "02:30 (+1 day)" in payroll.to_csv([r], *RANGE)

    def test_csv_omits_employees_without_shifts(self, make_employee, make_shift, settings_writer):
        settings_writer()
        make_employee()
        make_employee(emp_id="e2", first="Sam", last="Lee")
        make_employee(emp_id="e3", first="Kim", last="Park")
        make_shift("2026-06-29T09:00:00", "2026-06-29T17:00:00")
        make_shift("2026-06-30T09:00:00", None, emp_id="e3")      # open only: still listed
        csv_text = payroll.to_csv(payroll.compute_payroll(*RANGE), *RANGE)
        assert "Jane Doe" in csv_text and "Kim Park" in csv_text
        assert "Sam Lee" not in csv_text

class TestFlaggedShifts:
    def test_open_shift_flagged(self, make_employee, make_shift, settings_writer):
        settings_writer()
        make_employee()
        make_shift("2026-06-29T09:00:00", None)
        r = _row(payroll.compute_payroll(*RANGE))
        assert len(r.flagged_shifts) == 1
        fs = r.flagged_shifts[0]
        assert fs.reasons == ["Open — no clock-out"]
        assert fs.clock_out is None and fs.hours is None
        assert fs.week_start == "2026-06-28"

    def test_short_shift_flagged(self, make_employee, make_shift, settings_writer):
        settings_writer()
        make_employee()
        make_shift("2026-06-29T09:00:00", "2026-06-29T11:00:00")  # 2h
        fs = _row(payroll.compute_payroll(*RANGE)).flagged_shifts
        assert len(fs) == 1
        assert "Under 3h" in fs[0].reasons
        assert fs[0].hours == 2.0

    def test_auto_closed_flagged(self, make_employee, make_shift, settings_writer):
        settings_writer()
        make_employee()
        make_shift("2026-06-29T09:00:00", "2026-06-30T09:30:00", auto_clocked_out=True)
        fs = _row(payroll.compute_payroll(*RANGE)).flagged_shifts
        assert len(fs) == 1
        assert "Auto clock-out" in fs[0].reasons

    def test_clean_shift_not_flagged(self, make_employee, make_shift, settings_writer):
        settings_writer(break_enabled=True)
        make_employee()
        make_shift("2026-06-29T09:00:00", "2026-06-29T17:00:00")  # 8h, clean
        assert _row(payroll.compute_payroll(*RANGE)).flagged_shifts == []

    def test_row_to_dict_shape(self, make_employee, make_shift, settings_writer):
        settings_writer()
        make_employee()
        make_shift("2026-06-29T09:00:00", "2026-06-29T11:00:00")  # short
        d = payroll.row_to_dict(_row(payroll.compute_payroll(*RANGE)))
        assert d["name"] == "Jane Doe"
        assert d["flag_count"] == 1
        assert isinstance(d["flagged_shifts"], list)
        assert d["flagged_shifts"][0]["reasons"] == ["Under 3h"]

    def test_flag_count_sums_all_issues(self, make_employee, make_shift, settings_writer):
        settings_writer()
        make_employee(rate=5.0)  # below min wage
        make_shift("2026-06-29T09:00:00", None)                    # open
        make_shift("2026-06-30T09:00:00", "2026-06-30T11:00:00", rate=5.0)   # short, underpaid
        d = payroll.row_to_dict(_row(payroll.compute_payroll(*RANGE)))
        # 1 open + 1 short + 1 shift paid below min wage = 3
        assert d["flag_count"] == 3


class TestHolidayPay:
    def test_esa_formula(self, make_employee, make_shift, settings_writer):
        settings_writer()
        make_employee(rate=20.0, vacation_pay_percent=4.0)
        # Canada Day Wed 2026-07-01 -> its week starts Sun Jun 28; the window
        # is the 4 weeks May 31 .. Jun 27. Put two 8h shifts inside it.
        make_shift("2026-06-15T09:00:00", "2026-06-15T17:00:00")
        make_shift("2026-06-22T09:00:00", "2026-06-22T17:00:00")
        rows, start, end = payroll.compute_holiday_pay(date(2026, 7, 1))
        assert (start, end) == (datetime(2026, 5, 31), datetime(2026, 6, 28))   # [start, end)
        r = rows[0]
        assert r.regular_wages == 320.0
        assert r.vacation_pay == 12.80
        assert r.holiday_pay == 16.64          # (320 + 12.80) / 20

    def test_hours_formula(self, make_employee, make_shift, settings_writer):
        settings_writer(ot_enabled=True, ot_threshold=10.0)
        make_employee(rate=0.0, vacation_pay_percent=4.0)   # works with no pay rate entered
        make_shift("2026-06-15T09:00:00", "2026-06-15T17:00:00", rate=0.0)
        make_shift("2026-06-16T09:00:00", "2026-06-16T17:00:00", rate=0.0)   # 16h in the week: 6h OT
        make_shift("2026-06-22T09:00:00", "2026-06-22T17:00:00", rate=0.0)
        [r] = payroll.compute_holiday_pay(date(2026, 7, 1))[0]
        assert (r.regular_hours, r.overtime_hours) == (18.0, 6.0)
        assert r.holiday_hours == 0.90                       # 18 / 20
        assert r.holiday_hours_with_vacation == 0.94         # 18 x 1.04 / 20 = 0.936
        assert r.holiday_pay == 0.0

    def test_wages_outside_window_ignored(self, make_employee, make_shift, settings_writer):
        settings_writer()
        make_employee(rate=20.0)
        # In the holiday's own week — must NOT count.
        make_shift("2026-06-29T09:00:00", "2026-06-29T17:00:00")
        rows, _, _ = payroll.compute_holiday_pay(date(2026, 7, 1))
        assert rows == []


class TestSummary:
    def test_totals_and_departments(self, make_employee, make_shift, settings_writer):
        settings_writer()
        make_employee(rate=20.0, vacation_pay_percent=4.0, roles=[
            {"id": "r1", "title": "Cook", "department": "Restaurant", "hourly_rate": 20.0},
            {"id": "r2", "title": "Desk", "department": "Lanes", "hourly_rate": 18.0},
        ])
        make_shift("2026-06-29T09:00:00", "2026-06-29T17:00:00")          # 8h @ 20
        make_shift("2026-06-30T09:00:00", "2026-06-30T13:00:00", rate=18.0,
                   role_id="r2", role_title="Desk", department="Lanes")   # 4h @ 18
        s = payroll.build_summary(payroll.compute_payroll(*RANGE), *RANGE)
        assert s.shift_count == 2
        assert s.regular_hours == 12.0
        assert s.total_wages == 232.0
        assert s.vacation_pay == 9.28
        assert s.total_payable == 241.28
        assert [(d.department, d.hours, d.pay) for d in s.departments] == [
            ("Lanes", 4.0, 72.0), ("Restaurant", 8.0, 160.0)]
        assert s.department_pay_total == s.total_wages
        assert s.attention == []
        assert s.alignment_note is None          # RANGE is one whole Sunday-start week

    def test_only_employees_with_shifts_listed(self, make_employee, make_shift, settings_writer):
        settings_writer()
        make_employee()
        make_employee(emp_id="e2", first="Sam", last="Lee", rate=1.0)  # no shifts, below min wage
        make_shift("2026-06-29T09:00:00", "2026-06-29T17:00:00")
        s = payroll.build_summary(payroll.compute_payroll(*RANGE), *RANGE)
        assert [r.name for r in s.rows] == ["Jane Doe"]
        assert not any("Sam" in a for a in s.attention)  # Sam isn't in this payroll

    def test_attention_names_employees(self, make_employee, make_shift, settings_writer):
        settings_writer()
        make_employee()
        make_employee(emp_id="e2", first="Sam", last="Lee")
        make_shift("2026-06-29T09:00:00", "2026-06-29T11:00:00")               # under 3h
        make_shift("2026-06-30T09:00:00", None, emp_id="e2")                   # open
        s = payroll.build_summary(payroll.compute_payroll(*RANGE), *RANGE)
        assert [r.name for r in s.rows] == ["Jane Doe", "Sam Lee"]  # open-only still listed
        assert s.shift_count == 1
        assert any(a.startswith("Open shift") and "Sam Lee" in a for a in s.attention)
        assert any("3-hour rule" in a and "Jane Doe" in a for a in s.attention)

    def test_day_grid_one_week(self, make_employee, make_shift, settings_writer):
        settings_writer()
        make_employee()
        make_employee(emp_id="e2", first="Sam", last="Lee")
        make_shift("2026-06-29T09:00:00", "2026-06-29T13:00:00")              # Mon 4h
        make_shift("2026-06-29T17:00:00", "2026-06-29T20:30:00")              # Mon 3.5h
        make_shift("2026-07-03T20:00:00", "2026-07-04T02:00:00")              # Fri overnight 6h
        make_shift("2026-07-01T09:00:00", None, emp_id="e2")                  # Wed open
        s = payroll.build_summary(payroll.compute_payroll(*RANGE), *RANGE)
        assert s.day_labels[0] == "Sun Jun 28" and s.day_labels[6] == "Sat Jul 4"
        assert not s.multi_week
        jane, sam = s.grid
        (cook,) = jane.positions
        (week,) = cook.weeks
        assert cook.label == "Cook" and jane.line_count == 1
        assert [[d.hours for d in cell] for cell in week.days] == [
            [], [4.0, 3.5], [], [], [], [6.0], []]                # overnight stays on Friday
        assert week.hours == jane.total_hours == 13.5
        assert [d.hours for d in sam.positions[0].weeks[0].days[3]] == [None]
        assert sam.total_hours == 0.0

    def test_day_grid_multi_week_and_pay_week_start(self, make_employee, make_shift, settings_writer):
        from app import repo
        settings_writer()
        s = repo.load_settings()
        s.pay_week = s.pay_week.model_validate({"weekday": 5, "start_time": "06:00"})
        repo.save_settings(s)
        make_employee()
        make_shift("2026-09-26T05:00:00", "2026-09-26T08:00:00")    # Sat 5am: previous week's last day
        make_shift("2026-09-26T09:00:00", "2026-09-26T17:00:00")    # Sat: first day of the next week
        start, end = datetime(2026, 9, 19, 6), datetime(2026, 10, 3, 6)
        summ = payroll.build_summary(payroll.compute_payroll(start, end), start, end)
        assert summ.multi_week
        assert summ.day_labels == ["Sat", "Sun", "Mon", "Tue", "Wed", "Thu", "Fri"]
        (jane,) = summ.grid
        (cook,) = jane.positions
        assert [w.label for w in cook.weeks] == ["Sep 19", "Sep 26"]
        assert [d.hours for d in cook.weeks[0].days[6]] == [3.0]
        assert [d.hours for d in cook.weeks[1].days[0]] == [8.0]
        assert [w.hours for w in cook.weeks] == [3.0, 8.0]
        assert jane.total_hours == 11.0

    def test_positions_split_regular_holiday_overtime(self, make_employee, make_shift, settings_writer):
        settings_writer(ot_enabled=True, ot_threshold=10.0, holiday_enabled=True)
        make_employee(rate=20.0)
        desk = dict(rate=18.0, role_id="r2", role_title="Desk", department="Lanes")
        make_shift("2026-06-29T09:00:00", "2026-06-29T17:00:00")              # Mon cook 8h: regular
        make_shift("2026-06-30T09:00:00", "2026-06-30T13:00:00", **desk)      # Tue desk 4h: 2 regular, 2 OT
        make_shift("2026-07-01T09:00:00", "2026-07-01T14:00:00", **desk)      # Canada Day desk 5h
        make_shift("2026-07-02T09:00:00", "2026-07-02T12:00:00")              # Thu cook 3h: all OT
        s = payroll.build_summary(payroll.compute_payroll(*RANGE), *RANGE)
        (jane,) = s.grid
        split = lambda h: (h.regular_hours, h.premium_hours, h.overtime_hours, h.total_hours)
        assert [(p.label, split(p)) for p in jane.positions] == [      # by department, then title
            ("Desk", (2.0, 5.0, 2.0, 9.0)), ("Cook", (8.0, 0.0, 3.0, 11.0))]
        assert split(jane) == (10.0, 5.0, 5.0, 20.0)
        assert (s.regular_hours, s.premium_hours, s.overtime_hours) == (10.0, 5.0, 5.0)
        # Each position's row has only its own shifts and hours.
        assert [[d.hours for d in cell] for cell in jane.positions[0].weeks[0].days] == [
            [], [], [4.0], [5.0], [], [], []]
        assert [p.weeks[0].hours for p in jane.positions] == [9.0, 11.0]
        assert jane.line_count == 3                                    # two positions + "All positions"

    def test_csv_pay_by_role_has_the_same_split(self, make_employee, make_shift, settings_writer):
        settings_writer(ot_enabled=True, ot_threshold=10.0, holiday_enabled=True)
        make_employee(rate=20.0)
        desk = dict(rate=18.0, role_id="r2", role_title="Desk", department="Lanes")
        make_shift("2026-06-29T09:00:00", "2026-06-29T17:00:00")              # 8h regular
        make_shift("2026-06-30T09:00:00", "2026-06-30T13:00:00", **desk)      # 2 regular, 2 OT
        make_shift("2026-07-01T09:00:00", "2026-07-01T14:00:00", **desk)      # Canada Day 5h
        make_shift("2026-07-02T09:00:00", "2026-07-02T12:00:00")              # 3h OT
        lines = payroll.to_csv(payroll.compute_payroll(*RANGE), *RANGE).splitlines()
        at = lines.index("Pay by role")
        assert lines[at + 1:at + 5] == [
            "Employee,Department,Role,Regular Hours,Overtime Hours,Holiday Hours,Total Hours,Pay",
            "Jane Doe,Lanes,Desk,2.00,2.00,5.00,9.00,225.00",       # 36 + 54 + 135
            "Jane Doe,Restaurant,Cook,8.00,3.00,0.00,11.00,250.00",  # 160 + 90
            "",
        ]

    def test_role_total_adds_across_after_rounding(self, make_employee, make_shift, settings_writer):
        # 2h20 regular + 1h20 on the holiday: 2.33 + 1.33 = 3.66 on every report,
        # not 3.67 (3h40 rounded once).
        settings_writer(holiday_enabled=True)
        make_employee(rate=20.0)
        make_shift("2026-06-29T09:00:00", "2026-06-29T11:20:00")
        make_shift("2026-07-01T09:00:00", "2026-07-01T10:20:00")
        rows = payroll.compute_payroll(*RANGE)
        ((rp,),) = [r.role_pay for r in rows]
        assert (rp.regular_hours, rp.premium_hours, rp.hours) == (2.33, 1.33, 3.66)
        (jane,) = payroll.build_summary(rows, *RANGE).grid
        assert jane.positions[0].total_hours == jane.total_hours == 3.66

    def test_position_with_only_an_open_shift(self, make_employee, make_shift, settings_writer):
        settings_writer()
        make_employee()
        make_shift("2026-06-29T09:00:00", "2026-06-29T17:00:00")
        make_shift("2026-06-30T09:00:00", None, role_id="r2", role_title="Desk", department="Lanes")
        (jane,) = payroll.build_summary(payroll.compute_payroll(*RANGE), *RANGE).grid
        assert [(p.label, p.total_hours) for p in jane.positions] == [("Desk", 0.0), ("Cook", 8.0)]
        assert jane.total_hours == 8.0

    def test_same_title_in_two_departments_is_told_apart(self, make_employee, make_shift, settings_writer):
        settings_writer()
        make_employee()
        make_employee(emp_id="e2", first="Sam", last="Lee")
        make_shift("2026-06-29T09:00:00", "2026-06-29T17:00:00", role_title="Cashier", department="Lanes")
        make_shift("2026-06-29T09:00:00", "2026-06-29T17:00:00", emp_id="e2",
                   role_title="Cashier", department="Restaurant")
        make_shift("2026-06-30T09:00:00", "2026-06-30T17:00:00", emp_id="e2")
        s = payroll.build_summary(payroll.compute_payroll(*RANGE), *RANGE)
        assert [[p.label for p in g.positions] for g in s.grid] == [
            ["Cashier (Lanes)"], ["Cashier (Restaurant)", "Cook"]]

    def test_holiday_pay_only_row(self, make_employee, make_shift, settings_writer):
        settings_writer(holiday_enabled=True)
        make_employee()
        make_shift("2026-06-15T09:00:00", "2026-06-15T17:00:00")       # in Canada Day's 4-week window
        (jane,) = payroll.build_summary(payroll.compute_payroll(*RANGE), *RANGE).grid
        assert [(p.label, p.total_hours) for p in jane.positions] == [("—", 0.0)]
        assert jane.line_count == 1

    def test_split_week_warning(self, make_employee, make_shift, settings_writer):
        settings_writer()
        make_employee()
        start, end = date(2026, 6, 29), date(2026, 7, 5)   # Mon..Sun: splits two weeks
        s = payroll.build_summary(payroll.compute_payroll(start, end), start, end)
        assert "splits a pay week" in s.alignment_note
        assert "Sunday 12:00 AM" in s.alignment_note
        assert "WARNING: Range splits" in payroll.to_csv([], start, end)
        assert "WARNING" not in payroll.to_csv([], *RANGE)


class TestHolidayPayRules:
    def test_vacation_pay_includes_overtime_wages(self, make_employee, make_shift, settings_writer):
        # Ministry guide: vacation pay payable = 4% of ALL wages in the window.
        settings_writer(ot_enabled=True, ot_threshold=10.0, ot_multiplier=1.5)
        make_employee(rate=20.0, vacation_pay_percent=4.0)
        make_shift("2026-06-15T08:00:00", "2026-06-15T20:00:00")   # 12h: 10 regular + 2 OT
        [r] = payroll.compute_holiday_pay(date(2026, 7, 1))[0]
        assert r.regular_wages == 200.0
        assert r.overtime_pay == 60.0
        assert r.vacation_pay == 10.40                              # 4% of 260, not of 200
        assert r.holiday_pay == 10.52                               # (200 + 10.40) / 20

    def test_flags_earlier_holiday_worked_in_window(self, make_employee, make_shift, settings_writer):
        settings_writer()
        make_employee(rate=20.0)
        # New Year's Day 2027 (Fri): window Nov 29 .. Dec 27 2026 holds Christmas.
        make_shift("2026-12-25T10:00:00", "2026-12-25T16:00:00")
        make_shift("2026-12-18T10:00:00", "2026-12-18T16:00:00")
        [r] = payroll.compute_holiday_pay(date(2027, 1, 1))[0]
        assert r.worked_holidays == [("Christmas Day", date(2026, 12, 25), 6.0, 120.0)]

    def test_ontario_holiday_dates(self):
        days = dict((n, d) for d, n in payroll.ontario_public_holidays(2026))
        assert days["Good Friday"] == date(2026, 4, 3)
        assert days["Family Day"] == date(2026, 2, 16)
        assert days["Victoria Day"] == date(2026, 5, 18)
        assert days["Labour Day"] == date(2026, 9, 7)
        assert days["Thanksgiving"] == date(2026, 10, 12)
        assert payroll.holiday_name(date(2027, 3, 26)) == "Good Friday"
        assert payroll.holiday_name(date(2027, 5, 24)) == "Victoria Day"   # May 24 itself a Monday
        assert payroll.holiday_name(date(2026, 10, 13)) is None

    def test_zero_rate_worker_listed_and_flagged(self, make_employee, make_shift, settings_writer):
        settings_writer()
        make_employee(rate=0.0)
        make_shift("2026-06-15T09:00:00", "2026-06-15T17:00:00", rate=0.0)
        [r] = payroll.compute_holiday_pay(date(2026, 7, 1))[0]
        assert (r.holiday_pay, r.zero_rate_hours) == (0.0, 8.0)
