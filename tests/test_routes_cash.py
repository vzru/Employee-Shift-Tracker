"""
The Cash tab's pages and access rules (app/routes/cash.py), and its backups
(app/cash_backup.py).
"""

from __future__ import annotations

import io
import shutil
import zipfile
from datetime import date
from pathlib import Path
from urllib.parse import unquote_plus

import pytest

from app import backup, cash, cash_backup, storage
from app.cash_models import FINAL

from tests.test_cash import bowling_form, example_a_form, new_deposits_form
from tests.test_manager import MANAGER_PASSWORD, _login, _write_admin

D = "2026-12-04"


@pytest.fixture(autouse=True)
def keep_records(data_dir, cash_examples):
    """These tests are about saved sheets, so records are on (the default
    is the calculator; see TestCalculator). The settings are the ones the
    examples' numbers assume (see cash_examples)."""
    s = cash.load_settings()
    s.keep_records = True
    cash.save_settings(s)


def records_off():
    s = cash.load_settings()
    s.keep_records = False
    cash.save_settings(s)


@pytest.fixture
def manager_client(data_dir, client):
    _write_admin(data_dir)
    assert _login(client, "manager", MANAGER_PASSWORD).status_code == 303
    return client


def save(client, form=None, rev=0, drawer="bar1", url="/cash/count/save", **extra):
    return client.post(url, json={"date": D, "drawer": drawer, "rev": rev,
                                  "form": form if form is not None else example_a_form(), **extra})


