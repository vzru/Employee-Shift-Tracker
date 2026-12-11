"""
The Passes tab's pages (app/routes/passes.py): which pages are open, which
need the manager or admin password and which are the admin's; main PC only;
the strict content policy; privacy (no phone, email or postal code without a
sign-in, in search results, on the slip or in the audit log); the whole
flow from a sale to a refused third visit; warnings allowed anyway; late
Intercard receipts; voids, cancels and renewals; the settings page; and the
CSV exports' formula guard.
"""

from __future__ import annotations

import csv
import io
import json
from datetime import date
from urllib.parse import quote

import pytest

from app import main, network, passes
from app.pass_models import OVERRIDE_LATE, OVERRIDE_WEEKDAY, REFUNDED
from app.routes import network as network_routes

from tests.conftest import ADMIN_PASSWORD, new_client
from tests.test_manager import MANAGER_PASSWORD, _login, _write_admin
from tests.test_network import OTHER_PC, _approve
from tests.test_passes import FRI, JANE, JOHN, TUE, Clock

N = "FBP-0001"
URL = f"/passes/p/{N}"
PHONE, EMAIL, POSTAL = "705-555-0123", "jane@example.com", "P3A 1B2"   # JANE's, as stored
NOTE = "Prefers lane 7"


@pytest.fixture
def clock(data_dir, monkeypatch) -> Clock:
    """passes' clock, at Tuesday Jan 5 2027, 6 PM (see tests/test_passes.Clock)."""
    return Clock(monkeypatch)


@pytest.fixture
def staff(data_dir, client):
    """Both passwords set (admin.json), nobody signed in yet."""
    _write_admin(data_dir)
    return client


@pytest.fixture
def manager(staff):
    assert _login(staff, "manager", MANAGER_PASSWORD).status_code == 303
    return staff


@pytest.fixture
def admin(staff):
    assert _login(staff, "admin", ADMIN_PASSWORD).status_code == 303
    return staff


@pytest.fixture
def sold(clock):
    """FBP-0001 for Jane (with contact details and a note) and John, sold
    on Tuesday Jan 5 2027: Jan 5 - Feb 4."""
    return passes.sell([JANE, JOHN], "R100", notes=NOTE, by="manager")


def sell_form(**changes) -> dict:
    form = {"adult1_first_name": "Jane", "adult1_last_name": "Doe",
            "adult1_phone": "(705) 555-0123", "adult1_email": EMAIL,
            "adult1_postal_code": "p3a1b2", "adult2_first_name": "John",
            "adult2_last_name": "Doe", "pos_receipt": "R100", "renewal_mode": "counter",
            "notes": NOTE}
    form.update(changes)
    return form


def visit_form(**changes) -> dict:
    return {"adult": "0", "bowlers": "4", "time": "18:00", **changes}


def follow(client, r):
    """The page a redirect goes to."""
    assert r.status_code == 303, r.text[:500]
    return client.get(r.headers["location"])


def no_contact(html: str) -> None:
    for private in (PHONE, "555-0123", EMAIL, POSTAL, NOTE):
        assert private not in html, private


def audit_entries(data_dir) -> list[dict]:
    f = data_dir / "audit.log"
    return [json.loads(x) for x in f.read_text("utf-8").splitlines()] if f.exists() else []


# --- Who can open what ---------------------------------------------------------

