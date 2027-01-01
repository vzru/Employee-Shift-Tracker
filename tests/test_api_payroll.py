"""Payroll and holiday pay over the JSON API. The web pages show the same
things, from the same code (app/payroll_pages.py)."""

from __future__ import annotations

import html
import json
import re
from datetime import date, timezone

import pytest

from app import changes, payroll, repo, schedule, versions
from app.models import FixedHours
from app.timeutil import now_local, parse_iso, to_offset_iso
from tests.api_client import MANAGER_PASSWORD, V1, approved, audit_log, error, lan, sign_in  # noqa: F401
from tests.conftest import ADMIN_PASSWORD, new_client
from tests.test_api_cash_integrity import together
from tests.test_api_schedule import planned

URL = f"{V1}/admin/payroll"
HOLIDAY = f"{V1}/admin/holiday"
THANKSGIVING = "2026-10-12"                             # a Monday
WEEK, NEXT = "2026-10-11T00:00", "2026-10-18T00:00"     # its pay week


def at(text: str) -> str:
    """A local time as the app sends it."""
    return to_offset_iso(parse_iso(text))


PERIOD = {"start": at(WEEK), "end": at(NEXT)}


@pytest.fixture
def setup(lan, settings_writer, make_employee, make_shift, monkeypatch):
    """The week of Thanksgiving. Ana worked the day itself and is still
    clocked in on Thursday; Bo is a student under the minimum wage; Cy is
    salaried; Dee didn't come. Before it, Ana worked in two positions."""
    monkeypatch.setattr(repo, "sweep", lambda *a, **k: ([], {}))
    settings_writer(holiday_enabled=True, ot_enabled=True)
    make_employee("e1", "Ana", "Ruiz", rate=20)
    make_employee("e2", "Bo", "Chen", rate=15, student=True)
    make_employee("e3", "Cy", "Dale", rate=30)
    make_employee("e4", "Dee", "Eng", rate=20)
    make_employee("e5", "Flo", "Gray", rate=20)         # nothing at all
    people = repo.load_employees()
    people[2].fixed_hours = [FixedHours(id="f1", start="2026-10-04", hours=40, role_id="r1",
                                        role_title="Cook", department="Restaurant", hourly_rate=30)]
    repo.save_employees(people)
    host = dict(role_id="r2", role_title="Host", rate=18.0)
    for day, kw in (("2026-09-15", {}), ("2026-09-22", {}), ("2026-10-06", host)):
        make_shift(f"{day}T09:00:00", f"{day}T17:00:00", emp_id="e1", **kw)
    make_shift("2026-09-16T09:00:00", "2026-09-16T17:00:00", emp_id="e2", rate=15)
    make_shift("2026-10-12T09:00:00", "2026-10-12T17:00:00", emp_id="e1", shift_id="day")
    make_shift("2026-10-13T09:00:00", "2026-10-13T17:00:00", emp_id="e1", shift_id="after", **host)
    make_shift("2026-10-15T09:00:00", None, emp_id="e1", shift_id="open")
    make_shift("2026-10-14T09:00:00", "2026-10-14T11:00:00", emp_id="e2", shift_id="short", rate=15)
    make_shift("2026-10-16T09:00:00", "2026-10-16T15:00:00", emp_id="e2", shift_id="auto", rate=15,
               auto_clocked_out=True)
    schedule.add_shifts([
        planned("before", "e1", "2026-10-06T09:00", "2026-10-06T17:00"),
        planned("next", "e1", "2026-10-13T09:00", "2026-10-13T17:00", break_minutes=30),
        planned("missed", "e2", "2026-10-13T09:00", "2026-10-13T17:00"),
        planned("gone", "e4", "2026-10-14T09:00", "2026-10-14T17:00")], 6)
    return lan


@pytest.fixture
def admin(setup):
    return sign_in(approved(admin=True))


@pytest.fixture
def manager(setup):
    return sign_in(approved(admin=True), "manager")