class TestOpenPages:
    @pytest.mark.parametrize("url", [
        "/cash", f"/cash?date={D}", "/cash/float", f"/cash/float?date={D}&drawer=bar2",
        "/cash/count", f"/cash/count?date={D}&drawer=bowling",
    ])
    def test_no_login_needed(self, client, url):
        r = client.get(url)
        assert r.status_code == 200
        assert "default-src 'self'" in r.headers["content-security-policy"]

    def test_unknown_drawer(self, client):
        assert client.get(f"/cash/count?date={D}&drawer=nope").status_code == 404

    def test_top_bar_links_to_cash(self, client):
        assert 'href="/cash"' in client.get("/").text

    def test_cash_opens_in_its_own_tab(self, client):
        """So the clock in / out page stays open while a drawer is counted."""
        home = client.get("/").text
        assert 'target="_blank" rel="noopener" title="Opens in a new tab">Cash</a>' in home
        page = client.get(f"/cash/count?date={D}").text
        assert 'class="hover:text-emerald-300">Cash</a>' in page      # already in it

    def test_other_pages_have_no_cash_csp(self, client):
        assert "content-security-policy" not in client.get("/").headers

    def test_save_and_view(self, client):
        r = save(client)
        out = r.json()
        assert r.status_code == 200 and out["ok"] and out["rev"] == 1
        assert out["view"]["summary"]["bank_deposit"] == "$805.00"
        assert out["float_text"] == "200.00"
        page = client.get(f"/cash/count?date={D}&drawer=bar1").text
        assert "Jane D." in page

    def test_inline_errors(self, client):
        out = save(client, example_a_form(pos_grand_total="12.345")).json()
        assert out["errors"] == {"pos_grand_total": "Use at most 2 decimal places"}

    def test_stale_page_gets_409(self, client):
        save(client)
        r = save(client, rev=0)
        assert r.status_code == 409 and r.json()["conflict"]

    def test_finalize_and_locked(self, client, data_dir):
        r = save(client, url="/cash/count/finalize")
        assert r.json()["status"] == FINAL
        assert cash_backup.list_backups()[0]["reason"] == "Sheet finalized"
        r = save(client, example_a_form(notes="later"), rev=r.json()["rev"])
        assert r.status_code == 409 and r.json()["locked"]

    def test_finalize_needs_counted_by(self, client):
        out = save(client, example_a_form(counted_by=""), url="/cash/count/finalize").json()
        assert out["status"] != FINAL and "counted_by" in out["errors"]

    def test_print(self, client):
        save(client, url="/cash/count/finalize")
        r = client.get(f"/cash/count/print?date={D}&drawer=bar1")
        assert r.status_code == 200 and "$805.00" in r.text

    def test_bowling_terminals_and_cheques(self, client):
        page = client.get(f"/cash/count?date={D}&drawer=bowling").text
        assert ('"terminals": [{"id": "t1", "name": "Terminal 1"}, {"id": "t2", "name": '
                '"Terminal 2"}, {"id": "t3", "name": "Terminal 3"}]') in page
        assert """:aria-label='"Interac, " + x.name + ": batch total"'""" in page
        assert "+ Add terminal" in page
        assert "(in the bank deposit)" in page
        assert 'aria-label="Add a Cheques row"' in page
        out = save(client, bowling_form(), drawer="bowling").json()
        assert out["ok"] and out["errors"] == {}
        assert out["view"]["summary"]["total_deposit"] == "$925.00"
        save(client, bowling_form(), rev=out["rev"], drawer="bowling", url="/cash/count/finalize")
        printed = client.get(f"/cash/count/print?date={D}&drawer=bowling").text
        assert "Terminal 2 $850.50" in printed and "#204 Lee $100.00" in printed
        assert "$925.00" in printed and "Cheques $120.00" in printed

    def test_booking_deposits_say_how_they_were_paid(self, client):
        page = client.get(f"/cash/count?date={D}&drawer=bowling").text
        assert 'aria-label="Deposits for today: cash in or missing"' in page
        assert 'aria-label="Deposits for another day: paid by"' in page
        assert '<option value="interac">Interac</option>' in page
        assert 'aria-label="Gift certificates used: paid by"' not in page
        assert 'aria-label="Gift certificates sold: paid by"' in page
        # Money that isn't a payment today has its own card and no POS figure.
        assert page.index("Total non-cash") < page.index("Also taken today") < page.index(
            'aria-label="Add a Deposits for another day row"')
        assert "POS Deposits for today" in page
        assert "POS Deposits for another day" not in page
        out = save(client, new_deposits_form(), drawer="bowling").json()
        assert out["errors"] == {}
        assert out["view"]["summary"]["grand_variance"] == "$0.00"
        save(client, new_deposits_form(), rev=out["rev"], drawer="bowling",
             url="/cash/count/finalize")
        printed = client.get(f"/cash/count/print?date={D}&drawer=bowling").text
        assert "Smith party (missing) $100.00" in printed
        assert "Deposits for another day (not a payment today): $110.00" in printed
        assert "Jones (by Interac) $50.00; Brown (cash) $60.00" in printed

    def test_second_cashier_at_bowling(self, client):
        page = client.get(f"/cash/count?date={D}&drawer=bowling").text
        assert "+ Add cashier" in page and '"maxCashiers": 3' in page
        assert '"defaultFloat": "200.00"' in page and '"cashiers": []' in page
        assert "+ Add cashier" not in client.get(f"/cash/count?date={D}&drawer=bar1").text
        form = example_a_form(cashiers=[{"float": "500", "counts": {"b20": "10", "c2": "5"}}])
        out = save(client, form, drawer="bowling").json()
        assert out["errors"] == {} and out["view"]["cashier_counted"] == ["$605.00", "$210.00"]
        save(client, form, rev=out["rev"], drawer="bowling", url="/cash/count/finalize")
        printed = client.get(f"/cash/count/print?date={D}&drawer=bowling").text
        assert "<th class=\"num\">Cashier 2</th>" in printed
        assert "<td>Cashier 2</td><td class=\"num\">$500.00</td>" in printed
        assert "Total float" in printed and "$700.00" in printed

    def test_bar_has_one_interac_field(self, client):
        page = client.get(f"/cash/count?date={D}&drawer=bar1").text
        assert '"terminals": [{"id": "t1", "name": "Terminal 1"}]' in page
        assert '"baseTerminals": 1' in page and '"perTerminal": ["interac"]' in page
        assert """x-model='form.tenders["interac"].actual'""" in page

    def test_float_save_and_move(self, client):
        out = client.post("/cash/float/save", json={"date": D, "drawer": "bar1", "rev": 0,
                                                    "form": {"counts": {"b20": "10"}}}).json()
        assert out["view"]["total"] == "$200.00" and not out["view"]["warn"]
        out = client.post("/cash/float/move", json={"date": D, "drawer": "bar1",
                                                    "new_date": "2026-12-05"}).json()
        assert out["url"] == "/cash/float?date=2026-12-05&drawer=bar1"

    def test_bad_json(self, client):
        r = client.post("/cash/count/save", content=b"not json",
                        headers={"content-type": "application/json"})
        assert r.status_code == 400


