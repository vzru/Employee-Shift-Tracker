"""The schedule over the JSON API: its screens, and every change to it, which
go through the same code as the web pages' (app/schedule_actions.py)."""

from __future__ import annotations

import uuid
from datetime import date, timedelta
from urllib.parse import unquote_plus

import pytest

from app import (
    availability, changes, paths, repo, schedule, schedule_undo, staffing, storage, versions,
)
from app.models import ScheduledShift, StaffingMinimum, StaffingPlan, StaffingSlot, TimeOff
from app.timeutil import parse_iso, to_iso, to_offset_iso
from tests.api_client import (  # noqa: F401
    MANAGER_PASSWORD, V1, approved, audit_log, error, lan, sign_in,
)
from tests.conftest import ADMIN_PASSWORD, new_client
from tests.test_dst_and_overnight import toronto  # noqa: F401

URL = f"{V1}/admin/schedule"
WEEK, NEXT, LATER = "2026-11-08", "2026-11-15", "2026-11-22"        # Sundays
MON, TUE, FRI = "2026-11-09", "2026-11-10", "2026-11-13"
RATE, LOW = 23.45, 3.21


def at(text: str) -> str:
    """A local time as the app sends it."""
    return to_offset_iso(parse_iso(text))


def planned(shift_id: str, who: str | None, start: str, end: str, role: str = "Cook",
            **fields) -> ScheduledShift:
    return ScheduledShift(id=shift_id, employee_id=who, department="Restaurant", role_title=role,
                          start=to_iso(parse_iso(start)), end=to_iso(parse_iso(end)), **fields)


def drafts(week: str = WEEK) -> dict[str, ScheduledShift]:
    return {s.id: s for s in schedule.load_week(date.fromisoformat(week)).shifts}


@pytest.fixture
def setup(lan, make_employee):
    """Ana and Bo are cooks, Cy is a host; four shifts on the week."""
    make_employee("e1", "Ana", "Ruiz", rate=RATE)
    make_employee("e2", "Bo", "Chen", rate=LOW)
    make_employee("e3", "Cy", "Dale", roles=[
        {"id": "r3", "title": "Host", "department": "Restaurant", "hourly_rate": RATE}])
    schedule.add_shifts([
        planned("a", "e1", f"{MON}T09:00", f"{MON}T17:00", break_minutes=30, break_at=180, note="am"),
        planned("b", "e2", f"{TUE}T09:00", f"{TUE}T17:00", series_id="s1"),
        planned("c", "e3", f"{TUE}T16:00", "2026-11-11T00:30", role="Host"),
        planned("o", None, f"{FRI}T10:00", f"{FRI}T12:00"),
        planned("b2", "e1", "2026-11-17T09:00", "2026-11-17T15:00", series_id="s1", note="mine"),
    ], 6)
    return lan


@pytest.fixture
def manager(setup):
    return sign_in(approved(admin=True), "manager")


@pytest.fixture
def admin(setup):
    return sign_in(approved(admin=True))


@pytest.fixture
def web(setup):
    """The web's schedule pages, at the main PC."""
    client = new_client()
    client.post("/admin/login", data={"password": ADMIN_PASSWORD})
    return client


def get(client, path: str, **query) -> dict:
    r = client.get(f"{URL}/{path}", params=query)
    assert r.status_code == 200, r.text
    return r.json()


def version(week: str = WEEK) -> str:
    return schedule.week_version(schedule.load_week(date.fromisoformat(week)))


def post(client, path: str, key: str | None = None, **body):
    return client.post(f"{URL}/{path}", json=body,
                       headers={"Idempotency-Key": key} if key else {})


def done(r, status: int = 200) -> dict:
    """A change that worked: every week it names is at the version it says,
    and the week it gives back is what reading it gives."""
    assert r.status_code == status, r.text
    got = r.json()
    assert set(got) == {"result", "message", "view", "weeks"} and got["message"]
    assert [w["version"] for w in got["weeks"]] == [version(w["week_start"]) for w in got["weeks"]]
    return got


def weeks(got: dict) -> list[str]:
    return [w["week_start"] for w in got["weeks"]]


def patch(client, shift_id: str = "a", week: str = WEEK, **fields):
    sent = {"week_key": week, **fields}
    if shift_id in drafts(week):
        sent.setdefault("version", versions.of(drafts(week)[shift_id]))
    return client.patch(f"{URL}/shifts/{shift_id}", json=sent)


def delete(client, shift_id: str, week: str = WEEK, sent: str | None = None, **query):
    return client.delete(f"{URL}/shifts/{shift_id}", params={"week_key": week, **query},
                         headers={"If-Match": f'"{sent or version(week)}"'})


