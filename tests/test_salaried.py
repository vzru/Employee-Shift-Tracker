"""Salaried employees (app/salaried.py): fixed hours paid every pay week
without clocking in — setting them up, what payroll pays, how the sheet and
the CSV show it, the kiosk, and public holidays."""

from __future__ import annotations

import csv
import io
import json
import re
from datetime import date, datetime, timedelta

import pytest
from app import board, payroll, repo, salaried, security
from app.models import Employee, Role

from tests.conftest import ADMIN_PASSWORD, _settings_dict

# Sunday-start pay weeks at midnight; the second holds Canada Day.
W1, W2, W3 = date(2026, 6, 21), date(2026, 6, 28), date(2026, 7, 5)
TWO_WEEKS = (W1, date(2026, 7, 4))

COOK = Role(id="r1", title="Cook", department="Restaurant", hourly_rate=20.0)
OFFICE = Role(id="r2", title="Office", department="Admin", hourly_rate=30.0)


def _give(week=W1, hours=40.0, emp_id="e1", role_id="r1"):
    employees = repo.load_employees()
    e = next(e for e in employees if e.id == emp_id)
    salaried.set_hours(e, next(r for r in e.roles if r.id == role_id), week, hours)
    repo.save_employees(employees)


def _row(rng=TWO_WEEKS, name="Jane Doe"):
    return next(r for r in payroll.compute_payroll(*rng) if r.name == name)


def _summary(rng=TWO_WEEKS, **kw):
    return payroll.build_summary(payroll.compute_payroll(*rng), *rng, **kw)


class TestEntries:
    def _emp(self, **kw):
        return Employee(id="e1", first_name="Jane", last_name="Doe", roles=[COOK, OFFICE], **kw)

    def _hours(self, e, week):
        return [(f.role_title, f.hours, f.hourly_rate) for f in salaried.in_effect(e, week)]

    def test_from_a_week_on_until_the_next_entry(self):
        e = self._emp()
        salaried.set_hours(e, COOK, W2, 40)
        salaried.set_hours(e, COOK, W3, 32)
        assert [self._hours(e, w) for w in (W1, W2, W3, date(2027, 1, 3))] == [
            [], [("Cook", 40, 20.0)], [("Cook", 32, 20.0)], [("Cook", 32, 20.0)]]

    def test_same_week_replaces(self):
        e = self._emp()
        salaried.set_hours(e, COOK, W2, 40)
        salaried.set_hours(e, COOK, W2, 35)
        assert [f.hours for f in e.fixed_hours] == [35]

    def test_stop_keeps_the_weeks_before(self):
        e = self._emp()
        salaried.set_hours(e, COOK, W1, 40)
        salaried.set_hours(e, OFFICE, W1, 5)
        salaried.set_hours(e, COOK, W3, 20)
        assert salaried.stop(e, W2, "r1")
        assert self._hours(e, W1) == [("Cook", 40, 20.0), ("Office", 5, 30.0)]
        assert self._hours(e, W2) == self._hours(e, W3) == [("Office", 5, 30.0)]
        assert not salaried.stop(e, W2, "r1")

    def test_stop_from_the_week_it_started(self):
        e = self._emp()
        salaried.set_hours(e, COOK, W2, 40)
        assert salaried.stop(e, W2) and e.fixed_hours == []

    def test_none_after_their_last_day(self):
        e = self._emp(end_date="2026-06-30")
        salaried.set_hours(e, COOK, W1, 40)
        assert self._hours(e, W2) and not self._hours(e, W3)

    def test_new_rate_and_name_from_this_week(self):
        e = self._emp()
        salaried.set_hours(e, COOK, W1, 40)
        e.roles = [COOK.model_copy(update={"title": "Chef", "hourly_rate": 25.0}), OFFICE]
        salaried.follow_roles(e, W2)
        assert self._hours(e, W1) == [("Cook", 40, 20.0)]
        assert self._hours(e, W2) == [("Chef", 40, 25.0)]
        before = [f.model_dump() for f in e.fixed_hours]
        salaried.follow_roles(e, W3)                # nothing changed since
        assert [f.model_dump() for f in e.fixed_hours] == before

    def test_a_rate_entered_later_fills_in_the_past(self):
        e = self._emp()
        e.roles = [COOK.model_copy(update={"hourly_rate": 0.0})]
        salaried.set_hours(e, e.roles[0], W1, 40)
        e.roles = [COOK]
        salaried.follow_roles(e, W3)
        assert self._hours(e, W1) == self._hours(e, W3) == [("Cook", 40, 20.0)]
        assert len(e.fixed_hours) == 1

    def test_a_position_taken_away_stops_the_week_after(self):
        e = self._emp()
        salaried.set_hours(e, COOK, W1, 40)
        e.roles = [OFFICE]
        salaried.follow_roles(e, W2)
        assert self._hours(e, W2) and not self._hours(e, W3)


