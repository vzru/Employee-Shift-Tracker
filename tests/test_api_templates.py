"""Week templates over the JSON API: saving, editing and applying them, with
the web's rules (app/schedule_actions.py)."""

from __future__ import annotations

import json
import uuid
from datetime import date
from urllib.parse import unquote_plus

import pytest

from app import repo, schedule, versions
from app.models import ScheduleTemplate, TemplateShift
from tests.api_client import V1, error, lan  # noqa: F401
from tests.test_api_schedule import (  # noqa: F401
    LATER, MON, NEXT, WEEK, done, drafts, get, manager, post, setup, web, weeks,
)

URL = f"{V1}/admin/schedule/templates"
EMPTY = "2026-11-29"


@pytest.fixture
def saved(manager) -> dict:
    """The week as a template, with its people."""
    r = post(manager, "templates", name="  Fall ", week_start=WEEK, keep_employees=True)
    assert r.status_code == 201, r.text
    return r.json()


def stored(template: dict) -> ScheduleTemplate:
    return next(t for t in schedule.load_templates() if t.id == template["id"])


def patch(client, template: dict, version: str | None = None, **fields):
    return client.patch(f"{URL}/{template['id']}", json={
        "version": versions.of(stored(template)) if version is None else version, **fields})


class TestTemplates:
    def test_saving_a_week(self, manager, saved):
        assert saved["name"] == "Fall" and [s["day"] for s in saved["shifts"]] == [1, 2, 2, 5]
        assert saved["shifts"][0] == {
            "day": 1, "start_time": "09:00", "end_time": "17:00", "department": "Restaurant",
            "role_title": "Cook", "employee_id": "e1", "break_minutes": 30,
            "break_after_minutes": 180, "note": "am"}
        assert saved["shifts"][2]["end_time"] == "00:30"
        assert manager.get(f"{URL}/{saved['id']}").json() == saved
        assert manager.get(URL).json() == {"templates": [
            {"id": saved["id"], "name": "Fall", "version": saved["version"], "shift_count": 4}]}
        key, body = str(uuid.uuid4()), dict(name="Open", week_start=WEEK)
        first = post(manager, "templates", key, **body)
        assert first.json()["shifts"][0]["employee_id"] is None
        assert post(manager, "templates", key, **body).json() == first.json()
        assert len(schedule.load_templates()) == 2

    def test_refused(self, manager):
        for name, text in (("", "Give the template a name."), ("  ", "Give the template a name."),
                           ("n" * 61, "At most 60 characters.")):
            assert error(post(manager, "templates", name=name, week_start=WEEK), 400,
                         "validation_failed")["fields"] == {"name": text}
        error(post(manager, "templates", name="x", week_start=MON), 404, "not_found")
        for r in (manager.get(f"{URL}/x"), post(manager, "templates/x/apply", week_start=WEEK),
                  manager.patch(f"{URL}/x", json={"version": "v", "name": "y"}),
                  manager.delete(f"{URL}/x", headers={"If-Match": '"v"'}),
                  post(manager, "templates/apply-rotation", template_ids=["x", "y"], count=2,
                       week_start=WEEK)):
            error(r, 404, "not_found")
        assert schedule.load_templates() == []

    def test_editing(self, manager, saved):
        before = stored(saved).shifts
        r = patch(manager, saved, name=" Winter ")
        assert r.json()["name"] == "Winter" and stored(saved).shifts == before
        shifts = saved["shifts"][:1] + [{"day": 6, "start_time": "18:00", "end_time": "01:00",
                                         "department": "Restaurant", "role_title": "Cook"}]
        r = patch(manager, saved, shifts=shifts)
        assert r.status_code == 200 and r.json()["name"] == "Winter"
        assert r.json()["version"] == versions.of(stored(saved)) != saved["version"]
        assert stored(saved).shifts == [before[0], TemplateShift(
            day=6, start="18:00", end="01:00", department="Restaurant", role_title="Cook")]

    def test_stored_like_the_webs(self, manager, web, saved):
        """The same shifts from the web's editor."""
        sent = [{"day": s["day"], "start": s["start_time"], "end": s["end_time"],
                 "role": f"{s['department']}||{s['role_title']}",
                 "employee_id": s["employee_id"] or "", "break_minutes": s["break_minutes"],
                 "break_at": s["break_after_minutes"], "note": s["note"]} for s in saved["shifts"]]
        r = web.post("/admin/schedule/template/update", data={
            "template_id": saved["id"], "name": "Fall", "shifts_json": json.dumps(sent)})
        assert "ok=" in unquote_plus(r.headers["location"])
        from_web = stored(saved)
        # Something that isn't a shift is refused: it used to stop the page.
        r = web.post("/admin/schedule/template/update", data={
            "template_id": saved["id"], "name": "Fall", "shifts_json": "[1]"})
        assert "err=" in r.headers["location"] and stored(saved) == from_web
        assert patch(manager, saved, shifts=saved["shifts"]).status_code == 200
        assert stored(saved) == from_web

    def test_someone_who_left(self, manager, saved):
        """Their shifts in a template can stay, but no new one can name them."""
        people = repo.load_employees()
        people[0].active = False
        repo.save_employees(people)
        shifts = saved["shifts"]
        assert patch(manager, saved, shifts=[{**shifts[0], "day": 3}, *shifts[1:]]).status_code == 200
        shifts = [*shifts, {**shifts[2], "employee_id": "e1"}]
        assert error(patch(manager, saved, shifts=shifts), 400, "validation_failed")["fields"] == {
            "shifts.4.employee_id": "That employee isn't active."}

    def test_bad_shifts(self, manager, saved):
        before = stored(saved)
        good = saved["shifts"][0]
        bad = [{**good, "day": 7}, good, {**good, "end_time": "09:00"}, {**good, "break_minutes": 480},
               {**good, "break_minutes": 0}, {**good, "break_after_minutes": 10**12},
               {**good, "break_after_minutes": -10**12}, {**good, "role_title": "Juggler"},
               {**good, "employee_id": "e3"}, {**good, "note": "n" * 81}]
        assert error(patch(manager, saved, shifts=bad), 400, "validation_failed")["fields"] == {
            "shifts.0.day": "Choose a day from 0, the week's first, to 6.",
            "shifts.2.end_time": "A shift can't start and end at the same time.",
            "shifts.3.break_minutes": "The break must be shorter than the shift.",
            "shifts.4.break_after_minutes": "This shift has no break to set a time for.",
            "shifts.5.break_after_minutes": "The break has to fit inside the shift.",
            "shifts.6.break_after_minutes": "The break has to fit inside the shift.",
            "shifts.7.role_title": "Choose a role from the list.",
            "shifts.8.employee_id": "Cy Dale doesn't hold the Cook role.",
            "shifts.9.note": "At most 80 characters."}
        assert error(patch(manager, saved, name=" "), 400, "validation_failed")["field"] == "name"
        for sent, field, text in (
                ([1], "shifts.0", "Input should be an object"),
                ([good, {**good, "start_time": "9am"}], "shifts.1.start_time",
                 "Send a time like 09:30 or 16:00."),
                ("x", "shifts", "Input should be a valid list")):
            assert error(patch(manager, saved, shifts=sent), 400, "validation_failed")["fields"] == {
                field: text}
        error(patch(manager, saved, color="red"), 400, "unknown_field")
        assert stored(saved) == before

    def test_versions(self, manager, saved):
        assert patch(manager, saved, name="B").status_code == 200
        body = error(patch(manager, saved, saved["version"], name="C"), 409, "version_conflict")
        assert body["details"]["current"]["name"] == "B"
        error(manager.patch(f"{URL}/{saved['id']}", json={"name": "C"}), 428, "version_required")
        error(manager.delete(f"{URL}/{saved['id']}"), 428, "version_required")
        error(manager.delete(f"{URL}/{saved['id']}", headers={"If-Match": f'"{saved["version"]}"'}),
              409, "version_conflict")
        r = manager.delete(f"{URL}/{saved['id']}",
                           headers={"If-Match": f'"{versions.of(stored(saved))}"'})
        assert r.json() == {"result": {"id": saved["id"]}, "message": 'Deleted template "B"',
                            "view": {"templates": []}}
        assert schedule.load_templates() == []


