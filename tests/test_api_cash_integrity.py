"""What keeps the cash sheets right when the iPad and Mac app saves them: one
save wins when two start from the same sheet, whether the other is the app or
a web page; nothing is made, signed off or backed up twice when a request is
sent again; a sheet is never lost or doubled by a move; and a sheet that's
final stays as it is until someone signed in reopens it."""

from __future__ import annotations

import asyncio
import threading
import time
from datetime import date, datetime

import httpx
import pytest
from fastapi.testclient import TestClient

from app import cash, cash_backup, paths, storage
from app.cash_models import DRAFT, FINAL
from tests.api_client import approved, audit_log, error, lan, sign_in  # noqa: F401
from tests.conftest import new_client
from tests.test_api_cash import (
    CASH, D, DAY, NEXT, at, finalized, ipad, saved, started,  # noqa: F401
)
from tests.test_cash import CLOSE, SHIFT1, SHIFT2, bowling_form, example_a_form, shift_form

NEXT_DAY = date(2026, 12, 5)


@pytest.fixture
def backups(monkeypatch) -> list[str]:
    """Why each automatic backup was made, without making it."""
    made: list[str] = []
    monkeypatch.setattr(cash_backup, "backup_quietly", made.append)
    return made


@pytest.fixture
def clock_at(monkeypatch):
    def set_to(hour: int, minute: int = 0) -> None:
        monkeypatch.setattr(cash, "now_local", lambda: datetime(2026, 12, 4, hour, minute))
    set_to(15)
    return set_to


def sign_off(ipad, sid: str, rev: int = 1, drawer: str = "bowling", **form):
    return ipad.post(at(drawer, f"/shifts/{sid}/finalize"),
                     json={"rev": rev, "form": shift_form(**form)})


def all_of_it() -> dict:
    """Every file under cash/, to see that nothing changed."""
    root = paths.data_dir() / "cash"
    return {p.relative_to(root).as_posix(): p.read_bytes() for p in root.rglob("*") if p.is_file()}


# --- Revisions ---------------------------------------------------------------------

class TestRevisions:
    def test_each_save_is_the_next(self, ipad):
        for rev in range(3):
            assert saved(ipad, rev=rev)["rev"] == rev + 1
        assert cash.get_count(DAY, "bar1").rev == 3

    def test_an_old_one_is_refused(self, ipad):
        saved(ipad)
        saved(ipad, form=example_a_form(notes="second"), rev=1)
        ipad.post(at("bar1", "/float/save"), json={"rev": 0, "form": {}})
        sid = started(ipad)["id"]
        before = all_of_it()
        for url, revs in ((at("bar1", "/count/save"), (0, 1, 3, 99)),
                          (at("bar1", "/count/finalize"), (0, 1, 3)),
                          (at("bar1", "/float/save"), (0, 2)),
                          (at("bowling", f"/shifts/{sid}/save"), (0, 2)),
                          (at("bowling", f"/shifts/{sid}/finalize"), (0, 2)),
                          # Nothing there to have a revision: it was moved.
                          (at("bar2", "/count/save"), (1,)), (at("bar2", "/float/save"), (1,))):
            for rev in revs:
                got = error(ipad.post(url, json={"rev": rev, "form": {}}), 409, "version_conflict")
                assert "details" not in got or not got["details"]
        assert all_of_it() == before

    def test_a_final_sheet(self, ipad, backups):
        finalized(ipad)
        sid = started(ipad)["id"]
        assert sign_off(ipad, sid).json()["status"] == "final"
        before = all_of_it()
        for url, rev in ((at("bar1", "/count"), 2), (at("bowling", f"/shifts/{sid}"), 3)):
            for action in ("save", "finalize"):
                error(ipad.post(f"{url}/{action}", json={"rev": rev, "form": example_a_form()}),
                      409, "sheet_final")
        error(ipad.post(at("bar1", "/count/move"), json={"new_date": NEXT}), 409, "sheet_final")
        assert all_of_it() == before and backups == ["finalize", "finalize"]

    def test_reopened_while_someone_has_the_old_one_open(self, ipad):
        finalized(ipad)                                     # rev 2
        sign_in(ipad, "manager")
        ipad.post(at("bar1", "/count/reopen"), json={"reason": "Miscounted"})
        for rev in (1, 2):
            error(ipad.post(at("bar1", "/count/save"), json={"rev": rev, "form": {}}),
                  409, "version_conflict")
        rev = ipad.get(at("bar1", "/count")).json()["rev"]
        assert rev == 3 and saved(ipad, rev=rev)["rev"] == 4

    def test_a_shift_change_deleted_meanwhile(self, ipad):
        sid = started(ipad)["id"]
        assert approved(cash=True).delete(at("bowling", f"/shifts/{sid}")).status_code == 204
        error(ipad.post(at("bowling", f"/shifts/{sid}/save"), json={"rev": 1, "form": {}}),
              404, "not_found")
        assert cash.load_day(DAY).shifts == {}


