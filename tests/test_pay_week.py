"""
Pay week (weekday + time boundary) for payroll periods, overtime and holiday
pay; the scheduled auto clock-out; the kiosk's "this pay week" shift list; and
the settings that drive them.
"""

from __future__ import annotations

import json
from datetime import date, datetime, time

import pytest

from app import payroll, repo
from app.routes import kiosk
from app.timeutil import pay_week_start_for, scheduled_clockout_after

SAT_6AM = {"weekday": 5, "start_time": "06:00"}
# Fri Oct 2 2026, 8 PM — inside the pay week Sat Sep 26 06:00 .. Sat Oct 3 06:00.
NOW = datetime(2026, 10, 2, 20, 0)


@pytest.fixture
def pay_week_sat_6am(settings_writer):
    settings_writer(ot_enabled=True, ot_threshold=10.0)
    s = repo.load_settings()
    s.pay_week = s.pay_week.model_validate(SAT_6AM)
    repo.save_settings(s)


@pytest.fixture
def frozen_now(monkeypatch):
    monkeypatch.setattr(repo, "now_local", lambda: NOW)
    monkeypatch.setattr(kiosk, "now_local", lambda: NOW)
    monkeypatch.setattr(payroll, "now_local", lambda: NOW)
    return NOW


def _row(rows, name="Jane Doe"):
    return next(r for r in rows if r.name == name)


class TestHelpers:
    def test_pay_week_start_boundary(self):
        assert pay_week_start_for(datetime(2026, 10, 3, 5, 59), 5, time(6)) == datetime(2026, 9, 26, 6)
        assert pay_week_start_for(datetime(2026, 10, 3, 6, 0), 5, time(6)) == datetime(2026, 10, 3, 6)

    def test_schedule_next_close(self):
        sched = ["23:00"] * 4 + ["01:00", "01:00", "23:00"]  # Fri/Sat close 1 AM next morning
        assert scheduled_clockout_after(datetime(2026, 10, 2, 18), sched) == datetime(2026, 10, 3, 1)
        assert scheduled_clockout_after(datetime(2026, 10, 3, 0, 30), sched) == datetime(2026, 10, 3, 1)
        assert scheduled_clockout_after(datetime(2026, 10, 3, 1, 30), sched) == datetime(2026, 10, 4, 1)
        assert scheduled_clockout_after(datetime(2026, 10, 2, 18), [""] * 7) is None

    def test_settings_default_pay_week_follows_storage_week(self):
        from app.models import Settings
        assert Settings(overtime={"week_start_weekday": 0}).pay_week.weekday == 0
        assert Settings().pay_week.start_time == "00:00"


