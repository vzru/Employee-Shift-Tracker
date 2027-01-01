"""The Cash API (app/api/cash.py): what each endpoint answers and to whom, what
it can't read, records off, the change feed, and the same figures as the web.
Saving, sign-offs and two devices at once are in test_api_cash_integrity.py."""

from __future__ import annotations

import html
import json
from datetime import date, datetime

import pytest

from app import board, cash, cash_sheets, changes, network, repo
from app.cash_models import FINAL
from app.timeutil import to_iso
from tests.api_client import V1, approved, device, error, lan, sign_in  # noqa: F401
from tests.conftest import new_client
from tests.test_api_signin import clock  # noqa: F401
from tests.test_cash import bowling_form, example_a_form, new_deposits_form, shift_form
from tests.test_dst_and_overnight import toronto  # noqa: F401

CASH = f"{V1}/cash"
D, NEXT = "2026-12-04", "2026-12-05"
DAY = date(2026, 12, 4)


def at(drawer: str, rest: str = "", day: str = D) -> str:
    return f"{CASH}/days/{day}/drawers/{drawer}{rest}"


def records(on: bool) -> None:
    s = cash.load_settings()
    s.keep_records = on
    cash.save_settings(s)


def set_active(drawer: str, active: bool) -> None:
    s = cash.load_settings()
    cash.drawer_by_id(s, drawer).active = active
    cash.save_settings(s)


@pytest.fixture
def ipad(lan, cash_examples):
    """A Kiosk + Cash iPad, nobody signed in, with records on and the
    settings the worked examples are for."""
    records(True)
    return approved(cash=True)


def saved(ipad, drawer="bar1", form=None, rev=0, day=D) -> dict:
    r = ipad.post(at(drawer, "/count/save", day), json={"rev": rev, "form": form or example_a_form()})
    assert r.status_code == 200, r.text
    return r.json()


def finalized(ipad, drawer="bar1", form=None, rev=0) -> dict:
    r = ipad.post(at(drawer, "/count/finalize"), json={"rev": rev, "form": form or example_a_form()})
    assert r.json()["status"] == "final", r.text
    return r.json()


def started(ipad, drawer="bowling") -> dict:
    r = ipad.post(at(drawer, "/shifts"))
    assert r.status_code == 201, r.text
    return r.json()


def plain(x):
    """As it comes out of JSON."""
    return json.loads(json.dumps(x, default=str))


def every_endpoint(sid: str = "abc") -> list[tuple[str, str, dict | None, str]]:
    """(method, address, body, who: "" for no sign-in, "staff" or "admin")."""
    save, shift = {"rev": 0, "form": {}}, f"/shifts/{sid}"
    return [
        ("GET", f"{CASH}/settings", None, ""),
        ("PATCH", f"{CASH}/settings", {"version": "x"}, "admin"),
        ("GET", f"{CASH}/days/{D}", None, ""),
        ("GET", at("bar1", "/count"), None, ""),
        ("POST", at("bar1", "/count/calculate"), {"form": {}}, ""),
        ("POST", at("bar1", "/count/save"), save, ""),
        ("POST", at("bar1", "/count/finalize"), save, ""),
        ("POST", at("bar1", "/count/reopen"), {"reason": "x"}, "staff"),
        ("POST", at("bar1", "/count/move"), {"new_date": NEXT}, ""),
        ("GET", at("bar1", "/float"), None, ""),
        ("POST", at("bar1", "/float/save"), save, ""),
        ("POST", at("bar1", "/float/move"), {"new_date": NEXT}, ""),
        ("POST", at("bar1", "/shifts"), None, ""),
        ("GET", at("bar1", shift), None, ""),
        ("POST", at("bar1", shift + "/save"), save, ""),
        ("POST", at("bar1", shift + "/finalize"), save, ""),
        ("POST", at("bar1", shift + "/reopen"), {"reason": "x"}, "staff"),
        ("DELETE", at("bar1", shift), None, ""),
        ("GET", f"{CASH}/days/{D}/summary", None, "staff"),
        ("GET", f"{CASH}/history", None, "staff"),
        ("GET", f"{CASH}/history.csv", None, "staff"),
    ]


def test_the_list_above_is_every_endpoint(lan):
    from fastapi.routing import APIRoute
    from starlette.routing import Match
    routes = [r for r in new_client().app.app.routes
              if isinstance(r, APIRoute) and r.path.startswith(CASH)]
    found = []
    for method, url, _, _ in every_endpoint():
        scope = {"type": "http", "method": method, "path": url, "root_path": ""}
        found += [r.operation_id for r in routes if r.matches(scope)[0] == Match.FULL]
    assert sorted(found) == sorted(r.operation_id for r in routes) and len(set(found)) == 21


# --- Who may --------------------------------------------------------------------------

class TestWhoMay:
    @pytest.fixture
    def nothing_read(self, monkeypatch):
        """Fails the test if any cash data is read or saved."""
        def no(*a, **k):
            raise AssertionError("cash data was touched")
        return lambda: [monkeypatch.setattr(cash, name, no) for name in (
            "load_settings", "load_day", "_write_day", "save_settings", "history")]

    def test_the_device_needs_cash(self, ipad, nothing_read):
        others = [approved(), approved(admin=True), sign_in(approved(admin=True))]
        nothing_read()
        for client in others:
            for method, url, body, _ in every_endpoint():
                got = error(client.request(method, url, json=body), 403, "device_not_allowed")
                assert got["details"] == {"permission": "cash"}, url

    def test_the_device_has_to_be_approved(self, ipad, nothing_read):
        gone = approved(cash=True)
        gone_id = gone.get(f"{V1}/device/me").json()["id"]
        network.remove(gone_id)
        no_key, unknown, bad = new_client("192.168.1.61"), device(), device()
        bad.headers["Authorization"] = "Device nope"
        nothing_read()
        for method, url, body, _ in every_endpoint():
            for client in (no_key, unknown, gone):
                error(client.request(method, url, json=body), 403, "device_not_approved")
            error(bad.request(method, url, json=body), 400, "bad_device_key")

    def test_some_need_a_sign_in(self, ipad, nothing_read):
        nothing_read()
        for method, url, body, who in every_endpoint():
            if who:
                error(ipad.request(method, url, json=body), 401, "signed_out")

    def test_the_rest_dont(self, ipad):
        """What's refused here is refused for the sheets, not for who asks."""
        sid = started(ipad, "bar1")["id"]
        answers = {url.removeprefix(CASH): ipad.request(method, url, json=body).status_code
                   for method, url, body, who in every_endpoint(sid) if not who
                   and not url.endswith(("/finalize", "/move", f"/shifts/{sid}"))}
        here = f"/days/{D}/drawers/bar1"
        assert answers == {
            "/settings": 200, f"/days/{D}": 200, f"{here}/count": 200,
            f"{here}/count/calculate": 200, f"{here}/count/save": 200, f"{here}/float": 200,
            f"{here}/float/save": 200, f"{here}/shifts": 201,
            f"{here}/shifts/{sid}/save": 409}       # its rev is 1
        url = at("bar1", f"/shifts/{sid}")
        assert ipad.get(url).status_code == 200
        r = ipad.post(f"{url}/finalize", json={"rev": 1, "form": shift_form(counted_by="")})
        assert r.status_code == 200 and r.json()["errors"]
        assert ipad.delete(url).status_code == 204
        assert ipad.post(at("bar1", "/count/finalize"), json={
            "rev": 1, "form": example_a_form()}).json()["status"] == "final"
        assert ipad.post(at("bar1", "/float/move"), json={"new_date": NEXT}).status_code == 200
        saved(ipad, "bar2")
        assert ipad.post(at("bar2", "/count/move"), json={"new_date": NEXT}).status_code == 200

    @pytest.mark.parametrize("role", ["manager", "admin"])
    def test_a_manager_or_the_admin(self, ipad, role):
        finalized(ipad)
        sid = started(ipad)["id"]
        form = shift_form()
        assert ipad.post(at("bowling", f"/shifts/{sid}/finalize"),
                         json={"rev": 1, "form": form}).json()["status"] == "final"
        sign_in(ipad, role)
        assert ipad.post(at("bar1", "/count/reopen"), json={"reason": "a"}).json() == {"ok": True}
        assert ipad.post(at("bowling", f"/shifts/{sid}/reopen"),
                         json={"reason": "b"}).json() == {"ok": True}
        for url in (f"{CASH}/days/{D}/summary", f"{CASH}/history", f"{CASH}/history.csv"):
            assert ipad.get(url).status_code == 200, url

    def test_only_the_admin_changes_the_settings(self, ipad):
        version = ipad.get(f"{CASH}/settings").json()["version"]
        body = {"version": version, "tolerance": "5"}
        sign_in(ipad, "manager")
        error(ipad.patch(f"{CASH}/settings", json=body), 403, "admin_only")
        assert cash.load_settings().tolerance == 0
        sign_in(ipad, "admin")
        assert ipad.patch(f"{CASH}/settings", json=body).status_code == 200

    def test_a_sign_in_that_timed_out(self, ipad, clock):
        finalized(ipad)
        sign_in(ipad)
        clock.t += 24 * 3600
        for method, url, body, who in every_endpoint():
            if who:
                error(ipad.request(method, url, json=body), 401, "signed_out")
        assert cash.get_count(DAY, "bar1").status == FINAL

    def test_a_sign_in_from_another_device(self, ipad):
        other = sign_in(approved(cash=True))
        ipad.cookies = other.cookies
        for method, url, body, who in every_endpoint():
            if who:
                error(ipad.request(method, url, json=body), 401, "signed_out")

    def test_counting_keeps_nobody_signed_in(self, ipad):
        sign_in(ipad)
        for method, url, body, who in every_endpoint():
            if not who:
                assert "set-cookie" not in ipad.request(method, url, json=body).headers, url

    def test_the_backups_have_no_endpoint(self, ipad):
        sign_in(ipad)
        for path in ("backups", "backups/now", "backups/restore", "backups/download"):
            error(ipad.get(f"{CASH}/{path}"), 404, "not_found")
            error(ipad.post(f"{CASH}/{path}"), 404, "not_found")
        # And the web's are the main PC's own.
        assert ipad.get("/cash/backups").status_code in (403, 404)