# --- Two at once ----------------------------------------------------------------------

def together(*requests) -> list:
    """Send these at the same moment to the app as it runs: one loop, where
    requests from every device and page take turns. Each is (client,
    address, json)."""
    async def one(client, url, body):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=client.app),
                                     base_url=str(client.base_url), headers=client.headers,
                                     cookies=client.cookies) as c:
            return await c.post(url, json=body)

    async def run():
        return await asyncio.gather(*(one(*r) for r in requests))
    return asyncio.run(run())


class TestTwoAtOnce:
    def test_two_devices_save_the_same_sheet(self, ipad):
        saved(ipad)
        other = approved(cash=True)
        url = at("bar1", "/count/save")
        for rev in range(1, 6):
            got = together(*((c, url, {"rev": rev, "form": example_a_form(notes=note)})
                             for c, note in ((ipad, "one"), (other, "two"))))
            assert sorted(r.status_code for r in got) == [200, 409]
            lost = next(r for r in got if r.status_code == 409)
            assert lost.json()["error"]["code"] == "version_conflict"
            kept = ("one", "two")[[r.status_code for r in got].index(200)]
            sheet = cash.get_count(DAY, "bar1")
            assert (sheet.rev, sheet.notes) == (rev + 1, kept)

    def test_a_device_and_the_web(self, ipad):
        """The web page's own save, at the main PC, at the same moment."""
        saved(ipad)
        web = new_client()
        for rev in range(1, 6):
            api, page = together(
                (ipad, at("bar1", "/count/save"), {"rev": rev, "form": example_a_form(notes="app")}),
                (web, "/cash/count/save", {"date": D, "drawer": "bar1", "rev": rev,
                                           "form": example_a_form(notes="web")}))
            assert sorted((api.status_code, page.status_code)) == [200, 409]
            sheet = cash.get_count(DAY, "bar1")
            assert sheet.rev == rev + 1
            assert sheet.notes == ("app" if api.status_code == 200 else "web")

    @pytest.mark.parametrize("second", ["app", "web"])
    def test_the_check_and_the_save_are_one(self, ipad, monkeypatch, second):
        """Without the requests taking turns (two threads, each with a loop of
        its own), and with both past everything they do before the data lock:
        the rev is still checked and the sheet saved as one."""
        saved(ipad)
        other = approved(cash=True) if second == "app" else new_client()
        both_here, save, load = threading.Barrier(2), cash.save_count, cash.load_day

        def save_together(*a, **k):
            both_here.wait(10)
            return save(*a, **k)

        def slow_load(d):
            day = load(d)
            time.sleep(0.05)        # long enough to read the same sheet twice
            return day
        monkeypatch.setattr(cash, "save_count", save_together)
        monkeypatch.setattr(cash, "load_day", slow_load)
        for rev in range(1, 4):
            out = {}

            def send(client, url, note, **more):
                out[note] = client.post(url, json={"rev": rev, "form": example_a_form(notes=note),
                                                   **more})
            api = at("bar1", "/count/save")
            web = {"date": D, "drawer": "bar1"}
            threads = [threading.Thread(target=send, args=(ipad, api, "one")),
                       threading.Thread(target=send, args=(other, api, "two")) if second == "app"
                       else threading.Thread(target=send, args=(other, "/cash/count/save", "two"),
                                             kwargs=web)]
            for t in threads:
                t.start()
            for t in threads:
                t.join(20)
            assert sorted(r.status_code for r in out.values()) == [200, 409]
            kept = next(note for note, r in out.items() if r.status_code == 200)
            sheet = cash.get_count(DAY, "bar1")
            assert (sheet.rev, sheet.notes) == (rev + 1, kept)

    def test_two_start_the_same_shift_change(self, ipad):
        other = approved(cash=True)
        got = together(*((c, at("bowling", "/shifts"), None) for c in (ipad, other, ipad)))
        assert [r.status_code for r in got] == [201, 201, 201]
        assert len({r.json()["id"] for r in got}) == 1
        assert len(cash.load_day(DAY).shifts["bowling"]) == 1

    def test_two_finalize_the_same_sheet(self, ipad, backups):
        saved(ipad)
        other = approved(cash=True)
        got = together(*((c, at("bar1", "/count/finalize"), {"rev": 1, "form": example_a_form()})
                         for c in (ipad, other)))
        assert sorted(r.status_code for r in got) == [200, 409]
        sheet = cash.get_count(DAY, "bar1")
        assert sheet.status == FINAL and [e.kind for e in sheet.log] == ["finalized"]
        assert backups == ["finalize"]