class TestAccess:
    @pytest.mark.parametrize("url", ["/passes", "/passes/search?q=Doe", URL, f"{URL}/redeem",
                                     f"{URL}/slip"])
    def test_open_without_login(self, client, sold, url):
        r = client.get(url)
        assert r.status_code == 200
        assert "default-src 'self'" in r.headers["content-security-policy"]

    @pytest.mark.parametrize("url", ["/passes/new", f"{URL}/renew", f"{URL}/edit",
                                     "/passes/expiring", "/passes/report",
                                     "/passes/export/passes.csv"])
    def test_locked_pages_go_to_login_and_back(self, staff, sold, url):
        r = staff.get(url)
        assert r.status_code == 303
        assert r.headers["location"] == "/admin/login?next=" + quote(url, safe="")
        r = staff.post("/admin/login", data={"role": "manager", "password": MANAGER_PASSWORD,
                                             "next": url})
        assert r.headers["location"] == url
        assert staff.get(url).status_code == 200

    @pytest.mark.parametrize("action", ["cancel", "reinstate", "visits/abc/void"])
    def test_locked_forms_go_back_to_the_pass_after_login(self, staff, sold, action):
        r = staff.post(f"{URL}/{action}", data={"reason": "x"})
        assert r.headers["location"] == "/admin/login?next=" + quote(URL, safe="")
        assert passes.get_pass(N).status == "active"

    def test_locked_posts_change_nothing(self, staff, sold, clock):
        r = staff.post("/passes/new", data=sell_form())
        assert r.headers["location"] == "/admin/login?next=%2Fpasses%2Fnew"
        r = staff.post(f"{URL}/renew", data={"pos_receipt": "R2"})
        assert r.headers["location"].startswith("/admin/login?next=")
        r = staff.post(f"{URL}/edit", data=sell_form(adult1_first_name="Eve"))
        assert r.headers["location"].startswith("/admin/login?next=")
        book = passes.load_book()
        assert len(book.passes) == 1 and len(book.passes[0].periods) == 1
        assert book.passes[0].adults[0].first_name == "Jane"

    def test_settings_are_the_admins(self, staff):
        r = staff.get("/admin/settings/passes")
        assert r.status_code == 303 and r.headers["location"].startswith("/admin/login")
        _login(staff, "manager", MANAGER_PASSWORD)
        r = staff.get("/admin/settings/passes")
        assert r.status_code == 303 and r.headers["location"].startswith("/admin?err=")
        r = staff.post("/admin/settings/passes", data={"product_name": "Hacked"})
        assert r.status_code == 303
        r = staff.post("/admin/settings/passes/holidays", data={"year": "2027"})
        assert r.status_code == 303 and passes.load_settings().exclusions == []
        assert passes.load_settings().product_name == "Family Bowl Pass"
        _login(staff, "admin", ADMIN_PASSWORD)
        r = staff.get("/admin/settings/passes")
        assert r.status_code == 200 and "Pass settings" in r.text
        assert "default-src 'self'" in r.headers["content-security-policy"]

    def test_exclusions_are_the_admins(self, staff, clock):
        x = passes.add_exclusion("2027-03-15", "2027-03-19", "March break")
        before = passes.load_settings().exclusions

        def tries():
            return (staff.post("/admin/settings/passes/exclusions",
                               data={"start": "2027-04-01", "end": "", "label": "Easter"}),
                    staff.post(f"/admin/settings/passes/exclusions/{x.id}/remove"))
        for r in tries():                                   # nobody signed in
            assert r.status_code == 303 and r.headers["location"].startswith("/admin/login")
        _login(staff, "manager", MANAGER_PASSWORD)
        for r in tries():                                   # the manager
            assert r.status_code == 303 and r.headers["location"].startswith("/admin?err=")
        assert passes.load_settings().exclusions == before

    def test_unknown_pass(self, client, clock):
        for url in ("/passes/p/FBP-0099", "/passes/p/FBP-0099/redeem", "/passes/p/FBP-0099/slip"):
            r = client.get(url)
            assert r.status_code == 404 and "There's no pass FBP-0099" in r.text
        assert client.post("/passes/p/FBP-0099/redeem", data=visit_form()).status_code == 404

    def test_unknown_export(self, manager):
        assert manager.get("/passes/export/secrets.csv").status_code == 404


class TestNavigation:
    def test_top_bar_link_opens_its_own_tab(self, client):
        home = client.get("/").text
        assert 'target="_blank" rel="noopener" title="Opens in a new tab">Passes</a>' in home
        page = client.get("/passes").text
        assert 'class="hover:text-emerald-300">Passes</a>' in page        # already in it

    def test_sections_lock_until_signed_in(self, staff):
        page = staff.get("/passes").text
        assert 'aria-label="needs sign-in"' in page and "/admin/settings/passes" not in page
        _login(staff, "admin", ADMIN_PASSWORD)
        page = staff.get("/passes").text
        assert 'aria-label="needs sign-in"' not in page and 'href="/admin/settings/passes"' in page
        assert "Signed in as admin" in page

    def test_linked_from_admin_settings(self, admin):
        assert 'href="/admin/settings/passes"' in admin.get("/admin/settings").text

    def test_pages_are_never_kept_by_the_browser(self, staff, sold):
        """A signed-in manager's pass page (phone, email) mustn't come back
        with the Back button after they sign out."""
        for url in ("/passes", URL, f"{URL}/slip", f"{URL}/redeem", "/passes/search?q=Doe"):
            assert staff.get(url).headers["cache-control"] == "no-store", url
        _login(staff, "manager", MANAGER_PASSWORD)
        for url in (URL, f"{URL}/edit", f"{URL}/renew", "/passes/new", "/passes/expiring",
                    "/passes/report"):
            r = staff.get(url)
            assert r.status_code == 200 and r.headers["cache-control"] == "no-store", url
        assert PHONE in staff.get(URL).text
        _login(staff, "admin", ADMIN_PASSWORD)
        assert staff.get("/admin/settings/passes").headers["cache-control"] == "no-store"
        assert staff.get("/").headers.get("cache-control") != "no-store"
        assert main.no_store_path("/passes/p/X") and not main.no_store_path("/cash")
        assert not main.no_store_path("/passesx") and not main.no_store_path("/admin/settings")

    def test_strict_csp_paths(self, client):
        assert main.strict_csp_path("/passes") and main.strict_csp_path("/passes/p/X/slip")
        assert main.strict_csp_path("/admin/settings/passes/holidays")
        assert main.strict_csp_path("/cash") and main.strict_csp_path("/admin/settings/cash")
        assert not main.strict_csp_path("/passesx") and not main.strict_csp_path("/admin/settings")
        assert "content-security-policy" not in client.get("/").headers