class TestPayrollPayWeek:
    def test_range_with_times_filters_by_clock_in(self, pay_week_sat_6am, make_employee, make_shift):
        make_employee(rate=20.0)
        make_shift("2026-09-26T05:00:00", "2026-09-26T09:00:00")   # before 6 AM: previous week
        make_shift("2026-09-26T07:00:00", "2026-09-26T11:00:00")   # in
        make_shift("2026-10-03T00:30:00", "2026-10-03T04:00:00")   # Fri night, before 6 AM Sat: in
        rows = payroll.compute_payroll(datetime(2026, 9, 26, 6), datetime(2026, 10, 3, 6))
        assert _row(rows).regular_hours == 7.5

    def test_overtime_week_uses_pay_week(self, pay_week_sat_6am, make_employee, make_shift):
        make_employee(rate=20.0)
        # Two 6h shifts either side of Sat 6 AM: separate pay weeks, so no OT
        # at a 10h threshold, though both are in the same Sunday-start week.
        make_shift("2026-09-25T22:00:00", "2026-09-26T04:00:00")
        make_shift("2026-09-26T08:00:00", "2026-09-26T14:00:00")
        r = _row(payroll.compute_payroll(datetime(2026, 9, 19, 6), datetime(2026, 10, 3, 6)))
        assert (r.regular_hours, r.overtime_hours) == (12.0, 0.0)
        assert [wh.label for wh in r.weekly_hours] == ["2026-09-19 06:00", "2026-09-26 06:00"]

    def test_alignment_note_and_period_label(self, pay_week_sat_6am):
        s = repo.load_settings()
        assert payroll.range_alignment_note(datetime(2026, 9, 26, 6), datetime(2026, 10, 3, 6), s) is None
        note = payroll.range_alignment_note(date(2026, 9, 26), date(2026, 10, 2), s)
        assert "Saturday 6:00 AM" in note
        assert payroll.format_period(datetime(2026, 9, 26, 6), datetime(2026, 10, 3, 6)) == \
            "Sat Sep 26, 2026 6:00 AM – Sat Oct 3, 2026 6:00 AM"
        assert payroll.format_period(date(2026, 9, 1), date(2026, 9, 14)) == "Sep 1, 2026 – Sep 14, 2026"

    def test_holiday_window_uses_pay_week(self, pay_week_sat_6am, make_employee, make_shift):
        make_employee(rate=20.0)
        # Thanksgiving Mon Oct 12 2026 -> pay week from Sat Oct 10 06:00.
        _, start, end = payroll.compute_holiday_pay(date(2026, 10, 12))
        assert (start, end) == (datetime(2026, 9, 12, 6), datetime(2026, 10, 10, 6))

    def test_presets_line_up_with_pay_week(self, pay_week_sat_6am, frozen_now):
        s = repo.load_settings()
        assert payroll.pay_week_preset(s, 0, 1) == (datetime(2026, 9, 26, 6), datetime(2026, 10, 3, 6))
        assert payroll.pay_week_preset(s, 1, 2) == (datetime(2026, 9, 12, 6), datetime(2026, 9, 26, 6))

    def test_payroll_page_accepts_times(self, admin_client, make_employee, make_shift):
        s = repo.load_settings()
        s.pay_week = s.pay_week.model_validate(SAT_6AM)
        repo.save_settings(s)
        make_employee(rate=20.0)
        make_shift("2026-09-26T07:00:00", "2026-09-26T11:00:00")
        r = admin_client.get("/admin/payroll?start=2026-09-26T06:00&end=2026-10-03T06:00")
        assert r.status_code == 200
        assert "Sat Sep 26, 2026 6:00 AM – Sat Oct 3, 2026 6:00 AM" in r.text
        # JSON in Alpine attributes must sit in single quotes or the attribute breaks.
        assert """x-data='periodForm("2026-09-26T06:00", "2026-10-03T06:00")'""" in r.text
        r = admin_client.get("/admin/payroll/export?start=2026-09-26T06:00&end=2026-10-03T06:00")
        assert 'filename="payroll_2026-09-26_0600_to_2026-10-03_0600.csv"' in r.headers["content-disposition"]
        assert "Jane Doe" in r.text
        r = admin_client.get("/admin/payroll?start=2026-10-03T06:00&end=2026-09-26T06:00")
        assert "The end must be after the start." in r.text