# --- Sent again ----------------------------------------------------------------------------

class TestSentAgain:
    """The app can't tell a lost request from a lost answer, so it may send
    the same one twice."""

    def test_starting_a_shift_change(self, ipad):
        first = started(ipad)
        assert started(ipad) == first and len(cash.load_day(DAY).shifts["bowling"]) == 1

    def test_finalizing(self, ipad, backups, lan):
        body = {"rev": 0, "form": example_a_form()}
        assert ipad.post(at("bar1", "/count/finalize"), json=body).json()["status"] == "final"
        again = ipad.post(at("bar1", "/count/finalize"), json=body)
        assert again.status_code == 409
        sid = started(ipad)["id"]
        assert sign_off(ipad, sid).json()["status"] == "final"
        assert sign_off(ipad, sid).status_code == 409
        day = cash.load_day(DAY)
        assert len(day.counts["bar1"].log) == len(day.shifts["bowling"][0].log) == 1
        assert backups == ["finalize", "finalize"]
        actions = [e["action"] for e in audit_log(lan)]
        assert actions.count("cash_count_finalized") == 1
        assert actions.count("cash_shift_count_signed_off") == 1

    def test_deleting(self, ipad, clock_at):
        sid = started(ipad)["id"]
        sign_off(ipad, sid)
        clock_at(19)
        second = started(ipad)["id"]
        url = at("bowling", f"/shifts/{second}")
        assert ipad.delete(url).status_code == 204
        error(ipad.delete(url), 404, "not_found")
        assert [s.id for s in cash.load_day(DAY).shifts["bowling"]] == [sid]

    @pytest.mark.parametrize("kind", ["count", "float"])
    def test_moving(self, ipad, kind):
        ipad.post(at("bar1", f"/{kind}/save"), json={"rev": 0, "form": {"notes": "mine"}})
        url = at("bar1", f"/{kind}/move")
        assert ipad.post(url, json={"new_date": NEXT}).status_code == 200
        before = all_of_it()
        error(ipad.post(url, json={"new_date": NEXT}), 400, "invalid_request")
        assert all_of_it() == before

    def test_saving(self, ipad):
        """Refused, so the app reads the sheet again and sees its own save."""
        saved(ipad)
        error(ipad.post(at("bar1", "/count/save"), json={"rev": 0, "form": example_a_form()}),
              409, "version_conflict")
        assert ipad.get(at("bar1", "/count")).json()["form"]["pos_cash"] == "850.00"


# --- Moving --------------------------------------------------------------------------------------