# --- Main PC only ----------------------------------------------------------------

class TestMainPcOnly:
    @pytest.fixture
    def bar_pc(self, data_dir, monkeypatch):
        monkeypatch.setattr(network, "running", None)
        _write_admin(data_dir)
        network.set_access(True, network.DEFAULT_PORT)
        pc = new_client(OTHER_PC)
        _approve(pc)
        return pc

    def test_paths_are_main_pc_only(self):
        for path in ("/passes", "/passes/p/FBP-0001/redeem", "/admin/settings/passes",
                     "/admin/settings/passes/holidays"):
            assert network_routes.main_pc_only(path)

    @pytest.mark.parametrize("url", ["/passes", "/passes/search?q=Doe", URL, f"{URL}/slip",
                                     "/passes/report", "/admin/settings/passes"])
    def test_pages_blocked_on_another_pc(self, bar_pc, sold, url):
        r = bar_pc.get(url)
        assert r.status_code == 403 and "Main PC only" in r.text
        assert "The Cash and Passes tabs" in r.text
        assert "Jane" not in r.text

    def test_posts_blocked_on_another_pc(self, bar_pc, sold):
        assert bar_pc.post(f"{URL}/redeem", data=visit_form()).status_code == 403
        assert bar_pc.post("/admin/settings/passes/holidays", data={"year": "2027"}).status_code == 403
        assert passes.get_pass(N).visits == []

    def test_no_passes_link_on_another_pc(self, bar_pc, client):
        assert 'href="/passes"' not in bar_pc.get("/").text
        assert 'href="/passes"' in client.get("/").text
        bar_pc.post("/admin/login", data={"password": ADMIN_PASSWORD})
        settings = bar_pc.get("/admin/settings").text
        assert "/admin/settings/passes" not in settings and "pass settings" in settings


# --- Privacy -------------------------------------------------------------------

class TestPrivacy:
    def test_pass_page_contact_details_only_signed_in(self, staff, sold):
        page = staff.get(URL).text
        assert "Jane Doe &amp; John Doe" in page and N in page
        no_contact(page)
        assert "R100" not in page                       # billing is login-only too
        assert "sign in" in page
        _login(staff, "manager", MANAGER_PASSWORD)
        page = staff.get(URL).text
        for private in (PHONE, EMAIL, POSTAL, NOTE, "R100", "$67.79"):
            assert private in page

    def test_search_by_phone_never_shows_it(self, client, sold):
        r = client.get("/passes/search?q=5550123")
        assert r.status_code == 200
        assert N in r.text and "Matched: Phone" in r.text
        no_contact(r.text.replace('value="5550123"', ""))

    def test_part_of_a_phone_needs_a_sign_in(self, staff, sold):
        """Without a sign-in, 4 to 9 digits from inside a phone find nothing,
        so the number can't be worked out a digit at a time."""
        for q in ("7055", "0555", "55501", "705555", "7055550", "70555501"):
            r = staff.get(f"/passes/search?q={q}")
            assert r.status_code == 200 and "No passes found" in r.text, q
        assert "their phone number (all of it, or the last 7 digits)" in r.text
        assert "last 7 digits" in staff.get("/passes").text
        for q in ("705-555-0123", "5550123"):
            assert "Matched: Phone" in staff.get(f"/passes/search?q={q}").text, q
        _login(staff, "manager", MANAGER_PASSWORD)
        r = staff.get("/passes/search?q=7055")
        assert N in r.text and "Matched: Phone" in r.text
        assert "4 or more digits of their phone number" in staff.get("/passes").text

    def test_slip_redeem_and_home_have_no_contact_details(self, client, sold):
        passes.redeem(N, visit_form())
        for url in (f"{URL}/slip", f"{URL}/redeem", "/passes", "/passes/search?q=Doe"):
            no_contact(client.get(url).text)

    def test_audit_log_has_no_contact_details(self, manager, clock, data_dir):
        follow(manager, manager.post("/passes/new", data=sell_form()))
        manager.post(f"{URL}/edit", data=sell_form(adult1_phone="705 555 0199"))
        manager.post(f"{URL}/redeem", data=visit_form())
        text = (data_dir / "audit.log").read_text("utf-8")
        for private in (PHONE, "555-0199", "5550123", EMAIL, POSTAL, "P3A"):
            assert private not in text
        actions = [e["action"] for e in audit_entries(data_dir)]
        assert {"pass_sold", "pass_edited", "pass_visit"} <= set(actions)
        assert all(e["actor"] == "manager" for e in audit_entries(data_dir)
                   if e["action"].startswith("pass_"))