# --- What it answers ------------------------------------------------------------------------

COUNT_KEYS = {"date", "drawer", "drawer_name", "rev", "status", "final", "saved", "status_label",
              "finalized_at", "reopen_reason", "keep_records", "snapshot", "form", "view", "tabs",
              "steps", "can_move", "log", "names", "limits"}
SHIFT_KEYS = {"date", "drawer", "drawer_name", "id", "time", "rev", "status", "final",
              "status_label", "first", "can_delete", "reopen_reason", "snapshot", "form", "view",
              "tabs", "steps", "log", "names"}


class TestAnswers:
    def test_every_answer_is_json_nobody_keeps(self, ipad):
        finalized(ipad)
        sid = started(ipad)["id"]
        sign_in(ipad)
        for method, url, body, _ in every_endpoint(sid):
            r = ipad.request(method, url.replace("bar1/shifts", "bowling/shifts"), json=body)
            assert r.headers["cache-control"] == "no-store", url
            assert "location" not in r.headers and r.status_code not in (301, 302, 303, 307), url
            if r.status_code == 204:
                assert method == "DELETE" and r.content == b""
            elif url.endswith(".csv"):
                assert r.headers["content-type"] == "text/csv; charset=utf-8"
            else:
                assert r.headers["content-type"] == "application/json", url

    def test_the_settings(self, ipad):
        got = ipad.get(f"{CASH}/settings").json()
        version = got.pop("version")
        assert got == plain(cash.settings_form(cash.load_settings()))
        assert got["keep_records"] is True and len(version) == 16
        assert got["drawers"][0]["id"] == "bowling" and got["drawers"][0]["active"] is True

    def test_the_day(self, ipad, monkeypatch):
        monkeypatch.setattr(cash, "now_local", lambda: datetime(2026, 12, 5, 1, 30))
        saved(ipad)
        ipad.post(at("bar2", "/float/save", NEXT), json={
            "rev": 0, "form": {"counts": {"b20": "10"}, "built_by": "Sam K."}})
        started(ipad)
        got = ipad.get(f"{CASH}/days/{D}").json()
        assert set(got) == {"date", "business_today", "label", "cards"}
        assert (got["date"], got["business_today"], got["label"]) == (
            D, D, "Friday, December 4, 2026")          # 1:30 AM: still the day before
        assert got["cards"] == plain(cash.home_cards(DAY, cash.load_settings()))
        bowling, bar1, bar2 = got["cards"]
        # A drawer that isn't counted has no figures, not empty ones.
        assert "cash_variance" not in bowling and bar1["cash_variance"] == "$0.00"
        assert bowling["open_shift"]["time"] == "01:30" and bar1["open_shift"] is None
        assert bar1["tomorrow"] is None and bar2["tomorrow"]["total"] == "$200.00"

    def test_a_blank_count(self, ipad):
        got = ipad.get(at("bowling", "/count")).json()
        assert set(got) == COUNT_KEYS
        drawer = cash.drawer_by_id(cash.load_settings(), "bowling")
        sheet, _ = cash.count_or_blank(DAY, drawer, cash.load_settings())
        assert got["form"] == plain(cash.count_form(sheet))
        assert got["view"] == plain(cash.count_view(sheet))
        assert got["snapshot"] == plain(sheet.snapshot.model_dump())
        assert {k: got[k] for k in ("date", "drawer", "drawer_name", "rev", "status", "final",
                                    "saved", "status_label", "finalized_at", "reopen_reason",
                                    "keep_records", "can_move", "log")} == {
            "date": D, "drawer": "bowling", "drawer_name": "Bowling", "rev": 0, "status": "draft",
            "final": False, "saved": False, "status_label": "Not counted", "finalized_at": None,
            "reopen_reason": "", "keep_records": True, "can_move": True, "log": []}
        assert got["tabs"] == [{"id": i, "name": n, "status": "Not counted"} for i, n in (
            ("bowling", "Bowling"), ("bar1", "Bar 1"), ("bar2", "Bar 2"))]
        assert got["steps"] == {"items": [{"id": "count", "label": "Closing count",
                                           "status": "Not counted"}],
                                "current": "count", "can_start": True, "has_shifts": False}
        assert got["limits"] == {"max_cashiers": 3, "max_terminals": 10, "base_terminals": 3,
                                 "default_float": "200.00", "per_terminal": ["interac"],
                                 "max_pos": 10}
        assert cash.load_day(DAY).counts == {}          # looking made nothing

    def test_a_count_through_its_life(self, ipad, toronto, monkeypatch):
        monkeypatch.setattr(cash, "now_local", lambda: datetime(2026, 12, 4, 22, 10, 5))
        first = saved(ipad)
        assert set(first) == {"rev", "errors", "view", "status", "saved_at", "float_text"}
        assert (first["rev"], first["errors"], first["status"]) == (1, {}, "draft")
        assert first["float_text"] == "200.00" and first["view"]["summary"]["cash_variance"] == "$0.00"
        typed = saved(ipad, form=example_a_form(float_source="entered", float="210"), rev=1)
        assert "float_text" not in typed and typed["view"]["first_float"] == "$210.00"
        got = ipad.get(at("bar1", "/count")).json()
        assert (got["saved"], got["status_label"], got["finalized_at"]) == (True, "Draft", None)
        assert got["form"]["float"] == "210.00" and got["form"]["pos_cash"] == "850.00"
        assert got["form"]["counts"]["c005"] == ""      # none: empty, not "0"
        # A typed float stays until the form asks for the automatic one.
        assert "float_text" not in saved(ipad, rev=2)
        done = finalized(ipad, form=example_a_form(float_source="auto"), rev=3)
        assert set(done) == set(first) and done["rev"] == 5
        got = ipad.get(at("bar1", "/count")).json()
        assert (got["status"], got["final"], got["status_label"]) == ("final", True, "Final")
        assert got["finalized_at"] == "2026-12-04T22:10:05-05:00"
        assert got["log"] == [{"ts": "2026-12-04 22:10", "kind": "finalized", "field": "Finalized",
                               "old": "", "new": "", "reason": "", "by": ""}]
        sign_in(ipad, "manager")
        ipad.post(at("bar1", "/count/reopen"), json={"reason": "Miscounted"})
        got = ipad.get(at("bar1", "/count")).json()
        assert (got["status"], got["final"], got["status_label"], got["reopen_reason"]) == (
            "draft", False, "Reopened", "Miscounted")
        assert got["log"][-1]["by"] == "Manager" and got["log"][-1]["reason"] == "Miscounted"

    def test_times_in_the_repeated_hour(self, ipad, toronto, monkeypatch):
        """The night the clocks go back, 1:30 comes twice."""
        for drawer, fold, offset in (("bar1", 0, "-04:00"), ("bar2", 1, "-05:00")):
            now = datetime(2026, 11, 1, 1, 30, fold=fold)
            monkeypatch.setattr(cash, "now_local", lambda: now)
            finalized(ipad, drawer)
            assert ipad.get(at(drawer, "/count")).json()["finalized_at"] == (
                "2026-11-01T01:30:00" + offset)
            r = ipad.post(at(drawer, "/float/save"), json={"rev": 0, "form": {}})
            assert r.status_code == 200
            assert ipad.get(at(drawer, "/float")).json()["updated_at"] == (
                "2026-11-01T01:30:00" + offset)

    def test_a_float(self, ipad):
        s = cash.load_settings()
        cash.drawer_by_id(s, "bar1").default_mix = {"b20": 5, "c2": 10}
        cash.save_settings(s)
        got = ipad.get(at("bar1", "/float")).json()
        assert set(got) == {"date", "drawer", "drawer_name", "rev", "saved", "updated_at",
                            "snapshot", "form", "view", "mix", "tabs", "names"}
        assert (got["rev"], got["saved"], got["updated_at"]) == (0, False, "")
        assert got["mix"] == {"b20": "5", "c2": "10"} and got["snapshot"]["target"] == 20000
        assert {t["status"] for t in got["tabs"]} == {"Not built"}
        assert cash.load_day(DAY).floats == {}
        r = ipad.post(at("bar1", "/float/save"), json={
            "rev": 0, "form": {"counts": {"b20": "9"}, "built_by": "Sam K."}})
        assert set(r.json()) == {"rev", "errors", "view", "saved_at"}       # no status
        assert r.json()["rev"] == 1 and r.json()["view"]["difference"] == "-$20.00"
        sheet = cash.load_day(DAY).floats["bar1"]
        got = ipad.get(at("bar1", "/float")).json()
        assert got["form"] == plain(cash.float_form(sheet)) and got["names"][0] == "Sam K."
        assert got["view"] == plain(cash.float_view(sheet)) == r.json()["view"]
        assert got["saved"] is True and got["updated_at"][:19] == sheet.updated_at
        assert [t["status"] for t in got["tabs"]] == ["Not built", "Built", "Not built"]

    def test_shift_changes(self, ipad, monkeypatch):
        now = [datetime(2026, 12, 4, 15, 0)]
        monkeypatch.setattr(cash, "now_local", lambda: now[0])
        got = started(ipad)
        assert set(got) == SHIFT_KEYS
        assert (got["time"], got["rev"], got["status"], got["status_label"], got["first"],
                got["can_delete"]) == ("15:00", 1, "draft", "Draft", True, True)
        shifts = cash.shifts_of(cash.load_day(DAY), "bowling")
        assert got["form"] == plain(cash.shift_form(shifts[0]))
        assert got["view"] == plain(cash.shift_view(shifts, 0))
        assert got["snapshot"] == plain(shifts[0].snapshot.model_dump())
        assert got["steps"]["current"] == got["id"] and got["steps"]["can_start"] is False
        assert [i["label"] for i in got["steps"]["items"]] == ["Shift change 15:00", "Closing count"]
        assert ipad.get(at("bowling", f"/shifts/{got['id']}")).json() == got
        url = at("bowling", f"/shifts/{got['id']}")
        r = ipad.post(f"{url}/save", json={"rev": 1, "form": shift_form()}).json()
        assert set(r) == {"rev", "errors", "view", "status", "saved_at", "float_text"}
        done = ipad.post(f"{url}/finalize", json={"rev": 2, "form": shift_form()}).json()
        assert (done["status"], done["rev"], done["errors"]) == ("final", 4, {})
        after = ipad.get(url).json()
        assert (after["final"], after["status_label"], after["can_delete"]) == (
            True, "Signed off", False)
        now[0] = datetime(2026, 12, 4, 19, 0)
        second = started(ipad)
        assert second["id"] != got["id"] and second["first"] is False
        # The float is on the first one only, so only that one has it sent back.
        r = ipad.post(at("bowling", f"/shifts/{second['id']}/save"),
                      json={"rev": 1, "form": shift_form(time="19:00")}).json()
        assert r["errors"] == {} and "float_text" not in r
        count = ipad.get(at("bowling", "/count")).json()
        assert count["can_move"] is False and count["steps"]["has_shifts"] is True
        assert len(count["view"]["shifts"]) == 3 and count["view"]["float_locked"] is True
        assert ipad.delete(at("bowling", f"/shifts/{second['id']}")).status_code == 204
        error(ipad.get(at("bowling", f"/shifts/{second['id']}")), 404, "not_found")

    def test_moves(self, ipad):
        saved(ipad)
        ipad.post(at("bar1", "/float/save"), json={"rev": 0, "form": {"counts": {"b20": "1"}}})
        for kind in ("count", "float"):
            r = ipad.post(at("bar1", f"/{kind}/move"), json={"new_date": "2027-01-02"})
            assert r.status_code == 200 and r.json() == {"date": "2027-01-02", "drawer": "bar1"}
            assert ipad.get(at("bar1", f"/{kind}", "2027-01-02")).json()["saved"] is True
            assert ipad.get(at("bar1", f"/{kind}")).json()["saved"] is False

    def test_no_pay_or_secrets(self, ipad, make_employee):
        make_employee(rate=23.45, last="Doe", roles=None)
        repo.load_employees()
        finalized(ipad)
        sign_in(ipad, "manager")
        for method, url, _, _ in every_endpoint():
            if method == "GET":
                text = ipad.get(url).text
                for word in ("23.45", "hourly", "wage", "password", "hash", "secret", "token",
                             "vacation", "Doe", "\\\\", "data/"):
                    assert word not in text, (url, word)
        assert "Jane D." in ipad.get(at("bar1", "/count")).json()["names"]