class TestMoving:
    @pytest.mark.parametrize("kind", ["count", "float"])
    def test_never_over_another(self, ipad, kind):
        for day, note in ((D, "mine"), (NEXT, "theirs")):
            ipad.post(at("bar1", f"/{kind}/save", day), json={"rev": 0, "form": {"notes": note}})
        before = all_of_it()
        got = error(ipad.post(at("bar1", f"/{kind}/move"), json={"new_date": NEXT}),
                    400, "invalid_request")
        assert got["message"] == (f"Bar 1 already has a {kind} sheet for "
                                  "Saturday, December 5, 2026.")
        assert all_of_it() == before

    @pytest.mark.parametrize("kind", ["count", "float"])
    @pytest.mark.parametrize("fails_at", [1, 2])
    @pytest.mark.parametrize("other_sheets", [True, False])
    def test_a_disk_that_fails_midway(self, ipad, monkeypatch, kind, fails_at, other_sheets):
        """Writing either day fails: the sheet is where it was, once, and the
        other day is as it was too."""
        save = {"rev": 0, "form": {"counts": {"b20": "7"}, "notes": "mine"}}
        ipad.post(at("bar1", f"/{kind}/save"), json=save)
        ipad.post(at("bowling", f"/{kind}/save"), json=save)    # so the old day is written too
        if other_sheets:
            ipad.post(at("bar2", f"/{kind}/save", NEXT), json=save)
        before = cash.load_day(DAY), cash.load_day(NEXT_DAY)
        days = {paths.cash_day_file(d) for d in (DAY, NEXT_DAY)}
        write, tries = storage.write_json, []

        def failing(path, data, *a, **k):
            if path in days:
                tries.append(path.name)
                if len(tries) == fails_at:
                    raise OSError(f"the disk is full: {path}")
            return write(path, data, *a, **k)
        monkeypatch.setattr(storage, "write_json", failing)
        quiet = TestClient(ipad.app, base_url=str(ipad.base_url), headers=ipad.headers,
                           raise_server_exceptions=False)
        r = quiet.post(at("bar1", f"/{kind}/move"), json={"new_date": NEXT})
        error(r, 500, "server_error")
        assert "disk" not in r.text and ".json" not in r.text
        assert len(tries) == (1 if fails_at == 1 else 3 if other_sheets else 2)
        assert (cash.load_day(DAY), cash.load_day(NEXT_DAY)) == before
        assert paths.cash_day_file(NEXT_DAY).exists() == other_sheets
        # And it can be moved once the disk is all right.
        assert quiet.post(at("bar1", f"/{kind}/move"), json={"new_date": NEXT}).status_code == 200

    def test_what_goes_with_it(self, ipad, lan):
        """A moved float is what the new day's count starts from, and no
        longer the old day's."""
        ipad.post(at("bar1", "/float/save"), json={"rev": 0, "form": {"counts": {"b20": "11"}}})
        for day in (D, NEXT):
            saved(ipad, form={"float_source": "default"}, day=day)
        here, there = (lambda: ipad.get(at("bar1", "/count")).json()["form"]["float"],
                       lambda: ipad.get(at("bar1", "/count", NEXT)).json()["form"]["float"])
        assert (here(), there()) == ("220.00", "200.00")
        ipad.post(at("bar1", "/float/move"), json={"new_date": NEXT})
        assert (here(), there()) == ("200.00", "220.00")
        moved = audit_log(lan)[-1]
        assert (moved["action"], moved["sheet"], moved["old_date"], moved["new_date"]) == (
            "cash_sheet_moved", "float", D, NEXT)

    def test_a_count_with_shift_changes_stays(self, ipad):
        saved(ipad, "bowling", bowling_form())
        started(ipad)
        got = error(ipad.post(at("bowling", "/count/move"), json={"new_date": NEXT}),
                    400, "invalid_request")
        assert "has shift change counts on this date" in got["message"]


# --- Finalizing, and the backup -------------------------------------------------------------------