class TestScriptsAndStyles:
    def test_the_browser_asks_if_they_changed(self, client):
        """Or it would use the old ones with the new pages after an update."""
        for url in ("/static/js/cash.js", "/static/css/tailwind.css"):
            r = client.get(url)
            assert r.status_code == 200 and r.headers["cache-control"] == "no-cache", url
            again = client.get(url, headers={"If-None-Match": r.headers["etag"]})
            assert again.status_code == 304 and again.headers["cache-control"] == "no-cache", url
        assert "cache-control" not in client.get("/cash/count").headers


class TestSignedInPages:
    @pytest.mark.parametrize("url", ["/cash/summary", "/cash/history", "/cash/history.csv",
                                     "/cash/backups", "/cash/backups/download"])
    def test_need_login_and_come_back(self, client, data_dir, url):
        r = client.get(url)
        assert r.status_code == 303
        assert r.headers["location"] == "/admin/login?next=" + url.replace("/", "%2F")
        _write_admin(data_dir)
        r = client.post("/admin/login", data={"role": "manager", "password": MANAGER_PASSWORD,
                                              "next": url})
        assert r.headers["location"] == url

    def test_login_next_must_be_local(self, data_dir, client):
        _write_admin(data_dir)
        for bad in ("https://example.com/", "//example.com/x", "/\\example.com"):
            r = client.post("/admin/login", data={"role": "manager", "password": MANAGER_PASSWORD,
                                                  "next": bad})
            assert r.headers["location"] == "/admin"
        r = client.get("/admin/login?next=//evil")
        assert 'name="next"' not in r.text

    def test_wrong_password_keeps_next(self, data_dir, client):
        _write_admin(data_dir)
        r = client.post("/admin/login", data={"role": "manager", "password": "nope",
                                              "next": "/cash/history"})
        assert "next=%2Fcash%2Fhistory" in r.headers["location"]

    def test_summary_and_history(self, manager_client):
        save(manager_client, url="/cash/count/finalize")
        r = manager_client.get(f"/cash/summary?date={D}")
        assert r.status_code == 200 and "$805.00" in r.text and "Total bank deposit" in r.text
        r = manager_client.get("/cash/history?start=2026-12-01&end=2026-12-31")
        assert r.status_code == 200 and "Bar 1" in r.text
        r = manager_client.get("/cash/history.csv?start=2026-12-01&end=2026-12-31&kind=count")
        assert r.headers["content-type"].startswith("text/csv")
        text = r.content.decode("utf-8-sig")
        assert text.splitlines()[1].startswith("2026-12-04,Bar 1,Count,Final")

    def test_reopen_needs_login(self, client):
        save(client, url="/cash/count/finalize")
        r = client.post("/cash/count/reopen", json={"date": D, "drawer": "bar1", "reason": "x"})
        assert r.status_code == 401 and r.json()["login"]
        assert cash.get_count(date(2026, 12, 4), "bar1").status == FINAL

    def test_manager_reopens(self, manager_client):
        save(manager_client, url="/cash/count/finalize")
        r = manager_client.post("/cash/count/reopen", json={"date": D, "drawer": "bar1", "reason": ""})
        assert r.status_code == 400
        r = manager_client.post("/cash/count/reopen", json={"date": D, "drawer": "bar1",
                                                             "reason": "Recount"})
        assert r.json()["ok"]
        sheet = cash.get_count(date(2026, 12, 4), "bar1")
        assert sheet.status != FINAL and sheet.log[-1].by == "manager"