# --- What it can't read ------------------------------------------------------------------------

BAD_DATES = ["2026-02-30", "2026-13-01", "2026-1-1", "01-01-2026", "not-a-date", "2027-02-29",
             "20261204", "2026-12-04T00:00:00", "２０２６-12-04", "0001-01-01", "9999-12-31", " 2026-12-04"]


class TestInput:
    def test_dates(self, ipad):
        sign_in(ipad)
        for bad in BAD_DATES:
            got = error(ipad.get(f"{CASH}/days/{bad}"), 400, "invalid_request")
            assert got["field"] == "date", bad
        for method, url, body, _ in every_endpoint():
            if D in url:
                r = ipad.request(method, url.replace(D, "2026-02-30"), json=body)
                assert error(r, 400, "invalid_request")["field"] == "date", url
        assert ipad.get(f"{CASH}/days/2028-02-29").json()["label"] == "Tuesday, February 29, 2028"
        for day in ("2000-01-01", "2199-12-31"):
            assert ipad.get(f"{CASH}/days/{day}").status_code == 200

    def test_new_date_and_the_history_dates(self, ipad):
        saved(ipad)
        sign_in(ipad)
        for bad in BAD_DATES + [""]:
            r = ipad.post(at("bar1", "/count/move"), json={"new_date": bad})
            assert error(r, 400, "invalid_request")["field"] == "new_date", bad
        for bad in BAD_DATES:
            for name in ("start", "end"):
                for url in (f"{CASH}/history", f"{CASH}/history.csv"):
                    r = ipad.get(url, params={name: bad})
                    assert error(r, 400, "invalid_request")["field"] == name, bad
        for body in ({}, {"new_date": None}, {"new_date": 20261205}):
            r = ipad.post(at("bar1", "/count/move"), json=body)
            assert set(error(r, 422, "invalid_request")["fields"]) == {"new_date"}
        assert cash.get_count(DAY, "bar1").rev == 1

    def test_a_drawer_that_isnt_there(self, ipad):
        sign_in(ipad)
        main_pc = new_client()
        for drawer in ("nope", "bar2"):
            set_active("bar2", False)
            for method, url, body, _ in every_endpoint():
                if "/drawers/bar1" in url:
                    r = ipad.request(method, url.replace("/bar1", f"/{drawer}"), json=body)
                    error(r, 404, "not_found")
            for kind in ("count", "float"):
                said = error(ipad.get(at(drawer, f"/{kind}")), 404, "not_found")["message"]
                page = main_pc.get(f"/cash/{kind}?date={D}&drawer={drawer}")
                assert page.status_code == 404 and said in html.unescape(page.text)
        assert cash.load_day(DAY) == cash.CashDay()

    def test_an_inactive_drawers_old_sheets(self, ipad):
        saved(ipad, "bar2")
        ipad.post(at("bar2", "/float/save"), json={"rev": 0, "form": {}})
        sid = started(ipad, "bar2")["id"]
        set_active("bar2", False)
        got = ipad.get(at("bar2", "/count")).json()
        assert got["saved"] is True and got["limits"]["base_terminals"] == 1
        assert saved(ipad, "bar2", rev=1)["rev"] == 2
        assert ipad.get(at("bar2", "/float")).status_code == 200
        assert ipad.get(at("bar2", f"/shifts/{sid}")).status_code == 200
        # The open shift change is there to finish, but no new one.
        assert started(ipad, "bar2")["id"] == sid
        ipad.delete(at("bar2", f"/shifts/{sid}"))
        got = error(ipad.post(at("bar2", "/shifts")), 400, "invalid_request")
        assert got["message"] == "That drawer isn't set up in the cash settings."
        for kind in ("count", "float"):
            error(ipad.get(at("bar2", f"/{kind}", NEXT)), 404, "not_found")
        assert [c["id"] for c in ipad.get(f"{CASH}/days/{D}").json()["cards"]] == [
            "bowling", "bar1", "bar2"]
        # No longer in the settings at all: still there.
        s = cash.load_settings()
        s.drawers = s.drawers[:2]
        cash.save_settings(s)
        got = ipad.get(at("bar2", "/count")).json()
        assert got["saved"] is True and got["limits"]["base_terminals"] == 0

    def test_a_shift_of_another_drawer_or_day(self, ipad):
        sid = started(ipad)["id"]
        sign_in(ipad)
        for where in (at("bar1", f"/shifts/{sid}"), at("bowling", f"/shifts/{sid}", NEXT),
                      at("bowling", "/shifts/nope")):
            error(ipad.get(where), 404, "not_found")
            error(ipad.delete(where), 404, "not_found")
            for action in ("save", "finalize"):
                error(ipad.post(f"{where}/{action}", json={"rev": 1, "form": {}}), 404, "not_found")
            error(ipad.post(f"{where}/reopen", json={"reason": "x"}), 404, "not_found")
        assert ipad.get(at("bowling", f"/shifts/{sid}")).json()["rev"] == 1

    def test_the_address_wins_over_the_body(self, ipad):
        saved(ipad, "bar2")
        sid, other = started(ipad)["id"], started(ipad, "bar2")["id"]
        wrong = {"date": NEXT, "drawer": "bar2", "id": other}
        ipad.post(at("bar1", "/count/save"), json={"rev": 0, "form": example_a_form(), **wrong})
        ipad.post(at("bar1", "/float/save"), json={"rev": 0, "form": {}, **wrong})
        r = ipad.post(at("bowling", f"/shifts/{sid}/save"),
                      json={"rev": 1, "form": shift_form(notes="here"), **wrong})
        assert r.json()["rev"] == 2
        day = cash.load_day(DAY)
        assert set(day.counts) == {"bar1", "bar2"} and set(day.floats) == {"bar1"}
        assert day.counts["bar2"].rev == 1 and day.shifts["bar2"][0].rev == 1
        assert day.shifts["bowling"][0].notes == "here"
        assert cash.load_day(date(2026, 12, 5)) == cash.CashDay()
        r = ipad.post(at("bar1", "/count/move"), json={"new_date": "2026-12-09", **wrong})
        assert r.json() == {"date": "2026-12-09", "drawer": "bar1"}

    def test_requests_that_cant_be_read(self, ipad):
        saved(ipad)
        url, form = at("bar1", "/count/save"), example_a_form()
        as_json = {"Content-Type": "application/json"}
        error(ipad.post(url, content=b"{nope", headers=as_json), 422, "invalid_request")
        error(ipad.post(url, content=b'{"rev": 1, "form": {"pos_cash": NaN1}}', headers=as_json),
              422, "invalid_request")
        error(ipad.post(url, data={"rev": "1"}), 415, "unsupported_media_type")
        big = ipad.post(url, json={"rev": 1, "form": {"notes": "x" * 300_000}})
        assert error(big, 413, "body_too_large")["details"] == {"limit_bytes": 256 * 1024}
        for body in ([], "x", 5, None):
            error(ipad.post(url, json=body), 422, "invalid_request")
        for body, field in (
                ({"form": form}, "rev"), ({"rev": 1}, "form"), ({"rev": 1, "form": None}, "form"),
                ({"rev": 1, "form": []}, "form"), ({"rev": 1, "form": "x"}, "form"),
                ({"rev": -1, "form": form}, "rev"), ({"rev": "1", "form": form}, "rev"),
                ({"rev": 1.5, "form": form}, "rev"), ({"rev": True, "form": form}, "rev"),
                ({"rev": None, "form": form}, "rev")):
            for action in ("save", "finalize"):
                r = ipad.post(at("bar1", f"/count/{action}"), json=body)
                assert list(error(r, 422, "invalid_request")["fields"]) == [field], body
            if field == "rev":
                r = ipad.post(at("bar1", "/float/save"), json={**body, "form": {}})
                error(r, 422, "invalid_request")
        assert cash.get_count(DAY, "bar1").rev == 1 and cash.load_day(DAY).floats == {}

    @pytest.mark.parametrize("part, value", [
        ("counts", []), ("counts", None), ("line_items", {}), ("line_items", None),
        ("line_items", ["x"]), ("tenders", []), ("tenders", {"gift": []}),
        ("tenders", {"gift": {"items": {}}}), ("tenders", {"interac": {"terminals": []}}),
        ("cashiers", {}), ("terminals", "x"), ("notes", 5), ("counted_by", None),
        ("line_items", [{"category_id": "drop", "amount": "5"}]),           # no id
        ("line_items", [{"id": "a b", "category_id": "drop", "amount": "5"}]),
        ("line_items", [{"id": f"l{i}", "category_id": "drop"} for i in range(201)]),
        ("cashiers", [{}, {}, {}]), ("more_pos", ["1"] * 10)])
    def test_a_form_in_the_wrong_shape_saves_nothing(self, ipad, part, value):
        """The web would take these for empty, and clear what was there."""
        saved(ipad)
        before = cash.load_day(DAY)
        r = ipad.post(at("bar1", "/count/save"),
                      json={"rev": 1, "form": example_a_form(**{part: value})})
        got = error(r, 422, "invalid_request")
        assert all(name.startswith(f"form.{part}") for name in got["fields"])
        assert cash.load_day(DAY) == before