class TestScreens:
    def test_a_week(self, admin, manager):
        got = get(admin, "week", week="2026-11-12")         # any date in the week
        assert {k: got[k] for k in ("week_start", "week_end", "prev", "next", "status")} == {
            "week_start": WEEK, "week_end": "2026-11-14", "prev": "2026-11-01", "next": NEXT,
            "status": "draft"}
        assert got["version"] == version() and got["published_at"] is None
        first = next(s for s in got["shifts"] if s["id"] == "a")
        assert first == {
            "id": "a", "week_key": WEEK, "version": versions.of(drafts()["a"]), "series": False,
            "employee_id": "e1", "name": "Ana Ruiz", "department": "Restaurant",
            "role_title": "Cook", "start": at(f"{MON}T09:00"), "end": at(f"{MON}T17:00"),
            "break_minutes": 30, "break_start": at(f"{MON}T12:00"), "paid_hours": 7.5,
            "overtime_hours": 0.0, "holiday_hours": 0.0, "note": "am", "changed": False,
            "blocking": [], "warnings": [], "notes": []}
        assert got["open_shift_ids"] == ["o"]
        assert next(s for s in got["shifts"] if s["id"] == "o")["employee_id"] is None
        row = next(r for r in got["rows"] if r["employee_id"] == "e1")
        assert row["hours"] == 7.5 and row["departments"] == ["Restaurant"]
        assert row["shift_ids_by_day"][MON] == ["a"] and len(row["shift_ids_by_day"]) == 7
        wp = schedule.analyze_week(date.fromisoformat(WEEK))
        assert got["totals"] == {"hours": round(wp.hours, 2), "overtime_hours": 0.0,
                                 "cost": round(wp.cost, 2), "full_cost": round(wp.full_cost, 2),
                                 "budget_lines": []}
        assert [d["date"] for d in got["days"]] == [d.day.isoformat() for d in wp.days]
        assert got["departments"] == [{"name": "Restaurant", "color": 0}]
        assert got["undo"] is got["redo"] is None
        # A manager gets the same, without pay and the warnings that quote it.
        theirs = get(manager, "week", week=WEEK)
        assert set(theirs["totals"]) == {"hours", "overtime_hours"}
        assert set(got["days"][0]) - set(theirs["days"][0]) == {"cost"}
        assert any("minimum wage" in i["text"] for i in got["issues"])
        assert not any("$" in i["text"] for i in theirs["issues"])
        assert theirs["version"] == got["version"]

    def test_budgets_are_the_admins(self, admin, manager):
        staffing.save(StaffingPlan(budgets={"Restaurant": 50.0}))
        got = get(admin, "week", week=WEEK)
        [line] = got["totals"]["budget_lines"]
        assert line["department"] == "Restaurant" and line["budget"] == 50 and line["cost"] > 50
        assert got["warning_count"] == get(manager, "week", week=WEEK)["warning_count"] + 2
        assert "budget" not in manager.get(f"{URL}/week", params={"week": WEEK}).text

    def test_a_day(self, manager):
        staffing.save(StaffingPlan(slots=[StaffingSlot(
            id="s", department="Restaurant", role_title="Cook", start="09:00", end="17:00",
            counts=[2] * 7)], minimums=[StaffingMinimum(
                id="m", department="Restaurant", role_title="Cook", start="09:00", end="17:00",
                counts=[1] * 7)]))
        got = get(manager, "day", date=MON)
        assert (got["date"], got["prev"], got["next"]) == (MON, WEEK, TUE)
        assert got["version"] == version() and [s["id"] for s in got["shifts"]] == ["a"]
        in_week = get(manager, "week", week=WEEK)["days"][1]
        day = got["day"]
        assert day["window_start"] == at(f"{MON}T08:00")        # an hour more on each side
        assert in_week["window_start"] == at(f"{MON}T09:00")
        assert day["coverage"] == [0, *in_week["coverage"], 0] and len(day["needed"]) == len(day["coverage"])
        assert day["needs"] == [{
            "department": "Restaurant", "role_title": "Cook", "start": at(f"{MON}T09:00"),
            "end": at(f"{MON}T17:00"), "count": 2, "filled": 1, "open": 0, "missing": 1,
            "who": ["Ana Ruiz"]}]
        assert day["gaps"] == ["Cook: only 0 of 1 working 12p–12:30p (Ana Ruiz on break)"]
        assert (day["open_label"], day["open"], day["hours_kind"], day["staffed_like"]) == (
            "Hours not set", None, "regular", 0)

    def test_a_month(self, admin, manager):
        got = get(admin, "month", month="2026-11")
        assert (got["month"], got["prev"], got["next"]) == ("2026-11", "2026-10", "2026-12")
        assert [w["week_start"] for w in got["weeks"]] == [
            "2026-11-01", WEEK, NEXT, LATER, "2026-11-29"]
        assert got["copy_weeks"][1] == {"week_start": WEEK, "shift_count": 4}
        assert len(got["copy_weeks"]) == 13 and got["month_open"] == 1
        assert got["month_hours"] == sum(w["totals"]["hours"] for w in got["weeks"]) == 32.0 and got["month_cost"]
        assert "month_cost" not in get(manager, "month", month="2026-11")
        assert get(manager, "month")["month"] == get(manager, "month")["this_month"]
        for bad in ("2026-13", "2026", "1999-12", "9999-12", "x"):
            assert error(manager.get(f"{URL}/month", params={"month": bad}), 422,
                         "invalid_request")["fields"] == {"month": "Send a month like 2026-12."}

    def test_the_overview(self, admin, manager, monkeypatch):
        now = parse_iso(f"{MON}T08:00:00")
        for module in ("schedule_pages", "attendance", "schedule_changes"):
            monkeypatch.setattr(f"app.{module}.now_local", lambda: now)
        availability.save_time_off([TimeOff(id="t1", employee_id="e1", start=TUE, end=TUE,
                                            reason="Exam", status="pending")])
        got = get(admin, "overview")
        assert got["this_week"] == WEEK and len(got["weeks"]) == 8
        assert got["weeks"][0] == {
            "week_start": WEEK, "week_end": "2026-11-14", "status": "draft", "shift_count": 4,
            "hours": 26.0, "full_cost": got["weeks"][0]["full_cost"], "missing_total": 0,
            "open_count": 1, "blocking_count": 0, "over_budget": [],
            "warning_count": got["weeks"][0]["warning_count"]}
        [wanted] = got["pending_time_off"]
        assert (wanted["id"], wanted["name"], wanted["reason"]) == ("t1", "Ana Ruiz", "Exam")
        assert got["late"] == got["no_shows"] == 0 and got["published_conflicts"] == []
        assert set(got["weeks"][0]) - set(get(manager, "overview")["weeks"][0]) == {
            "full_cost", "over_budget"}

    def test_who_can_work_it(self, admin, manager):
        ask = dict(department="Restaurant", role_title="Cook", date=MON, start_time="12:00",
                   end_time="20:00")
        bo, ana = get(admin, "candidates", **ask)["candidates"]
        assert (bo["name"], bo["ok"], bo["hours"], bo["hourly_rate"]) == ("Bo Chen", True, 8.0, LOW)
        assert bo["warnings"][0] == "Rate below minimum wage"
        assert not ana["ok"] and ana["blockers"] == ["Already working Mon 9a–5p"]
        theirs = get(manager, "candidates", **ask)["candidates"]
        assert "hourly_rate" not in theirs[0] and not any("wage" in w for w in theirs[0]["warnings"])
        assert get(manager, "candidates", **ask, shift_id="a")["candidates"][0]["ok"]
        assert error(manager.get(f"{URL}/candidates", params={**ask, "end_time": "12:00"}), 400,
                     "validation_failed")["field"] == "end_time"
        assert error(manager.get(f"{URL}/candidates", params={**ask, "end_time": "7pm"}), 422,
                     "invalid_request")["fields"] == {"end_time": "Send a time like 09:30 or 16:00."}

    def test_quick_picks(self, manager):
        staffing.save(StaffingPlan(slots=[StaffingSlot(
            id="s", department="Restaurant", role_title="Cook", start="10:00", end="16:00",
            counts=[1] * 7)]))
        got = get(manager, "quick-shifts", date="2026-11-16", employee_id="e1")
        assert got["slots"] == [{"label": "Cook 10a–4p", "department": "Restaurant",
                                 "role_title": "Cook", "start_time": "10:00", "end_time": "16:00",
                                 "date": "2026-11-16", "count": 1, "missing": 1, "open": 0}]
        assert got["recent"] == [{"label": "Same as last Mon: Cook 9a–5p", "department": "Restaurant",
                                  "role_title": "Cook", "start_time": "09:00", "end_time": "17:00",
                                  "break_minutes": 30}]
        assert get(manager, "quick-shifts", date=MON, employee_id="nobody") == {
            "slots": [], "recent": []}

    def test_published_versions(self, manager):
        ws = date.fromisoformat(WEEK)
        assert get(manager, f"weeks/{WEEK}/history")["versions"] == []
        schedule.publish(ws)
        schedule.remove_shifts(ws, {"o"})
        schedule.publish(ws)
        schedule.replace_shift(ws, drafts()["a"].model_copy(update={"role_title": "Host"}), 6)
        got = get(manager, f"weeks/{WEEK}/history")
        newest, oldest = got["versions"]
        assert (newest["current"], newest["shift_count"], oldest["current"]) == (True, 3, False)
        assert newest["changes"] == {"added": [], "changed": [],
                                     "removed": ["Fri Nov 13 10a–12p · Cook · Open shift"]}
        assert oldest["changes"] is None
        [line] = got["unpublished"]["changed"]
        assert (line["before"], line["after"]) == ("Mon Nov 9 9a–5p · Cook · Ana Ruiz",
                                                   "Mon Nov 9 9a–5p · Host · Ana Ruiz")

    def test_the_printed_week(self, manager):
        ws = date.fromisoformat(WEEK)
        got = get(manager, f"weeks/{WEEK}/print")
        assert got["is_draft"] and not got["published"]
        [group] = got["groups"]
        ana = group["rows"][0]
        assert (group["department"], ana["name"], ana["hours"]) == ("Restaurant", "Ana R.", 7.5)
        assert ana["shifts"][MON] == ["9a–5p (break 12p)"] and ana["shifts"][TUE] == []
        assert got["days"][5]["open_shifts"] == ["10a–12p Cook"]
        schedule.publish(ws)
        schedule.remove_shifts(ws, {"a"})
        assert not get(manager, f"weeks/{WEEK}/print")["is_draft"]
        assert len(get(manager, f"weeks/{WEEK}/print", version="draft")["groups"][0]["rows"]) == 2

    def test_only_a_weeks_first_day_names_it(self, manager):
        for path in ("history", "print"):
            error(manager.get(f"{URL}/weeks/{MON}/{path}"), 404, "not_found")
        for bad in ("9999-12-31", "0001-01-01", "2026-02-30"):
            error(manager.get(f"{URL}/week", params={"week": bad}), 422, "invalid_request")
            error(manager.get(f"{URL}/day", params={"date": bad}), 422, "invalid_request")