def at_main_pc(role: str = "admin"):
    """The web's pages, at the main PC."""
    client = new_client()
    password = ADMIN_PASSWORD if role == "admin" else MANAGER_PASSWORD
    r = client.post("/admin/login", data={"role": role, "password": password})
    assert r.headers["location"] == "/admin"
    return client


def good(r) -> dict:
    assert r.status_code == 200, r.text
    return r.json()


def read(client, path: str = "", **period) -> dict:
    return good(client.get(URL + path, params={**PERIOD, **period}))


def keys(answer) -> set[str]:
    if isinstance(answer, dict):
        return set(answer) | {k for v in answer.values() for k in keys(v)}
    return {k for v in answer for k in keys(v)} if isinstance(answer, list) else set()


class TestThePeriod:
    def test_quick_picks(self, manager):
        got = good(manager.get(f"{URL}/periods"))
        assert got["pay_week_text"] == payroll.pay_week_text(repo.load_settings())
        assert [p["label"] for p in got["periods"]] == [
            "This pay week", "Last pay week", "Last 2 pay weeks"]
        this, last, two = got["periods"]
        start, end = payroll.pay_week_preset(repo.load_settings())
        assert (this["start"], this["end"]) == (to_offset_iso(start), to_offset_iso(end))
        assert last["end"] == two["end"] == this["start"] and two["start"] < last["start"]
        # Each can be sent back just as it is.
        assert good(manager.get(URL, params={k: last[k] for k in ("start", "end")}))["start"] == last["start"]

    @pytest.mark.parametrize("path", ["", "/summary", "/export.csv"])
    def test_refused(self, admin, path):
        def ask(**period):
            return admin.get(URL + path, params=period)
        for start, end in ((PERIOD["end"], PERIOD["start"]), (PERIOD["start"], PERIOD["start"])):
            assert error(ask(start=start, end=end), 400, "validation_failed")["fields"] == {
                "end": "The end must be after the start."}
        assert error(ask(start=at(WEEK), end="2206-10-18T00:00:00-04:00"), 400,
                     "validation_failed")["fields"] == {"end": "Choose a valid start and end."}
        assert error(ask(start=at(WEEK), end=at("2062-10-18T00:00")), 400, "validation_failed")["fields"] == {
            "end": "Choose a period of 10 years or less."}
        error(ask(start="2026-10-11T00:00", end=at(NEXT)), 422, "offset_required")
        for wrong in ("2026-10-18", "9999-12-31T00:00:00-05:00", "0001-01-01T00:00:00+14:00", "x"):
            assert set(error(ask(start=at(WEEK), end=wrong), 422, "invalid_request")["fields"]) == {"end"}
        assert set(error(ask(), 422, "invalid_request")["fields"]) == {"start", "end"}

    def test_any_offset_is_the_same_moment(self, admin):
        in_utc = parse_iso(WEEK).astimezone(timezone.utc)
        assert read(admin, start=f"{in_utc:%Y-%m-%dT%H:%M:%SZ}") == read(admin)


