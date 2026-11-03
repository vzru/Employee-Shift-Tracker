"""Schedule routes: admin week/day/month pages and actions, and the kiosk's
published-only staff view and today's times on the clock cards."""

from __future__ import annotations

from datetime import date, timedelta

from app import schedule
from app.timeutil import now_local, week_start_for

WEEK = date(2026, 11, 8)
WSW = 6


def _add(client, **fields):
    data = {"return_to": f"/admin/schedule?week={WEEK.isoformat()}",
            "employee_id": "e1", "role": "Restaurant||Cook", "day": "2026-11-09",
            "start": "16:00", "end": "22:00", "break_minutes": "30"}
    data.update(fields)
    return client.post("/admin/schedule/shift/save", data=data)


class TestAuth:
    def test_pages_need_login(self, client, settings_writer):
        settings_writer(password_hash="x")
        for url in ("/admin/schedule", "/admin/schedule/day", "/admin/schedule/month"):
            assert "/admin/login" in client.get(url).headers["location"]
        r = client.post("/admin/schedule/publish", data={"week": WEEK.isoformat()})
        assert "/admin/login" in r.headers["location"]


class TestPages:
    def test_week_day_month_render(self, admin_client, make_employee):
        make_employee(emp_id="e1", first="Ana", last="Ruiz")
        assert _add(admin_client).status_code == 303
        assert _add(admin_client, employee_id="", day="2026-11-13", start="18:00", end="01:00").status_code == 303

        html = admin_client.get(f"/admin/schedule?week={WEEK.isoformat()}").text
        assert "Ana Ruiz" in html and "4p–10p" in html and "6p–1a" in html
        assert "Draft" in html

        html = admin_client.get("/admin/schedule/day?date=2026-11-13").text
        assert "Open shift" in html and "6p–1a" in html

        html = admin_client.get("/admin/schedule/month?month=2026-11").text
        assert "November 2026" in html and "1 open" in html

    def test_bad_params_fall_back(self, admin_client):
        assert admin_client.get("/admin/schedule?week=nope").status_code == 200
        assert admin_client.get("/admin/schedule/day?date=nope").status_code == 200
        assert admin_client.get("/admin/schedule/month?month=13-2026").status_code == 200


class TestShiftActions:
    def test_add_validates(self, admin_client, make_employee):
        make_employee(emp_id="e1")
        r = _add(admin_client, role="Restaurant||Bartender")
        assert "doesn" in r.headers["location"] and "err=" in r.headers["location"]
        r = _add(admin_client, start="16:00", end="16:00")
        assert "err=" in r.headers["location"]
        r = _add(admin_client, break_minutes="400")
        assert "err=" in r.headers["location"]
        assert schedule.load_week(WEEK).shifts == []

    def test_repeat_then_edit_and_delete_following(self, admin_client, make_employee):
        make_employee(emp_id="e1")
        r = _add(admin_client, repeat_until="2026-11-30")
        assert "4+weekly+shifts+added" in r.headers["location"]
        weeks = [WEEK + timedelta(weeks=k) for k in range(4)]
        first = schedule.load_week(weeks[1]).shifts[0]

        r = admin_client.post("/admin/schedule/shift/save", data={
            "return_to": "/admin/schedule", "shift_id": first.id, "week": weeks[1].isoformat(),
            "employee_id": "e1", "role": "Restaurant||Cook", "day": "2026-11-17",
            "start": "17:00", "end": "23:00", "break_minutes": "30", "scope": "following"})
        assert "3+shifts+updated" in r.headers["location"]
        assert schedule.load_week(weeks[0]).shifts[0].start == "2026-11-09T16:00:00"
        # Moved a day later and an hour later, in every later repeat.
        assert schedule.load_week(weeks[3]).shifts[0].start == "2026-12-01T17:00:00"

        r = admin_client.post("/admin/schedule/shift/delete", data={
            "return_to": "/admin/schedule", "shift_id": first.id,
            "week": weeks[1].isoformat(), "scope": "following"})
        assert "3+shifts+deleted" in r.headers["location"]
        assert [len(schedule.load_week(w).shifts) for w in weeks] == [1, 0, 0, 0]

    def test_move_json(self, admin_client, make_employee):
        make_employee(emp_id="e1")
        _add(admin_client)
        sid = schedule.load_week(WEEK).shifts[0].id
        r = admin_client.post("/admin/schedule/shift/move", data={
            "shift_id": sid, "week": WEEK.isoformat(),
            "start": "2026-11-09T17:00", "end": "2026-11-10T00:30"})
        assert r.json() == {"ok": True}
        s = schedule.load_week(WEEK).shifts[0]
        assert (s.start, s.end) == ("2026-11-09T17:00:00", "2026-11-10T00:30:00")
        r = admin_client.post("/admin/schedule/shift/move", data={
            "shift_id": sid, "week": WEEK.isoformat(),
            "start": "2026-11-09T17:00", "end": "2026-11-09T17:15"})
        assert r.status_code == 400   # shorter than its 30-minute break

    def test_redirect_stays_on_schedule_pages(self, admin_client, make_employee):
        make_employee(emp_id="e1")
        r = _add(admin_client, return_to="https://example.com/")
        assert r.headers["location"].startswith("/admin/schedule?ok=")