class TestAdding:
    body = dict(employee_id="e1", department="Restaurant", role_title="Cook", dates=["2026-11-11"],
                start_time="16:00", end_time="23:00")

    def test_one(self, manager, setup):
        key = str(uuid.uuid4())
        got = done(post(manager, "shifts", key, **{**self.body, "note": "  League night "}), 201)
        [new] = got["result"]["shift_ids"]
        stored = drafts()[new]
        assert got["result"]["shift"]["id"] == new and got["result"]["week_key"] == WEEK
        assert weeks(got) == [WEEK] and got["message"] == "Shift added"
        assert stored.note == "League night" and stored.series_id is None
        assert stored.break_minutes == 0 and stored.break_at is None
        assert got["view"]["undo"]["label"] == "Added a shift for Ana on Wed Nov 11"
        entry = audit_log(setup)[-1]
        assert (entry["action"], entry["actor"], entry["via"]) == ("schedule_shift_added", "manager", "api")
        again = post(manager, "shifts", key, **{**self.body, "note": "  League night "})
        assert again.status_code == 201 and again.json() == got and len(drafts()) == 5

    def test_the_usual_break(self, manager):
        """Left out, it's the break the web's form would put in."""
        s = repo.load_settings()
        s.break_rules.enabled, s.break_rules.trigger_hours, s.break_rules.duration_minutes = True, 5, 30
        repo.save_settings(s)
        for end, sent, minutes in (("23:00", {}, 30), ("20:00", {}, 0), ("23:00", {"break_minutes": 0}, 0)):
            got = done(post(manager, "shifts", **{**self.body, "end_time": end, **sent}), 201)
            assert got["result"]["shift"]["break_minutes"] == minutes

    def test_several_days_repeating(self, manager):
        got = done(post(manager, "shifts", **{
            **self.body, "employee_id": None, "dates": ["2026-11-12", "2026-11-11"],
            "start_time": "18:00", "end_time": "01:00", "break_minutes": 30, "break_time": "00:15",
            "repeat_until": "2026-11-25"}), 201)
        assert weeks(got) == [WEEK, NEXT, LATER] and got["message"] == "5 shifts added"
        new = [s for ws in (WEEK, NEXT, LATER) for s in drafts(ws).values()
               if s.id in got["result"]["shift_ids"]]
        assert len({s.series_id for s in new}) == 2 and all(s.break_at == 375 for s in new)
        assert got["result"]["shift"]["start"] == at("2026-11-11T18:00")
        assert got["result"]["shift"]["end"] == at("2026-11-12T01:00")

    def test_like_the_webs(self, manager, web):
        """The same shift from the web's form and from the app is stored the
        same, but for its ids."""
        r = web.post("/admin/schedule/shift/save", data={
            "role": "Restaurant||Cook", "employee_id": "e1", "day": "2026-11-11", "also": ["2026-11-12"],
            "start": "18:00", "end": "01:00", "break_minutes": "30", "break_time": "22:00",
            "note": " x ", "repeat_until": "2026-11-19"})
        assert "ok=4" in unquote_plus(r.headers["location"])
        before = {ws: drafts(ws) for ws in (WEEK, NEXT)}
        done(post(manager, "shifts", **{
            **self.body, "dates": ["2026-11-11", "2026-11-12"], "start_time": "18:00",
            "end_time": "01:00", "break_minutes": 30, "break_time": "22:00", "note": " x ",
            "repeat_until": "2026-11-19"}), 201)
        for ws in (WEEK, NEXT):
            new = [s for i, s in drafts(ws).items() if i not in before[ws]]
            web_made = [s for i, s in before[ws].items() if s.note == "x"]
            assert len(new) == 2
            assert [s.model_dump(exclude={"id", "series_id"}) for s in new] == [
                s.model_dump(exclude={"id", "series_id"}) for s in web_made]

    @pytest.mark.parametrize("change, field, text", [
        ({"role_title": "Juggler"}, "role_title", "Choose a role from the list."),
        ({"employee_id": "e3"}, "employee_id", "Cy Dale doesn't hold the Cook role."),
        ({"employee_id": "nobody"}, "employee_id", "That employee isn't active."),
        ({"dates": []}, "dates", "Choose a date."),
        ({"dates": [f"2026-11-{d:02d}" for d in range(8, 16)]}, "dates",
         "Add a shift on up to 7 days at a time."),
        ({"end_time": "16:00"}, "end_time", "A shift can't start and end at the same time."),
        ({"break_minutes": -5}, "break_minutes", "The break must be shorter than the shift."),
        ({"break_minutes": 420}, "break_minutes", "The break must be shorter than the shift."),
        ({"break_minutes": 30, "break_time": "22:45"}, "break_time",
         "The break has to fit inside the shift."),
        ({"break_minutes": 0, "break_time": "19:00"}, "break_time",
         "This shift has no break to set a time for."),
        ({"note": "n" * 81}, "note", "At most 80 characters."),
        ({"repeat_until": "2026-11-10"}, "repeat_until",
         "Repeat-until must be on or after the shift's date."),
        ({"repeat_until": "2027-11-17"}, "repeat_until", "A shift can repeat for up to 53 weeks."),
    ])
    def test_refused(self, manager, change, field, text):
        body = error(post(manager, "shifts", **{**self.body, **change}), 400, "validation_failed")
        assert body["fields"] == {field: text} and body["field"] == field
        assert len(drafts()) == 4 and not paths.schedule_undo_file().exists()

    def test_unreadable(self, manager):
        for change, field in (({"start_time": "4pm"}, "start_time"),
                              ({"start_time": "1٩:00"}, "start_time"), ({"end_time": "24:00"}, "end_time"),
                              ({"dates": ["9999-12-31"]}, "dates.0"), ({"dates": ["soon"]}, "dates.0"),
                              ({"repeat_until": "9999-12-31"}, "repeat_until")):
            body = error(post(manager, "shifts", **{**self.body, **change}), 422, "invalid_request")
            assert set(body["fields"]) == {field}