class TestThePreview:
    def test_everyone_with_something_in_it(self, admin):
        got = read(admin)
        assert got["period_label"] == "Oct 11, 2026 – Oct 17, 2026" and got["alignment_note"] is None
        assert got["holidays"] == [{"date": THANKSGIVING, "name": "Thanksgiving"}]
        # Dee only on the schedule, and Flo not at all.
        assert [e["name"] for e in got["employees"]] == ["Ana Ruiz", "Bo Chen", "Cy Dale", "Dee Eng"]
        assert got["has_schedule"] and got["scheduled_total"] == 23.5
        ana, bo, cy, dee = got["employees"]
        # 304 in regular wages and 4% on it, over 20: her 12 hours as Cook at
        # 1.5x on the day, and her 8 as Host.
        owed = 24.13                                    # (464 + 18.56) / 20
        assert ana["holiday_details"] == [{"name": "Thanksgiving", "date": THANKSGIVING, "pay": owed}]
        assert {k: ana[k] for k in ana if k.endswith(("_hours", "_pay", "_total", "variance"))} == {
            "regular_hours": 8, "premium_hours": 8, "overtime_hours": 0, "total_hours": 16,
            "fixed_hours": 0, "scheduled_hours": 7.5, "hours_variance": 8.5, "regular_pay": 144,
            "overtime_pay": 0, "premium_pay": 240, "holiday_pay": owed, "holiday_total": 264.13,
            "total_pay": 408.13, "vacation_pay": 16.33}
        assert [(p["role_title"], p["hours"], p["pay"], p["rates"]) for p in ana["positions"]] == [
            ("Cook", 8, 240, [20]), ("Host", 8, 144, [18])]
        assert ana["open_shift_count"] == ana["flag_count"] == 1
        [flagged] = ana["flagged_shifts"]
        assert flagged == {"shift_id": "open", "week_key": "2026-10-11", "role_title": "Cook",
                           "reasons": ["Open — no clock-out"], "department": "Restaurant",
                           "clock_in": at("2026-10-15T09:00"), "clock_out": None, "hours": None}
        assert (bo["below_min_wage_count"], bo["short_shift_count"], bo["auto_clocked_out_count"]) == (2, 1, 1)
        assert [f["reasons"] for f in bo["flagged_shifts"]] == [
            ["Under 3h", "Below min wage ($16.90)"], ["Auto clock-out", "Below min wage ($16.90)"]]
        assert (cy["fixed_hours"], cy["total_pay"], cy["hours_variance"]) == (40, 1200, 0)
        assert dee["positions"] == [] and (dee["scheduled_hours"], dee["hours_variance"]) == (8, -8)
        assert got["totals"] == {
            "regular_hours": 56, "premium_hours": 8, "overtime_hours": 0, "total_hours": 64,
            "open_shifts": 1, "auto_closed": 1,
            "total_pay": round(sum(e["total_pay"] for e in got["employees"]), 2),
            "holiday_total": round(sum(e["holiday_total"] for e in got["employees"]), 2),
            "vacation_pay": round(sum(e["vacation_pay"] for e in got["employees"]), 2)}

    def test_by_week_and_by_role(self, admin):
        got = read(admin, start=at("2026-10-04T00:00"))
        ana = [w for w in got["by_week"] if w["employee_id"] == "e1"]
        assert ana == [{"employee_id": "e1", "name": "Ana Ruiz", "week_start": at(day), "hours": hours}
                       for day, hours in (("2026-10-04T00:00", 8), (WEEK, 16))]
        roles = [(r["name"], r["role_title"], r["hours"], r["pay"]) for r in got["by_role"]]
        assert roles[:2] == [("Ana Ruiz", "Cook", 8, 240), ("Ana Ruiz", "Host", 16, 288)]

    @pytest.mark.parametrize("role", ["admin", "manager"])
    @pytest.mark.parametrize("start", [WEEK, "2026-09-13T00:00", "2026-10-14T06:00"])
    def test_same_as_the_web(self, setup, role, start):
        got = read(sign_in(approved(admin=True), role), start=at(start))
        page = at_main_pc(role).get("/admin/payroll", params={"start": start, "end": NEXT}).text
        shown = json.loads(html.unescape(re.search(r"payrollTables\((\{.*?\})\)'", page).group(1)))
        theirs = [{k: v for k, v in row.items() if k not in ("position", "student", "below_min_wage")}
                  for row in shown["main"]]
        ours = got["employees"]
        for row, e in zip(theirs, ours, strict=True):
            for f, g in zip(row.pop("flagged_shifts"), e["flagged_shifts"], strict=True):
                assert (f["reasons"], at(f["clock_in"]), f["hours"]) == (g["reasons"], g["clock_in"], g["hours"])
            paid = [f"{h['name']} ${h['pay']:.2f}" if "pay" in h else h["name"]
                    for h in e["holiday_details"]]
            assert row.pop("holiday_details") == paid
            assert row == {k: v for k, v in e.items() if k not in ("holiday_details", "flagged_shifts")}
        assert [(w["name"], at(w["week_start"] + "T00:00"), w["hours"]) for w in shown["weekly"]] == [
            (w["name"], w["week_start"], w["hours"]) for w in got["by_week"]]
        assert shown["role"] == [{k: v for k, v in r.items() if k != "employee_id"} for r in got["by_role"]]
        for text in [got["period_label"], got["alignment_note"], f"{got['scheduled_total']:.2f}"]:
            assert text is None or text in html.unescape(page)

    def test_a_split_pay_week_and_the_policy_off(self, admin):
        s = repo.load_settings()
        s.holiday_pay.enabled = False
        repo.save_settings(s)
        got = read(admin, start=at("2026-10-12T06:00"))
        assert "splits a pay week" in got["alignment_note"] and got["holidays"] == []
        assert got["employees"][0]["holiday_details"] == [] and got["totals"]["holiday_total"] == 0

    def test_over_48_hours_and_counted_twice(self, admin, make_shift):
        for day in range(12, 18):
            make_shift(f"2026-10-{day}T06:00:00", f"2026-10-{day}T16:00:00", emp_id="e3", rate=30)
        cy = next(e for e in read(admin)["employees"] if e["name"] == "Cy Dale")
        assert cy["excess_hours_weeks"] == ["Oct 11"]
        assert cy["fixed_and_shifts"] == [
            "60.00 h of shifts in the week of Oct 11 on top of their fixed hours"]

    def test_nothing_and_nobody(self, lan):
        got = read(sign_in(approved(admin=True)))
        assert got["employees"] == got["by_week"] == got["by_role"] == []
        assert set(got["totals"].values()) == {0} and not got["has_schedule"]
        sheet = read(sign_in(approved(admin=True)), "/summary")
        assert sheet["employee_count"] == 0 and sheet["salaried"] is sheet["stat_pay"] is None

    def test_a_shift_filed_in_another_week(self, admin, make_shift):
        """``week_key`` is the file it's in, where it can be corrected."""
        make_shift("2026-10-10T20:00:00", "2026-10-10T22:00:00", emp_id="e4", shift_id="moved")
        repo.update_shift(date(2026, 10, 4), "moved", "2026-10-11T20:00:00", "2026-10-11T22:00:00")
        dee = next(e for e in read(admin, start=at("2026-10-04T00:00"))["employees"]
                   if e["employee_id"] == "e4")
        assert [(f["shift_id"], f["week_key"]) for f in dee["flagged_shifts"]] == [("moved", "2026-10-04")]