class TestFinalizing:
    @pytest.mark.parametrize("over, errors", [
        ({"pos_cash": "x"}, {"pos_cash"}), ({"pos_cash": 850}, {"pos_cash"}),
        ({"counted_by": ""}, {"counted_by"}), ({"counted_by": "  "}, {"counted_by"}),
        ({"counts": {"b20": "1.5"}}, {"counts.b20"})])
    def test_not_while_something_is_missing(self, ipad, backups, lan, over, errors):
        """It's saved all the same, as a draft."""
        r = ipad.post(at("bar1", "/count/finalize"),
                      json={"rev": 0, "form": example_a_form(notes="typed", **over)})
        got = r.json()
        assert r.status_code == 200 and set(got["errors"]) == errors
        assert (got["status"], got["rev"]) == ("draft", 1)
        sheet = cash.get_count(DAY, "bar1")
        assert (sheet.status, sheet.notes, sheet.log) == (DRAFT, "typed", [])
        assert not sheet.finalized_at
        assert backups == [] and "cash_count_finalized" not in {e["action"] for e in audit_log(lan)}

    def test_one_backup_each(self, ipad, backups):
        saved(ipad)
        assert backups == []
        finalized(ipad, rev=1)
        assert backups == ["finalize"]
        sid = started(ipad)["id"]
        sign_off(ipad, sid, verified_by="")
        assert backups == ["finalize"]
        sign_off(ipad, sid, rev=2)
        assert backups == ["finalize"] * 2

    def test_a_real_backup(self, ipad):
        finalized(ipad)
        made = list((paths.data_dir() / "backups").rglob("*finalize*")) or [
            p for p in paths.data_dir().rglob("*.zip")]
        assert len(made) == 1

    def test_a_backup_that_fails_doesnt_stop_it(self, ipad, monkeypatch, capsys):
        def no(reason):
            raise OSError("no room")
        monkeypatch.setattr(cash_backup, "create_backup", no)
        assert finalized(ipad)["status"] == "final"

    def test_open_shift_changes_first(self, ipad, backups):
        sid = started(ipad)["id"]
        got = ipad.post(at("bowling", "/count/finalize"), json={"rev": 0, "form": bowling_form()}).json()
        assert set(got["errors"]) == {"_finalize"} and got["status"] == "draft"
        assert "Sign off the shift change count" in got["errors"]["_finalize"]
        assert backups == []
        sign_off(ipad, sid)
        got = ipad.post(at("bowling", "/count/finalize"),
                        json={"rev": got["rev"], "form": bowling_form()}).json()
        assert got["errors"] == {} and got["status"] == "final" and "float_text" in got

    def test_signing_off_a_shift_change(self, ipad, clock_at, backups):
        sid = started(ipad)["id"]
        for n, (form, key) in enumerate((
                ({"counted_by": ""}, "counted_by"), ({"verified_by": ""}, "verified_by"),
                ({"verified_by": " ALEX  p. "}, "verified_by"),     # the same person
                ({"time": ""}, "time"), ({"time": "25:00"}, "time")), 1):
            r = sign_off(ipad, sid, n, **form)
            assert r.status_code == 200 and key in r.json()["errors"], form
            assert r.json()["status"] == "draft"
        assert sign_off(ipad, sid, 6).json()["status"] == "final"
        clock_at(19)
        second = started(ipad)["id"]
        # Not before the one it follows, and the first stays signed off.
        r = sign_off(ipad, second, time="14:00").json()
        assert r["errors"] and r["status"] == "draft"
        assert sign_off(ipad, second, 2, time="19:00").json()["status"] == "final"
        assert backups == ["finalize"] * 2

    def test_a_day_comes_to_the_same_as_on_the_web(self, ipad, clock_at):
        """The worked example with two handovers: -5.00, +2.00 and 0.00."""
        first = started(ipad)["id"]
        assert sign_off(ipad, first, **SHIFT1).json()["status"] == "final"
        clock_at(19)
        second = started(ipad)["id"]
        assert sign_off(ipad, second, **SHIFT2).json()["status"] == "final"
        got = finalized(ipad, "bowling", {**bowling_form(), **CLOSE})
        assert got["view"]["summary"]["cash_variance"] == "-$3.00"
        sign_in(ipad, "manager")
        rows = ipad.get(f"{CASH}/history?start={D}&end={D}&drawer=bowling").json()["rows"]
        variances = [(r["result"] or r["shift_result"])["cash_variance"] for r in rows]
        assert sorted(variances) == ["+$2.00", "-$3.00", "-$5.00"]


# --- Reopening and deleting ---------------------------------------------------------------------------