class TestEditing:
    def test_only_what_was_sent(self, manager):
        before = drafts()["a"]
        got = done(patch(manager, note="pm"))
        assert drafts()["a"] == before.model_copy(update={"note": "pm"})
        assert got["message"] == "Shift updated" and got["result"]["shift"]["note"] == "pm"
        assert got["result"]["shift"]["version"] == versions.of(drafts()["a"])
        done(patch(manager, employee_id=None))
        assert drafts()["a"] == before.model_copy(update={"note": "pm", "employee_id": None})
        assert manager.get(f"{URL}/week", params={"week": WEEK}).json() == done(
            patch(manager, note="pm"))["view"]          # nothing changed, so nothing to undo

    def test_the_break_moves_along(self, manager):
        got = done(patch(manager, start=at(f"{MON}T10:00"), end=at(f"{MON}T18:00")))
        assert got["result"]["shift"]["break_start"] == at(f"{MON}T13:00")
        done(patch(manager, start=at(f"{MON}T11:00")))              # only an end: same clock time
        assert drafts()["a"].break_at == 120
        done(patch(manager, start=at(f"{MON}T14:00")))              # no longer fits
        assert drafts()["a"].break_at is None and drafts()["a"].break_minutes == 30
        done(patch(manager, break_start=at(f"{MON}T15:30")))
        assert drafts()["a"].break_at == 90
        done(patch(manager, break_minutes=0))
        assert (drafts()["a"].break_minutes, drafts()["a"].break_at) == (0, None)

    def test_times(self, manager, toronto):
        """In any offset, and across the hour that repeats in November."""
        got = done(patch(manager, start=f"{MON}T15:00:00Z", end=f"{MON}T23:00:00.5Z"))
        assert (drafts()["a"].start, drafts()["a"].end) == (f"{MON}T10:00:00", f"{MON}T18:00:00")
        assert got["result"]["shift"]["start"] == f"{MON}T10:00:00-05:00"
        error(patch(manager, start=f"{MON}T10:00:00"), 422, "offset_required")
        got = done(post(manager, "shifts", department="Restaurant", role_title="Cook",
                        dates=["2026-10-31"], start_time="18:00", end_time="02:30"), 201)
        late = got["result"]["shift"]
        assert (late["start"], late["end"], late["paid_hours"]) == (
            "2026-10-31T18:00:00-04:00", "2026-11-01T02:30:00-05:00", 9.5)

    def test_into_another_week(self, manager):
        got = done(patch(manager, start=at("2026-11-16T09:00"), end=at("2026-11-16T17:00")))
        assert got["result"]["week_key"] == NEXT and got["result"]["shift"]["week_key"] == NEXT
        assert weeks(got) == [WEEK, NEXT] and got["view"]["week_start"] == WEEK
        assert "a" not in drafts() and drafts(NEXT)["a"].break_at == 180
        body = error(patch(manager, version="x", note="y"), 404, "not_found")
        assert body["message"] == "That shift no longer exists."

    def test_this_and_later(self, manager):
        """Only what's sent changes on the later ones: each keeps its person,
        its length and its note."""
        got = done(patch(manager, "b", scope="following", break_minutes=30))
        assert got["result"]["shift_ids"] == ["b", "b2"] and got["message"] == "2 shifts updated"
        later = drafts(NEXT)["b2"]
        assert (later.employee_id, later.note, later.break_minutes) == ("e1", "mine", 30)
        assert later.end == "2026-11-17T15:00:00"
        # New times move them all by as much, and make them as long.
        done(patch(manager, "b", scope="following", start=at("2026-11-11T12:00"),
                   end=at("2026-11-11T18:00")))
        later = drafts(NEXT)["b2"]
        assert (later.start, later.end) == ("2026-11-18T12:00:00", "2026-11-18T18:00:00")
        # And the whole form, like the web's dialog, makes them all the same.
        shift = next(s for s in get(manager, "week", week=WEEK)["shifts"] if s["id"] == "b")
        done(patch(manager, "b", scope="following", **{k: shift[k] for k in (
            "employee_id", "department", "role_title", "start", "end", "break_minutes",
            "break_start", "note")}))
        assert drafts(NEXT)["b2"].employee_id == "e2" and drafts(NEXT)["b2"].note == ""

    def test_a_series_edit_can_be_undone(self, manager):
        before = drafts(), drafts(NEXT)
        got = done(patch(manager, "b", scope="following", note="later"))
        assert (drafts(), drafts(NEXT)) != before
        undo = got["view"]["undo"]
        assert undo["ok"] and undo["label"] == "Edited 2 repeats of Bo's Tue shift" and not undo["whose"]
        got = done(post(manager, "undo", weeks=[WEEK], entry_id=undo["id"]))
        assert (drafts(), drafts(NEXT)) == before and weeks(got) == [WEEK, NEXT]
        assert got["view"]["redo"]["label"] == undo["label"]

    def test_one_later_repeat_in_the_way(self, manager, make_employee):
        before = drafts(), drafts(NEXT)
        body = error(patch(manager, "b", scope="following", break_minutes=400), 400, "validation_failed")
        assert body["fields"] == {
            "break_minutes": "Tue Nov 17: The break must be shorter than the shift."}
        assert (drafts(), drafts(NEXT)) == before

    @pytest.mark.parametrize("change, field, text", [
        ({"employee_id": "e3"}, "employee_id", "Cy Dale doesn't hold the Cook role."),
        ({"role_title": "Host"}, "employee_id", "Ana Ruiz doesn't hold the Host role."),
        ({"role_title": "Juggler"}, "role_title", "Choose a role from the list."),
        ({"end": at(f"{MON}T09:00")}, "end", "The shift has to end after it starts."),
        ({"end": at("2026-11-10T10:00")}, "end", "That shift length isn't allowed."),
        ({"end": at(f"{MON}T09:30")}, "break_minutes", "The break must be shorter than the shift."),
        ({"break_start": at(f"{MON}T08:00")}, "break_start", "The break has to fit inside the shift."),
        ({"break_start": at(f"{MON}T16:45")}, "break_start", "The break has to fit inside the shift."),
        ({"break_minutes": 0, "break_start": at(f"{MON}T12:00")}, "break_start",
         "This shift has no break to set a time for."),
        ({"note": "n" * 81}, "note", "At most 80 characters."),
    ])
    def test_refused(self, manager, change, field, text):
        before = drafts()
        assert error(patch(manager, **change), 400, "validation_failed")["fields"] == {field: text}
        assert drafts() == before

    def test_fields_it_doesnt_have(self, manager):
        for change in ({"hourly_rate": 5}, {"id": "z"}, {"series": True}):
            error(patch(manager, **change), 400, "unknown_field")
        assert error(patch(manager, scope="all"), 422, "invalid_request")["fields"] == {
            "scope": "Send one or following."}
        r = manager.patch(f"{URL}/shifts/a", json={"note": "x"})
        assert set(error(r, 422, "invalid_request")["fields"]) == {"week_key"}

    def test_versions(self, manager):
        error(patch(manager, version=None, note="x"), 428, "version_required")
        old = versions.of(drafts()["a"])
        done(patch(manager, note="first"))
        body = error(patch(manager, version=old, note="second"), 409, "version_conflict")
        assert body["details"]["current"]["note"] == "first" and drafts()["a"].note == "first"
        assert body["details"]["current"]["version"] == versions.of(drafts()["a"])
        # Another shift's change is no conflict: a shift has its own.
        done(patch(manager, "o", note="other"))
        done(patch(manager, version=versions.of(drafts()["a"]), note="third"))

    def test_deleting(self, manager):
        error(manager.delete(f"{URL}/shifts/a", params={"week_key": WEEK}), 428, "version_required")
        old = version()
        got = done(delete(manager, "a"))
        assert got["result"] == {"shift_ids": ["a"], "week_key": None, "shift": None}
        assert "a" not in drafts() and got["message"] == "Shift deleted" and weeks(got) == [WEEK]
        body = error(delete(manager, "b", sent=old), 409, "version_conflict")
        assert body["details"]["current"]["version"] == version()
        error(delete(manager, "b", NEXT), 404, "not_found")
        got = done(delete(manager, "b", scope="following"))
        assert got["message"] == "2 shifts deleted" and not drafts(NEXT)