class TestScheduledClockout:
    def _set_schedule(self, sched, threshold_on=False):
        s = repo.load_settings()
        s.auto_clockout.enabled = threshold_on
        s.auto_clockout.schedule_enabled = True
        s.auto_clockout.schedule = sched
        repo.save_settings(s)

    def test_closes_at_scheduled_time(self, settings_writer, make_employee, make_shift, frozen_now):
        settings_writer()
        make_employee()
        self._set_schedule(["23:00"] * 7)
        make_shift("2026-10-01T18:00:00", None)                      # Thu 6 PM, still open
        closed, open_map = repo.sweep_and_open_shifts()
        assert [(c.clock_out, c.hours, c.auto_clocked_out) for c in closed] == [
            ("2026-10-01T23:00:00", 5.0, True)]
        assert open_map == {}

    def test_not_closed_before_schedule(self, settings_writer, make_employee, make_shift, frozen_now):
        settings_writer()
        make_employee()
        self._set_schedule(["23:00"] * 7)
        make_shift("2026-10-02T17:00:00", None)                      # tonight's close is 11 PM
        closed, open_map = repo.sweep_and_open_shifts()
        assert closed == [] and "e1" in open_map

    def test_schedule_disabled_or_blank_day_does_nothing(self, settings_writer, make_employee, make_shift, frozen_now):
        settings_writer()
        make_employee()
        self._set_schedule([""] * 7)
        make_shift("2026-10-01T18:00:00", None)
        assert repo.sweep_and_open_shifts()[0] == []

    def test_schedule_wins_over_threshold(self, settings_writer, make_employee, make_shift, frozen_now):
        settings_writer()
        make_employee()
        self._set_schedule(["23:00"] * 7, threshold_on=True)        # threshold 24h also passed
        make_shift("2026-09-30T18:00:00", None)
        [c] = repo.sweep_and_open_shifts()[0]
        assert c.clock_out == "2026-09-30T23:00:00"

    def test_settings_form_saves_schedule_and_pay_week(self, admin_client):
        r = admin_client.post("/admin/settings", data={
            "pay_week_weekday": "5", "pay_week_start_time": "06:00",
            "auto_schedule_enabled": "on",
            "auto_schedule": ["23:00", "23:00", "23:00", "23:00", "01:00", "01:00", ""],
        })
        assert "Settings+saved" in r.headers["location"]
        s = repo.load_settings()
        assert (s.pay_week.weekday, s.pay_week.start_time) == (5, "06:00")
        assert s.auto_clockout.schedule_enabled
        assert s.auto_clockout.schedule[4:] == ["01:00", "01:00", ""]

    def test_settings_form_saves_open_hours_separately(self, admin_client):
        r = admin_client.post("/admin/settings", data={
            "auto_schedule_enabled": "on",
            "auto_schedule": ["23:30"] * 7,
            "open_hours_open": ["", "11:00", "11:00", "11:00", "11:00", "10:00", "10:00"],
            "open_hours_close": ["", "22:00", "22:00", "22:00", "23:00", "01:00", "21:00"],
        })
        assert "Settings+saved" in r.headers["location"]
        s = repo.load_settings()
        days = s.open_hours.days
        assert not days[0].is_open                                  # Monday closed
        assert (days[5].open, days[5].close) == ("10:00", "01:00")  # Saturday past midnight
        assert s.auto_clockout.schedule == ["23:30"] * 7            # clock-out untouched
        # Edited on Schedule > Open hours now; Settings links there.
        assert "/admin/schedule/hours" in admin_client.get("/admin/settings").text
        assert '"close": "01:00"' in admin_client.get("/admin/schedule/hours").text

    def test_settings_form_without_open_hours_keeps_them(self, admin_client):
        admin_client.post("/admin/settings", data={
            "open_hours_open": ["11:00"] * 7, "open_hours_close": ["23:00"] * 7})
        r = admin_client.post("/admin/settings", data={"auto_schedule": [""] * 7})
        assert "Settings+saved" in r.headers["location"]
        assert repo.load_settings().open_hours.days[3].close == "23:00"

    def test_settings_form_rejects_half_open_day(self, admin_client):
        r = admin_client.post("/admin/settings", data={
            "open_hours_open": ["11:00"] + [""] * 6,
            "open_hours_close": [""] * 7,
        })
        assert "err=Open+hours" in r.headers["location"]
        assert not repo.load_settings().open_hours.days[0].is_open  # nothing saved

    def test_open_hours_default_closed(self):
        from app.models import Settings
        assert [d.is_open for d in Settings().open_hours.days] == [False] * 7

    def test_settings_form_rejects_bad_time(self, admin_client):
        r = admin_client.post("/admin/settings", data={"pay_week_start_time": "25:99"})
        assert "err=" in r.headers["location"]


class TestKioskWeekShifts:
    def test_lists_this_pay_weeks_shifts_only(self, client, pay_week_sat_6am, make_employee,
                                               make_shift, frozen_now):
        make_employee()
        make_shift("2026-09-26T05:00:00", "2026-09-26T09:00:00")          # previous pay week
        make_shift("2026-09-26T07:00:00", "2026-09-26T11:30:00")
        make_shift("2026-10-01T22:00:00", "2026-10-02T01:05:00")
        make_shift("2026-09-29T09:00:00", "2026-09-29T12:00:00", voided=True)
        make_shift("2026-10-02T18:00:00", None)                           # clocked in now
        html = client.get("/").text
        data = json.loads(html.split("weekShifts: ")[1].split(",\n")[0])
        assert [(s["day"], s["in"], s["out"], s["hours"]) for s in data["e1"]] == [
            ("Sat Sep 26", "7:00 AM", "11:30 AM", 4.5),
            ("Thu Oct 1", "10:00 PM", "1:05 AM (Fri)", 3.08),
            ("Fri Oct 2", "6:00 PM", "", None),
        ]
        assert "since Sat Sep 26, 6:00 AM" in html


