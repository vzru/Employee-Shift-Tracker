"""Schedule setup over the JSON API: staffing needs, open hours, availability
and time off. The web pages' forms go through the same code
(app/schedule_setup.py)."""

from __future__ import annotations

import json
import uuid
from datetime import date, datetime, timedelta

import pytest

from app import (
    availability, changes, hours, repo, schedule, schedule_setup, security, staffing, versions,
)
from app.models import (
    Availability, BusinessHours, OpenHoursDay, Season, SpecialDay, StaffingMinimum, StaffingPlan,
    StaffingSlot, TimeOff,
)
from tests.api_client import V1, approved, audit_log, error, lan, sign_in  # noqa: F401
from tests.conftest import ADMIN_PASSWORD, new_client

URL = f"{V1}/admin/schedule"
OPEN = {"open": "11:00", "close": "23:00"}
CLOSED = {"open": None, "close": None}
ANY = {"mode": "any", "start": None, "end": None}
SLOT = {"department": "Restaurant", "role_title": "Cook", "counts": [1, 1, 1, 1, 2, 2, 0],
        "start": {"kind": "time", "time": "16:00"}, "end": {"kind": "close", "offset_minutes": 30}}


@pytest.fixture
def setup(lan, make_employee):
    """Two cooks and a host who left, the business open 11 to 11, and one of
    everything."""
    make_employee("e1", "Ana", "Ruiz")
    make_employee("e2", "Bo", "Chen", student=True)
    make_employee("e3", "Cy", "Dale", active=False, roles=[
        {"id": "r3", "title": "Host", "department": "Restaurant", "hourly_rate": 20}])
    settings = repo.load_settings()
    settings.open_hours.days = [OpenHoursDay(**OPEN) for _ in range(6)] + [OpenHoursDay()]
    repo.save_settings(settings)
    staffing.save(StaffingPlan(
        slots=[StaffingSlot(id="s1", department="Restaurant", role_title="Cook", start="open-30",
                            end="16:00", counts=[1] * 7, note="am"),
               StaffingSlot(id="s2", department="Gone", role_title="Juggler", start="16:00",
                            end="close", counts=[1] * 7)],
        minimums=[StaffingMinimum(id="m1", department="Restaurant", role_title="Cook",
                                  start="12:00", end="14:00", counts=[2] * 7)],
        budgets={"Restaurant": 1000.5}, employer_cost_percent=10))
    hours.save(BusinessHours(
        seasons=[Season(id="w", name="Winter", start="2026-12-10", end="2027-02-28",
                        days=[OpenHoursDay(open="12:00", close="01:00")] * 7)],
        dates={"2026-12-24": SpecialDay(name="Christmas Eve", mode="custom", open="10:00",
                                        close="16:00", staff_like=5)}))
    availability.save_availability("e1", Availability(
        days=[{"mode": "off"}, {"mode": "between", "start": "16:00", "end": "01:00"}],
        min_hours=20, max_hours=30, note="School"))
    return lan


@pytest.fixture
def manager(setup):
    return sign_in(approved(admin=True), "manager")


@pytest.fixture
def admin(setup):
    return sign_in(approved(admin=True))


@pytest.fixture
def web(setup):
    """The web's pages, at the main PC."""
    client = new_client()
    client.post("/admin/login", data={"password": ADMIN_PASSWORD})
    return client


def get(client, path: str, **query) -> dict:
    r = client.get(f"{URL}/{path}", params=query)
    assert r.status_code == 200, r.text
    return r.json()


def good(r, status: int = 200) -> dict:
    assert r.status_code == status, r.text
    return r.json()


def post(client, path: str, body: dict, key: str | None = None):
    return client.post(f"{URL}/{path}", json=body,
                       headers={"Idempotency-Key": key} if key else {})


def patch(client, path: str, **body):
    return client.patch(f"{URL}/{path}", json=body)


def delete(client, path: str, version: str | None, **query):
    return client.delete(f"{URL}/{path}", params=query,
                         headers={"If-Match": f'"{version}"'} if version else {})


def areas(do) -> list[str]:
    """The change-feed areas ``do`` bumped."""
    epoch, seq = changes.now()
    do()
    return changes.since(epoch, seq)[2]


