"""Open hours (regular week, seasons, holidays, special dates), staffing needs
(slots and hourly minimums), and how both feed the schedule."""

from __future__ import annotations

from datetime import date, datetime

import pytest

from app import hours, repo, schedule, staffing
from app.models import (
    BusinessHours, OpenHoursDay, ScheduledShift, Season, SpecialDay, StaffingMinimum,
    StaffingPlan, StaffingSlot,
)

WEEK = date(2026, 11, 8)    # Sunday
FRI = date(2026, 11, 13)


@pytest.fixture
def setup(settings_writer, make_employee):
    settings_writer()
    s = repo.load_settings()
    for wd in range(7):   # Mon..Sun: 4p–11p, Fri/Sat 4p–1a
        s.open_hours.days[wd] = OpenHoursDay(open="16:00", close="01:00" if wd in (4, 5) else "23:00")
    repo.save_settings(s)
    make_employee(emp_id="e1", first="Ana", last="Ruiz", roles=[
        {"id": "r1", "title": "Server", "department": "Restaurant", "hourly_rate": 18.0}])
    make_employee(emp_id="e2", first="Ben", last="Ode", roles=[
        {"id": "r2", "title": "Server", "department": "Restaurant", "hourly_rate": 18.0}])
    return s


def _slot(start="open", end="close", counts=None, title="Server", **kw):
    return StaffingSlot(id=repo.new_id(), department="Restaurant", role_title=title,
                        start=start, end=end, counts=counts or [1] * 7, **kw)


def _shift(start, end, emp="e1"):
    return ScheduledShift(id=repo.new_id(), employee_id=emp, department="Restaurant",
                          role_title="Server", start=start, end=end)


class TestHours:
    def test_regular_season_and_dates(self, setup):
        bh = BusinessHours(
            seasons=[
                Season(id="a", name="Fall", start="2026-11-01", end="2026-11-30",
                       days=[OpenHoursDay(open="12:00", close="22:00")] * 7),
                Season(id="b", name="Late fall", start="2026-11-10", end="2026-11-20",
                       days=[OpenHoursDay(open="13:00", close="22:00")] * 7),
            ],
            dates={"2026-11-14": SpecialDay(name="Tournament", mode="custom", open="09:00",
                                            close="02:00", staff_like=5),
                   "2026-11-12": SpecialDay(name="Staff party", mode="closed")},
        )
        hours.save(bh)
        s = repo.load_settings()
        assert hours.day_hours(date(2026, 10, 30), s).label == "4p–1a"
        assert hours.day_hours(date(2026, 11, 9), s).source == "Fall"
        later = hours.day_hours(date(2026, 11, 11), s)
        assert later.source == "Late fall" and later.label == "1p–10p"
        closed = hours.day_hours(date(2026, 11, 12), s)
        assert closed.closed_by_date and not closed.is_open and closed.kind == "special"
        special = hours.day_hours(date(2026, 11, 14), s)
        assert special.close == datetime(2026, 11, 15, 2) and special.staff_like == 5

    def test_holiday_defaults_to_normal(self, setup):
        dh = hours.day_hours(date(2026, 12, 25), repo.load_settings())
        assert dh.kind == "holiday" and dh.source == "Christmas Day" and dh.label == "4p–1a"
        rows = hours.date_rows(2026, hours.load())
        assert len(rows) == 9 and all(r.entry.mode == "normal" for r in rows)

    def test_custom_needs_times(self):
        with pytest.raises(ValueError):
            SpecialDay(mode="custom")