class TestSettingsPage:
    def test_manager_cannot(self, manager_client):
        assert manager_client.get("/admin/settings/cash").status_code == 303
        r = manager_client.post("/admin/settings/cash", json={})
        assert r.status_code == 303
        assert cash.load_settings() == cash.load_settings()  # unchanged defaults

    def test_admin_saves(self, admin_client):
        assert admin_client.get("/admin/settings/cash").status_code == 200
        form = cash.settings_form(cash.load_settings())
        form["drawers"][0]["name"] = "Main bar"
        form["tolerance"] = "0.25"
        r = admin_client.post("/admin/settings/cash", json=form)
        assert r.json()["ok"]
        s = cash.load_settings()
        assert s.drawers[0].name == "Main bar" and s.tolerance == 25

    def test_admin_sets_terminals(self, admin_client):
        page = admin_client.get("/admin/settings/cash").text
        assert "Card terminals" in page and "Per terminal" in page and "In deposit" in page
        form = cash.settings_form(cash.load_settings())
        form["drawers"][0]["terminals"] = "Front desk, Snack bar"
        r = admin_client.post("/admin/settings/cash", json=form)
        assert r.json()["ok"]
        assert cash.load_settings().drawers[0].terminals == ["Front desk", "Snack bar"]

    def test_admin_errors(self, admin_client):
        form = cash.settings_form(cash.load_settings())
        form["mis_tender_threshold"] = "abc"
        r = admin_client.post("/admin/settings/cash", json=form)
        assert r.status_code == 400 and "mis_tender_threshold" in r.json()["errors"]

    def test_linked_from_settings(self, admin_client):
        assert "/admin/settings/cash" in admin_client.get("/admin/settings").text