def slot(need_id: str = "s1") -> StaffingSlot:
    return schedule_setup.find_need("slot", need_id)


class TestNeeds:
    def test_reading(self, admin, manager):
        got = get(admin, "needs")
        assert [s["id"] for s in got["slots"]] == ["s2", "s1"]          # by department
        assert got["slots"][1] == {
            "id": "s1", "version": versions.of(slot()), "time_label": "Opening − 30m – 4p",
            "department": "Restaurant", "role_title": "Cook", "counts": [1] * 7, "note": "am",
            "start": {"kind": "open", "time": None, "offset_minutes": -30},
            "end": {"kind": "time", "time": "16:00", "offset_minutes": None}}
        [minimum] = got["minimums"]
        assert minimum["id"] == "m1" and "note" not in minimum
        assert got["roles"] == [{"department": "Restaurant", "role_title": "Cook"},
                                {"department": "Restaurant", "role_title": "Host"}]
        assert [d["name"] for d in got["departments"]] == ["Gone", "Restaurant"]
        # Sunday first, as the week runs; closed then, so only set times count.
        assert [p["weekday"] for p in got["preview"]] == [6, 0, 1, 2, 3, 4, 5]
        sunday, monday = got["preview"][:2]
        assert (sunday["open_label"], sunday["people"]) == ("Closed", 0)
        assert monday["open_label"] == "11a–11p" and monday["window_start"] == "10:00"
        assert (monday["people"], monday["people_hours"]) == (2, 12.5)
        assert monday["needed"] == [1, 1, 2, 2] + [1] * 9      # from 10:30, so in the 10:00 hour
        assert got["labour_budgets"] == {
            "budgets": {"Restaurant": 1000.5}, "employer_cost_percent": 10.0,
            "departments": ["Restaurant"],
            "version": versions.of({"budgets": {"Restaurant": 1000.5},
                                    "employer_cost_percent": 10.0})}
        theirs = get(manager, "needs")
        assert "labour_budgets" not in theirs and "1000.5" not in json.dumps(theirs)
        del got["labour_budgets"]
        assert theirs == got

    def test_adding(self, manager, setup):
        key = str(uuid.uuid4())
        made = []
        assert areas(lambda: made.append(post(manager, "needs/slots", {**SLOT, "note": " pm "},
                                              key))) == ["schedule_setup"]
        got = good(made[0], 201)
        assert got == get(manager, "needs")["slots"][1] | {"id": got["id"]} or got["note"] == "pm"
        saved = slot(got["id"])
        assert (saved.start, saved.end, saved.note, saved.counts) == (
            "16:00", "close+30", "pm", SLOT["counts"])
        assert got["version"] == versions.of(saved)
        again = post(manager, "needs/slots", {**SLOT, "note": " pm "}, key)
        assert again.headers["Idempotent-Replayed"] == "true" and again.json() == got
        assert len(staffing.load().slots) == 3
        entry = audit_log(setup)[-1]
        assert (entry["action"], entry["actor"], entry["via"]) == (
            "staffing_slot_saved", "manager", "api")
        made = good(post(manager, "needs/minimums", {**SLOT, "role_title": "cook"}), 201)
        assert made["role_title"] == "Cook"                 # as the list spells it
        assert schedule_setup.find_need("minimum", made["id"]).end == "close+30"

    @pytest.mark.parametrize("change, field, says", [
        ({"role_title": "Juggler"}, "role_title", "Choose a role from the list."),
        ({"counts": [1] * 6}, "counts", "Send 7 numbers, Monday first."),
        ({"counts": [51] * 7}, "counts", "Each day takes 0 to 50 people."),
        ({"counts": [-1] + [1] * 6}, "counts", "Each day takes 0 to 50 people."),
        ({"counts": [0] * 7}, "counts", "Set how many people on at least one day."),
        ({"start": {"kind": "time"}}, "start.time", "Enter a start and an end."),
        ({"start": {"kind": "close", "offset_minutes": 30}}, "end", "Start and end can't be the same."),
        ({"end": {"kind": "open", "offset_minutes": -721}}, "end.offset_minutes",
         "At most 720 minutes before or after."),
        ({"note": "n" * 81}, "note", "At most 80 characters."),
    ])
    def test_what_isnt_allowed(self, manager, change, field, says):
        before = staffing.load()
        body = error(post(manager, "needs/slots", {**SLOT, **change}), 400, "validation_failed")
        assert body["fields"] == {field: says}
        sent = {"version": versions.of(slot()), **{k: v for k, v in SLOT.items() if k != "note"}}
        body = error(patch(manager, "needs/slots/s1", **{**sent, **change}), 400, "validation_failed")
        assert body["fields"] == {field: says}
        assert staffing.load() == before

    def test_changing_only_what_was_sent(self, manager):
        got = good(patch(manager, "needs/slots/s1", version=versions.of(slot()),
                         start={"offset_minutes": 15}))
        assert got["start"] == {"kind": "open", "time": None, "offset_minutes": 15}
        assert slot() == StaffingSlot(id="s1", department="Restaurant", role_title="Cook",
                                      start="open+15", end="16:00", counts=[1] * 7, note="am")
        # A time left from before is ignored once it follows closing.
        got = good(patch(manager, "needs/slots/s1", version=got["version"], end={"kind": "close"}))
        assert slot().end == "close" and got["end"]["time"] is None
        # A role nobody has any more can stay, and everything else change.
        good(patch(manager, "needs/slots/s2", version=versions.of(slot("s2")), note="x"))
        assert (slot("s2").role_title, slot("s2").note) == ("Juggler", "x")
        minimum = schedule_setup.find_need("minimum", "m1")
        good(patch(manager, "needs/minimums/m1", version=versions.of(minimum), counts=[3] * 7))
        assert schedule_setup.find_need("minimum", "m1").counts == [3] * 7
        body = error(patch(manager, "needs/minimums/m1", version=versions.of(
            schedule_setup.find_need("minimum", "m1")), note="x"), 400, "unknown_field")
        assert body["field"] == "note"

    def test_versions(self, manager, web):
        version = versions.of(slot())
        web.post("/admin/schedule/needs/save", data={
            "kind": "slot", "id": "s1", "role": "Restaurant||Cook", "start_time": "09:00",
            "end_time": "12:00", "count_0": "4"})
        for r in (patch(manager, "needs/slots/s1", version=version, note="mine"),
                  delete(manager, "needs/slots/s1", version)):
            body = error(r, 409, "version_conflict")
            assert body["details"]["current"] == get(manager, "needs")["slots"][1]
            assert body["message"].startswith("This standard shift was changed")
        error(patch(manager, "needs/slots/s1", note="mine"), 428, "version_required")
        error(delete(manager, "needs/slots/s1", None), 428, "version_required")
        assert slot().counts[0] == 4

    def test_deleting(self, manager, setup):
        got = good(delete(manager, "needs/slots/s1", versions.of(slot())))
        assert got["result"] == {"id": "s1"} and got["message"] == "Deleted"
        assert got["view"] == get(manager, "needs")
        assert [s["id"] for s in got["view"]["slots"]] == ["s2"]
        good(delete(manager, "needs/minimums/m1", got["view"]["minimums"][0]["version"]))
        assert staffing.load().minimums == []
        assert [e["action"] for e in audit_log(setup)[-2:]] == [
            "staffing_slot_deleted", "staffing_minimum_deleted"]
        # A slot isn't a minimum, and what's gone is gone.
        for path in ("needs/slots/s1", "needs/minimums/s2"):
            assert error(delete(manager, path, "x"), 404, "not_found")["message"] == (
                "That item no longer exists.")
            error(patch(manager, path, version="x"), 404, "not_found")

    def test_budgets(self, admin, manager, setup):
        now = get(admin, "needs")["labour_budgets"]
        assert error(patch(manager, "needs/budgets", version=now["version"], budgets={}), 403,
                     "admin_only")
        for sent, field in (({"budgets": {"Restaurant": -1}}, "budgets.Restaurant"),
                            ({"budgets": {"Typo": 5}}, "budgets.Typo"),
                            ({"budgets": {"Restaurant": None}}, "budgets.Restaurant"),
                            ({"employer_cost_percent": 51}, "employer_cost_percent"),
                            ({"employer_cost_percent": -1}, "employer_cost_percent")):
            body = error(patch(admin, "needs/budgets", version=now["version"], **sent), 400,
                         "validation_failed")
            assert list(body["fields"]) == [field], sent
        error(patch(admin, "needs/budgets", version="old", budgets={}), 409, "version_conflict")
        got = good(patch(admin, "needs/budgets", version=now["version"], employer_cost_percent=12.5))
        assert got == get(admin, "needs")["labour_budgets"]
        assert got["budgets"] == {"Restaurant": 1000.5} and got["employer_cost_percent"] == 12.5
        good(patch(admin, "needs/budgets", version=got["version"], budgets={"Restaurant": 0}))
        assert staffing.load().budgets == {"Restaurant": 0}
        good(patch(admin, "needs/budgets", version=get(admin, "needs")["labour_budgets"]["version"],
                   budgets={}))
        plan = staffing.load()
        assert plan.budgets == {} and plan.employer_cost_percent == 12.5 and len(plan.slots) == 2