class TestStaffing:
    def test_refs_follow_hours(self, setup):
        s = repo.load_settings()
        dh = hours.day_hours(FRI, s)
        slot = _slot(start="close-120", end="close+30")
        assert staffing.need_times(slot, dh) == (datetime(2026, 11, 13, 23), datetime(2026, 11, 14, 1, 30))
        assert staffing.ref_label("close+30") == "Closing + 30m"
        assert staffing.ref_label("open-15") == "Opening − 15m"
        assert staffing.ref_label("18:30") == "6:30p"

    def test_closed_days(self, setup):
        s = repo.load_settings()
        s.open_hours.days[0] = OpenHoursDay()     # closed Mondays
        repo.save_settings(s)
        mon = hours.day_hours(date(2026, 11, 9), s)
        assert staffing.need_times(_slot(), mon) is None             # tied to opening
        assert staffing.need_times(_slot("08:00", "14:00"), mon)      # set times still apply
        hours.save(BusinessHours(dates={"2026-11-10": SpecialDay(name="Closed", mode="closed")}))
        tue = hours.day_hours(date(2026, 11, 10), s)
        assert staffing.need_times(_slot("08:00", "14:00"), tue) is None

    def test_match_minimums_and_needed(self, setup):
        plan = StaffingPlan(
            slots=[_slot("18:00", "close", counts=[2] * 7)],
            minimums=[StaffingMinimum(id="m", department="Restaurant", role_title="Server",
                                      start="open", end="close", counts=[1] * 7)])
        staffing.save(plan)
        schedule.add_shifts([
            _shift("2026-11-13T18:00:00", "2026-11-14T01:00:00", "e1"),
            ScheduledShift(id="open1", department="Restaurant", role_title="Server",
                           start="2026-11-13T18:00:00", end="2026-11-14T01:00:00"),
        ], 6)
        fri = schedule.analyze_week(WEEK).days[5]
        need = fri.needs[0]
        assert (need.count, need.filled, len(need.open), need.missing) == (2, 1, 1, 0)
        assert fri.gaps == ["Server: only 0 of 1 on shift 4p–6p"]
        # 4p..6p needs the minimum (1); from 6p the slot's 2.
        hours_from = [(fri.window_start.hour + i) % 24 for i in range(len(fri.needed))]
        needed = dict(zip(hours_from, fri.needed))
        assert (needed[16], needed[17], needed[18], needed[0]) == (1, 1, 2, 2)
        assert fri.short_hours[hours_from.index(18)]          # 1 on shift, 2 needed

    def test_fill_needs_creates_open_shifts(self, setup):
        staffing.save(StaffingPlan(slots=[_slot(counts=[0, 0, 0, 0, 2, 0, 0], note="Busy")]))
        wp = schedule.analyze_week(WEEK)
        assert wp.needed_total == 2 and wp.missing_total == 2
        assert schedule.fill_needs(wp, repo.load_settings()) == 2
        wp = schedule.analyze_week(WEEK)
        assert wp.missing_total == 0 and len(wp.open_shifts) == 2
        s = wp.open_shifts[0].shift
        assert (s.start, s.end, s.note, s.break_minutes) == (
            "2026-11-13T16:00:00", "2026-11-14T01:00:00", "Busy", 0)   # breaks off in test settings

    def test_holiday_staffed_like_saturday(self, setup):
        # Christmas 2026 is a Friday; staffed like a Saturday with short hours.
        staffing.save(StaffingPlan(slots=[_slot(counts=[0, 0, 0, 0, 1, 3, 0])]))
        hours.save(BusinessHours(dates={"2026-12-25": SpecialDay(
            mode="custom", open="12:00", close="18:00", staff_like=5)}))
        xmas = schedule.analyze_week(date(2026, 12, 20)).days[5]
        assert xmas.needed_total == 3
        assert xmas.needs[0].label == "12p–6p"
        assert xmas.business.source == "Christmas Day"