class TestApplying:
    def test_every_other_week(self, manager, saved):
        key, sent = str(uuid.uuid4()), dict(week_start=LATER, count=2, every=2, keep_employees=True)
        url = f"templates/{saved['id']}/apply"
        got = done(post(manager, url, key, **sent))
        assert got["result"] == {"created": 8, "weeks": [LATER, "2026-12-06"], "skipped_weeks": [],
                                 "opened": 0, "replaced": 0}
        assert got["view"]["undo"]["label"] == 'Applied template "Fall"'
        assert {s.employee_id for s in drafts(LATER).values()} == {"e1", "e2", "e3", None}
        again = post(manager, url, key, **sent)
        assert again.json() == got and len(drafts(LATER)) == 4
        # Weeks with shifts already: left alone, replaced, or added to.
        for mode, count, replaced in (("skip", 1, 0), ("replace", 4, 1), ("add", 8, 0)):
            got = done(post(manager, url, week_start=NEXT, mode=mode))
            assert (got["result"]["replaced"], len(drafts(NEXT))) == (replaced, count)
            assert got["result"]["skipped_weeks"] == ([NEXT] if mode == "skip" else [])

    def test_a_rotation(self, manager, saved):
        other = post(manager, "templates", name="Quiet", week_start=NEXT).json()
        ids = [saved["id"], other["id"]]
        got = done(post(manager, "templates/apply-rotation", str(uuid.uuid4()), template_ids=ids,
                        week_start=LATER, count=3))
        assert [len(drafts(w)) for w in (LATER, EMPTY, "2026-12-06")] == [4, 1, 4]
        assert weeks(got) == [LATER, EMPTY, "2026-12-06"] and got["view"]["week_start"] == LATER
        undo = got["view"]["undo"]
        assert undo["label"] == "Applied the Fall / Quiet rotation"
        done(post(manager, "undo", weeks=[LATER], entry_id=undo["id"]))
        assert not drafts(LATER) and not drafts("2026-12-06")

    def test_refused(self, manager, saved):
        url = f"templates/{saved['id']}/apply"
        for body, field in (({"count": 0}, "count"), ({"count": 27}, "count"), ({"every": 0}, "every"),
                            ({"every": 5}, "every")):
            assert error(post(manager, url, **{"week_start": LATER, **body}), 400,
                         "validation_failed")["field"] == field
        error(post(manager, url, week_start=MON), 404, "not_found")
        error(post(manager, url, week_start=LATER, mode="eat"), 422, "invalid_request")
        assert error(post(manager, "templates/apply-rotation", template_ids=[saved["id"]], count=2,
                          week_start=LATER), 400, "validation_failed")["field"] == "template_ids"
        assert error(post(manager, "templates/apply-rotation", template_ids=[saved["id"]] * 2,
                          count=27, week_start=LATER), 400, "validation_failed")["field"] == "count"
        assert not drafts(LATER)
        assert date.fromisoformat(LATER) not in schedule.schedule_weeks_on_disk()