def day_of(screen: dict, on: str) -> dict:
    return next(d for d in screen["days"] if d["date"] == on)


class TestOpenHours:
    def test_reading(self, manager):
        got = get(manager, "hours", month="2026-12")
        assert (got["month"], got["prev"], got["next"], got["year"]) == (
            "2026-12", "2026-11", "2027-01", 2026)
        assert (got["days"][0]["date"], got["days"][-1]["date"], len(got["days"])) == (
            "2026-11-29", "2027-01-02", 35)
        assert got["regular"] == {"version": versions.of(repo.load_settings().open_hours),
                                  "days": [OPEN] * 6 + [CLOSED]}
        [season] = got["seasons"]
        assert season == {"id": "w", "version": versions.of(hours.load().seasons[0]),
                          "name": "Winter", "start": "2026-12-10", "end": "2027-02-28",
                          "days": [{"open": "12:00", "close": "01:00"}] * 7}
        eve = day_of(got, "2026-12-24")
        assert eve["setting"] == {
            "date": "2026-12-24", "version": versions.of(hours.load().dates["2026-12-24"]),
            "saved": True, "holiday": None, "name": "Christmas Eve", "mode": "custom",
            "open": "10:00", "close": "16:00", "staff_like": 5, "hours_label": "10a–4p",
            "normal": {"open": "12:00", "close": "01:00"}, "normal_label": "12p–1a"}
        assert (eve["hours_kind"], eve["hours_source"], eve["staffed_like"]) == (
            "special", "Christmas Eve", 5)
        xmas = day_of(got, "2026-12-25")
        assert (xmas["holiday"], xmas["setting"]["name"], xmas["setting"]["saved"]) == (
            "Christmas Day", "Christmas Day", False)
        assert xmas["setting"]["version"] == versions.of(None)
        first = day_of(got, "2026-12-01")
        assert (first["open_label"], first["hours_kind"]) == ("11a–11p", "regular")
        assert day_of(got, "2026-12-06")["open"] is None
        assert [d["date"] for d in got["dates"]][-3:] == ["2026-12-24", "2026-12-25", "2026-12-26"]
        # The list can show another year than the calendar.
        other = get(manager, "hours", month="2026-12", year=2030)
        assert other["month"] == "2026-12" and {d["date"][:4] for d in other["dates"]} == {"2030"}
        assert get(manager, "hours")["month"] == get(manager, "hours")["this_month"]
        for asked in ({"month": "2026-13"}, {"year": 1999}, {"year": "x"}):
            error(manager.get(f"{URL}/hours", params=asked), 422, "invalid_request")

    def test_the_same_calendar_as_the_schedule(self, manager):
        """A day here is the day on the schedule's own screens."""
        days = {d["date"]: d for d in get(manager, "week", week="2026-12-24")["days"]}
        for d in get(manager, "hours", month="2026-12")["days"]:
            if d["date"] in days:
                del d["setting"]
                assert d.items() <= days[d["date"]].items()

    def test_the_regular_week(self, manager, setup):
        version = get(manager, "hours")["regular"]["version"]
        late = [{"open": "11:00", "close": "01:30"}] * 6 + [CLOSED]
        assert set(areas(lambda: good(patch(manager, "hours/regular", version=version,
                                            days=late)))) >= {"settings", "board"}
        now = repo.load_settings()
        assert [d.close for d in now.open_hours.days] == ["01:30"] * 6 + [""]
        entry = audit_log(setup)[-1]
        assert entry["action"] == "open_hours_saved" and entry["before"] != entry["after"]
        body = error(patch(manager, "hours/regular", version=version, days=late), 409,
                     "version_conflict")
        assert body["details"]["current"] == get(manager, "hours")["regular"]
        version = body["details"]["current"]["version"]
        for days, field in (([OPEN] * 6, "days"), ([OPEN] * 6 + [{"open": "11:00"}], "days.6"),
                            ([OPEN, {"open": "11:00", "close": "11:00"}] + [OPEN] * 5, "days.1"),
                            ([{"open": "9:00", "close": "17:00"}] + [OPEN] * 6, "days.0.open")):
            body = error(patch(manager, "hours/regular", version=version, days=days), 400,
                         "validation_failed")
            assert list(body["fields"]) == [field]
        assert repo.load_settings() == now

    def test_seasons(self, manager, setup):
        new = {"name": " Summer ", "start": "2027-06-15", "end": "2027-09-07", "days": [OPEN] * 7}
        key = str(uuid.uuid4())
        got = good(post(manager, "hours/seasons", new, key), 201)
        assert post(manager, "hours/seasons", new, key).json() == got
        assert [s["name"] for s in get(manager, "hours")["seasons"]] == ["Winter", "Summer"]
        assert day_of(get(manager, "hours", month="2027-07"), "2027-07-04")["hours_source"] == "Summer"
        for change, field in (({"name": " "}, "name"), ({"name": "n" * 41}, "name"),
                              ({"end": "2027-06-14"}, "end"), ({"days": [OPEN]}, "days"),
                              ({"days": [OPEN] * 6 + [{"close": "11:00"}]}, "days.6")):
            body = error(post(manager, "hours/seasons", {**new, **change}), 400, "validation_failed")
            assert list(body["fields"]) == [field]
            error(patch(manager, f"hours/seasons/{got['id']}", version=got["version"], **change),
                  400, "validation_failed")
        error(post(manager, "hours/seasons", {**new, "start": "June"}), 422, "invalid_request")
        changed = good(patch(manager, f"hours/seasons/{got['id']}", version=got["version"],
                             end="2027-09-01"))
        assert changed == {**got, "end": "2027-09-01", "version": changed["version"]}
        body = error(delete(manager, f"hours/seasons/{got['id']}", got["version"]), 409,
                     "version_conflict")
        assert body["details"]["current"] == changed
        gone = good(delete(manager, f"hours/seasons/{got['id']}", changed["version"],
                           month="2027-07", year=2028))
        assert gone["result"] == {"id": got["id"]} and gone["message"] == "Deleted Summer"
        # The same screen as asked for with the same month and year.
        assert gone["view"] == get(manager, "hours", month="2027-07", year=2028)
        for r in (delete(manager, f"hours/seasons/{got['id']}", "x"),
                  patch(manager, f"hours/seasons/{got['id']}", version="x")):
            assert error(r, 404, "not_found")["message"] == "That season no longer exists."
        assert [e["action"] for e in audit_log(setup)] == [
            "hours_season_saved", "hours_season_saved", "hours_season_deleted"]

    def test_a_holiday(self, manager):
        unset = versions.of(None)
        got = good(patch(manager, "hours/dates/2026-12-25", version=unset, mode="closed"))
        assert (got["saved"], got["name"], got["mode"]) == (True, "Christmas Day", "closed")
        # Its own name isn't stored, so it follows the holiday list.
        assert hours.load().dates["2026-12-25"] == SpecialDay(mode="closed")
        assert day_of(get(manager, "hours", month="2026-12"), "2026-12-25")["open_label"] == "Closed"
        error(patch(manager, "hours/dates/2026-12-25", version=unset, mode="normal"), 409,
              "version_conflict")
        got = good(patch(manager, "hours/dates/2026-12-25", version=got["version"], mode="custom",
                         open="10:00", close="15:00", staff_like=6))
        assert got["hours_label"] == "10a–3p" and got["staff_like"] == 6
        # Back to normal: nothing is kept.
        got = good(patch(manager, "hours/dates/2026-12-25", version=got["version"], mode="normal",
                         staff_like=None))
        assert (got["saved"], got["open"], got["version"]) == (False, None, unset)
        assert "2026-12-25" not in hours.load().dates

    def test_a_special_date(self, manager):
        unset = versions.of(None)
        for sent, field in (({"mode": "closed"}, "name"), ({"name": "n" * 41}, "name"),
                            ({"name": "NYE", "mode": "custom", "open": "18:00"}, "open"),
                            ({"name": "NYE", "mode": "custom", "open": "18:00", "close": "18:00"}, "open"),
                            ({"name": "NYE", "mode": "party"}, "mode"),
                            ({"name": "NYE", "staff_like": 7}, "staff_like")):
            body = error(patch(manager, "hours/dates/2026-12-31", version=unset, **sent), 400,
                         "validation_failed")
            assert list(body["fields"]) == [field], sent
        got = good(patch(manager, "hours/dates/2026-12-31", version=unset, name="NYE", mode="custom",
                         open="18:00", close="03:00"))
        assert got["hours_label"] == "6p–3a" and hours.load().dates["2026-12-31"].name == "NYE"
        error(delete(manager, "hours/dates/2026-12-31", None), 428, "version_required")
        gone = good(delete(manager, "hours/dates/2026-12-31", got["version"], month="2026-12"))
        assert gone["result"] == {"date": "2026-12-31"} and gone["message"] == "Removed"
        assert not day_of(gone["view"], "2026-12-31")["setting"]["saved"]
        assert error(delete(manager, "hours/dates/2026-12-31", unset), 404, "not_found")[
            "message"] == "That date has nothing set."
        for on in ("2026-02-30", "x", "1999-12-31"):
            error(patch(manager, f"hours/dates/{on}", version=unset, name="x"), 422, "invalid_request")