class TestDragging:
    def test_new_times(self, manager):
        times = {"start": at(f"{MON}T10:00"), "end": at(f"{MON}T18:00")}
        error(post(manager, "shifts/a/move", week_key=WEEK, **times), 428, "version_required")
        error(post(manager, "shifts/a/move", week_key=WEEK, version="old", **times), 409,
              "version_conflict")
        got = done(post(manager, "shifts/a/move", week_key=WEEK, version=version(), **times))
        assert got["result"]["shift"]["break_start"] == at(f"{MON}T13:00")
        assert got["view"]["undo"]["label"] == "Moved Ana's Mon shift"
        for end in (f"{MON}T10:30", f"{MON}T09:00", "2026-11-10T10:30"):
            body = error(post(manager, "shifts/a/move", week_key=WEEK, version=version(),
                              start=times["start"], end=at(end)), 400, "validation_failed")
            assert body["fields"] == {"end": "That shift length isn't allowed."}
        error(post(manager, "shifts/a/move", week_key=NEXT, version=version(NEXT), **times), 404,
              "not_found")

    def test_to_another_day_or_person(self, manager):
        go = dict(week_key=WEEK, date=TUE, employee_id="e2")
        body = error(post(manager, "shifts/a/move-to", **go), 428, "version_required")
        assert body["details"] == {"weeks": [WEEK]}
        body = error(post(manager, "shifts/a/move-to", **go, versions={WEEK: "old"}), 409,
                     "version_conflict")
        assert body["details"]["current"]["week_start"] == WEEK
        got = done(post(manager, "shifts/a/move-to", **go, versions={WEEK: version()}))
        assert drafts()["a"].employee_id == "e2" and got["result"]["shift"]["start"] == at(f"{TUE}T09:00")
        assert got["result"]["shift"]["blocking"] == ["Overlaps their Tue 9a–5p shift"]
        # Into the next week, as a copy: it reads both.
        go = dict(week_key=WEEK, date="2026-11-16", employee_id=None, duplicate=True)
        body = error(post(manager, "shifts/a/move-to", **go, versions={WEEK: version()}), 428,
                     "version_required")
        assert body["details"] == {"weeks": [NEXT]}
        key, both = str(uuid.uuid4()), {WEEK: version(), NEXT: version(NEXT)}
        got = done(post(manager, "shifts/a/move-to", key, **go, versions=both))
        [new] = got["result"]["shift_ids"]
        assert new != "a" and drafts(NEXT)[new].employee_id is None and "a" in drafts()
        assert weeks(got) == [NEXT] and got["result"]["week_key"] == NEXT
        assert got["view"]["undo"]["id"]            # offered on the page it was done from
        r = post(manager, "shifts/a/move-to", key, **go, versions=both)
        assert r.headers["Idempotent-Replayed"] == "true" and len(drafts(NEXT)) == 2

    def test_who_cant(self, manager):
        body = error(post(manager, "shifts/a/move-to", week_key=WEEK, date=MON, employee_id="e3",
                          versions={WEEK: version()}), 400, "validation_failed")
        assert body["fields"] == {"employee_id": "Cy Dale doesn't hold the Cook role."}
        error(post(manager, "shifts/a/move-to", week_key=WEEK, date=MON), 422, "invalid_request")

    def test_swapping(self, manager):
        now = {WEEK: version()}
        got = done(post(manager, "shifts/swap", week_key=WEEK, shift_ids=["a", "b"], versions=now))
        assert (drafts()["a"].employee_id, drafts()["b"].employee_id) == ("e2", "e1")
        assert got["view"]["undo"]["label"] == "Swapped Ana and Bo"
        now = {WEEK: version()}
        body = error(post(manager, "shifts/swap", week_key=WEEK, shift_ids=["a", "c"], versions=now),
                     400, "validation_failed")
        assert body["fields"] == {"shift_ids": "Bo Chen can't work Host."}
        for ids in (["a"], ["a", "b", "c"]):
            error(post(manager, "shifts/swap", week_key=WEEK, shift_ids=ids, versions=now), 400,
                  "validation_failed")
        error(post(manager, "shifts/swap", week_key=WEEK, shift_ids=["a", "zz"], versions=now), 404,
              "not_found")
        error(post(manager, "shifts/swap", week_key=WEEK, shift_ids=["a", "b"], versions={}), 428,
              "version_required")

    def test_several_at_once(self, manager):
        url = f"weeks/{WEEK}/bulk"

        def bulk(**body):
            return post(manager, url, **{"version": version(), **body})
        got = done(bulk(action="assign", shift_ids=["a", "b", "c", "zz"], employee_id="e1"))
        assert got["result"] == {"done": 1, "skipped": 1, "unchanged": 1, "missing": 1}
        assert "they don't hold that role" in got["message"]
        got = done(bulk(action="open", shift_ids=["o"]))
        assert got["result"]["done"] == 0 and got["weeks"] == []
        assert got["message"] == "Nothing changed: 1 shift was already open."
        got = done(bulk(action="move", shift_ids=["a", "b"], days=7))
        assert weeks(got) == [WEEK, NEXT] and {"a", "b"} <= set(drafts(NEXT))
        got = done(bulk(action="copy", shift_ids=["c"], days=-1))
        assert len(drafts()) == 3 and weeks(got) == [WEEK]
        assert done(bulk(action="delete", shift_ids=["c", "o"]))["result"]["done"] == 2
        for body, field in (({"action": "open", "shift_ids": []}, "shift_ids"),
                            ({"action": "move", "shift_ids": ["a"], "days": 2}, "days"),
                            ({"action": "assign", "shift_ids": ["a"]}, "employee_id"),
                            ({"action": "assign", "shift_ids": ["a"], "employee_id": "x"},
                             "employee_id")):
            assert error(bulk(**body), 400, "validation_failed")["field"] == field
        error(bulk(action="eat", shift_ids=["a"]), 422, "invalid_request")
        error(bulk(action="open", shift_ids=["a"], version="old"), 409, "version_conflict")
        error(bulk(action="open", shift_ids=["a"], version=""), 428, "version_required")