class TestTheSummary:
    def test_what_is_printed(self, admin):
        got = read(admin, "/summary")
        assert (got["day_count"], got["employee_count"], got["shift_count"]) == (7, 3, 4)
        assert got["day_labels"][0] == "Sun Oct 11" and not got["multi_week"]
        assert got["holidays"] == ["Thanksgiving Mon Oct 12"]
        ana = got["employees"][0]
        cook, host = ana["positions"]
        assert (ana["name"], ana["total_hours"], cook["label"], host["label"]) == ("Ana Ruiz", 16, "Cook", "Host")
        [week] = cook["weeks"]
        assert week["week_start"] == at(WEEK) and week["label"] == "Oct 11"
        assert week["days"] == [[], [{"hours": 8, "holiday_hours": 8}], [], [],
                                [{"hours": None, "holiday_hours": 0}], [], []]
        # The salaried have a table of their own, and aren't in the hours above.
        cy = {"name": "Cy Dale", "hours": [40], "total_hours": 40}
        assert got["salaried"] == {
            "weeks": ["Oct 11"], "employees": [{**cy, "positions": [{**cy, "name": "Cook"}]}],
            "total": {**cy, "name": "Total"}, "also_worked": []}
        assert (got["regular_hours"], got["salaried_hours"], got["total_hours"]) == (16, 40, 64)
        assert got["departments"][-1] == {
            "department": "Public holiday pay", "hours": 0, "pay": got["holiday_pay"]}
        assert got["total_payable"] == round(got["total_wages"] + got["vacation_pay"], 2)
        assert "minimum wage $17.95" in got["rules"]
        assert "Shift(s) paid below the minimum wage: Bo Chen" in got["attention"]
        stat = got["stat_pay"]
        assert stat["holidays"] == [{"name": "Thanksgiving", "day": "Mon Oct 12"}]
        assert stat["windows"] == ["Sep 13 – Oct 10"] and stat["in_salary"] == ["Cy Dale"]
        line = stat["employees"][0]
        assert (line["name"], line["window_hours"], line["hours"], line["pay"]) == ("Ana Ruiz", [24], [1.2], 24.13)
        assert [p["name"] for p in line["positions"]] == ["Cook", "Host"]
        assert stat["total"]["pay"] == got["holiday_pay"]

    def test_for_a_manager(self, admin, manager):
        theirs, ours = read(admin, "/summary"), read(manager, "/summary")
        assert keys(theirs) - keys(ours) == {
            "regular_pay", "overtime_pay", "premium_pay", "holiday_pay", "total_wages", "vacation_pay",
            "total_payable", "department_pay_total", "pay", "no_rate"}
        assert ours["rules"] == theirs["rules"].replace("; minimum wage $17.95 (student $16.90)", "")
        assert [d["department"] for d in ours["departments"]] == ["Restaurant"]
        assert not any("minimum wage" in text for text in ours["attention"])
        assert ours["stat_pay"]["employees"][0]["hours"] == [1.2]

    def test_several_weeks(self, admin):
        got = read(admin, "/summary", start=at("2026-09-13T00:00"))
        assert got["multi_week"] and got["day_labels"] == ["Sun", "Mon", "Tue", "Wed", "Thu", "Fri", "Sat"]
        cook = got["employees"][0]["positions"][0]
        assert [w["label"] for w in cook["weeks"]] == ["Sep 13", "Sep 20", "Oct 11"]
        assert got["salaried"]["weeks"] == ["Oct 4", "Oct 11"]

    def test_only_holiday_pay(self, admin):
        """Someone with nothing but that has one line, with no week."""
        week = date(2026, 10, 11)
        for s in repo.load_week_shifts(week):
            if s.employee_id == "e2":
                repo.set_shift_voided(week, s.id, True)
        bo = next(e for e in read(admin, "/summary")["employees"] if e["name"] == "Bo Chen")
        assert bo["positions"] == [{
            "label": "—", "regular_hours": 0, "premium_hours": 0, "overtime_hours": 0, "total_hours": 0,
            "weeks": [{"week_start": None, "label": "—", "days": [[]] * 7, "hours": 0}]}]