class TestPayroll:
    def test_paid_each_pay_week_without_shifts(self, settings_writer, make_employee):
        settings_writer(ot_enabled=True)
        make_employee()
        make_employee(emp_id="e2", first="Sam", last="Lee")
        _give(hours=40)
        r = _row()
        assert (r.regular_hours, r.overtime_hours, r.fixed_hours) == (80.0, 0.0, 80.0)
        assert (r.regular_pay, r.total_pay, r.vacation_pay) == (1600.0, 1600.0, 64.0)
        assert [(w.label, w.hours) for w in r.weekly_hours] == [("2026-06-21", 40.0), ("2026-06-28", 40.0)]
        assert [(p.role_title, p.hours, p.pay, p.rates) for p in r.role_pay] == [("Cook", 80.0, 1600.0, [20.0])]
        assert r.has_activity and not _row(name="Sam Lee").has_activity

    def test_only_weeks_that_start_in_the_period(self, settings_writer, make_employee):
        settings_writer()
        make_employee()
        _give(week=W2)
        assert _row((W1, date(2026, 6, 27))).fixed_hours == 0
        assert _row((W1, date(2026, 7, 4))).fixed_hours == 40
        # From mid-week to mid-week: the one week that starts in between.
        assert _row((date(2026, 7, 1), date(2026, 7, 7))).fixed_hours == 40

    def test_pay_week_starting_in_the_morning(self, settings_writer, make_employee):
        settings_writer()
        s = repo.load_settings()
        s.pay_week.weekday, s.pay_week.start_time = 6, "06:00"
        repo.save_settings(s)
        make_employee()
        _give()
        assert _row((datetime(2026, 6, 21, 6), datetime(2026, 7, 5, 6))).fixed_hours == 80

    def test_never_overtime_but_shifts_on_top_are(self, settings_writer, make_employee, make_shift):
        settings_writer(ot_enabled=True, ot_threshold=44.0)
        make_employee()
        _give(hours=40)
        make_shift("2026-06-22T09:00:00", "2026-06-22T17:00:00")
        r = _row()
        assert (r.regular_hours, r.overtime_hours) == (84.0, 4.0)
        assert r.fixed_and_shifts == [("Jun 21", 8.0)]
        _give(hours=50)
        assert (_row().regular_hours, _row().overtime_hours) == (100.0, 8.0)

    def test_two_positions(self, settings_writer, make_employee):
        settings_writer()
        make_employee(roles=[COOK.model_dump(), OFFICE.model_dump()])
        _give(hours=30)
        _give(hours=10, role_id="r2")
        r = _row()
        assert [(p.role_title, p.hours, p.pay) for p in r.role_pay] == [
            ("Office", 20.0, 600.0), ("Cook", 60.0, 1200.0)]
        assert r.total_pay == 1800.0

    def test_below_minimum_wage_flagged(self, settings_writer, make_employee):
        settings_writer(min_wage=17.60)
        make_employee(rate=10.0)
        _give()
        assert _row().below_min_wage_count == 2

    def test_without_a_rate(self, settings_writer, make_employee):
        settings_writer()
        make_employee(rate=0.0)
        _give()
        r = _row()
        assert (r.regular_hours, r.total_pay, r.below_min_wage) == (80.0, 0.0, False)


class TestPublicHoliday:
    def test_covered_by_their_fixed_hours(self, settings_writer, make_employee, make_shift):
        settings_writer(holiday_enabled=True)
        make_employee()
        make_employee(emp_id="e2", first="Sam", last="Lee")
        make_shift("2026-06-15T09:00:00", "2026-06-15T17:00:00")
        make_shift("2026-06-15T09:00:00", "2026-06-15T17:00:00", emp_id="e2")
        _give()
        r = _row()
        assert (r.holiday_details, r.total_pay) == ([], 1600.0)
        assert [n for n, _d, _a in _row(name="Sam Lee").holiday_details] == ["Canada Day"]
        assert payroll.holiday_in_salary(date(2026, 7, 1)) == ["Jane Doe"]
        sp = _summary().stat_pay
        assert [ln.name for ln in sp.lines] == ["Sam Lee"] and sp.in_salary == ["Jane Doe"]

    def test_fixed_hours_count_once_they_have_stopped(self, settings_writer, make_employee):
        settings_writer(holiday_enabled=True)
        make_employee(vacation_pay_percent=0.0)
        _give(week=date(2026, 6, 14))
        _give(week=W2, hours=0)
        [h] = payroll.compute_holiday_pay(date(2026, 7, 1))[0]
        assert (h.regular_hours, h.holiday_hours, h.holiday_pay) == (80.0, 4.0, 80.0)