NOT_TEXT = [12.5, 1250, 0, -5, True, False, None, [], ["5"], {}, {"a": 1}]
SAY = "Send amounts as text, like 12.50"


def _put(form: dict, path: str, value) -> None:
    *way, last = path.split("/")
    for step in way:
        form = form[int(step) if isinstance(form, list) else step]
    form[last] = value


# A Bowling count with something in every kind of field: where it goes in the
# form, its key in ``errors``, and what was typed.
FIELDS = [
    ("float", "float", "210.00"), ("pos_cash", "pos_cash", "850.00"),
    ("pos_grand_total", "pos_grand_total", "2945.50"),
    ("counts/b20", "counts.b20", "7"), ("cashiers/0/counts/b5", "cashier.c2.counts.b5", "3"),
    ("cashiers/0/float", "cashier.c2.float", "50.00"),
    ("line_items/0/amount", "line.l1.amount", "250.00"),
    ("tenders/interac/pos", "tender.interac.pos", "1850.50"),
    ("tenders/interac/terminals/t2/actual", "tterm.interac.t2.actual", "850.50"),
    ("tenders/cheque/items/0/amount", "titem.cheque.q1.amount", "100.00")]


def _full_form(**over) -> dict:
    return bowling_form(float_source="entered", float="210",
                        cashiers=[{"id": "c2", "float": "50", "counts": {"b5": "3"}}], **over)