def version_of(employee_id: str) -> str:
    return versions.of(availability.load_availability().get(employee_id))


class TestAvailability:
    def test_reading(self, manager):
        got = get(manager, "availability")
        assert got["student_max_hours"] == 28
        # Only people who can be scheduled.
        ana, bo = got["employees"]
        assert ana == {
            "employee_id": "e1", "name": "Ana Ruiz", "student": False, "version": version_of("e1"),
            "days": [{**ANY, "mode": "off"}, {"mode": "between", "start": "16:00", "end": "01:00"}]
            + [ANY] * 5, "labels": ["Not available", "4p–1a"] + ["Any time"] * 5,
            "target_hours": 20.0, "max_hours": 30.0, "note": "School"}
        assert bo == {"employee_id": "e2", "name": "Bo Chen", "student": True,
                      "version": versions.of(None), "days": [ANY] * 7, "labels": ["Any time"] * 7,
                      "target_hours": None, "max_hours": None, "note": ""}

    def test_changing(self, manager, setup):
        sent = []
        assert areas(lambda: sent.append(patch(
            manager, "availability/e1", version=version_of("e1"), target_hours=None))) == [
                "schedule_setup"]
        got = good(sent[0])
        assert got == get(manager, "availability")["employees"][0]
        now = availability.load_availability()["e1"]
        assert (now.min_hours, now.max_hours, now.note, now.days[0].mode) == (None, 30, "School", "off")
        good(patch(manager, "availability/e2", version=versions.of(None), max_hours=12.5,
                   days=[{"mode": "off"}] * 7, note=" Exams "))
        now = availability.load_availability()["e2"]
        assert (now.max_hours, now.note, {d.mode for d in now.days}) == (12.5, "Exams", {"off"})
        assert audit_log(setup)[-1]["action"] == "availability_saved"
        body = error(patch(manager, "availability/e2", version=versions.of(None), note="x"), 409,
                     "version_conflict")
        assert body["details"]["current"] == get(manager, "availability")["employees"][1]
        error(patch(manager, "availability/zz", version="x"), 404, "not_found")

    def test_what_isnt_allowed(self, manager):
        for sent, field in (({"max_hours": 0}, "max_hours"), ({"max_hours": 100.5}, "max_hours"),
                            ({"target_hours": 31}, "target_hours"), ({"target_hours": 0}, "target_hours"),
                            ({"max_hours": 19}, "target_hours"), ({"note": "n" * 121}, "note"),
                            ({"days": [ANY] * 6}, "days"),
                            ({"days": [ANY, {"mode": "between", "start": "16:00"}] + [ANY] * 5}, "days.1"),
                            ({"days": [{"mode": "some"}] + [ANY] * 6}, "days.0.mode")):
            body = error(patch(manager, "availability/e1", version=version_of("e1"), **sent), 400,
                         "validation_failed")
            assert list(body["fields"]) == [field], sent