# --- The front desk ------------------------------------------------------------

class TestFlow:
    def test_sell_then_two_visits_then_third_refused(self, manager, clock):
        r = manager.post("/passes/new", data=sell_form())
        loc = r.headers["location"]
        assert loc.startswith(f"{URL}?ok=") and loc.endswith("&sold=1")
        page = follow(manager, r).text
        assert f"Pass {N} sold to Jane Doe &amp; John Doe: Jan 5 – Feb 4, 2027, $67.79 with HST." in page
        assert f'href="{URL}/slip"' in page and "Print the slip" in page
        p = passes.get_pass(N)
        assert p.periods[0].pos_receipt == "R100" and p.periods[0].total == 6779
        assert p.adults[0].phone == PHONE and p.adults[0].postal_code == POSTAL

        desk = new_client()                             # nobody signed in at the counter
        page = desk.get(URL).text
        assert f'href="{URL}/redeem"' in page and "Record a visit" in page
        r = desk.post(f"{URL}/redeem", data=visit_form(adult="1", bowlers="5", lane="7",
                                                        staff="Sam"))
        page = follow(desk, r).text
        assert "Visit 1 of 2 recorded for John Doe." in page
        assert "1 extra bowler: $5.00 before HST, taken in the POS." in page

        clock.plus(1, "18:30")                          # Wednesday: visit 2, the bonus
        form = desk.get(f"{URL}/redeem").text
        assert "Visit 2 of 2" in form and "load 40 arcade credits" in form
        r = desk.post(f"{URL}/redeem", data=visit_form(time="18:30"))
        assert r.status_code == 400 and "Intercard receipt number" in r.text
        assert len(passes.get_pass(N).visits) == 1
        r = desk.post(f"{URL}/redeem", data=visit_form(time="18:30", intercard_receipt="IC-77"))
        page = follow(desk, r).text
        assert "Visit 2 of 2 recorded for Jane Doe." in page
        assert "40 arcade credits loaded (Intercard receipt IC-77)." in page

        clock.plus(1)                                   # Thursday: nothing left
        page = desk.get(URL).text
        assert "No visit can be recorded" in page and "both visits this month are used" in page
        assert f'href="{URL}/redeem"' not in page
        r = desk.get(f"{URL}/redeem")
        assert r.status_code == 200 and "No visit can be recorded" in r.text
        assert 'name="bowlers"' not in r.text
        r = desk.post(f"{URL}/redeem", data=visit_form())
        assert "err=" in r.headers["location"]
        assert "No visits left" in follow(desk, r).text
        p = passes.get_pass(N)
        assert [(v.number, v.bowlers, v.credits) for v in p.visits] == [(1, 5, 0), (2, 4, 40)]
        assert p.visits[0].extra_charge == 500 and p.visits[0].lane == "7"

    def test_field_errors_keep_what_was_typed(self, client, sold):
        r = client.post(f"{URL}/redeem", data=visit_form(bowlers="9", lane="12", staff="Sam"))
        assert r.status_code == 400 and "Enter 1 to 6 bowlers" in r.text
        assert 'value="12"' in r.text and 'value="Sam"' in r.text
        assert passes.get_pass(N).visits == []

    def test_one_visit_a_day(self, client, sold):
        follow(client, client.post(f"{URL}/redeem", data=visit_form()))
        r = client.post(f"{URL}/redeem", data=visit_form())
        assert "one visit per day" in follow(client, r).text

    def test_warnings_need_allow_anyway_and_a_reason(self, client, sold, clock, data_dir):
        clock.at(FRI, "19:30")
        form = client.get(f"{URL}/redeem").text         # shown up front too
        assert 'name="override_weekday"' in form and 'name="override_after_last_start"' in form
        r = client.post(f"{URL}/redeem", data=visit_form(time="19:30"))
        assert r.status_code == 200 and "Nothing was recorded yet" in r.text
        assert "Not a pass day: allow anyway" in r.text
        assert "After the last start time: allow anyway" in r.text
        r = client.post(f"{URL}/redeem", data=visit_form(time="19:30", override_weekday="1",
                                                         override_reason="Birthday party"))
        assert r.status_code == 400 and "Tick" in r.text and 'value="Birthday party"' in r.text
        r = client.post(f"{URL}/redeem", data=visit_form(time="19:30", override_weekday="1",
                                                         override_after_last_start="1"))
        assert r.status_code == 400 and "Enter why it" in r.text
        assert passes.get_pass(N).visits == []
        r = client.post(f"{URL}/redeem", data=visit_form(
            time="19:30", override_weekday="1", override_after_last_start="1",
            override_reason="Birthday party"))
        page = follow(client, r).text
        v = passes.get_pass(N).visits[0]
        assert v.overrides == [OVERRIDE_WEEKDAY, OVERRIDE_LATE]
        assert v.override_reason == "Birthday party"
        assert "Allowed anyway: Not a pass day, After the last start time. Birthday party" in page
        entry = [e for e in audit_entries(data_dir) if e["action"] == "pass_visit"][-1]
        assert entry["override_reason"] == "Birthday party" and entry["actor"] == "kiosk"

    def test_start_time_keeps_its_minutes(self, client, sold):
        form = client.get(f"{URL}/redeem").text
        assert '"round": 1' in form                     # the picker doesn't round to 15
        assert "Rounds to 15 minutes" not in form
        r = client.post(f"{URL}/redeem", data=visit_form(time="19:05"))
        assert r.status_code == 200 and "After the last start time: allow anyway" in r.text
        assert "7:05 PM" in r.text and passes.get_pass(N).visits == []

    def test_late_intercard_receipt(self, client, sold, clock):
        passes.redeem(N, visit_form())
        clock.plus(1)
        r = client.post(f"{URL}/redeem", data=visit_form(credits_not_loaded="1"))
        page = follow(client, r).text
        assert "40 credits still to load" in page
        assert "40 credits pending — record the Intercard receipt" in page
        home = client.get("/passes").text
        assert "Bonus credits still to load" in home and URL in home
        vid = passes.get_pass(N).visits[1].id
        r = client.post(f"{URL}/credits", data={"visit_id": vid, "intercard_receipt": ""})
        assert "Enter the Intercard receipt number" in follow(client, r).text
        r = client.post(f"{URL}/credits", data={"visit_id": vid, "intercard_receipt": "IC-9"})
        assert "Intercard receipt IC-9 recorded for the 40 credits." in follow(client, r).text
        v = passes.get_pass(N).visits[1]
        assert not v.credits_pending and v.intercard_receipt == "IC-9"
        assert "Bonus credits still to load" not in client.get("/passes").text

    def test_pass_page_says_the_next_visit_is_the_bonus_visit(self, client, sold, clock):
        assert "gets the bonus" not in client.get(URL).text          # visit 1 next
        passes.redeem(N, visit_form())
        assert "gets the bonus" not in client.get(URL).text          # visited today
        clock.plus(1)
        page = client.get(URL).text
        assert "The next visit, visit 2 of 2, gets the bonus: load 40 arcade credits" in page

    def test_slip(self, client, sold):
        s = passes.load_settings()
        s.exclusions.append(passes.Exclusion(id="x1", start="2027-01-18", end="2027-01-18",
                                             label="Teacher day"))
        passes.save_settings(s)
        page = client.get(f"{URL}/slip").text
        assert N in page and "Jane Doe &amp; John Doe" in page and "Jan 5 – Feb 4, 2027" in page
        assert "Monday to Thursday, last start 7:00 PM" in page
        assert "Teacher day" in page and "2 of 2" in page
        assert "window.print()" in page and f'href="{URL}"' in page

    def test_slip_of_an_expired_pass(self, client, sold, clock):
        clock.at(date(2027, 2, 10))
        page = client.get(f"{URL}/slip").text
        assert "Expired Feb 4, 2027" in page and "Last membership month" in page
        assert "Jan 5 – Feb 4, 2027" in page and "No paid month" not in page
        assert "0 of 2" in page

    def test_home_lists_todays_visits(self, client, sold):
        passes.redeem(N, visit_form(adult="1"))
        page = client.get("/passes").text
        assert "1 of 50" in page and "John Doe" in page and "Visit 1 of 2" in page
        assert 'autofocus' in page