def _get(form: dict, path: str):
    for step in path.split("/"):
        form = form[int(step) if isinstance(form, list) else step]
    return form


class TestAmounts:
    @pytest.mark.parametrize("path, key, typed", FIELDS)
    def test_only_as_text(self, ipad, path, key, typed):
        """A JSON 1250 could be dollars or cents, so it's never read as
        either. The rest of the form is still saved."""
        saved(ipad, "bowling", _full_form())
        for rev, bad in enumerate(NOT_TEXT, 1):
            form = _full_form(notes=f"save {rev}")
            _put(form, path, bad)
            got = saved(ipad, "bowling", form, rev)
            say = SAY if "counts" not in key else "Send counts as text, like 12"
            assert got["errors"] == {key: say}, bad
            sheet = cash.get_count(DAY, "bowling")
            assert _get(cash.count_form(sheet), path) == typed, bad     # kept
            assert sheet.notes == f"save {rev}" and got["rev"] == rev + 1

    def test_in_the_other_forms(self, ipad):
        sid = started(ipad)["id"]
        url = at("bowling", f"/shifts/{sid}/save")
        ipad.post(url, json={"rev": 1, "form": shift_form(pos_cash="300", counts={"b20": "4"})})
        form = shift_form(pos_cash=300, counts={"b20": 4}, float=5, float_source="entered")
        assert ipad.post(url, json={"rev": 2, "form": form}).json()["errors"] == {
            "pos_cash": SAY, "float": SAY, "counts.b20": "Send counts as text, like 12"}
        sh = cash.load_day(DAY).shifts["bowling"][0]
        assert (sh.pos_cash, sh.counts, sh.float_amount) == (30000, {"b20": 4}, 20000)
        r = ipad.post(at("bar1", "/float/save"), json={"rev": 0, "form": {"counts": {"b20": 5}}})
        assert r.json()["errors"] == {"counts.b20": "Send counts as text, like 12"}
        r = ipad.post(at("bar1", "/count/calculate"),
                      json={"form": {"pos_grand_total": 1250, "more_pos": ["5", 12.5]}}).json()
        assert r["errors"] == {"pos_grand_total": SAY, "more_pos.1": SAY}

    @pytest.mark.parametrize("path, key, typed", FIELDS)
    def test_text_follows_the_webs_rules(self, ipad, path, key, typed):
        """The same message as the web gives for the same text, and the last
        good value kept."""
        saved(ipad, "bowling", _full_form())
        main_pc = new_client()
        main_pc.post("/cash/count/save", json={"date": NEXT, "drawer": "bowling", "rev": 0,
                                               "form": _full_form()})
        good = {"", " 12 ", "$1,234.50", "0.05", "12.3", "007"}
        rev = 1
        for text in ("-5", "(5)", "12.345", "abc", "1,23", "1e3", ".", "9" * 17, "9999999", "1.5",
                     "٣", *sorted(good)):
            form = _full_form()
            _put(form, path, text)
            here = saved(ipad, "bowling", form, rev)
            there = main_pc.post("/cash/count/save", json={
                "date": NEXT, "drawer": "bowling", "rev": rev, "form": form}).json()
            rev += 1
            assert (here["errors"], here["view"]) == (there["errors"], there["view"]), text
            assert set(here["errors"]) <= {key}
            if here["errors"]:
                again = _full_form()
                _put(again, path, _get(cash.count_form(cash.get_count(DAY, "bowling")), path))
                assert again and _get(again, path) != ""
        assert cash.count_form(cash.get_count(DAY, "bowling")) == cash.count_form(
            cash.get_count(date(2026, 12, 5), "bowling"))

    def test_a_bad_field_keeps_its_last_good_value(self, ipad):
        saved(ipad)
        got = saved(ipad, form=example_a_form(pos_cash="850.555", counted_by="Lee"), rev=1)
        assert got["errors"] == {"pos_cash": "Use at most 2 decimal places"}
        sheet = cash.get_count(DAY, "bar1")
        assert (sheet.pos_cash, sheet.counted_by) == (85000, "Lee")
        assert got["view"]["summary"]["pos_cash_entered"] == "$850.00"


# --- Records off -----------------------------------------------------------------------------------

class TestRecordsOff:
    @pytest.fixture
    def off(self, ipad):
        """Turned off after a sheet of each kind was saved."""
        finalized(ipad, form=example_a_form(notes="private note", counted_by="Quinn X."))
        ipad.post(at("bar1", "/float/save"), json={"rev": 0, "form": {"counts": {"b20": "3"}}})
        ipad.sid = started(ipad)["id"]
        records(False)
        return ipad

    def _files(self, lan) -> dict:
        return {p: p.read_bytes() for p in (lan / "cash").rglob("*") if p.is_file()}

    def test_everything_but_the_calculator(self, off, lan):
        sign_in(off)
        before, feed = self._files(lan), changes.now()
        open_ones = ("/settings", "/count", "/count/calculate")
        for method, url, body, _ in every_endpoint(off.sid):
            if not url.endswith(open_ones):
                got = error(off.request(method, url, json=body), 409, "records_off")
                assert got["message"] == cash_sheets.CALC_ONLY_MESSAGE, url
        assert self._files(lan) == before and changes.now() == feed
        assert off.get(f"{CASH}/settings").json()["keep_records"] is False

    def test_the_calculator(self, off):
        got = off.get(at("bar1", "/count")).json()
        assert set(got) == COUNT_KEYS
        assert {k: got[k] for k in ("rev", "saved", "keep_records", "steps", "names", "log",
                                    "can_move", "status", "final", "status_label",
                                    "finalized_at", "reopen_reason")} == {
            "rev": 0, "saved": False, "keep_records": False, "steps": None, "names": [], "log": [],
            "can_move": False, "status": "draft", "final": False, "status_label": "Not counted",
            "finalized_at": None, "reopen_reason": ""}
        assert [t["status"] for t in got["tabs"]] == ["", "", ""]
        drawer = cash.drawer_by_id(cash.load_settings(), "bar1")
        blank = cash.new_calc_sheet(DAY, drawer, cash.load_settings())
        assert got["form"] == plain(cash.count_form(blank))
        assert got["view"] == plain(cash.count_view(blank))
        # Only the POS grand totals are typed.
        assert got["form"]["more_pos"] == [] and "pos_cash" not in got["form"]
        assert "pos" not in got["form"]["tenders"]["interac"]

    def test_saved_sheets_stay_hidden(self, off):
        for r in (off.get(at("bar1", "/count")),
                  off.post(at("bar1", "/count/calculate"), json={"form": {}})):
            assert r.status_code == 200
            for word in ("Quinn", "private note", "850", "2,825"):
                assert word not in r.text
        # An inactive drawer with a sheet that day isn't given away either.
        set_active("bar1", False)
        error(off.get(at("bar1", "/count")), 404, "not_found")
        error(off.post(at("bar1", "/count/calculate"), json={"form": {}}), 404, "not_found")

    def test_turning_records_on_from_the_app(self, off):
        sign_in(off)
        version = off.get(f"{CASH}/settings").json()["version"]
        r = off.patch(f"{CASH}/settings", json={"version": version, "keep_records": True})
        assert r.status_code == 200 and r.json()["keep_records"] is True
        assert off.get(at("bar1", "/count")).json()["status"] == "final"