class TestTheCsv:
    def test_the_same_file_as_the_web(self, admin):
        for start, name in ((WEEK, "payroll_2026-10-11_to_2026-10-17.csv"),
                            ("2026-10-11T06:00", "payroll_2026-10-11_0600_to_2026-10-18_0000.csv")):
            ours = admin.get(f"{URL}/export.csv", params={**PERIOD, "start": at(start)})
            web = at_main_pc().get("/admin/payroll/export", params={"start": start, "end": NEXT})
            assert ours.status_code == web.status_code == 200

            def lines(r):                               # without when it was made
                return [x for x in r.content.split(b"\r\n") if not x.startswith(b"Generated ")]
            assert lines(ours) == lines(web) and ours.content.startswith(b"\xef\xbb\xbf")
            for header in ("content-type", "content-disposition"):
                assert ours.headers[header] == web.headers[header]
            assert ours.headers["content-disposition"] == f'attachment; filename="{name}"'
            assert ours.headers["cache-control"] == "no-store"

    def test_only_for_the_admin(self, manager):
        error(manager.get(f"{URL}/export.csv", params=PERIOD), 403, "admin_only")
        # Whatever period: who's asking comes first.
        error(manager.get(f"{URL}/export.csv", params={**PERIOD, "end": PERIOD["start"]}), 403, "admin_only")