class TestRoutes:
    def test_needs_page_save_delete(self, admin_client, setup):
        assert "Staffing needs" in admin_client.get("/admin/schedule/needs").text
        r = admin_client.post("/admin/schedule/needs/save", data={
            "kind": "slot", "role": "Restaurant||Server",
            "start_kind": "time", "start_time": "18:00", "end_kind": "close", "end_offset": "30",
            "count_4": "2", "count_5": "2", "note": "Rush"})
        assert "ok=" in r.headers["location"]
        slot = staffing.load().slots[0]
        assert (slot.start, slot.end, slot.counts) == ("18:00", "close+30", [0, 0, 0, 0, 2, 2, 0])
        page = admin_client.get("/admin/schedule/needs").text
        assert "6p – Closing + 30m" in page

        r = admin_client.post("/admin/schedule/needs/save", data={
            "kind": "minimum", "role": "Restaurant||Server", "start_kind": "open",
            "end_kind": "close", "start_offset": "0", "end_offset": "0"})
        assert "err=" in r.headers["location"]                 # no counts
        r = admin_client.post("/admin/schedule/needs/delete", data={"kind": "slot", "id": slot.id})
        assert "Deleted" in r.headers["location"] and staffing.load().slots == []

    def test_hours_page_actions(self, admin_client, setup):
        page = admin_client.get("/admin/schedule/hours?month=2026-12").text
        assert "Christmas Day" in page and "Regular week" in page

        r = admin_client.post("/admin/schedule/hours/regular", data={
            **{f"open_{i}": "11:00" for i in range(7)}, **{f"close_{i}": "23:00" for i in range(7)}})
        assert "ok=" in r.headers["location"]
        assert repo.load_settings().open_hours.days[2].open == "11:00"
        r = admin_client.post("/admin/schedule/hours/regular", data={"open_0": "11:00"})
        assert "err=" in r.headers["location"]

        r = admin_client.post("/admin/schedule/hours/season/save", data={
            "name": "Summer", "start": "2027-06-15", "end": "2027-09-06",
            **{f"open_{i}": "10:00" for i in range(7)}, **{f"close_{i}": "01:00" for i in range(7)}})
        assert "Summer" in r.headers["location"]
        sid = hours.load().seasons[0].id
        assert admin_client.post("/admin/schedule/hours/season/save", data={
            "id": sid, "name": "Summer", "start": "2027-09-06", "end": "2027-06-15"}).headers["location"].count("err=")
        admin_client.post("/admin/schedule/hours/season/delete", data={"id": sid})
        assert hours.load().seasons == []

        r = admin_client.post("/admin/schedule/hours/date/save", data={
            "day": "2026-12-25", "name": "Christmas Day", "mode": "closed", "staff_like": ""})
        assert hours.load().dates["2026-12-25"].mode == "closed"
        assert hours.load().dates["2026-12-25"].name == ""      # holiday's own name not stored
        admin_client.post("/admin/schedule/hours/date/save", data={
            "day": "2026-12-25", "name": "", "mode": "normal", "staff_like": ""})
        assert "2026-12-25" not in hours.load().dates            # back to normal

        r = admin_client.post("/admin/schedule/hours/date/save", data={
            "day": "2026-12-24", "name": "", "mode": "custom", "open": "11:00", "close": "17:00"})
        assert "err=" in r.headers["location"]                   # a special date needs a name
        admin_client.post("/admin/schedule/hours/date/save", data={
            "day": "2026-12-24", "name": "Christmas Eve", "mode": "custom",
            "open": "11:00", "close": "17:00", "staff_like": "6"})
        assert hours.load().dates["2026-12-24"].staff_like == 6
        admin_client.post("/admin/schedule/hours/date/delete", data={"day": "2026-12-24"})
        assert hours.load().dates == {}

    def test_week_shows_needs_and_fills(self, admin_client, setup):
        staffing.save(StaffingPlan(slots=[_slot(counts=[0, 0, 0, 0, 1, 0, 0])]))
        page = admin_client.get(f"/admin/schedule?week={WEEK.isoformat()}").text
        assert "Staffing needs" in page and "0/1 filled" in page and "for unfilled needs" in page
        r = admin_client.post("/admin/schedule/needs/fill", data={
            "week": WEEK.isoformat(), "return_to": "/admin/schedule/day?date=2026-11-13"})
        assert r.headers["location"].startswith("/admin/schedule/day?date=2026-11-13&ok=Added+1")
        assert "1 open shift" in admin_client.get("/admin/schedule/day?date=2026-11-13").text
        assert "Staffing needs" in admin_client.get("/admin/schedule/month?month=2026-11").text