class TestCalculate:
    @pytest.mark.parametrize("keep", [True, False])
    def test_it_saves_nothing(self, ipad, lan, monkeypatch, keep):
        from app import cash_backup
        monkeypatch.setattr(cash_backup, "backup_quietly", lambda why: pytest.fail("backed up"))
        saved(ipad)
        records(keep)
        files = {p: p.read_bytes() for p in lan.rglob("*") if p.is_file()}
        feed = changes.now()
        r = ipad.post(at("bar1", "/count/calculate"), json={"rev": 1, "form": example_a_form()})
        got = r.json()
        assert r.status_code == 200
        assert set(got) == {"rev", "errors", "view", "status", "saved_at", "float_text"}
        assert (got["rev"], got["saved_at"], got["status"]) == (0, "", "draft")
        assert got["view"]["summary"]["cash_variance"] == "$0.00" and got["view"]["summary"]["steps"]
        ipad.post(at("bar1", "/count/calculate"), json={"rev": "whatever", "form": {}})
        assert changes.now() == feed
        assert {p: p.read_bytes() for p in lan.rglob("*") if p.is_file()} == files

    def test_as_the_web(self, ipad):
        main_pc = new_client()
        for drawer, form in (("bar1", example_a_form()), ("bowling", bowling_form()),
                             ("bar1", new_deposits_form()), ("bar1", example_a_form(pos_cash="x")),
                             ("bar2", {"pos_grand_total": "10.5", "more_pos": ["5", "x"]}),
                             ("bowling", {"float_source": "entered", "float": "100"})):
            here = ipad.post(at(drawer, "/count/calculate"), json={"form": form}).json()
            there = main_pc.post("/cash/count/calc",
                                 json={"date": D, "drawer": drawer, "form": form}).json()
            assert {"ok": True, **here} == there

    def test_an_inactive_drawer(self, ipad):
        saved(ipad, "bar2")
        set_active("bar2", False)
        r = ipad.post(at("bar2", "/count/calculate"), json={"form": {}})
        assert error(r, 400, "invalid_request")["message"] == (
            "That drawer isn't set up. Reload the page.")


# --- The same as the web ------------------------------------------------------------------------------

def _as_web(monkeypatch) -> None:
    now = datetime(2026, 12, 4, 15, 0)
    for module in (cash, cash_sheets):
        monkeypatch.setattr(module, "now_local", lambda: now)


class TestAsTheWeb:
    def test_saves_answer_the_same(self, ipad, monkeypatch):
        """One sheet through the API and its twin, a day later, on the web."""
        _as_web(monkeypatch)
        main_pc = new_client()

        def both(here: str, there: str, here_id="", there_id="", **body) -> dict:
            a = ipad.post(at("bar1", here), json=body).json()
            b = main_pc.post(there, json={"date": NEXT, "drawer": "bar1", "id": there_id, **body}).json()
            a_text = json.dumps(a).replace(here_id, "ID") if here_id else json.dumps(a)
            b_text = json.dumps(b).replace(there_id, "ID") if there_id else json.dumps(b)
            assert {"ok": True, **json.loads(a_text)} == json.loads(b_text)
            return a
        both("/float/save", "/cash/float/save", rev=0, form={"counts": {"b20": "9", "c2": "x"}})
        both("/count/save", "/cash/count/save", rev=0, form=example_a_form())
        mine = started(ipad, "bar1")["id"]
        main_pc.post("/cash/shift/new", data={"date": NEXT, "drawer": "bar1"})
        its = cash.load_day(date(2026, 12, 5)).shifts["bar1"][0].id
        ids = {"here_id": mine, "there_id": its}
        both(f"/shifts/{mine}/save", "/cash/shift/save", **ids, rev=1,
             form=shift_form(pos_cash="1.234"))
        both("/count/finalize", "/cash/count/finalize", **ids, rev=1, form=example_a_form())
        both(f"/shifts/{mine}/finalize", "/cash/shift/finalize", **ids, rev=2,
             form=shift_form(verified_by="alex  P."))
        got = both(f"/shifts/{mine}/finalize", "/cash/shift/finalize", **ids, rev=3, form=shift_form())
        assert got["status"] == "final"
        got = both("/count/finalize", "/cash/count/finalize", **ids, rev=2, form=example_a_form())
        assert got["status"] == "final" and got["saved_at"] == "3:00 PM"

    def test_the_summary(self, ipad):
        saved(ipad, form=example_a_form(pos_cash="840"))
        finalized(ipad, "bowling", bowling_form(second_person="Lee"))
        sid = started(ipad, "bar2")["id"]
        ipad.post(at("bar2", f"/shifts/{sid}/save"), json={"rev": 1, "form": shift_form(
            line_items=[{"id": "s1", "category_id": "tips", "amount": "5", "note": "Kim"}])})
        sign_in(ipad, "manager")
        got = ipad.get(f"{CASH}/days/{D}/summary").json()
        s = cash.daily_summary(DAY)
        assert set(got) == set(s)
        assert {k: v for k, v in got.items() if k != "columns"} == plain(
            {k: v for k, v in s.items() if k != "columns"})
        assert got["columns"] == [
            {"id": "bowling", "name": "Bowling", "status": "Final",
             "sheet": {"counted_by": "Jane D.", "second_person": "Lee"}},
            {"id": "bar1", "name": "Bar 1", "status": "Draft",
             "sheet": {"counted_by": "Jane D.", "second_person": ""}},
            {"id": "bar2", "name": "Bar 2", "status": "Not counted", "sheet": None}]
        main_pc = sign_in_on_the_web(new_client())
        page = " ".join(html.unescape(main_pc.get(f"/cash/summary?date={D}").text).split())
        for title, rows in got["sections"]:
            assert title in page
            for row in rows:
                for text in (row["label"], row["total_text"], *row["cells_text"]):
                    assert text in page, text
        assert got["bank_deposit"] in page and got["shift_rows"][0]["start"] in page
        assert got["drafts"] == ["Bar 1", "Bar 2 shift change " + got["drafts"][1][-5:]]

    def test_an_empty_summary(self, ipad):
        sign_in(ipad, "manager")
        got = ipad.get(f"{CASH}/days/{D}/summary").json()
        assert got["missing"] == ["Bowling", "Bar 1", "Bar 2"] and got["line_items"] == []
        assert got["sections"][0][1][0]["total"] is None

    def test_the_history(self, ipad):
        saved(ipad, form=example_a_form(pos_cash="840", second_person="Lee"))
        sid = started(ipad)["id"]
        ipad.post(at("bar2", "/float/save", NEXT), json={"rev": 0, "form": {
            "counts": {"b20": "9"}, "built_by": "Sam K."}})
        set_active("bar2", False)
        sign_in(ipad, "manager")
        got = ipad.get(f"{CASH}/history", params={"start": D, "end": NEXT}).json()
        assert set(got) == {"start", "end", "drawer", "kind", "drawers", "rows"}
        assert (got["start"], got["end"], got["drawer"], got["kind"]) == (D, NEXT, "", "")
        assert got["drawers"] == [{"id": "bowling", "name": "Bowling"}, {"id": "bar1", "name": "Bar 1"},
                                  {"id": "bar2", "name": "Bar 2 (inactive)"}]
        rows = got["rows"]
        assert [(r["date"], r["drawer_id"], r["kind"], r["id"]) for r in rows] == [
            (NEXT, "bar2", "float", None), (D, "bowling", "shift", sid), (D, "bar1", "count", None)]
        built, shift, count = rows
        assert built["float_result"] == {"total": "$180.00", "target": "$200.00",
                                         "difference": "-$20.00", "warn": True}
        assert built["result"] is None and built["shift_result"] is None and built["by"] == "Sam K."
        assert shift["shift_result"]["start_cash"] == "$200.00" and shift["status"] == "Draft"
        result = count["result"]
        assert (result["cash_variance"], result["cash_status"]) == ("+$10.00", "Over")
        assert result["pos_check"] == "+$10.00" and result["float_amount"] == "$200.00"
        assert result["tenders"][0]["variance"] == "$0.00" and count["second"] == "Lee"
        assert all("url" not in r for r in rows)
        # The same figures as the page.
        main_pc = sign_in_on_the_web(new_client())
        page = html.unescape(main_pc.get(f"/cash/history?start={D}&end={NEXT}").text)
        for text in (result["cash_variance"], result["grand_variance"], result["total_deposit"],
                     built["float_result"]["total"], shift["shift_result"]["start_cash"]):
            assert text in page

    @pytest.mark.parametrize("asked", [
        {}, {"start": "", "end": "", "drawer": "", "kind": ""}, {"start": D, "end": NEXT},
        {"start": NEXT, "end": D}, {"end": NEXT, "kind": "count"}, {"end": NEXT, "kind": "shift"},
        {"end": NEXT, "kind": "float"}, {"end": NEXT, "kind": "nope"},
        {"end": NEXT, "drawer": "bar1"}, {"end": NEXT, "drawer": "nope"}])
    def test_the_filters_and_the_csv(self, ipad, monkeypatch, asked):
        _as_web(monkeypatch)
        saved(ipad, form=example_a_form(counted_by='Zoë "Z", X'))
        finalized(ipad, "bowling", bowling_form())
        started(ipad, "bar2")
        ipad.post(at("bar1", "/float/save", NEXT), json={"rev": 0, "form": {}})
        sign_in(ipad, "manager")
        main_pc = sign_in_on_the_web(new_client())
        here, there = ipad.get(f"{CASH}/history.csv", params=asked), main_pc.get(
            "/cash/history.csv", params=asked)
        assert here.status_code == there.status_code == 200
        assert here.content == there.content and here.content.startswith(b"\xef\xbb\xbf")
        for name in ("content-type", "content-disposition"):
            assert here.headers[name] == there.headers[name]
        got = ipad.get(f"{CASH}/history", params=asked).json()
        assert len(got["rows"]) == len(here.text.strip().splitlines()) - 1
        assert got["kind"] == (asked.get("kind", "") if asked.get("kind") != "nope" else "")
        assert got["start"] <= got["end"]
        if not asked:
            assert (got["start"], got["end"]) == ("2026-11-05", NEXT)   # as the web page