class TestHolidayPay:
    def test_which_to_pick(self, manager):
        got = good(manager.get(HOLIDAY))["holidays"]
        today = now_local().date()
        past = [h["date"] for h in got if h["past"]]
        coming = [h["date"] for h in got if not h["past"]]
        assert len(got) == 27 and [h["date"] for h in got] == past + coming
        assert past == sorted(past, reverse=True) and coming == sorted(coming)
        assert max(past) < today.isoformat() <= min(coming)
        newest = date.fromisoformat(past[0])
        assert got[0]["label"] == f"{got[0]['name']} {newest:%b} {newest.day}, {newest.year}"

    def test_a_holiday(self, admin):
        got = good(admin.get(f"{HOLIDAY}/{THANKSGIVING}"))
        assert (got["holiday"], got["holiday_name"], got["policy_enabled"], got["premium_multiplier"]) == (
            THANKSGIVING, "Thanksgiving", True, 1.5)
        assert (got["window_start"], got["window_end"]) == (at("2026-09-13T00:00"), at(WEEK))
        assert got["window_label"] == "Sep 13, 2026 – Oct 10, 2026" and got["in_salary"] == ["Cy Dale"]
        ana, bo = got["rows"]
        assert ana == {
            "employee_id": "e1", "name": "Ana Ruiz", "eligible": True, "regular_hours": 24,
            "overtime_hours": 0, "holiday_hours": 1.2, "holiday_hours_with_vacation": 1.25,
            "regular_wages": 464, "overtime_pay": 0, "vacation_pay": 18.56, "vacation_pay_percent": 4,
            "holiday_pay": 24.13, "zero_rate_hours": 0, "open_shift_count": 0, "auto_closed_count": 0,
            "worked_holidays": [], "around": {
                "last_before": {"date": "2026-10-06", "department": "Restaurant", "role_title": "Cook",
                                "start": at("2026-10-06T09:00"), "end": at("2026-10-06T17:00"),
                                "worked": True, "status": "on_time", "absence_note": ""},
                "first_after": {"date": "2026-10-13", "department": "Restaurant", "role_title": "Cook",
                                "start": at("2026-10-13T09:00"), "end": at("2026-10-13T17:00"),
                                "worked": True, "status": "on_time", "absence_note": ""}}}
        assert bo["around"]["last_before"] is None
        assert (bo["around"]["first_after"]["status"], bo["around"]["first_after"]["worked"]) == ("no_show", False)
        assert got["totals"]["holiday_pay"] == round(ana["holiday_pay"] + bo["holiday_pay"], 2)
        assert (got["ineligible"], got["version"]) == ([], versions.of(set()))

    def test_for_a_manager(self, admin, manager):
        theirs, ours = (good(c.get(f"{HOLIDAY}/{THANKSGIVING}")) for c in (admin, manager))
        assert keys(theirs) - keys(ours) == {
            "regular_wages", "overtime_pay", "vacation_pay", "vacation_pay_percent", "holiday_pay",
            "zero_rate_hours"}
        assert ours["totals"] == {"regular_hours": 32, "holiday_hours": 1.6,
                                  "holiday_hours_with_vacation": 1.67}
        assert ours["version"] == theirs["version"]

    def test_an_earlier_holiday_in_the_four_weeks(self, admin, manager):
        """Those hours are left out with the policy on, and counted with it
        off, where the person is told to take them off."""
        for on, regular in ((True, 16), (False, 24)):
            s = repo.load_settings()
            s.holiday_pay.enabled = on
            repo.save_settings(s)
            ana = good(admin.get(f"{HOLIDAY}/2026-11-09"))["rows"][0]
            assert ana["worked_holidays"] == [
                {"name": "Thanksgiving", "date": THANKSGIVING, "hours": 8, "wages": 160}]
            assert ana["regular_hours"] == regular - 8 and ana["open_shift_count"] == 1
        ours = good(manager.get(f"{HOLIDAY}/2026-11-09"))
        assert ours["rows"][0]["worked_holidays"] == [
            {"name": "Thanksgiving", "date": THANKSGIVING, "hours": 8}]
        assert ours["holiday_name"] is None and ours["policy_enabled"] is False

    def test_nobody_worked_and_dates_that_arent(self, manager):
        got = good(manager.get(f"{HOLIDAY}/2026-07-01"))
        assert got["rows"] == [] and got["totals"] is None
        for wrong in ("2026-02-30", "1999-12-25", "2200-01-01", "9999-12-31", "x", "eligibility"):
            assert set(error(manager.get(f"{HOLIDAY}/{wrong}"), 422, "invalid_request")["fields"]) == {"date"}


