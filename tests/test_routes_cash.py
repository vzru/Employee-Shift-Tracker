"""
The Cash tab's pages and access rules (app/routes/cash.py), and its backups
(app/cash_backup.py).
"""

from __future__ import annotations

import io
import zipfile
from datetime import date

import pytest

from app import backup, cash, cash_backup
from app.cash_models import FINAL

from tests.test_cash import example_a_form
from tests.test_manager import MANAGER_PASSWORD, _login, _write_admin

D = "2026-12-04"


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

    def test_admin_errors(self, admin_client):
        form = cash.settings_form(cash.load_settings())
        form["mis_tender_threshold"] = "abc"
        r = admin_client.post("/admin/settings/cash", json=form)
        assert r.status_code == 400 and "mis_tender_threshold" in r.json()["errors"]

    def test_linked_from_settings(self, admin_client):
        assert "/admin/settings/cash" in admin_client.get("/admin/settings").text


class TestBackups:
    def test_create_skips_identical_and_prunes(self, data_dir, monkeypatch):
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