def sign_in_on_the_web(client):
    from tests.conftest import ADMIN_PASSWORD
    assert client.post("/admin/login", data={"password": ADMIN_PASSWORD}).status_code == 303
    return client


# --- The settings ---------------------------------------------------------------------------------------

class TestSettings:
    URL = f"{CASH}/settings"

    @pytest.fixture
    def admin(self, ipad):
        return sign_in(ipad)

    def change(self, client, **sent):
        version = client.get(self.URL).json()["version"]
        return client.patch(self.URL, json={"version": version, **sent})

    def test_only_what_was_sent_changes(self, admin):
        before = cash.load_settings()
        r = self.change(admin, tolerance="2.50")
        assert r.status_code == 200 and r.json() == admin.get(self.URL).json()
        assert r.json()["tolerance"] == "2.50"
        before.tolerance = 250
        assert cash.load_settings() == before

    def test_the_version(self, admin):
        old = admin.get(self.URL).json()["version"]
        error(admin.patch(self.URL, json={"tolerance": "5"}), 428, "version_required")
        error(admin.patch(self.URL, json={"version": 5, "tolerance": "5"}), 428, "version_required")
        set_active("bar2", False)               # someone else, on the web
        r = admin.patch(self.URL, json={"version": old, "tolerance": "5"})
        current = error(r, 409, "version_conflict")["details"]["current"]
        assert current == admin.get(self.URL).json() and current["drawers"][2]["active"] is False
        assert cash.load_settings().tolerance == 0
        assert admin.patch(self.URL, json={"version": current["version"],
                                           "tolerance": "5"}).status_code == 200

    def test_the_whole_answer_can_be_sent_back(self, admin):
        before = cash.load_settings()
        r = admin.patch(self.URL, json=admin.get(self.URL).json())
        assert r.status_code == 200 and cash.load_settings() == before

    def test_drawers(self, admin):
        rows = admin.get(self.URL).json()["drawers"]
        rows[1].update(name="Main bar", default_float="250")
        new = {"name": "Patio", "default_float": "150", "default_mix": {"b20": "5"},
               "terminals": "", "extra_cashiers": False, "active": True}
        got = self.change(admin, drawers=[rows[0], rows[1], new]).json()["drawers"]
        assert [(d["name"], d["active"]) for d in got] == [
            ("Bowling", True), ("Main bar", True), ("Patio", True), ("Bar 2", False)]
        assert got[1]["id"] == "bar1" and got[2]["id"] and got[2]["mix_total"] == "$100.00"

    def test_refused_and_nothing_saved(self, admin):
        before = cash.load_settings()
        rows = admin.get(self.URL).json()["drawers"]
        short = [{k: v for k, v in row.items() if k != "default_float"} for row in rows]
        for sent, code, fields in (
                ({"tolerance": 5}, "validation_failed", {"tolerance"}),
                ({"tolerance": 12.5}, "validation_failed", {"tolerance"}),
                ({"tolerance": "-5", "day_cutoff": "25:00"}, "validation_failed",
                 {"tolerance", "day_cutoff"}),
                ({"drawers": [rows[0], {**rows[1], "name": "bowling"}]}, "validation_failed",
                 {"drawers.1.name"}),
                ({"drawers": [{**rows[0], "default_float": 250}]}, "validation_failed",
                 {"drawers.0.default_float"}),
                ({"drawers": short}, "validation_failed",       # it would have become $0.00
                 {f"drawers.{i}.default_float" for i in range(3)}),
                ({"drawers": None}, "validation_failed", {"drawers"}),
                ({"keep_records": "false"}, "validation_failed", {"keep_records"}),
                ({"keep_records": None}, "validation_failed", {"keep_records"}),
                ({"colour": "red"}, "unknown_field", {"colour"})):
            got = error(self.change(admin, **sent), 400, code)
            assert set(got["fields"]) == fields, sent
        assert error(self.change(admin, tolerance=5), 400, "validation_failed")["fields"] == {
            "tolerance": SAY}
        error(admin.patch(self.URL, json=[]), 422, "invalid_request")
        assert cash.load_settings() == before

    def test_saved_sheets_dont_change(self, admin):
        saved(admin)
        before = admin.get(at("bar1", "/count")).json()
        rows = admin.get(self.URL).json()["drawers"]
        rows[1].update(name="Main bar", default_float="999")
        assert self.change(admin, drawers=rows, tolerance="50").status_code == 200
        after = admin.get(at("bar1", "/count")).json()
        assert {k: after[k] for k in ("snapshot", "form", "view", "drawer_name")} == {
            k: before[k] for k in ("snapshot", "form", "view", "drawer_name")}


# --- The change feed -----------------------------------------------------------------------------------------

class TestTheFeed:
    def bumped(self, do) -> set[str]:
        before = changes.now()
        do()
        return set(changes.since(*before)[2])

    def test_each_save(self, ipad):
        here = f"cash:{D}"
        form = example_a_form(counted_by="")        # a name also goes on the suggestions
        post = ipad.post
        assert self.bumped(lambda: saved(ipad, form=form)) == {here}
        # A field that can't be read: the rest was still saved.
        assert self.bumped(lambda: saved(ipad, form=example_a_form(counted_by="", pos_cash="x"),
                                         rev=1)) == {here}
        assert self.bumped(lambda: finalized(ipad, rev=2)) == {here, "cash_settings"}
        float_save = {"rev": 0, "form": {"counts": {"b20": "1"}}}
        assert self.bumped(lambda: post(at("bar2", "/float/save"), json=float_save)) == {here}
        sid = []
        assert self.bumped(lambda: sid.append(started(ipad)["id"])) == {here}
        url = at("bowling", f"/shifts/{sid[0]}")
        no_names = shift_form(counted_by="", verified_by="")
        assert self.bumped(lambda: post(f"{url}/save", json={"rev": 1, "form": no_names})) == {here}
        assert here in self.bumped(lambda: post(f"{url}/finalize", json={"rev": 2, "form": shift_form()}))
        sign_in(ipad)
        assert self.bumped(lambda: post(f"{url}/reopen", json={"reason": "x"})) == {here}
        assert self.bumped(lambda: post(at("bar1", "/count/reopen"), json={"reason": "x"})) == {here}
        gone = started(ipad, "bar2")["id"]
        assert self.bumped(lambda: ipad.delete(at("bar2", f"/shifts/{gone}"))) == {here}
        version = ipad.get(f"{CASH}/settings").json()["version"]
        assert self.bumped(lambda: ipad.patch(f"{CASH}/settings", json={
            "version": version, "tolerance": "1"})) == {"cash_settings"}

    def test_a_save_counts_once(self, ipad):
        _, before = changes.now()
        saved(ipad, form=example_a_form(counted_by=""))
        assert changes.now()[1] == before + 1

    @pytest.mark.parametrize("kind", ["count", "float"])
    def test_a_move_is_on_both_days(self, ipad, kind):
        ipad.post(at("bar1", f"/{kind}/save"), json={"rev": 0, "form": {}})
        url, both = at("bar1", f"/{kind}/move"), {f"cash:{D}", f"cash:{NEXT}"}
        assert self.bumped(lambda: ipad.post(url, json={"new_date": NEXT})) == both
        back = at("bar1", f"/{kind}/move", NEXT)
        assert self.bumped(lambda: ipad.post(back, json={"new_date": NEXT})) == set()

    def test_nothing_saved_says_nothing(self, ipad):
        finalized(ipad)
        sid = started(ipad)["id"]
        sign_in(ipad)
        ipad.get(f"{CASH}/settings")
        shift = at("bowling", f"/shifts/{sid}")
        before = changes.now()
        started(ipad)                               # the one that's open already
        for method, url, _, _ in every_endpoint():
            if method == "GET":
                ipad.get(url)
        ipad.get(shift)
        ipad.post(at("bar1", "/count/calculate"), json={"form": example_a_form()})
        for url, body, status in (
                (at("bar1", "/count/save"), {"rev": 2, "form": {}}, 409),
                (at("bar1", "/count/save"), {"rev": 0, "form": {}}, 409),
                (at("bar1", "/count/finalize"), {"rev": 2, "form": example_a_form()}, 409),
                (at("bar1", "/count/move"), {"new_date": NEXT}, 409),
                (at("bar1", "/count/move"), {"new_date": "x"}, 400),
                (at("bar1", "/count/reopen"), {"reason": " "}, 400),
                (at("bar2", "/count/reopen"), {"reason": "x"}, 400),
                (at("bar1", "/shifts"), None, 400),
                (f"{shift}/save", {"rev": 9, "form": {}}, 409),
                (f"{shift}/reopen", {"reason": "x"}, 400)):
            assert ipad.post(url, json=body).status_code == status, url
        ipad.patch(f"{CASH}/settings", json={"version": "x", "tolerance": "5"})
        assert changes.now() == before