class TestEligibility:
    def save(self, client, who, version=None, **more):
        body = {"holiday": THANKSGIVING, "ineligible": who, **more}
        if version is not None:
            body["version"] = version
        return client.post(f"{HOLIDAY}/eligibility", json=body)

    def test_saved_and_used(self, setup, manager, admin):
        none = versions.of(set())
        before = changes.now()
        got = good(self.save(manager, ["e2"], none))
        assert changes.since(*before)[2] == ["holidays"]
        assert got["message"] == "Eligibility saved"
        assert got["result"] == {"holiday": THANKSGIVING, "ineligible": ["e2"],
                                 "version": versions.of({"e2"})}
        assert [r["eligible"] for r in got["view"]["rows"]] == [True, False]
        assert got["view"]["totals"]["regular_hours"] == 24 and "holiday_pay" not in keys(got)
        bo = next(e for e in read(admin)["employees"] if e["name"] == "Bo Chen")
        assert bo["holiday_details"] == [] and bo["holiday_pay"] == 0
        assert read(admin, "/summary")["stat_pay"]["not_eligible"] == ["Bo Chen (Thanksgiving)"]
        [entry] = [e for e in audit_log(setup) if e["action"] == "holiday_eligibility_set"]
        assert (entry["holiday"], entry["ineligible"], entry["actor"], entry["via"]) == (
            THANKSGIVING, ["e2"], "manager", "api")
        # And back, which the admin sees in dollars.
        got = good(self.save(admin, [], got["result"]["version"]))
        assert got["result"]["ineligible"] == [] and got["view"]["totals"]["holiday_pay"] > 0

    def test_a_version_is_needed_and_has_to_be_the_latest(self, manager, admin):
        none = versions.of(set())
        error(self.save(manager, ["e2"]), 428, "version_required")
        good(self.save(admin, ["e1"], none))
        said = error(self.save(manager, ["e2"], none), 409, "version_conflict")
        assert said["details"]["current"] == {"holiday": THANKSGIVING, "ineligible": ["e1"],
                                              "version": versions.of({"e1"})}
        assert repo.load_holiday_ineligible(date(2026, 10, 12)) == {"e1"}

    def test_two_devices_at_once(self, manager, admin):
        none = versions.of(set())
        got = together(*((c, f"{HOLIDAY}/eligibility", {
            "holiday": THANKSGIVING, "ineligible": [who], "version": none})
            for c, who in ((manager, "e1"), (admin, "e2"))))
        assert sorted(r.status_code for r in got) == [200, 409]
        kept = ("e1", "e2")[[r.status_code for r in got].index(200)]
        assert repo.load_holiday_ineligible(date(2026, 10, 12)) == {kept}

    def test_someone_not_listed_stays_marked(self, manager):
        """As on the web page, which can only untick who it lists."""
        day = date(2026, 10, 12)
        repo.set_holiday_ineligible(day, {"e2", "e5", "left"})
        screen = good(manager.get(f"{HOLIDAY}/{THANKSGIVING}"))
        assert screen["ineligible"] == ["e2", "e5", "left"]
        got = good(self.save(manager, ["e1"], screen["version"]))
        assert got["result"]["ineligible"] == ["e1", "e5", "left"]
        # Sending them all back is fine too, and so is the same one twice.
        good(self.save(manager, ["e1", "e5", "left", "e1"], got["result"]["version"]))
        assert repo.load_holiday_ineligible(day) == {"e1", "e5", "left"}

    def test_the_web_saves_the_same(self, setup):
        web, day = at_main_pc("manager"), date(2026, 10, 12)
        repo.set_holiday_ineligible(day, {"e5"})
        r = web.post("/admin/holiday/eligibility", data={
            "holiday": THANKSGIVING, "employee_ids": ["e1", "e2"], "eligible": ["e1"],
            "version": versions.of({"e5"})})
        assert r.headers["location"] == f"/admin/holiday?holiday={THANKSGIVING}&ok=Eligibility+saved"
        assert repo.load_holiday_ineligible(day) == {"e2", "e5"}

    def test_refused(self, setup, manager):
        none, before = versions.of(set()), changes.now()
        said = error(self.save(manager, ["e2", "nobody"], none), 400, "validation_failed")
        assert set(said["fields"]) == {"ineligible"}
        for body in ({"ineligible": "e2"}, {"ineligible": [1]}, {"holiday": "9999-12-25"}, {"holiday": None}):
            error(self.save(manager, [], none, **body), 422, "invalid_request")
        assert repo.load_holiday_ineligible(date(2026, 10, 12)) == set()
        assert changes.since(*before)[2] == []
        assert not [e for e in audit_log(setup) if e["action"] == "holiday_eligibility_set"]

    def test_saving_the_same_is_not_in_the_log(self, setup, manager):
        good(self.save(manager, [], versions.of(set())))
        assert not [e for e in audit_log(setup) if e["action"] == "holiday_eligibility_set"]