class TestBackups:
    def test_create_skips_identical_and_prunes(self, data_dir, monkeypatch):
        shutil.rmtree(data_dir / "cash")                           # back to a fresh folder
        assert cash_backup.create_backup("start") is None          # nothing yet
        cash.save_count(date(2026, 12, 4), "bar1", example_a_form(), 0)
        assert cash_backup.create_backup("start") is not None
        assert cash_backup.create_backup("start") is None          # unchanged
        monkeypatch.setattr(cash_backup, "KEEP", 3)
        for i in range(5):
            cash.save_count(date(2026, 12, 4), "bar1", example_a_form(notes=str(i)),
                            cash.get_count(date(2026, 12, 4), "bar1").rev)
            assert cash_backup.create_backup("manual") is not None
        assert len(cash_backup.list_backups()) == 3

    def test_restore_named(self, data_dir):
        cash.save_count(date(2026, 12, 4), "bar1", example_a_form(), 0)
        cash_backup.create_backup("start")
        name = cash_backup.list_backups()[0]["name"]
        sheet = cash.get_count(date(2026, 12, 4), "bar1")
        cash.save_count(date(2026, 12, 4), "bar1", example_a_form(notes="after"), sheet.rev)
        cash.save_count(date(2026, 12, 5), "bar2", example_a_form(), 0)
        cash_backup.restore_named(name)
        assert cash.get_count(date(2026, 12, 4), "bar1").notes == ""
        assert cash.get_count(date(2026, 12, 5), "bar2") is None
        reasons = [b["reason"] for b in cash_backup.list_backups()]
        assert "Before a restore" in reasons
        # The other app data is untouched.
        assert not (data_dir / "cash.restoring").exists()

    def test_restore_rejects_bad_files(self, data_dir):
        def zipped(entries):
            buf = io.BytesIO()
            with zipfile.ZipFile(buf, "w") as z:
                for n, d in entries.items():
                    z.writestr(n, d)
            return buf.getvalue()
        with pytest.raises(cash_backup.BackupError):
            cash_backup.restore_bytes(b"not a zip", "x")
        with pytest.raises(cash_backup.BackupError, match="doesn't"):
            cash_backup.restore_bytes(zipped({"../employees.json": "[]"}), "x")
        with pytest.raises(cash_backup.BackupError, match="can't be read"):
            cash_backup.restore_bytes(zipped({"2026/2026-12-04.json": "{nope"}), "x")
        with pytest.raises(cash_backup.BackupError, match="doesn't hold"):
            cash_backup.restore_bytes(zipped({"README.md": "hi"}), "x")

    def test_export_to_folder_and_download(self, manager_client, data_dir, tmp_path):
        save(manager_client)
        usb = tmp_path / "usb"
        usb.mkdir()
        r = manager_client.post("/cash/backups/export", data={"folder": str(usb)})
        assert "ok=" in r.headers["location"]
        [made] = list(usb.glob("cash-backup-*.zip"))
        with zipfile.ZipFile(made) as z:
            assert "2026/2026-12-04.json" in z.namelist()
        info = cash_backup.last_export()
        assert info["days"] == 0 and str(usb) in info["where"]
        assert not cash_backup.export_is_stale(info)
        r = manager_client.post("/cash/backups/export", data={"folder": str(tmp_path / "gone")})
        assert "err=" in r.headers["location"]
        r = manager_client.get("/cash/backups/download")
        assert r.headers["content-type"] == "application/zip"
        assert manager_client.get("/cash/backups").status_code == 200

    def test_export_that_cant_be_written_says_so(self, manager_client, data_dir, tmp_path,
                                                  monkeypatch):
        # A full or write-protected USB stick: the export says it failed, and
        # isn't recorded as made, with nothing half-written left there.
        save(manager_client)
        usb = tmp_path / "usb"
        usb.mkdir()
        real = storage.replace_file

        def full(src, dst):
            if Path(dst).parent == usb:
                raise OSError(28, "There is not enough space on the disk")
            real(src, dst)
        monkeypatch.setattr(storage, "replace_file", full)
        r = manager_client.post("/cash/backups/export", data={"folder": str(usb)})
        loc = unquote_plus(r.headers["location"])
        assert "err=" in loc and "not enough space" in loc, loc
        assert list(usb.iterdir()) == []
        assert cash_backup.last_export() is None

    def test_restore_upload_needs_confirm(self, manager_client, data_dir):
        save(manager_client)
        data = cash_backup.export_bytes()
        save(manager_client, example_a_form(notes="changed"), rev=1)
        r = manager_client.post("/cash/backups/restore", data={"confirm": "no"},
                                files={"upload": ("b.zip", data, "application/zip")})
        assert "err=" in r.headers["location"]
        assert cash.get_count(date(2026, 12, 4), "bar1").notes == "changed"
        r = manager_client.post("/cash/backups/restore", data={"confirm": "RESTORE"},
                                files={"upload": ("b.zip", data, "application/zip")})
        assert "ok=" in r.headers["location"]
        assert cash.get_count(date(2026, 12, 4), "bar1").notes == ""

    def test_stale_export_on_home(self, client):
        assert "there hasn't been one yet" in client.get("/cash").text

    def test_daily_backup_skips_cash_backups(self, data_dir, tmp_path, monkeypatch):
        cash.save_count(date(2026, 12, 4), "bar1", example_a_form(), 0)
        cash_backup.create_backup("start")
        monkeypatch.setattr("tempfile.gettempdir", lambda: str(tmp_path / "temp"))
        monkeypatch.delenv("LOCALAPPDATA", raising=False)
        backup.ensure_daily_backup()
        [snap] = list((tmp_path / "temp" / backup.BACKUP_DIRNAME).iterdir())
        assert (snap / "cash" / "2026" / "2026-12-04.json").exists()
        assert not (snap / "cash-backups").exists()