class TestWeekActions:
    def test_publish_blocked_by_conflict_then_kiosk(self, admin_client, client, make_employee):
        make_employee(emp_id="e1", first="Ana", last="Ruiz")
        _add(admin_client)
        _add(admin_client, start="20:00", end="23:00", break_minutes="0")  # overlaps
        r = admin_client.post("/admin/schedule/publish", data={"week": WEEK.isoformat()})
        assert "conflict" in r.headers["location"]
        assert schedule.load_week(WEEK).published_shifts is None

        late = [s for s in schedule.load_week(WEEK).shifts if s.start.endswith("20:00:00")][0]
        admin_client.post("/admin/schedule/shift/delete", data={"shift_id": late.id, "week": WEEK.isoformat()})
        assert "published" in admin_client.post(
            "/admin/schedule/publish", data={"week": WEEK.isoformat()}).headers["location"]

        # A later draft edit isn't on the kiosk until published again.
        _add(admin_client, employee_id="", day="2026-11-10")
        html = client.get(f"/schedule?week={WEEK.isoformat()}").text
        assert "Ana R." in html and "4 PM – 10 PM" in html
        assert "Open shift" not in html
        admin_client.post("/admin/schedule/publish", data={"week": WEEK.isoformat()})
        assert "Open shift: ask a manager" in client.get(f"/schedule?week={WEEK.isoformat()}").text

        admin_client.post("/admin/schedule/unpublish", data={"week": WEEK.isoformat()})
        assert "hasn't been posted" in client.get(f"/schedule?week={WEEK.isoformat()}").text

    def test_copy_and_templates(self, admin_client, make_employee):
        make_employee(emp_id="e1")
        _add(admin_client)
        r = admin_client.post("/admin/schedule/copy", data={
            "week": WEEK.isoformat(), "count": "2", "keep_employees": "1", "mode": "skip"})
        assert "Added+2+shifts+to+2+weeks" in r.headers["location"]

        r = admin_client.post("/admin/schedule/template/save", data={
            "week": WEEK.isoformat(), "name": "Regular", "keep_employees": ""})
        assert "Regular" in r.headers["location"]
        t = schedule.load_templates()[0]
        assert "Regular" in admin_client.get("/admin/schedule").text

        target = WEEK + timedelta(weeks=4)
        r = admin_client.post("/admin/schedule/template/apply", data={
            "template_id": t.id, "week": target.isoformat(), "count": "2", "every": "2",
            "mode": "skip"})
        assert "Added+2+shifts+to+2+weeks" in r.headers["location"]
        assert schedule.load_week(target + timedelta(weeks=2)).shifts[0].employee_id is None

        r = admin_client.post("/admin/schedule/template/delete", data={"template_id": t.id})
        assert "Deleted" in r.headers["location"] and schedule.load_templates() == []

    def test_bad_counts_rejected(self, admin_client):
        r = admin_client.post("/admin/schedule/copy", data={"week": WEEK.isoformat(), "count": "99"})
        assert "err=" in r.headers["location"]


class TestKioskCards:
    def test_today_time_on_card(self, admin_client, client, make_employee):
        make_employee(emp_id="e1", first="Ana", last="Ruiz")
        today = now_local().date()
        _add(admin_client, day=today.isoformat(), start="09:00", end="17:00")
        admin_client.post("/admin/schedule/publish", data={
            "week": week_start_for(today, WSW).isoformat()})
        html = client.get("/").text
        assert "Today 9:00 AM – 5:00 PM" in html
        assert 'href="/schedule"' in html