class TestScheduleReviewFixes:
    """Closing times that passed before a shift (re)opened must not close it."""

    def _schedule(self, sched=("23:00",) * 7):
        s = repo.load_settings()
        s.auto_clockout.enabled = False
        s.auto_clockout.schedule_enabled = True
        s.auto_clockout.schedule = list(sched)
        repo.save_settings(s)

    def _at(self, monkeypatch, when):
        monkeypatch.setattr(repo, "now_local", lambda: when)
        monkeypatch.setattr(kiosk, "now_local", lambda: when)

    def test_backdated_clock_in_not_closed_at_past_close(self, settings_writer, make_employee, monkeypatch):
        settings_writer()
        make_employee()
        self._schedule()
        self._at(monkeypatch, datetime(2026, 10, 2, 1, 30))         # entered after Thu's 11 PM close
        repo.clock_in("e1", "2026-10-01T22:00:00", "r1")             # ...backdated to 10 PM Thu
        self._at(monkeypatch, datetime(2026, 10, 2, 8, 0))
        closed, open_map = repo.sweep_and_open_shifts()
        assert closed == [] and "e1" in open_map
        self._at(monkeypatch, datetime(2026, 10, 2, 23, 5))          # Fri's close does apply
        [c] = repo.sweep_and_open_shifts()[0]
        assert c.clock_out == "2026-10-02T23:00:00"

    def test_reopen_after_scheduled_close_stays_open(self, settings_writer, make_employee, make_shift, monkeypatch):
        settings_writer()
        make_employee()
        self._schedule()
        make_shift("2026-10-01T18:00:00", None)
        self._at(monkeypatch, datetime(2026, 10, 1, 23, 5))
        [c] = repo.sweep_and_open_shifts()[0]                         # closed at 11 PM
        self._at(monkeypatch, datetime(2026, 10, 1, 23, 10))
        repo.reopen_shift(date(2026, 9, 27), c.id)                    # clock-safety undo
        closed, open_map = repo.sweep_and_open_shifts()
        assert closed == [] and open_map["e1"].clock_out is None

    def test_admin_still_open_edit_not_reclosed(self, settings_writer, make_employee, make_shift, monkeypatch):
        settings_writer()
        make_employee()
        self._schedule()
        sid = make_shift("2026-10-01T18:00:00", "2026-10-01T23:00:00")
        self._at(monkeypatch, datetime(2026, 10, 2, 9, 0))
        repo.update_shift(date(2026, 9, 27), sid, "2026-10-01T18:00:00", None)
        assert repo.sweep_and_open_shifts()[0] == []

    def test_kiosk_tap_after_closing_time_uses_scheduled_time(self, client, settings_writer, make_employee,
                                                             make_shift, monkeypatch):
        settings_writer()
        make_employee()
        self._schedule()
        make_shift("2026-10-01T18:00:00", None)
        self._at(monkeypatch, datetime(2026, 10, 2, 9, 0))           # stale page, tapped next morning
        r = client.post("/clock", data={"employee_id": "e1", "timestamp": "2026-10-02T09:00"},
                        follow_redirects=False)
        assert "automatically+clocked+out" in r.headers["location"]
        shifts = repo.load_week_shifts(date(2026, 9, 27))
        assert [(s.clock_out, s.auto_clocked_out) for s in shifts] == [("2026-10-01T23:00:00", True)]

    def test_kiosk_embeds_active_employees_only(self, client, pay_week_sat_6am, make_employee,
                                                make_shift, frozen_now):
        make_employee()
        make_employee(emp_id="e2", first="Sam", last="Lee", active=False)
        make_shift("2026-09-29T09:00:00", "2026-09-29T12:00:00", emp_id="e2")
        html = client.get("/").text
        data = json.loads(html.split("weekShifts: ")[1].split(",\n")[0])
        assert "e2" not in data