# --- The schema ----------------------------------------------------------------------------------------------

class TestTheSchema:
    """openapi.json is this schema (test_api_docs.py checks that)."""

    @pytest.fixture
    def schema(self, lan):
        from tools import export_api_schema
        return export_api_schema.schema(new_client().app.app)

    def operations(self, schema) -> dict:
        """(method, path) -> (what's documented, who may call it)."""
        import re
        who = {(method, re.sub("/drawers/[^/]+", "/drawers/{drawer}", re.sub(
            "/shifts/[^/]+", "/shifts/{id}", url)).replace(D, "{date}")): w
            for method, url, _, w in every_endpoint()}
        found = {(m.upper(), path): op for path, ops in schema["paths"].items()
                 if path.startswith(CASH) for m, op in ops.items()}
        assert set(found) == set(who)
        return {k: (op, who[k]) for k, op in found.items()}

    def test_every_refusal_is_documented(self, schema):
        for (method, path), (op, who) in self.operations(schema).items():
            answers = op["responses"]
            good = [code for code in answers if code.startswith("2")]
            assert good == ["201" if path.endswith("/shifts") else
                            "204" if method == "DELETE" else "200"], path
            said = " ".join(a["description"] for code, a in answers.items() if code[0] == "4")
            assert "`device_not_allowed`" in answers["403"]["description"]
            assert ("401" in answers) == bool(who), path
            assert ("`admin_only`" in said) == (who == "admin"), path
            assert ("`records_off`" in said) == (
                not path.endswith(("/settings", "/count", "/count/calculate"))), path
            saves = path.endswith(("/save", "/finalize"))
            assert ("`version_conflict`" in said) == (saves or method == "PATCH"), path
            assert ("`sheet_final`" in said) == (
                (saves and "/float/" not in path) or path.endswith("/count/move")), path
            assert ("404" in answers) == ("/drawers/" in path), path
            for code, answer in answers.items():
                if code[0] == "4":
                    assert answer["content"]["application/json"]["schema"] == {
                        "$ref": "#/components/schemas/ErrorEnvelope"}

    def test_everything_it_refers_to_is_there(self, schema):
        text = json.dumps(schema)
        names = {part.split('"')[0] for part in text.split("#/components/schemas/")[1:]}
        assert names == set(schema["components"]["schemas"])

    def test_typed_amounts_are_text(self, schema):
        shapes = schema["components"]["schemas"]
        for shape, fields in (
                ("CashCountForm-Input", ("float", "pos_cash", "pos_grand_total")),
                ("CashShiftForm", ("float", "pos_cash")), ("CashLineItem", ("amount",)),
                ("CashTenderForm", ("pos", "actual", "tips")), ("CashTenderItem", ("amount",)),
                ("CashCashier", ("float",)), ("CashDrawerRow", ("default_float",)),
                ("CashSettingsChanges", ("tolerance", "mis_tender_threshold"))):
            for field in fields:
                assert shapes[shape]["properties"][field]["type"] == "string", (shape, field)

    def test_its_the_same_every_time(self, schema):
        """A field's default once showed on every other field of its type,
        depending on which was written first."""
        from tools import export_api_schema
        assert export_api_schema.schema(new_client().app.app) == schema
        shapes = schema["components"]["schemas"]
        assert "default" not in shapes["CashDrawerRow"]["properties"]["default_float"]
        assert shapes["CashLineItem"]["properties"]["amount"]["default"] == ""

    def test_what_can_be_left_out(self, schema):
        shapes = schema["components"]["schemas"]
        for shape in ("CashCountSaved", "CashShiftSaved"):
            assert set(shapes[shape]["properties"]) - set(shapes[shape]["required"]) == {
                "float_text"}
        saved = shapes["CashFloatSaved"]
        assert set(saved["properties"]) == set(saved["required"]) == {
            "rev", "errors", "view", "saved_at"}
        for shape, keys in (("CashCountAnswer", COUNT_KEYS), ("CashShiftAnswer", SHIFT_KEYS)):
            assert set(shapes[shape]["required"]) == keys
        assert shapes["CashSettingsChanges"]["required"] == ["version"]

    def test_the_csv(self, schema):
        content = schema["paths"][f"{CASH}/history.csv"]["get"]["responses"]["200"]["content"]
        assert content["text/csv"]["schema"] == {"type": "string", "format": "binary"}


# --- The kiosk board's pay week ----------------------------------------------------------------------------------

class TestPayWeekStart:
    @pytest.mark.parametrize("weekday, starts, now, began", [
        (5, "06:00", datetime(2027, 1, 1, 12), "2026-12-26"),          # over the new year
        (5, "06:00", datetime(2027, 1, 2, 5, 59), "2026-12-26"),       # before it starts
        (5, "06:00", datetime(2027, 1, 2, 6, 0), "2027-01-02"),
        (0, "00:00", datetime(2026, 12, 31, 23, 59), "2026-12-28"),
        (6, "00:00", datetime(2028, 3, 1, 9), "2028-02-27"),           # over a leap day
        (6, "04:00", datetime(2026, 11, 1, 1, 30, fold=1), "2026-10-25"),   # clocks go back
        (6, "04:00", datetime(2026, 11, 1, 4, 0), "2026-11-01"),
        (6, "02:00", datetime(2026, 3, 8, 3, 0), "2026-03-08")])       # and forward
    def test_the_day_it_began(self, lan, toronto, monkeypatch, weekday, starts, now, began):
        settings = repo.load_settings()
        settings.pay_week.weekday, settings.pay_week.start_time = weekday, starts
        repo.save_settings(settings)
        monkeypatch.setattr(board, "now_local", lambda: now)
        got = approved().get(f"{V1}/kiosk/board").json()
        assert got["pay_week_start"] == began
        assert set(got) == {"departments", "pay_week_start", "dialog_rules", "clock_safety",
                            "break_choices", "version"}

    def test_what_the_board_goes_back_to(self, lan, make_employee, make_shift, monkeypatch):
        now = datetime(2026, 12, 30, 12)
        monkeypatch.setattr(board, "now_local", lambda: now)
        make_employee(rate=23.45)
        start = board.load(repo.load_settings()).pay_week_start
        make_shift(to_iso(start), to_iso(start.replace(hour=start.hour + 1)))
        got = approved().get(f"{V1}/kiosk/board")
        assert got.json()["pay_week_start"] == start.date().isoformat()
        assert got.json()["departments"][0]["cards"][0]["week_shifts"][0]["clock_in"][:10] == (
            start.date().isoformat())
        assert "23.45" not in got.text and "$" not in got.text