class TestSearch:
    @pytest.mark.parametrize("q", [N, "fbp1", "FBP-1", "1", "0001"])
    def test_a_pass_number_goes_straight_to_the_pass(self, client, sold, q):
        r = client.get(f"/passes/search?q={quote(q)}")
        assert r.status_code == 303 and r.headers["location"] == URL

    def test_names_list_the_passes(self, client, sold):
        passes.sell([{**JANE, "first_name": "Mary", "phone": "705-555-0100"}], "R101", by="manager")
        r = client.get("/passes/search?q=doe")
        assert r.status_code == 200 and "2 passes found" in r.text
        assert N in r.text and "FBP-0002" in r.text and "Matched: Name" in r.text

    def test_blank_and_no_match(self, client, sold):
        assert client.get("/passes/search?q=+").headers["location"] == "/passes"
        r = client.get("/passes/search?q=Zed")
        assert r.status_code == 200 and "No passes found" in r.text
        assert 'value="Zed" autofocus' in r.text


# --- Manager pages ---------------------------------------------------------------

class TestSell:
    def test_form_shows_the_price_and_no_automatic_billing(self, manager, clock):
        page = manager.get("/passes/new").text
        assert "Jan 5 – Feb 4, 2027" in page and "$59.99" in page and "$7.80" in page
        assert "$67.79" in page and "Take the payment in the POS first" in page
        assert 'value="auto" class="mt-1 h-5 w-5" disabled>' in page
        assert "Automatic billing isn&#39;t set up yet" in page
        assert 'name="adult1_phone"' in page and 'autocomplete="off"' in page

    def test_errors_keep_what_was_typed(self, manager, clock):
        r = manager.post("/passes/new", data=sell_form(adult1_phone="123", pos_receipt="",
                                                       adult2_first_name=""))
        assert r.status_code == 400
        for msg in ("Enter a 10-digit phone number", "Enter the POS receipt number",
                    "Enter the first name"):
            assert msg in r.text
        assert 'value="Jane"' in r.text and 'value="123"' in r.text
        assert passes.load_book().passes == []

    def test_cap_reached(self, manager, clock):
        s = passes.load_settings()
        s.household_cap = 1
        passes.save_settings(s)
        follow(manager, manager.post("/passes/new", data=sell_form()))
        page = manager.get("/passes/new").text
        assert "All 1 passes are taken" in page and 'name="pos_receipt"' not in page
        assert "1 of 1" in manager.get("/passes").text
        r = manager.post("/passes/new", data=sell_form(pos_receipt="R2"))
        assert r.status_code == 409 and "All 1 passes are taken" in r.text
        assert len(passes.load_book().passes) == 1

    def test_sales_window(self, manager, clock):
        s = passes.load_settings()
        s.sales_start = "2027-02-01"
        passes.save_settings(s)
        assert "Pass sales start Feb 1, 2027." in manager.get("/passes/new").text
        assert "Pass sales start Feb 1, 2027." in manager.get("/passes").text