class TestReports:
    def _setup(self, settings_writer, make_employee, make_shift):
        settings_writer(ot_enabled=True)
        make_employee()
        make_employee(emp_id="e2", first="Sam", last="Lee", roles=[COOK.model_dump(), OFFICE.model_dump()])
        _give(hours=40)
        _give(hours=10, emp_id="e2", role_id="r2")
        make_shift("2026-06-22T09:00:00", "2026-06-22T17:00:00", emp_id="e2")

    def test_summary_keeps_them_apart_from_the_shifts(self, settings_writer, make_employee, make_shift):
        self._setup(settings_writer, make_employee, make_shift)
        s = _summary()
        [g] = s.grid
        assert (g.name, g.regular_hours, [p.label for p in g.positions]) == ("Sam Lee", 8.0, ["Cook"])
        assert (s.regular_hours, s.salaried_hours, s.shift_count, len(s.rows)) == (8.0, 100.0, 1, 2)
        assert s.salaried.weeks == ["Jun 21", "Jun 28"]
        assert [(ln.name, ln.hours, ln.total_hours, [p.name for p in ln.positions]) for ln in s.salaried.lines] == [
            ("Jane Doe", [40.0, 40.0], 80.0, ["Cook"]), ("Sam Lee", [10.0, 10.0], 20.0, ["Office"])]
        assert s.salaried.total.hours == [50.0, 50.0]
        assert s.salaried.also_worked == ["Sam Lee (8.00 h, week of Jun 21)"]
        assert {d.department: d.hours for d in s.departments} == {"Admin": 20.0, "Restaurant": 88.0}

    def test_same_position_fixed_and_worked(self, settings_writer, make_employee, make_shift):
        settings_writer()
        make_employee()
        _give()
        make_shift("2026-06-22T09:00:00", "2026-06-22T17:00:00")
        [g] = _summary().grid
        [p] = g.positions
        assert (g.total_hours, p.total_hours, p.weeks[0].hours) == (8.0, 8.0, 8.0)

    def test_nobody_salaried(self, settings_writer, make_employee, make_shift):
        settings_writer()
        make_employee()
        make_shift("2026-06-22T09:00:00", "2026-06-22T17:00:00")
        s = _summary()
        assert (s.salaried, s.salaried_hours) == (None, 0.0)
        assert "Salaried" not in payroll.to_csv(payroll.compute_payroll(*TWO_WEEKS), *TWO_WEEKS)

    def test_csv(self, settings_writer, make_employee, make_shift):
        self._setup(settings_writer, make_employee, make_shift)
        rows = list(csv.reader(io.StringIO(
            payroll.to_csv(payroll.compute_payroll(*TWO_WEEKS), *TWO_WEEKS))))
        jane = next(r for r in rows if r and r[0] == "Jane Doe")
        assert jane[1:5] == ["80.00", "0.00", "0.00", "80.00"] and jane[13] == "0"
        sam = next(r for r in rows if r and r[0] == "Sam Lee")
        assert "8.00H OF SHIFTS IN WEEK OF JUN 21 ON TOP OF FIXED HOURS" in sam[-1]
        at = next(i for i, r in enumerate(rows) if r and r[0].startswith("Salaried employees"))
        assert rows[at + 2:at + 6] == [
            ["Jane Doe", "Restaurant", "Cook", "2026-06-21", "40.00", "20.00", "800.00"],
            ["Jane Doe", "Restaurant", "Cook", "2026-06-28", "40.00", "20.00", "800.00"],
            ["Sam Lee", "Admin", "Office", "2026-06-21", "10.00", "30.00", "300.00"],
            ["Sam Lee", "Admin", "Office", "2026-06-28", "10.00", "30.00", "300.00"]]
        assert ["Itemized shifts"] in rows[at:]

    def test_printed_sheet_and_payroll_page(self, admin_client, make_employee, make_shift):
        make_employee()
        make_employee(emp_id="e2", first="Sam", last="Lee")
        _give()
        make_shift("2026-06-22T09:00:00", "2026-06-22T17:00:00", emp_id="e2")
        q = "start=2026-06-21T00:00&end=2026-07-05T00:00"
        html = admin_client.get(f"/admin/payroll/summary?{q}").text
        part = html[html.index("Salaried employees (fixed"):html.index("By department")]
        assert "Jane Doe" in part and "Sam Lee" not in part and "Week of Jun 28" in part
        assert "Counted twice?" not in part and ">88.00</div>" in html
        assert "Total (without salaried)" in html
        page = admin_client.get(f"/admin/payroll?{q}").text
        data = json.loads(re.search(r"payrollTables\((.*?)\)'>", page).group(1)
                          .replace("&#34;", '"').replace("\\u0027", "'"))
        jane = next(r for r in data["main"] if r["name"] == "Jane Doe")
        assert (jane["fixed_hours"], jane["total_hours"], jane["hours_variance"]) == (80.0, 80.0, 0.0)

    def test_one_week_sheet(self, admin_client, make_employee):
        make_employee()
        _give()
        html = admin_client.get("/admin/payroll/summary?start=2026-06-21T00:00&end=2026-06-28T00:00").text
        assert "Week of Jun 21" in html and "No shifts in this range." in html