@pytest.fixture
def off(setup):
    """Time off: a request, one that's over, and one from long ago."""
    today = date.today()

    def at(days: int) -> str:
        return (today + timedelta(days=days)).isoformat()
    items = [TimeOff(id="ask", employee_id="e2", start=at(5), end=at(6), status="pending",
                     reason="exam", created_at="2026-12-01T09:00:00"),
             TimeOff(id="past", employee_id="e1", start=at(-20), end=at(-20), start_time="14:00"),
             TimeOff(id="old", employee_id="gone", start=at(-90), end=at(-80), status="denied")]
    availability.save_time_off(items)
    return {t.id: t for t in items}


def listed(client, **query) -> list[str]:
    return [t["id"] for t in get(client, "time-off", **query)["time_off"]]


class TestTimeOff:
    def test_reading(self, manager, off):
        assert listed(manager) == ["past", "ask"]
        assert listed(manager, all="true") == listed(manager, all="1") == ["old", "past", "ask"]
        ask = get(manager, "time-off")["time_off"][1]
        assert ask == {
            "id": "ask", "version": versions.of(off["ask"]), "employee_id": "e2", "name": "Bo Chen",
            "start": off["ask"].start, "end": off["ask"].end, "start_time": None, "end_time": None,
            "reason": "exam", "status": "pending", "label": availability.time_off_label(off["ask"]),
            "created_at": ask["created_at"]}
        assert ask["created_at"].startswith("2026-12-01T09:00:00")
        old = get(manager, "time-off", all="true")["time_off"][0]
        assert (old["name"], old["created_at"]) == ("(unknown)", None)

    def test_adding(self, manager, setup):
        new = {"employee_id": "e1", "start": "2030-07-01"}
        key = str(uuid.uuid4())
        got = good(post(manager, "time-off", {**new, "reason": " trip "}, key), 201)
        assert post(manager, "time-off", {**new, "reason": " trip "}, key).json() == got
        [saved] = availability.load_time_off()
        assert (saved.start, saved.end, saved.reason, saved.status) == (
            "2030-07-01", "2030-07-01", "trip", "approved")
        assert got["version"] == versions.of(saved) and got["label"] == "Mon Jul 1"
        assert got["created_at"] and audit_log(setup)[-1]["action"] == "time_off_saved"
        for change, field in (({"employee_id": "zz"}, "employee_id"), ({"employee_id": "e3"}, "employee_id"),
                              ({"end": "2030-06-30"}, "end"), ({"reason": "r" * 81}, "reason"),
                              ({"start_time": "14:00", "end_time": "12:00"}, "end"),
                              ({"start": "0020-07-01"}, "start"), ({"end": "9999-12-31"}, "end")):
            body = error(post(manager, "time-off", {**new, **change}), 400, "validation_failed")
            assert list(body["fields"]) == [field], change
        for change in ({"status": "maybe"}, {"start": "July"}, {"start_time": "2pm"}):
            error(post(manager, "time-off", {**new, **change}), 422, "invalid_request")
        assert len(availability.load_time_off()) == 1

    def test_changing(self, manager, off):
        was = off["ask"]
        got = good(patch(manager, "time-off/ask", version=versions.of(was), start_time="14:00",
                         status="approved"))
        now = schedule_setup.find_time_off("ask")
        assert now == was.model_copy(update={"start_time": "14:00", "status": "approved"})
        assert got == get(manager, "time-off")["time_off"][1]
        got = good(patch(manager, "time-off/ask", version=got["version"], start_time=None))
        assert got["start_time"] is None
        body = error(patch(manager, "time-off/ask", version=versions.of(was), reason="x"), 409,
                     "version_conflict")
        assert body["details"]["current"] == got
        error(patch(manager, "time-off/ask", version=got["version"], end="2020-01-01"), 400,
              "validation_failed")
        error(patch(manager, "time-off/zz", version="x"), 404, "not_found")
        # Someone who has left can keep what they had, but not be given more.
        people = repo.load_employees()
        people[1].active = False
        repo.save_employees(people)
        got = good(patch(manager, "time-off/ask", version=got["version"], reason="y"))
        error(patch(manager, "time-off/past", version=versions.of(off["past"]), employee_id="e2"),
              400, "validation_failed")

    def test_deciding_and_deleting(self, manager, off):
        url = "time-off/old/set-status"
        error(post(manager, url, {"status": "approved"}), 428, "version_required")
        error(post(manager, url, {"status": "approved", "version": "x"}), 409, "version_conflict")
        got = good(post(manager, url + "?all=true", {"status": "approved",
                                                     "version": versions.of(off["old"])}))
        assert got["result"] == {"id": "old"} and got["message"] == "Time off approved"
        assert got["view"] == get(manager, "time-off", all="true")
        assert got["view"]["time_off"][0]["status"] == "approved"
        gone = good(delete(manager, "time-off/past", versions.of(off["past"])))
        assert gone["message"] == "Time off removed" and gone["view"] == get(manager, "time-off")
        assert listed(manager, all="true") == ["old", "ask"]
        for r in (delete(manager, "time-off/past", "x"),
                  post(manager, "time-off/past/set-status", {"status": "denied", "version": "x"})):
            assert error(r, 404, "not_found")["message"] == "That time off no longer exists."

    def test_a_far_year_cant_be_saved(self, web):
        """Time off ending on 9999-12-31 used to be saved, and then the home and
        schedule pages couldn't load."""
        for start, end in (("2026-12-20", "9999-12-31"), ("0020-12-20", "")):
            r = web.post("/admin/schedule/time-off/save", data={
                "employee_id": "e1", "start": start, "end": end})
            assert "err=Check+the+year" in r.headers["location"]
        assert availability.load_time_off() == []
        assert web.get("/admin").status_code == web.get("/admin/schedule").status_code == 200
        # Nor does one that was saved before stop anything.
        availability.save_time_off([TimeOff(id="t", employee_id="e1", start="2026-12-20",
                                            end="9999-12-31")])
        r = web.get("/admin/schedule/candidates", params={
            "day": "2026-12-22", "start": "17:00", "end": "21:00", "role": "Restaurant||Cook"})
        assert r.status_code == 200 and "On time off" in r.text