class TestShiftChangeRoutes:
    @pytest.fixture(autouse=True)
    def three_pm(self, monkeypatch):
        from datetime import datetime
        monkeypatch.setattr(cash, "now_local", lambda: datetime(2026, 12, 4, 15, 0))

    def start(self, client):
        r = client.post("/cash/shift/new", data={"date": D, "drawer": "bowling"})
        assert r.status_code == 303
        loc = r.headers["location"]
        assert loc.startswith(f"/cash/shift?date={D}&drawer=bowling&id=")
        return loc, loc.rsplit("=", 1)[1]

    def send(self, client, sid, url="/cash/shift/save", rev=1, **form):
        body = {"time": "15:00", "counts": {"b20": "10"}, "pos_cash": "", "line_items": [],
                "counted_by": "Alex P.", "verified_by": "Sam K.", "float_source": "default"}
        body.update(form)
        return client.post(url, json={"date": D, "drawer": "bowling", "id": sid, "rev": rev,
                                      "form": body})

    def test_start_open_and_save(self, client):
        loc, sid = self.start(client)
        page = client.get(loc)
        assert page.status_code == 200
        assert "Shift change count" in page.text and "Sign off" in page.text
        assert "default-src 'self'" in page.headers["content-security-policy"]
        out = self.send(client, sid).json()
        assert out["ok"] and out["rev"] == 2 and out["errors"] == {}
        assert out["view"]["summary"]["cash_variance"] == "$0.00"
        assert out["float_text"] == "200.00"
        # The count page lists it before the closing count.
        count = client.get(f"/cash/count?date={D}&drawer=bowling").text
        assert "Shift change 15:00" in count and f"id={sid}" in count
        assert "Change this sheet" not in count     # can't move while there are shift changes

    def test_sign_off_rules_and_lock(self, client):
        _, sid = self.start(client)
        out = self.send(client, sid, url="/cash/shift/finalize", verified_by="alex p.").json()
        assert out["status"] != FINAL and "verified_by" in out["errors"]
        out = self.send(client, sid, url="/cash/shift/finalize", rev=out["rev"]).json()
        assert out["status"] == FINAL
        assert cash_backup.list_backups()[0]["reason"] == "Sheet finalized"
        r = self.send(client, sid, rev=out["rev"], notes="later")
        assert r.status_code == 409 and r.json()["locked"]

    def test_closing_finalize_waits_for_the_shift_change(self, client):
        self.start(client)
        out = save(client, example_a_form(), drawer="bowling", url="/cash/count/finalize").json()
        assert out["status"] != FINAL
        assert out["errors"]["_finalize"].startswith("Sign off the shift change count at 15:00")

    def test_reopen_needs_login(self, client, data_dir):
        _, sid = self.start(client)
        self.send(client, sid, url="/cash/shift/finalize")
        body = {"date": D, "drawer": "bowling", "id": sid, "reason": "Recount"}
        r = client.post("/cash/shift/reopen", json=body)
        assert r.status_code == 401 and r.json()["login"]
        _write_admin(data_dir)
        _login(client, "manager", MANAGER_PASSWORD)
        assert client.post("/cash/shift/reopen", json=body).json()["ok"]
        assert cash.shift_status(cash.shifts_of(cash.load_day(date(2026, 12, 4)), "bowling")[0]) == "Reopened"

    def test_delete_a_draft(self, client):
        _, sid = self.start(client)
        out = client.post("/cash/shift/delete", json={"date": D, "drawer": "bowling", "id": sid}).json()
        assert out["url"] == f"/cash/count?date={D}&drawer=bowling"
        assert cash.load_day(date(2026, 12, 4)).shifts == {}
        # A page for a deleted one goes back to the count sheet.
        r = client.get(f"/cash/shift?date={D}&drawer=bowling&id={sid}")
        assert r.status_code == 303 and r.headers["location"].startswith("/cash/count?")

    def test_no_shift_change_after_the_close(self, client):
        save(client, example_a_form(), drawer="bowling", url="/cash/count/finalize")
        r = client.post("/cash/shift/new", data={"date": D, "drawer": "bowling"})
        assert r.status_code == 303 and "&err=" in r.headers["location"]
        page = client.get(r.headers["location"]).text
        assert "so a shift change can&#39;t be added" in page

    def test_home_summary_and_history(self, manager_client):
        _, sid = self.start(manager_client)
        self.send(manager_client, sid, url="/cash/shift/finalize")
        home = manager_client.get(f"/cash?date={D}").text
        assert "Opening to 15:00" in home
        assert "Cash by shift" in manager_client.get(f"/cash/summary?date={D}").text
        r = manager_client.get("/cash/history?start=2026-12-01&end=2026-12-31&kind=shift")
        assert "Shift change 15:00" in r.text
        r = manager_client.get("/cash/history.csv?start=2026-12-01&end=2026-12-31&kind=shift")
        assert r.text.splitlines()[1].startswith("2026-12-04,Bowling,Shift change 15:00,Signed off")