class TestTheWeek:
    actions = {"publish": {}, "unpublish": {}, "autofill": {}, "autofill/undo": {},
               "plan-breaks": {}, "fill-needs": {}, "copy-forward": {"count": 1},
               "copy-to": {"weeks": [NEXT]}, "bulk": {"action": "open", "shift_ids": ["a"]}}

    def test_versions_and_weeks(self, manager, setup):
        """Each needs the week's version, as it is now, and a real week."""
        before = drafts(), drafts(NEXT)
        for path, body in self.actions.items():
            error(post(manager, f"weeks/{WEEK}/{path}", **body), 428, "version_required")
            got = error(post(manager, f"weeks/{WEEK}/{path}", version="old", **body), 409,
                        "version_conflict")
            assert got["details"]["current"]["version"] == version(), path
            error(post(manager, f"weeks/{MON}/{path}", version=version(), **body), 404, "not_found")
            error(post(manager, f"weeks/9999-12-26/{path}", version=version(), **body), 422,
                  "invalid_request")
        assert (drafts(), drafts(NEXT)) == before
        assert [w.isoformat() for w in schedule.schedule_weeks_on_disk()] == [WEEK, NEXT]
        assert not [f for f in setup.glob("2026/week-*") if f.name not in (
            f"week-{WEEK}", f"week-{NEXT}")]

    def test_publishing(self, manager):
        schedule.add_shifts([planned("x", "e1", f"{MON}T10:00", f"{MON}T12:00")], 6)
        body = error(post(manager, f"weeks/{WEEK}/publish", version=version()), 400, "validation_failed")
        assert body["message"].startswith("Fix the 2 conflict(s)")
        schedule.remove_shifts(date.fromisoformat(WEEK), {"x"})
        got = done(post(manager, f"weeks/{WEEK}/publish", version=version()))
        assert got["result"] == {"status": "published"} == {"status": got["view"]["status"]}
        assert weeks(got) == [WEEK] and got["view"]["published_at"]
        done(patch(manager, note="later"))
        view = get(manager, "week", week=WEEK)
        assert (view["status"], view["changed_count"]) == ("changed", 1)
        assert [s["id"] for s in view["shifts"] if s["changed"]] == ["a"]
        got = done(post(manager, f"weeks/{WEEK}/unpublish", version=version()))
        assert got["result"] == {"status": "draft"} and drafts()["a"].note == "later"

    def test_auto_fill(self, manager, admin):
        schedule.remove_shifts(date.fromisoformat(WEEK), {"a"})
        got = done(post(manager, f"weeks/{WEEK}/autofill", str(uuid.uuid4()), version=version()))
        assert got["result"] == {"assigned": 1, "left_open": [], "needs_added": 0}
        assert got["view"]["autofill_left"] == 1 and drafts()["o"].employee_id == "e1"
        got = done(post(manager, f"weeks/{WEEK}/autofill/undo", version=version()))
        assert got["result"] == {"count": 1} and drafts()["o"].employee_id is None

    def test_auto_fill_says_nothing_of_pay(self, manager, admin):
        """The only one free is paid under the minimum wage: a manager isn't
        told that that's why."""
        people = repo.load_employees()
        people[0].active = False
        repo.save_employees(people)
        text = {}
        for who, client in (("admin", admin), ("manager", manager)):
            got = done(post(client, f"weeks/{WEEK}/autofill", version=version()))
            [left] = got["result"]["left_open"]
            assert left["shift"] == "Cook Fri 10a–12p" and left["why"] in got["message"]
            text[who] = left["why"]
        assert text == {"admin": "best fit Bo Chen: rate below minimum wage",
                        "manager": "best fit Bo Chen: ask the admin"}
        # Nor on the web.
        for role, password in (("admin", ADMIN_PASSWORD), ("manager", MANAGER_PASSWORD)):
            web = new_client()
            web.post("/admin/login", data={"password": password, "role": role})
            r = web.post("/admin/schedule/autofill", data={"week": WEEK})
            assert text[role] in unquote_plus(r.headers["location"]), role

    def test_breaks_and_needs(self, manager):
        staffing.save(StaffingPlan(slots=[StaffingSlot(
            id="s", department="Restaurant", role_title="Cook", start="09:00", end="17:00",
            counts=[1] * 7)]))
        got = done(post(manager, f"weeks/{WEEK}/fill-needs", version=version(), date=FRI))
        assert got["result"] == {"count": 1}
        got = done(post(manager, f"weeks/{WEEK}/fill-needs", version=version()))
        assert got["result"] == {"count": 4} and got["view"]["missing_total"] == 0
        got = done(post(manager, f"weeks/{WEEK}/fill-needs", version=version()))
        assert got["result"] == {"count": 0} and got["weeks"] == []
        done(patch(manager, "b", break_minutes=30))
        got = done(post(manager, f"weeks/{WEEK}/plan-breaks", version=version(), keep_planned=True))
        assert got["result"]["placed"] >= 1 and got["view"]["unplanned_breaks"] == 0
        assert drafts()["a"].break_at == 180
        for path in ("fill-needs", "plan-breaks"):
            body = error(post(manager, f"weeks/{WEEK}/{path}", version=version(), date=NEXT), 400,
                         "validation_failed")
            assert body["fields"] == {"date": "That day isn't in this week."}