class TestRenewEditCancel:
    def test_renew(self, manager, sold, clock):
        page = manager.get(f"{URL}/renew").text
        assert "Feb 5 – Mar 4, 2027" in page and "$67.79" in page and "no days are lost" in page
        r = manager.post(f"{URL}/renew", data={"pos_receipt": ""})
        assert r.status_code == 400 and "Enter the POS receipt number" in r.text
        r = manager.post(f"{URL}/renew", data={"pos_receipt": "R200"})
        page = follow(manager, r).text
        assert "Renewed: the next month is Feb 5 – Mar 4, 2027, $67.79 with HST." in page
        assert "Renewed: the next month is Feb 5 – Mar 4, 2027." in page
        assert "This pass is already renewed" in manager.get(f"{URL}/renew").text
        r = manager.post(f"{URL}/renew", data={"pos_receipt": "R201"})
        assert r.status_code == 409 and len(passes.get_pass(N).periods) == 2

    def test_edit(self, manager, sold):
        page = manager.get(f"{URL}/edit").text
        assert f'value="{PHONE}"' in page and NOTE in page
        r = manager.post(f"{URL}/edit", data=sell_form(adult1_phone="12"))
        assert r.status_code == 400 and "Enter a 10-digit phone number" in r.text
        assert 'value="12"' in r.text
        r = manager.post(f"{URL}/edit", data=sell_form(adult1_phone="705 555 0199",
                                                       adult2_first_name="", adult2_last_name=""))
        assert "details are saved" in follow(manager, r).text
        p = passes.get_pass(N)
        assert p.adults[0].phone == "705-555-0199" and len(p.adults) == 1

    def test_void_needs_login_then_frees_the_visit(self, staff, sold):
        v = passes.redeem(N, visit_form()).visit
        url = f"{URL}/visits/{v.id}/void"
        assert staff.post(url, data={"reason": "Wrong pass"}).status_code == 303
        assert not passes.get_pass(N).visits[0].voided
        assert "Void this visit" not in staff.get(URL).text
        _login(staff, "manager", MANAGER_PASSWORD)
        assert "Void this visit" in staff.get(URL).text
        r = staff.post(url, data={"reason": ""})
        assert "Enter why the visit is being voided" in follow(staff, r).text
        page = follow(staff, staff.post(url, data={"reason": "Wrong pass"})).text
        assert "is voided" in page and "Voided" in page and "Wrong pass" in page
        p = passes.get_pass(N)
        assert p.visits[0].voided and p.visits[0].voided_by == "manager"
        assert passes.pass_state(p, passes.load_settings(), TUE).visits_left == 2

    def test_cancel_with_refund_then_reinstate(self, manager, sold):
        per = sold.periods[0]
        page = manager.get(URL).text
        assert f'name="refund" value="{per.id}"' in page and "($67.79 with HST)" in page
        r = manager.post(f"{URL}/cancel", data={"reason": ""})
        assert "Enter why the pass is being cancelled" in follow(manager, r).text
        r = manager.post(f"{URL}/cancel", data={"reason": "Moved away", "refund": per.id})
        page = follow(manager, r).text
        assert "is cancelled. Refund $67.79 with HST in the POS (1 month)." in page
        assert "Reinstate the pass" in page and "Moved away" in page
        p = passes.get_pass(N)
        assert p.status == "cancelled" and p.periods[0].status == REFUNDED
        page = follow(manager, manager.post(f"{URL}/reinstate")).text
        assert "is reinstated" in page and "This pass has no paid month." in page
        p = passes.get_pass(N)
        assert p.status == "active" and p.periods[0].status == REFUNDED