class TestReopening:
    def test_it_needs_a_sign_in(self, ipad):
        finalized(ipad)
        sid = started(ipad)["id"]
        sign_off(ipad, sid)
        before = all_of_it()
        for url in (at("bar1", "/count/reopen"), at("bowling", f"/shifts/{sid}/reopen")):
            error(ipad.post(url, json={"reason": "x"}), 401, "signed_out")
        assert all_of_it() == before

    @pytest.mark.parametrize("reason", ["", "   ", "\n"])
    def test_it_needs_a_reason(self, ipad, reason):
        finalized(ipad)
        sid = started(ipad)["id"]
        sign_off(ipad, sid)
        sign_in(ipad)
        before = all_of_it()
        for url in (at("bar1", "/count/reopen"), at("bowling", f"/shifts/{sid}/reopen")):
            got = error(ipad.post(url, json={"reason": reason}), 400, "invalid_request")
            assert got["message"].startswith("Enter why")
            error(ipad.post(url, json={}), 400, "invalid_request")
            for body in ({"reason": None}, {"reason": 5}):
                error(ipad.post(url, json=body), 422, "invalid_request")
        assert all_of_it() == before

    def test_what_changed_after_is_logged(self, ipad, lan):
        finalized(ipad)
        sign_in(ipad, "manager")
        ipad.post(at("bar1", "/count/reopen"), json={"reason": "Miscounted the 20s"})
        saved(ipad, form=example_a_form(pos_cash="860"), rev=3)
        assert finalized(ipad, form=example_a_form(pos_cash="860"), rev=4)["status"] == "final"
        log = ipad.get(at("bar1", "/count")).json()["log"]
        assert [e["kind"] for e in log][:2] == ["finalized", "reopened"]
        assert log[1]["reason"] == "Miscounted the 20s" and log[1]["by"] == "Manager"
        changed = next(e for e in log if e["old"] and e["new"])
        assert (changed["old"], changed["new"], changed["by"]) == ("$850.00", "$860.00", "Manager")
        assert log[-1]["kind"] == "finalized" and log[-1]["reason"] == "Miscounted the 20s"
        cash_lines = [e for e in audit_log(lan) if e["action"].startswith("cash_count")]
        assert [(e["action"], e["actor"]) for e in cash_lines] == [
            ("cash_count_finalized", "kiosk"), ("cash_count_reopened", "manager"),
            ("cash_count_finalized", "manager")]
        assert all((e["via"], e["pc"]) == ("api", "Front desk iPad") for e in cash_lines)

    def test_the_audit_log_has_no_amounts_or_keys(self, ipad, lan):
        finalized(ipad, form=example_a_form(notes="a private note"))
        text = (lan / "audit.log").read_text("utf-8")
        assert "850" not in text and "private note" not in text
        assert ipad.headers["Authorization"].split()[1] not in text


class TestDeleting:
    def test_only_one_never_signed_off(self, ipad, lan):
        sid = started(ipad)["id"]
        url = at("bowling", f"/shifts/{sid}")
        assert sign_off(ipad, sid).json()["status"] == "final"
        sign_in(ipad)
        say = "Only a shift change count that was never signed off can be deleted."
        assert error(ipad.delete(url), 400, "invalid_request")["message"] == say
        assert ipad.post(f"{url}/reopen", json={"reason": "x"}).status_code == 200
        got = ipad.get(url).json()
        assert (got["status"], got["status_label"], got["can_delete"]) == ("draft", "Reopened", False)
        assert error(ipad.delete(url), 400, "invalid_request")["message"] == say
        assert len(cash.load_day(DAY).shifts["bowling"]) == 1
        assert "cash_shift_count_deleted" not in {e["action"] for e in audit_log(lan)}

    def test_a_draft(self, ipad, lan):
        got = started(ipad)
        assert got["can_delete"] is True
        r = ipad.delete(at("bowling", f"/shifts/{got['id']}"))
        assert r.status_code == 204 and r.content == b"" and r.headers["cache-control"] == "no-store"
        assert cash.load_day(DAY) == cash.CashDay()
        assert audit_log(lan)[-1]["action"] == "cash_shift_count_deleted"