class TestCopying:
    def test_forward(self, manager):
        key, sent = str(uuid.uuid4()), dict(version=version(), count=2, keep_employees=True)
        got = done(post(manager, f"weeks/{WEEK}/copy-forward", key, **sent))
        assert got["result"] == {"created": 4, "weeks": [LATER], "skipped_weeks": [NEXT],
                                 "opened": 0, "replaced": 0}
        assert weeks(got) == [LATER] and got["view"]["undo"]["label"].startswith("Copied the week")
        assert post(manager, f"weeks/{WEEK}/copy-forward", key, **sent).json() == got
        assert len(drafts(LATER)) == 4
        for count in (0, 27, -1):
            assert error(post(manager, f"weeks/{WEEK}/copy-forward", version=version(), count=count),
                         400, "validation_failed")["field"] == "count"
        error(post(manager, f"weeks/{WEEK}/copy-forward", version=version(), count=1, mode="x"), 422,
              "invalid_request")

    def test_into_chosen_weeks(self, manager):
        url = f"weeks/{WEEK}/copy-to"
        got = done(post(manager, url, version=version(), weeks=["2026-11-18", "2026-11-25"],
                        mode="replace"))
        assert got["result"]["weeks"] == [NEXT, LATER] and got["result"]["replaced"] == 1
        assert all(s.employee_id is None for s in drafts(NEXT).values())
        for weeks_, text in (([], "Choose at least one week to copy it to."),
                             ([MON], "Choose weeks other than the one you're copying."),
                             ([NEXT], "Nothing was copied: every week already had shifts (Nov 15 – Nov 21).")):
            body = error(post(manager, url, version=version(), weeks=weeks_), 400, "validation_failed")
            assert body["fields"] == {"weeks": text}

    def test_a_day(self, manager):
        url = f"days/{TUE}/copy-to"
        got = done(post(manager, url, version=version(), dates=["2026-11-11"], more_weeks=1,
                        keep_employees=True, mode="skip"))
        assert got["result"] == {"created": 4, "days": ["2026-11-11", "2026-11-18"],
                                 "skipped_days": ["2026-11-17"], "opened": 0, "replaced": 0}
        assert weeks(got) == [WEEK, NEXT]
        for body, field in (({}, "dates"), ({"dates": [TUE]}, "dates"),
                            ({"dates": [MON], "department": "Lanes"}, "date"),
                            ({"dates": [MON], "more_weeks": 13}, "more_weeks"),
                            ({"dates": [MON], "more_weeks": -1}, "more_weeks")):
            assert error(post(manager, url, version=version(), **body), 400,
                         "validation_failed")["field"] == field
        error(post(manager, url, dates=[MON]), 428, "version_required")
        error(post(manager, url, version="old", dates=[MON]), 409, "version_conflict")

    def test_pasting(self, manager):
        items = [{"week_key": WEEK, "shift_id": i} for i in ("a", "o", "zz")]
        key = str(uuid.uuid4())
        got = done(post(manager, "paste", key, items=items, date="2026-11-23", assign="employee",
                        employee_id="e1"))
        assert got["result"] == {"created": 2, "opened": 0, "missing": 1, "removed": 0}
        assert got["view"]["week_start"] == LATER and weeks(got) == [LATER]
        assert {(s.start[:10], s.employee_id) for s in drafts(LATER).values()} == {
            ("2026-11-23", "e1"), ("2026-11-27", "e1")}
        assert post(manager, "paste", key, items=items, date="2026-11-23", assign="employee",
                    employee_id="e1").json() == got
        got = done(post(manager, "paste", items=items[:1], mode="cut", date=FRI, assign="open"))
        assert got["result"]["removed"] == 1 and "a" not in drafts() and got["view"]["undo"]["ok"]
        for body, field in (({"items": []}, "items"), ({"items": items[2:]}, "items"),
                            ({"items": items * 67}, "items"), ({"assign": "employee"}, "employee_id"),
                            ({"assign": "employee", "employee_id": "gone"}, "employee_id")):
            assert error(post(manager, "paste", **{"items": items[1:2], "date": MON, **body}), 400,
                         "validation_failed")["field"] == field