class TestReports:
    def test_expiring_soon_has_contacts(self, manager, sold, clock):
        clock.at(date(2027, 2, 1))
        page = manager.get("/passes/expiring").text
        assert N in page and PHONE in page and EMAIL in page and "in 3 days" in page

    def test_report(self, manager, sold):
        passes.redeem(N, visit_form(bowlers="6"))
        page = manager.get("/passes/report").text
        assert "January 2027" in page and "so far" in page
        assert "Pass revenue (before HST)" in page and "$59.99" in page and "$10.00" in page
        assert "tracked in the POS" in page
        for name in passes.EXPORTS:
            assert f'href="/passes/export/{name}"' in page

    def test_csv_exports_guard_formulas(self, manager, clock, data_dir):
        follow(manager, manager.post("/passes/new", data=sell_form(
            adult1_first_name="=SUM(A1)", notes="+cmd", pos_receipt="@R1")))
        manager.post(f"{URL}/redeem", data=visit_form(staff="-Sam", lane="=7"))
        r = manager.get("/passes/export/passes.csv")
        assert r.status_code == 200 and r.headers["content-type"].startswith("text/csv")
        assert r.headers["content-disposition"] == 'attachment; filename="passes_2027-01-05.csv"'
        assert r.headers["cache-control"] == "no-store"
        rows = list(csv.reader(io.StringIO(r.content.decode("utf-8-sig"))))
        assert "'=SUM(A1)" in rows[1] and "'+cmd" in rows[1] and PHONE in rows[1]
        rows = list(csv.reader(io.StringIO(
            manager.get("/passes/export/billing.csv").content.decode("utf-8-sig"))))
        assert "'@R1" in rows[1]
        rows = list(csv.reader(io.StringIO(
            manager.get("/passes/export/visits.csv").content.decode("utf-8-sig"))))
        assert "'-Sam" in rows[1] and "'=7" in rows[1]
        downloads = [e for e in audit_entries(data_dir) if e["action"] == "pass_export_downloaded"]
        assert [e["file"] for e in downloads] == ["passes.csv", "billing.csv", "visits.csv"]
        assert all(e["actor"] == "manager" for e in downloads)