class TestEveryone:
    def test_who_may(self, setup):
        """Nothing here for a kiosk, or for a device where nobody signed in."""
        for path in ("needs", "hours", "availability", "time-off", "attendance"):
            error(approved().get(f"{URL}/{path}"), 403, "device_not_allowed")
            error(approved(admin=True).get(f"{URL}/{path}"), 401, "signed_out")
        error(post(approved(), "needs/slots", SLOT), 403, "device_not_allowed")
        error(post(approved(admin=True), "needs/slots", SLOT), 401, "signed_out")
        assert len(staffing.load().slots) == 2

    def test_what_it_plans(self, manager):
        """Needs, hours and time off show on the schedule at once."""
        got = get(manager, "week", week="2026-12-24")
        assert got["needed_total"] > 0
        good(patch(manager, "hours/dates/2026-12-24", version=versions.of(
            hours.load().dates["2026-12-24"]), mode="closed"))
        day = next(d for d in get(manager, "week", week="2026-12-24")["days"]
                   if d["date"] == "2026-12-24")
        assert (day["open_label"], day["needs"]) == ("Closed", [])

    def test_the_web_keeps_bringing_values_into_range(self, web):
        """What the API refuses, the web's forms shorten, as before."""
        web.post("/admin/schedule/needs/save", data={
            "kind": "slot", "role": "Restaurant||Cook", "start_kind": "open", "start_offset": "-9999",
            "end_time": "12:00", "count_0": "-4", "count_1": "2", "note": "n" * 90})
        made = staffing.load().slots[-1]
        assert (made.start, made.counts[:2], len(made.note)) == ("open-720", [0, 2], 80)