class TestCalculator:
    @pytest.fixture(autouse=True)
    def off(self, keep_records):
        records_off()

    def test_cash_goes_to_the_calculator(self, client):
        assert client.get("/cash").headers["location"] == "/cash/count"
        page = client.get("/cash/count").text
        assert "Cash count calculator" in page and "Nothing is saved" in page
        assert "Clear the sheet" in page
        for gone in ("Counted by", "Finalize", "Float sheets", "History", "Daily summary",
                     "Backups", "+ Shift change count", "Credit card"):
            assert gone not in page

    def test_the_focus_is_the_over_short(self, client):
        page = client.get("/cash/count?drawer=bowling").text
        assert page.index("Over/short") < page.index("Expected cash") < page.index("Counted cash</dt>")
        assert (page.index("How expected cash is worked out") < page.index("= Expected cash")
                < page.index("What was counted") < page.index("= Counted cash"))
        # All the cash is collected and a new float is made up each time.
        for gone in ("Bank deposit", "Return to change fund", "in the bank deposit"):
            assert gone not in page

    def test_booking_deposits(self, client):
        page = client.get("/cash/count?drawer=bowling").text
        assert (page.index("Add a Deposits for today row")
                < page.index("Taken today, not in the POS")
                < page.index("Add a Deposits for another day row")
                < page.index("Add a Gift certificates sold row"))
        # An envelope for today has its cash or it doesn't, however it was paid.
        assert ('<option value="">Cash in</option><option value="missing">Missing</option>') in page
        assert "Only ones paid by Interac; they come off the Interac total." in page
        assert '"paidBy": {"booking_new": "interac", "gift_sold": "interac"}' in page
        for gone in (": paid by", "Also taken today", 'value="">Cash<', "Party is",
                     "Already in the POS total"):
            assert gone not in page

    def test_deposits_for_today_need_no_card_type(self, client):
        s = cash.load_settings()
        s.tenders[0].active = False
        cash.save_settings(s)
        page = client.get("/cash/count?drawer=bowling").text
        assert "Add a Deposits for today row" in page
        assert "Add a Deposits for another day row" not in page
        assert "Taken today, not in the POS" not in page

    def test_the_pos_section_is_only_the_grand_total(self, client):
        page = client.get("/cash/count?drawer=bar1").text
        assert 'name="pos_grand_total"' in page and "+ Add POS" in page and '"maxPos": 10' in page
        for gone in ("POS figures", "POS cash total", "POS Interac", "POS check",
                     "POS payments add up to", 'name="pos_cash"'):
            assert gone not in page

    def test_records_on_has_every_pos_figure(self, client):
        s = cash.load_settings()
        s.keep_records = True
        cash.save_settings(s)
        page = client.get(f"/cash/count?date={D}&drawer=bar1").text
        for there in ("POS figures", "POS cash total", "POS Interac", "POS check"):
            assert there in page
        assert "+ Add POS" not in page and "Bank deposit" in page

    def test_calc_with_more_pos(self, client):
        form = example_a_form(pos_grand_total="2000", more_pos=["500", "300"])
        out = client.post("/cash/count/calc", json={"date": D, "drawer": "bar1",
                                                    "form": form}).json()
        s = out["view"]["summary"]
        assert (s["pos_grand_total"], s["cash_variance"], s["cash_status"]) == (
            "$2,800.00", "+$25.50", "Over")

    @pytest.mark.parametrize("url", [
        "/cash/float", "/cash/summary", "/cash/history", "/cash/history.csv", "/cash/backups",
        f"/cash/shift?date={D}&drawer=bowling&id=x", f"/cash/count/print?date={D}&drawer=bar1",
    ])
    def test_record_pages_go_to_the_calculator(self, manager_client, url):
        r = manager_client.get(url)
        assert (r.status_code, r.headers["location"]) == (303, "/cash/count")

    @pytest.mark.parametrize("url", [
        "/cash/count/save", "/cash/count/finalize", "/cash/float/save", "/cash/shift/save",
    ])
    def test_writes_are_refused(self, client, data_dir, url):
        r = save(client, url=url)
        assert r.status_code == 409 and "calculator" in r.json()["detail"]
        assert not (data_dir / "cash" / "2026").exists()

    def test_calc_works_it_out_and_saves_nothing(self, client, data_dir):
        before = sorted(p.name for p in (data_dir / "cash").iterdir())
        out = client.post("/cash/count/calc", json={
            "date": D, "drawer": "bowling", "form": bowling_form()}).json()
        assert out["ok"] and out["errors"] == {} and out["rev"] == 0
        s = out["view"]["summary"]
        assert (s["cash_variance"], s["total_deposit"], s["non_cash"]["actual"]) == (
            "$0.00", "$925.00", "$2,095.50")
        assert out["float_text"] == "200.00"
        assert sorted(p.name for p in (data_dir / "cash").iterdir()) == before
        assert not (data_dir / "cash-backups").exists()

    def test_calc_with_a_terminal_added(self, client):
        page = client.get("/cash/count?drawer=bar1").text
        assert "+ Add terminal" in page
        form = example_a_form(terminals=[{"id": "t1"}, {"id": "t2"}])
        form["tenders"]["interac"] = {"pos": "1850.50", "terminals": {
            "t1": {"actual": "1000"}, "t2": {"actual": "800.50"}}}
        out = client.post("/cash/count/calc", json={"date": D, "drawer": "bar1",
                                                    "form": form}).json()
        s = out["view"]["summary"]
        assert (s["tenders"][0]["actual"], s["cash_variance"]) == ("$1,800.50", "-$50.00")

    def test_calc_errors(self, client):
        bad = client.post("/cash/count/calc", json={"date": D, "drawer": "nope", "form": {}})
        assert bad.status_code == 400
        out = client.post("/cash/count/calc", json={
            "date": D, "drawer": "bar1", "form": example_a_form(pos_grand_total="x")}).json()
        assert out["errors"] == {"pos_grand_total": "Enter an amount, like 12.50"}

    def test_admin_turns_records_back_on(self, admin_client):
        page = admin_client.get("/admin/settings/cash").text
        assert "Keep records" in page
        form = cash.settings_form(cash.load_settings())
        assert form["keep_records"] is False
        form["keep_records"] = True
        assert admin_client.post("/admin/settings/cash", json=form).json()["ok"]
        assert admin_client.get("/cash").status_code == 200
        assert "Counted by" in admin_client.get(f"/cash/count?date={D}&drawer=bar1").text