# --- Settings (admin) ------------------------------------------------------------

def settings_post(**changes) -> dict:
    form = {k: v for k, v in passes.settings_form().items() if isinstance(v, str)}
    form.update({f"weekday_{i}": "1" for i in (0, 1, 2, 3)})
    form.update(changes)
    return form


class TestSettingsPage:
    def test_shows_the_settings(self, admin, clock):
        page = admin.get("/admin/settings/passes").text
        assert 'value="Family Bowl Pass"' in page and 'value="59.99"' in page
        assert 'name="weekday_0" value="1" class="h-4 w-4" checked' in page
        assert 'name="weekday_4" value="1" class="h-4 w-4">' in page
        assert "Add Ontario public holidays for 2027" in page

    def test_save(self, admin, clock, data_dir):
        r = admin.post("/admin/settings/passes", data=settings_post(
            price="64.99", last_start="18:30", household_cap="", weekday_4="1"))
        assert "Pass settings saved." in follow(admin, r).text
        s = passes.load_settings()
        assert (s.price, s.last_start, s.household_cap) == (6499, "18:30", None)
        assert s.allowed_weekdays == [0, 1, 2, 3, 4]
        entry = [e for e in audit_entries(data_dir) if e["action"] == "pass_settings_saved"][-1]
        assert entry["actor"] == "admin"
        assert set(entry["changed"]) == {"price", "last_start", "household_cap", "allowed_weekdays"}

    def test_errors_keep_what_was_typed(self, admin, clock):
        r = admin.post("/admin/settings/passes", data=settings_post(
            price="abc", visits_per_period="0", weekday_0="", weekday_1="", weekday_2="",
            weekday_3=""))
        assert r.status_code == 400 and "Nothing was saved" in r.text
        assert 'value="abc"' in r.text and "Pick at least one day" in r.text
        assert passes.load_settings().price == 5999

    def test_exclusions_and_holidays(self, admin, clock):
        r = admin.post("/admin/settings/passes/exclusions",
                       data={"start": "2027-03-15", "end": "2027-03-19", "label": "March break"})
        assert "Added March break: Mar 15 – Mar 19, 2027." in follow(admin, r).text
        x = passes.load_settings().exclusions[0]
        r = admin.post("/admin/settings/passes/exclusions",
                       data={"start": "2027-03-15", "end": "", "label": ""})
        assert r.status_code == 400 and 'value="2027-03-15"' in r.text
        r = admin.post(f"/admin/settings/passes/exclusions/{x.id}/remove")
        assert "Removed March break." in follow(admin, r).text
        assert passes.load_settings().exclusions == []
        r = admin.post(f"/admin/settings/passes/exclusions/{x.id}/remove")
        assert "already removed" in follow(admin, r).text
        r = admin.post("/admin/settings/passes/holidays", data={"year": "2027"})
        assert "Ontario public holidays for 2027." in follow(admin, r).text
        n = len(passes.load_settings().exclusions)
        assert n >= 9
        r = admin.post("/admin/settings/passes/holidays", data={"year": "2027"})
        assert "already in the list" in follow(admin, r).text
        assert len(passes.load_settings().exclusions) == n
        page = admin.get("/admin/settings/passes").text
        assert "Christmas Day" in page
        r = admin.post("/admin/settings/passes/holidays", data={"year": "nope"})
        assert "Pick a year." in follow(admin, r).text

    @pytest.mark.parametrize("typed", ["\u00b2", "\u2460", "\u0662\u0660\u0662\u0667",
                                       "9" * 5000])
    def test_odd_digits_are_an_error_not_a_crash(self, admin, clock, typed):
        r = admin.post("/admin/settings/passes/holidays", data={"year": typed})
        assert "Pick a year." in follow(admin, r).text
        r = admin.post("/admin/settings/passes", data=settings_post(visits_per_period=typed))
        assert r.status_code == 400 and "Enter a whole number" in r.text
        assert passes.load_settings().exclusions == []
        assert passes.load_settings().visits_per_period == 2