class TestUndo:
    def test_undo_and_redo(self, manager, setup):
        before = drafts()
        undo = done(patch(manager, note="x"))["view"]["undo"]
        after = drafts()
        got = done(post(manager, "undo", weeks=[MON, NEXT], entry_id=undo["id"]))
        assert got["result"] == {"label": "Edited Ana's Mon shift"} and drafts() == before
        assert got["message"] == "Undone: Edited Ana's Mon shift" and got["view"]["undo"] is None
        entry = audit_log(setup)[-1]
        assert (entry["action"], entry["via"]) == ("schedule_undone", "api")
        body = error(post(manager, "undo", weeks=[WEEK], entry_id=undo["id"]), 409, "undo_unavailable")
        assert body["details"] == {"reason": "schedule_changed"}
        got = done(post(manager, "redo", weeks=[WEEK], entry_id=got["view"]["redo"]["id"]))
        assert drafts() == after
        for body in ({"weeks": [], "entry_id": undo["id"]}, {"weeks": [WEEK], "entry_id": ""}):
            error(post(manager, "undo", **body), 400, "validation_failed")

    def test_changed_since(self, manager):
        undo = done(patch(manager, note="x"))["view"]["undo"]
        schedule.remove_shifts(date.fromisoformat(WEEK), {"o"})
        got = get(manager, "week", week=WEEK)["undo"]
        assert not got["ok"] and "was changed after it" in got["why"]
        assert error(post(manager, "undo", weeks=[WEEK], entry_id=undo["id"]), 409,
                     "undo_unavailable")["message"] == got["why"]

    def test_someone_elses(self, manager, web):
        admin = sign_in(approved(admin=True, name="Office"))
        done(patch(manager, note="x"))
        assert get(admin, "week", week=WEEK)["undo"]["whose"] == (
            "(made by the manager on the Front desk iPad)")
        assert "on the Front desk iPad)" in web.get(f"/admin/schedule?week={WEEK}").text

    def test_the_change_feed_names_every_week_it_shows_on(self, manager):
        """Undo is offered on the week a copy was made from too, though that
        one didn't change."""
        at_ = changes.now()
        done(post(manager, f"weeks/{WEEK}/copy-forward", version=version(), count=2, mode="add"))
        assert changes.since(*at_)[2] == ["board", *(f"schedule:{w}" for w in (WEEK, NEXT, LATER))]
        undo = get(manager, "week", week=WEEK)["undo"]
        at_ = changes.now()
        done(post(manager, "undo", weeks=[WEEK], entry_id=undo["id"]))
        assert changes.since(*at_)[2] == ["board", *(f"schedule:{w}" for w in (WEEK, NEXT, LATER))]
        at_ = changes.now()
        error(post(manager, "undo", weeks=[WEEK], entry_id=undo["id"]), 409, "undo_unavailable")
        get(manager, "month", month="2026-11")
        assert changes.now() == at_


def test_who_may(setup):
    """A manager or the admin, on a device with ``admin``."""
    kiosk, out = approved(cash=True), approved(admin=True)
    for client, status, code in ((kiosk, 403, "device_not_allowed"), (out, 401, "signed_out")):
        error(client.get(f"{URL}/week"), status, code)
        error(post(client, f"weeks/{WEEK}/publish", version=version()), status, code)
        error(delete(client, "a"), status, code)
        error(client.get(f"{URL}/templates"), status, code)
    assert len(drafts()) == 4


def test_the_last_days_there_are(manager):
    """As far as a date can be asked for, every screen still works."""
    for day in ("2000-01-02", "2199-12-31"):
        for path, query in (("week", {"week": day}), ("day", {"date": day}), ("month", {"month": day[:7]}),
                            ("quick-shifts", {"date": day, "employee_id": "e1"}),
                            ("candidates", {"department": "Restaurant", "role_title": "Cook", "date": day,
                                            "start_time": "18:00", "end_time": "02:00"})):
            get(manager, path, **query)
        got = done(post(manager, "shifts", department="Restaurant", role_title="Cook", dates=[day],
                        start_time="18:00", end_time="02:00", repeat_until="2199-12-31"
                        if day > "2100" else None), 201)
        ws = got["result"]["week_key"]
        done(post(manager, f"weeks/{ws}/copy-forward", version=version(ws), count=26))
        done(post(manager, f"days/{day}/copy-to", version=version(ws), more_weeks=12))
        done(post(manager, "paste", date=day, items=[
            {"week_key": ws, "shift_id": got["result"]["shift_ids"][0]}]))
        get(manager, "month", month=day[:7])