class TestYearsThatAreTypos:
    """One at either end of the calendar stopped the web's pages with an error."""

    @pytest.mark.parametrize("day", ["0001-01-01", "0026-10-12", "9999-12-31"])
    def test_on_the_web(self, setup, day):
        web = at_main_pc()
        assert "Enter a valid holiday date." in web.get("/admin/holiday", params={"holiday": day}).text
        r = web.post("/admin/holiday/eligibility", data={"holiday": day, "employee_ids": ["e1"]})
        assert r.headers["location"] == "/admin/holiday?err=Enter+a+valid+holiday+date."
        assert not (setup / "holidays.json").exists()
        for start, end in ((day, day), (f"{day}T00:00", NEXT), (WEEK, f"{day}T00:00")):
            asked = {"start": start, "end": end}
            assert "Choose a valid start and end." in web.get("/admin/payroll", params=asked).text
            for page in ("export", "summary"):
                assert web.get(f"/admin/payroll/{page}", params=asked).status_code == 303

    def test_the_first_and_last_that_are_allowed(self, setup):
        web = at_main_pc()
        for start, said in (("2016-10-18", "Period:"), ("2006-10-18", "Choose a period of 10 years or less.")):
            assert said in web.get("/admin/payroll", params={"start": start, "end": "2026-10-17"}).text
        for day in ("1900-01-01", "2199-12-30"):
            assert "window used" in web.get("/admin/holiday", params={"holiday": day}).text
            assert "Period:" in web.get("/admin/payroll", params={"start": day, "end": day}).text
        device = sign_in(approved(admin=True))
        for day in ("2000-01-01", "2199-12-31"):
            good(device.get(f"{HOLIDAY}/{day}"))
        good(device.get(URL, params={"start": at("2199-12-01T00:00"), "end": at("2199-12-31T00:00")}))


def test_needs_a_sign_in(setup):
    nobody = approved(admin=True)
    for path in ("payroll/periods", "payroll", "payroll/summary", "payroll/export.csv", "holiday",
                 f"holiday/{THANKSGIVING}"):
        error(nobody.get(f"{V1}/admin/{path}"), 401, "signed_out")
        error(approved().get(f"{V1}/admin/{path}"), 403, "device_not_allowed")
    error(nobody.post(f"{HOLIDAY}/eligibility", json={}), 401, "signed_out")