class TestKiosk:
    def _cards(self):
        return [(c.employee.id, c.role_title) for _d, cards in board.load(repo.load_settings()).departments
                for c in cards]

    def test_no_card_for_the_salaried_position(self, settings_writer, make_employee):
        settings_writer()
        make_employee(roles=[COOK.model_dump(), OFFICE.model_dump()])
        make_employee(emp_id="e2", first="Sam", last="Lee")
        this = salaried.pay_week(repo.load_settings())
        _give(week=this + timedelta(days=7))
        assert ("e1", "Cook") in self._cards()          # not yet
        _give(week=this)
        assert sorted(self._cards()) == [("e1", "Office"), ("e2", "Cook")]

    def test_can_still_clock_out(self, settings_writer, make_employee, make_shift):
        settings_writer()
        make_employee()
        make_shift((datetime.now() - timedelta(minutes=30)).isoformat(timespec="seconds"), None)
        _give(week=salaried.pay_week(repo.load_settings()))
        assert self._cards() == [("e1", "Cook")]


class TestEmployeesPage:
    URL = "/admin/employees/fixed-hours"

    def _save(self, client, **kw):
        this = salaried.pay_week(repo.load_settings())
        data = {"employee_id": "e1", "role_id": "r1", "hours": "40", "week": this.isoformat(), **kw}
        return client.post(self.URL, data=data).headers["location"]

    def _fixed(self):
        return [(f.start, f.hours, f.hourly_rate) for f in repo.get_employee("e1").fixed_hours]

    def test_add_change_stop_remove(self, admin_client, make_employee, data_dir):
        make_employee()
        page = admin_client.get("/admin/employees").text
        assert "Salaried employees" in page and "Change or stop" not in page
        this = salaried.pay_week(repo.load_settings())
        later = this + timedelta(days=7)
        assert "ok=" in self._save(admin_client)
        assert self._fixed() == [(this.isoformat(), 40.0, 20.0)]
        page = admin_client.get("/admin/employees").text
        assert "1 person, 40.00 hours this pay week" in page and "$800.00" in page

        assert "ok=" in self._save(admin_client, hours="32.5", week=later.isoformat())
        assert self._fixed()[1] == (later.isoformat(), 32.5, 20.0)
        assert "32.5 h from" in admin_client.get("/admin/employees").text

        r = admin_client.post(self.URL + "/stop", data={
            "employee_id": "e1", "role_id": "r1", "week": later.isoformat()})
        assert "stop+from+the+pay+week" in r.headers["location"]
        assert self._fixed()[1][1] == 0.0
        assert "stops from" in admin_client.get("/admin/employees").text

        entry = repo.get_employee("e1").fixed_hours[1].id
        r = admin_client.post(self.URL + "/remove", data={"employee_id": "e1", "entry_id": entry})
        assert "ok=" in r.headers["location"] and len(self._fixed()) == 1
        log = [json.loads(line) for line in (data_dir / "audit.log").read_text().splitlines()]
        assert [e["action"] for e in log].count("fixed_hours_changed") == 4

    def test_any_day_of_the_week_means_its_pay_week(self, admin_client, make_employee):
        make_employee()
        self._save(admin_client, week="2026-07-01")
        assert self._fixed()[0][0] == W2.isoformat()

    @pytest.mark.parametrize("bad", [
        {"hours": "0"}, {"hours": "-5"}, {"hours": "169"}, {"hours": "nan"}, {"hours": "inf"},
        {"hours": ""}, {"hours": "0.001"}, {"week": ""}, {"week": "soon"}, {"role_id": "nope"},
        {"role_id": ""}, {"employee_id": "nobody"}, {"version": "out-of-date"}])
    def test_refused(self, admin_client, make_employee, bad):
        make_employee()
        assert "err=" in self._save(admin_client, **bad)
        assert self._fixed() == []

    def test_inactive_refused(self, admin_client, make_employee):
        make_employee(active=False)
        assert "inactive" in self._save(admin_client)

    def test_stop_with_nothing_to_stop(self, admin_client, make_employee):
        make_employee()
        r = admin_client.post(self.URL + "/stop", data={
            "employee_id": "e1", "role_id": "r1", "week": "2026-07-01"})
        assert "err=" in r.headers["location"]

    def test_deactivating_stops_them_next_week(self, admin_client, make_employee):
        make_employee()
        self._save(admin_client)
        r = admin_client.post("/admin/employees/e1/set-active", data={"active": "false"})
        assert "stop+after+this+pay+week" in r.headers["location"]
        this = salaried.pay_week(repo.load_settings())
        e = repo.get_employee("e1")
        assert salaried.in_effect(e, this) and not salaried.in_effect(e, this + timedelta(days=7))
        page = admin_client.get("/admin/employees").text
        assert "stops from" in page

    def _edit(self, client, roles, **kw):
        return client.post("/admin/employees/e1/edit", data={
            "first_name": "Jane", "last_name": "Doe", "active": "on",
            "roles_json": json.dumps(roles), **kw}).headers["location"]

    def test_new_rate_applies_from_this_week(self, admin_client, make_employee):
        emp = make_employee()
        self._save(admin_client, week="2026-06-21")
        this = salaried.pay_week(repo.load_settings()).isoformat()
        self._edit(admin_client, [emp["roles"][0] | {"hourly_rate": 25.0}])
        assert self._fixed() == [("2026-06-21", 40.0, 20.0), (this, 40.0, 25.0)]

    def test_other_edits_leave_them_alone(self, admin_client, make_employee):
        emp = make_employee()
        self._save(admin_client)
        before = repo.get_employee("e1").fixed_hours
        self._edit(admin_client, emp["roles"], phone="555-0100")
        assert repo.get_employee("e1").fixed_hours == before

    def test_removing_the_position_stops_them(self, admin_client, make_employee):
        make_employee()
        self._save(admin_client)
        there = self._edit(admin_client, [{"id": "r9", "title": "Host", "department": "Restaurant",
                                           "hourly_rate": 18}])
        assert "stop+after+this+pay+week" in there
        page = admin_client.get("/admin/employees").text
        assert "They no longer have this position." in page

    def test_holiday_page_says_who_is_left_out(self, admin_client, make_employee, make_shift):
        make_employee()
        make_employee(emp_id="e2", first="Sam", last="Lee")
        make_shift("2026-06-15T09:00:00", "2026-06-15T17:00:00", emp_id="e2")
        self._save(admin_client, week="2026-06-07")
        page = admin_client.get("/admin/holiday?holiday=2026-07-01").text
        assert "Not listed: Jane Doe." in page and "Sam Lee" in page

    def test_manager_sets_hours_but_sees_no_pay(self, data_dir, client, make_employee):
        (data_dir / "admin.json").write_text(json.dumps({
            "password_hash": security.hash_password(ADMIN_PASSWORD),
            "manager_password_hash": security.hash_password("manager-pass-456"),
            "settings": _settings_dict()}))
        client.post("/admin/login", data={"role": "manager", "password": "manager-pass-456"})
        make_employee(rate=37.13)
        assert "ok=" in self._save(client, week="2026-06-21")
        assert self._fixed() == [("2026-06-21", 40.0, 37.13)]
        q = "start=2026-06-21T00:00&end=2026-07-05T00:00"
        for url in ("/admin/employees", f"/admin/payroll?{q}", f"/admin/payroll/summary?{q}"):
            page = re.sub(r"minimum wage \$[\d.]+ \(student \$[\d.]+\)", "", client.get(url).text)
            assert "Jane Doe" in page and "37.13" not in page and not re.search(r"\$\s?\d", page)

    def test_signed_out(self, client, make_employee):
        make_employee()
        client.post(self.URL, data={"employee_id": "e1", "role_id": "r1", "hours": "40", "week": "2026-06-21"})
        assert self._fixed() == []
