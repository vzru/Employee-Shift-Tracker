"""
The Passes tab's data and rules (app/passes.py, app/pass_billing.py):
period dates, selling and the cap, renewals, visits with their hard blocks
and warnings, the bonus credits, voids, cancels, search, the report, the
CSV exports, exclusions, settings, the billing framework, privacy in the
audit log, and that the daily backup takes data/passes.
"""

from __future__ import annotations

import csv
import io
import json
from datetime import date, datetime, timedelta

import pytest

from app import backup, datainfo, pass_billing, passes, paths
from app.pass_billing import BillingProvider, ChargeResult
from app.pass_models import (
    AUTO, CANCELLED, COUNTER, NEW, OVERRIDE_EXCLUDED, OVERRIDE_LATE, OVERRIDE_WEEKDAY, PAID,
    REFUNDED, RENEWAL, PassSettings, default_settings,
)

TUE = date(2027, 1, 5)      # a Tuesday in the pilot
FRI = date(2027, 1, 8)

JANE = {"first_name": "Jane", "last_name": "Doe", "phone": "(705) 555-0123",
        "email": "jane@example.com", "postal_code": "p3a1b2"}
JOHN = {"first_name": "John", "last_name": "Doe", "phone": "", "email": "", "postal_code": ""}


class Clock:
    """passes.now_local, settable: clock.at(date, "18:00")."""

    def __init__(self, monkeypatch):
        self.now = datetime(TUE.year, TUE.month, TUE.day, 18, 0)
        monkeypatch.setattr(passes, "now_local", lambda: self.now)

    def at(self, d: date, hhmm: str = "18:00") -> "Clock":
        hh, mm = map(int, hhmm.split(":"))
        self.now = datetime(d.year, d.month, d.day, hh, mm)
        return self

    def plus(self, days: int, hhmm: str = "18:00") -> "Clock":
        return self.at(self.now.date() + timedelta(days=days), hhmm)


@pytest.fixture
def clock(data_dir, monkeypatch) -> Clock:
    return Clock(monkeypatch)


def sell(adults=None, receipt="R100", **kw):
    return passes.sell(adults if adults is not None else [JANE], receipt, by="manager", **kw)


def visit(number, bowlers="4", **form):
    form = {"adult": "0", "bowlers": bowlers, **form}
    return passes.redeem(number, form)


def no_cap():
    s = passes.load_settings()
    s.household_cap = None
    passes.save_settings(s)


def audit_lines(data_dir) -> list[dict]:
    f = data_dir / "audit.log"
    return [json.loads(x) for x in f.read_text("utf-8").splitlines()] if f.exists() else []


# --- Period dates and money ---------------------------------------------------

class TestPeriodDates:
    @pytest.mark.parametrize("start, end", [
        (date(2027, 1, 15), date(2027, 2, 14)),
        (date(2027, 1, 31), date(2027, 2, 28)),     # no Feb 31: next month starts Mar 1
        (date(2027, 3, 31), date(2027, 4, 30)),
        (date(2028, 1, 30), date(2028, 2, 29)),     # leap year
        (date(2028, 1, 31), date(2028, 2, 29)),
        (date(2026, 12, 15), date(2027, 1, 14)),    # across the new year
        (date(2026, 12, 31), date(2027, 1, 30)),
        (date(2027, 2, 28), date(2027, 3, 27)),
    ])
    def test_period_end(self, start, end):
        assert passes.period_end(start) == end

    def test_next_start(self):
        assert passes.next_start(date(2027, 1, 15)) == date(2027, 2, 15)
        assert passes.next_start(date(2027, 1, 31)) == date(2027, 3, 1)
        assert passes.next_start(date(2027, 12, 31)) == date(2028, 1, 31)
        assert passes.next_start(date(2027, 11, 30)) == date(2027, 12, 30)


class TestMoney:
    def test_hst_rounds_half_up(self):
        assert passes.hst_of(5999, 1300) == 780
        assert passes.hst_of(50, 1300) == 7            # 6.5 cents -> 7
        assert passes.hst_of(500, 1300) == 65
        assert passes.price_breakdown(5999, 1300) == {
            "price": 5999, "hst": 780, "total": 6779,
            "price_text": "$59.99", "hst_text": "$7.80", "total_text": "$67.79"}

    def test_rate_text(self):
        assert [passes.rate_text(x) for x in (1300, 1350, 1305, 0)] == ["13%", "13.5%", "13.05%", "0%"]

    def test_sale_records_price_hst_total(self, clock):
        p = sell()
        per = p.periods[0]
        assert (per.price, per.hst, per.total, per.pos_receipt) == (5999, 780, 6779, "R100")
        assert (per.provider, per.sold_by, per.kind, per.status) == ("counter", "manager", NEW, PAID)

    def test_extra_bowlers_charged_at_the_settings_price(self, clock):
        p = sell()
        v = visit(p.number, bowlers="6").visit
        assert (v.bowlers, v.extra_bowlers, v.extra_charge) == (6, 2, 1000)
        clock.plus(1)
        v = visit(p.number, bowlers="5", intercard_receipt="IC1").visit
        assert (v.extra_bowlers, v.extra_charge) == (1, 500)


# --- Contact details ----------------------------------------------------------

class TestContact:
    @pytest.mark.parametrize("typed", ["(705) 555-0123", "705.555.0123", "1-705-555-0123",
                                       "+1 705 555 0123", "7055550123"])
    def test_phone_normalised(self, typed):
        assert passes.normalize_phone(typed) == "705-555-0123"

    @pytest.mark.parametrize("typed", ["555-0123", "2-705-555-0123", "705-555-01234", "phone"])
    def test_phone_rejected(self, typed):
        with pytest.raises(ValueError):
            passes.normalize_phone(typed)

    def test_email(self):
        assert passes.normalize_email(" a@b.ca ") == "a@b.ca"
        assert passes.normalize_email("") == ""
        for bad in ("a@b", "a@@b.ca", "ab.ca", "a b@c.ca", "@b.ca", "a@.ca", "a@b."):
            with pytest.raises(ValueError):
                passes.normalize_email(bad)

    def test_postal(self):
        assert passes.normalize_postal("p3a1b2") == "P3A 1B2"
        assert passes.normalize_postal("P3A-1B2") == "P3A 1B2"
        assert passes.normalize_postal("  ") == ""
        for bad in ("123456", "P3A 1B", "PP3 1B2"):
            with pytest.raises(ValueError):
                passes.normalize_postal(bad)

    def test_adult_one_needs_names_and_phone(self):
        adults, errors = passes.validate_adults([{"first_name": "", "last_name": "", "phone": ""}])
        assert set(errors) == {"adult1_first_name", "adult1_last_name", "adult1_phone"}

    def test_adult_two_optional_but_named_if_filled(self):
        adults, errors = passes.validate_adults([JANE, {"email": "x@y.ca"}])
        assert set(errors) == {"adult2_first_name", "adult2_last_name"}
        adults, errors = passes.validate_adults([JANE, {"first_name": " ", "phone": ""}])
        assert errors == {} and len(adults) == 1
        adults, errors = passes.validate_adults([JANE, JOHN])
        assert errors == {} and [a.first_name for a in adults] == ["Jane", "John"]
        assert (adults[0].phone, adults[0].postal_code) == ("705-555-0123", "P3A 1B2")

    def test_bad_fields_reported_by_form_name(self):
        _, errors = passes.validate_adults([{**JANE, "phone": "123", "email": "nope",
                                             "postal_code": "x"}])
        assert set(errors) == {"adult1_phone", "adult1_email", "adult1_postal_code"}

    def test_adults_from_and_to_form(self, clock):
        form = {"adult1_first_name": "Jane", "adult1_last_name": "Doe",
                "adult1_phone": "7055550123", "adult2_first_name": "John"}
        raw = passes.adults_from_form(form)
        assert raw[0]["phone"] == "7055550123" and raw[1]["first_name"] == "John"
        p = sell([JANE, JOHN])
        f = passes.adults_form(p)
        assert f["adult1_phone"] == "705-555-0123" and f["adult2_first_name"] == "John"


# --- Selling and the cap ------------------------------------------------------

class TestSell:
    def test_sell_creates_a_numbered_pass_starting_today(self, clock, data_dir):
        p = sell([JANE, JOHN], notes="Birthday Feb 2")
        assert p.number == "FBP-0001"
        assert (p.periods[0].start, p.periods[0].end) == ("2027-01-05", "2027-02-04")
        assert (p.created_by, p.renewal_mode, p.status, p.notes) == ("manager", COUNTER,
                                                                     "active", "Birthday Feb 2")
        raw = json.loads((data_dir / "passes" / "passes.json").read_text("utf-8"))
        assert raw["next_number"] == 2 and raw["passes"][0]["number"] == "FBP-0001"
        assert sell().number == "FBP-0002"

    def test_numbers_never_reused_after_cancel(self, clock):
        p1 = sell()
        passes.cancel_pass(p1.number, "Moved away", by="manager")
        assert sell().number == "FBP-0002"

    def test_prefix_from_settings(self, clock):
        s = passes.load_settings()
        s.number_prefix = "PASS"
        passes.save_settings(s)
        assert sell().number == "PASS0001"

    def test_receipt_and_adult_required(self, clock):
        with pytest.raises(passes.FormError) as e:
            passes.sell([{"first_name": "Jane"}], " ", by="manager")
        assert set(e.value.errors) == {"adult1_last_name", "adult1_phone", "pos_receipt"}
        assert passes.load_book().passes == []

    def test_automatic_renewal_mode_not_available_yet(self, clock):
        with pytest.raises(passes.FormError) as e:
            sell(renewal_mode=AUTO)
        assert e.value.errors == {"renewal_mode": passes.AUTO_UNAVAILABLE}
        assert str(e.value) == "Automatic billing isn't set up yet"

    def test_sales_window(self, clock):
        s = passes.load_settings()
        s.sales_start, s.sales_end = "2027-01-06", "2027-03-31"
        passes.save_settings(s)
        with pytest.raises(passes.SalesClosed, match="start Jan 6, 2027"):
            sell()
        clock.at(date(2027, 1, 6))
        assert sell().number == "FBP-0001"
        clock.at(date(2027, 4, 1))
        with pytest.raises(passes.SalesClosed, match="ended Mar 31, 2027"):
            sell()

    def test_cap_blocks_new_households(self, clock):
        s = passes.load_settings()
        s.household_cap = 2
        passes.save_settings(s)
        a, _b = sell(), sell()
        with pytest.raises(passes.CapReached, match="All 2 passes are taken"):
            sell()
        assert passes.sale_view()["blocked"].startswith("All 2 passes")
        passes.cancel_pass(a.number, "Changed their mind", by="manager")
        assert sell().number == "FBP-0003"

    def test_cap_default_and_no_cap(self, clock):
        assert passes.load_settings().household_cap == 50
        s = passes.load_settings()
        s.household_cap = 1
        passes.save_settings(s)
        sell()
        no_cap()
        for _ in range(3):
            sell()
        assert passes.active_households(passes.load_book(), TUE) == 4

    def test_expired_pass_frees_its_place_but_a_queued_month_keeps_it(self, clock):
        a = sell()
        b = sell()
        passes.renew(b.number, "R2", by="manager")          # queued: starts Feb 5
        clock.at(date(2027, 2, 5))
        book = passes.load_book()
        assert not passes.counts_as_active(passes.find_pass(book, a.number), clock.now.date())
        assert passes.counts_as_active(passes.find_pass(book, b.number), clock.now.date())
        clock.at(date(2027, 2, 4))
        assert passes.active_households(passes.load_book(), date(2027, 2, 4)) == 2


class TestState:
    def test_labels(self, clock):
        s = passes.load_settings()
        p = sell()
        st = passes.pass_state(p, s, TUE)
        assert (st.code, st.label, st.visits_left, st.tone) == ("active", "Active", 2, "ok")
        st = passes.pass_state(p, s, date(2027, 2, 5))
        assert (st.code, st.label, st.visits_left) == ("expired", "Expired Feb 4, 2027", 0)
        passes.renew(p.number, "R2", by="manager")
        p = passes.get_pass(p.number)
        assert passes.pass_state(p, s, TUE).queued.start == "2027-02-05"
        p.periods[0].status = REFUNDED
        st = passes.pass_state(p, s, TUE)
        assert (st.code, st.label) == ("upcoming", "Starts Feb 5, 2027")
        p.periods[1].status = REFUNDED
        assert passes.pass_state(p, s, TUE).label == "No paid month"
        p.status = CANCELLED
        assert passes.pass_state(p, s, TUE).label == "Cancelled"


# --- Renewals -------------------------------------------------------------------

class TestRenew:
    def test_renewing_while_active_starts_after_the_current_month(self, clock):
        p = sell()
        clock.at(date(2027, 2, 1))
        per = passes.renew(p.number, "R2", by="manager")
        assert (per.start, per.end, per.kind) == ("2027-02-05", "2027-03-04", RENEWAL)
        assert (per.price, per.hst, per.total, per.pos_receipt) == (5999, 780, 6779, "R2")

    def test_renewing_after_it_lapsed_starts_today(self, clock):
        p = sell()
        clock.at(date(2027, 2, 10))
        per = passes.renew(p.number, "R2", by="manager")
        assert (per.start, per.end) == ("2027-02-10", "2027-03-09")

    def test_only_one_month_queued(self, clock):
        p = sell()
        passes.renew(p.number, "R2", by="manager")
        with pytest.raises(passes.PassError, match="already renewed"):
            passes.renew(p.number, "R3", by="manager")
        assert "already renewed" in passes.renewal_view(passes.get_pass(p.number))["blocked"]

    def test_unused_visits_dont_carry_over(self, clock):
        p = sell()
        visit(p.number)
        passes.renew(p.number, "R2", by="manager")
        clock.at(date(2027, 2, 5))
        st = passes.pass_state(passes.get_pass(p.number), passes.load_settings(), date(2027, 2, 5))
        assert (st.current.kind, st.visits_left) == (RENEWAL, 2)

    def test_cancelled_pass_cant_renew(self, clock):
        p = sell()
        passes.cancel_pass(p.number, "Moved", by="manager")
        with pytest.raises(passes.PassError, match="cancelled"):
            passes.renew(p.number, "R2", by="manager")

    def test_receipt_required(self, clock):
        p = sell()
        with pytest.raises(passes.FormError) as e:
            passes.renew(p.number, "", by="manager")
        assert set(e.value.errors) == {"pos_receipt"}

    def test_cap_applies_only_to_a_lapsed_pass(self, clock):
        s = passes.load_settings()
        s.household_cap = 2
        passes.save_settings(s)
        a = sell()                                      # Jan 5 - Feb 4
        clock.at(date(2027, 1, 20))
        b = sell()                                      # Jan 20 - Feb 19
        with pytest.raises(passes.CapReached):
            sell()
        # a lapsed after Feb 4, which freed a place; c takes it.
        clock.at(date(2027, 2, 6))
        c = sell()
        with pytest.raises(passes.CapReached):
            passes.renew(a.number, "R3", by="manager")  # a rejoins as a new household
        assert passes.renewal_view(passes.get_pass(a.number))["blocked"].startswith("All 2")
        # b and c are active today: their renewals go through at the cap.
        passes.renew(b.number, "R4", by="manager")
        passes.renew(c.number, "R5", by="manager")
        assert passes.active_households(passes.load_book(), date(2027, 2, 6)) == 2

    def test_sales_window_applies(self, clock):
        p = sell()
        s = passes.load_settings()
        s.sales_end = "2027-01-31"
        passes.save_settings(s)
        clock.at(date(2027, 2, 1))
        with pytest.raises(passes.SalesClosed):
            passes.renew(p.number, "R2", by="manager")

    def test_renewal_view(self, clock):
        p = sell()
        visit(p.number)
        v = passes.renewal_view(passes.get_pass(p.number))
        assert (v["start"], v["end"], v["extends"], v["total_text"]) == (
            "2027-02-05", "2027-03-04", True, "$67.79")
        assert "1 unused visit" in v["unused_note"] and v["blocked"] == ""


# --- Visits -----------------------------------------------------------------------

class TestRedeem:
    def test_two_visits_then_blocked(self, clock):
        p = sell()
        r1 = visit(p.number, lane="12", staff="Sam")
        assert r1.ok and (r1.visit.number, r1.visit.credits, r1.visit.lane) == (1, 0, "12")
        assert r1.visit.adult_name == "Jane Doe" and r1.visit.time == "18:00"
        clock.plus(1)
        r2 = visit(p.number, intercard_receipt="IC-88")
        assert r2.ok and (r2.visit.number, r2.visit.credits, r2.visit.intercard_receipt,
                          r2.visit.credits_pending) == (2, 40, "IC-88", False)
        clock.plus(1)
        with pytest.raises(passes.VisitBlocked) as e:
            visit(p.number)
        assert e.value.code == passes.BLOCK_USED_UP and "both visits" in str(e.value)
        view = passes.pass_view(passes.get_pass(p.number))
        assert (view["visits_left"], view["can_redeem"]) == (0, False)

    def test_one_visit_a_day(self, clock):
        p = sell()
        visit(p.number)
        with pytest.raises(passes.VisitBlocked) as e:
            visit(p.number)
        assert e.value.code == passes.BLOCK_TODAY

    def test_blocked_when_expired_cancelled_or_not_started(self, clock):
        p = sell()
        clock.at(date(2027, 2, 5))
        with pytest.raises(passes.VisitBlocked, match="expired on Feb 4, 2027") as e:
            visit(p.number)
        assert e.value.code == passes.BLOCK_NO_PERIOD
        q = sell()
        passes.cancel_pass(q.number, "Moved", by="manager")
        with pytest.raises(passes.VisitBlocked) as e:
            visit(q.number)
        assert e.value.code == passes.BLOCK_CANCELLED
        # Only a future month: the current one refunded at a cancel, then reinstated.
        clock.at(TUE)
        r = sell()
        nxt = passes.renew(r.number, "R9", by="manager")
        cur = r.periods[0]
        passes.cancel_pass(r.number, "Paid twice", [cur.id], by="manager")
        passes.reinstate_pass(r.number, by="manager")
        with pytest.raises(passes.VisitBlocked, match="starts Feb 5, 2027"):
            visit(r.number)
        assert nxt.status == PAID

    def test_field_errors(self, clock):
        p = sell()
        r = passes.redeem(p.number, {"adult": "1", "bowlers": "7", "time": "25:00"})
        assert not r.ok and set(r.errors) == {"adult", "bowlers", "time"}
        assert "1 to 6 bowlers" in r.errors["bowlers"] and "$5.00" in r.errors["bowlers"]
        r = passes.redeem(p.number, {"adult": "0", "bowlers": "0"})
        assert set(r.errors) == {"bowlers"}
        assert passes.get_pass(p.number).visits == []

    def test_second_adult_can_come(self, clock):
        p = sell([JANE, JOHN])
        r = passes.redeem(p.number, {"adult": "1", "bowlers": "3"})
        assert r.visit.adult == 1 and r.visit.adult_name == "John Doe"

    def test_time_defaults_to_now_and_can_be_typed(self, clock):
        p = sell()
        clock.at(TUE, "17:42")
        assert visit(p.number, time="").visit.time == "17:42"
        clock.plus(1)
        assert visit(p.number, time="16:15", intercard_receipt="I").visit.time == "16:15"


class TestWarnings:
    def test_weekday_warning_needs_ticking_and_a_reason(self, clock, data_dir):
        p = sell()
        clock.at(FRI, "18:00")
        r = visit(p.number)
        assert not r.ok and r.needs_override and r.errors == {}
        assert [w["code"] for w in r.warnings] == [OVERRIDE_WEEKDAY]
        assert "Monday to Thursday" in r.warnings[0]["message"] and "Friday" in r.warnings[0]["message"]
        r = visit(p.number, override_weekday="on")
        assert not r.ok and set(r.errors) == {"override_reason"}
        r = visit(p.number, override_reason="Owner said yes")
        assert not r.ok and set(r.errors) == {"overrides"}
        r = visit(p.number, override_weekday="on", override_reason="Owner said yes")
        assert r.ok and r.visit.overrides == [OVERRIDE_WEEKDAY]
        assert r.visit.override_reason == "Owner said yes"
        entry = [e for e in audit_lines(data_dir) if e["action"] == "pass_visit"][-1]
        assert entry["overrides"] == [OVERRIDE_WEEKDAY]
        assert entry["override_reason"] == "Owner said yes" and entry["actor"] == "kiosk"

    def test_after_last_start(self, clock):
        p = sell()
        assert visit(p.number, time="19:00").ok              # the last start itself is fine
        clock.plus(1)
        r = visit(p.number, time="19:15", intercard_receipt="I")
        assert [w["code"] for w in r.warnings] == [OVERRIDE_LATE] and "7:00 PM" in r.warnings[0]["message"]
        r = visit(p.number, time="19:15", intercard_receipt="I",
                  overrides=[OVERRIDE_LATE], override_reason="Lane ran late")
        assert r.ok and r.visit.overrides == [OVERRIDE_LATE]

    def test_exclusion_and_two_warnings_together(self, clock):
        p = sell()
        passes.add_exclusion("2027-01-08", "2027-01-10", "Winter break")
        clock.at(FRI, "19:30")
        r = visit(p.number)
        assert [w["code"] for w in r.warnings] == [OVERRIDE_WEEKDAY, OVERRIDE_LATE,
                                                   OVERRIDE_EXCLUDED]
        assert "Winter break" in r.warnings[2]["message"]
        r = visit(p.number, override_weekday="on", override_after_last_start="on",
                  override_reason="Booked by the owner")
        assert set(r.errors) == {"overrides"}
        r = visit(p.number, override_weekday="1", override_after_last_start="1",
                  override_excluded="1", override_reason="Booked by the owner")
        assert r.ok and r.visit.overrides == [OVERRIDE_WEEKDAY, OVERRIDE_LATE, OVERRIDE_EXCLUDED]

    def test_hard_blocks_cant_be_overridden(self, clock):
        p = sell()
        visit(p.number)
        with pytest.raises(passes.VisitBlocked):
            visit(p.number, override_weekday="on", override_reason="please")

    def test_no_warnings_means_no_override_stored(self, clock):
        p = sell()
        r = visit(p.number, override_weekday="on", override_reason="just in case")
        assert r.ok and r.visit.overrides == [] and r.visit.override_reason == ""


class TestBonusCredits:
    def test_pending_then_recorded(self, clock, data_dir):
        p = sell()
        visit(p.number)
        clock.plus(1)
        r = visit(p.number)
        assert set(r.errors) == {"intercard_receipt"} and r.bonus
        r = visit(p.number, credits_not_loaded="on")
        assert r.ok and (r.visit.credits, r.visit.credits_pending) == (40, True)
        view = passes.pass_view(passes.get_pass(p.number))
        assert view["pending_credits"][0]["message"] == ("40 credits pending — record the "
                                                         "Intercard receipt")
        assert passes.home_view()["pending_credits"][0]["number"] == p.number
        with pytest.raises(passes.FormError):
            passes.record_credits(p.number, r.visit.id, " ")
        v = passes.record_credits(p.number, r.visit.id, "IC-9")
        assert (v.credits_pending, v.intercard_receipt) == (False, "IC-9") and v.credits_recorded_at
        with pytest.raises(passes.PassError, match="already recorded"):
            passes.record_credits(p.number, r.visit.id, "IC-10")
        assert passes.pass_view(passes.get_pass(p.number))["pending_credits"] == []
        assert any(e["action"] == "pass_credits_recorded" for e in audit_lines(data_dir))

    def test_loaded_once_per_period_even_after_a_void(self, clock):
        p = sell()
        visit(p.number)
        clock.plus(1)
        v2 = visit(p.number, intercard_receipt="IC-1").visit
        passes.void_visit(p.number, v2.id, "Wrong family", by="manager")
        clock.plus(1)
        r = visit(p.number)
        assert r.ok and (r.visit.number, r.visit.credits, r.bonus) == (2, 0, False)
        assert "already loaded" in r.note

    def test_pending_credits_voided_go_to_the_next_visit_two(self, clock):
        p = sell()
        visit(p.number)
        clock.plus(1)
        v2 = visit(p.number, credits_not_loaded="on").visit
        passes.void_visit(p.number, v2.id, "Wrong family", by="manager")
        assert passes.pass_view(passes.get_pass(p.number))["pending_credits"] == []
        clock.plus(1)
        r = visit(p.number, intercard_receipt="IC-2")
        assert r.ok and (r.visit.number, r.visit.credits) == (2, 40)

    def test_voiding_visit_one_renumbers_and_no_second_bonus(self, clock):
        p = sell()
        v1 = visit(p.number).visit
        clock.plus(1)
        v2 = visit(p.number, intercard_receipt="IC-1").visit
        passes.void_visit(p.number, v1.id, "Tested the screen", by="manager")
        assert passes.visit_by_id(passes.get_pass(p.number), v2.id).number == 1
        clock.plus(1)
        r = visit(p.number)
        assert r.ok and (r.visit.number, r.visit.credits) == (2, 0)

    def test_credits_still_pending_on_a_renumbered_visit_are_not_called_loaded(self, clock):
        # Visit 2's credits weren't loaded yet; voiding visit 1 makes it
        # visit 1. The new visit 2 gets no second bonus, and the note says
        # the credits are still to load (not "already loaded").
        p = sell()
        v1 = visit(p.number).visit
        clock.plus(1)
        visit(p.number, credits_not_loaded="on")
        passes.void_visit(p.number, v1.id, "Tested the screen", by="manager")
        clock.plus(1)
        note = passes.redeem_view(passes.get_pass(p.number))["bonus_note"]
        assert "still to load" in note and "already loaded" not in note and "Jan 6, 2027" in note
        r = visit(p.number)
        assert r.ok and (r.visit.number, r.visit.credits) == (2, 0) and "still to load" in r.note
        assert len(passes.pass_view(passes.get_pass(p.number))["pending_credits"]) == 1

    def test_next_month_gets_the_bonus_again(self, clock):
        p = sell()
        visit(p.number)
        clock.plus(1)
        visit(p.number, intercard_receipt="IC-1")
        passes.renew(p.number, "R2", by="manager")
        clock.at(date(2027, 2, 8))
        visit(p.number)
        clock.plus(1)
        r = visit(p.number, intercard_receipt="IC-2")
        assert r.visit.credits == 40 and r.visit.period_id != passes.get_pass(p.number).periods[0].id

    def test_pass_page_says_the_next_visit_is_the_bonus_visit(self, clock):
        p = sell()
        assert passes.pass_view(passes.get_pass(p.number))["next_visit_bonus"] == ""
        visit(p.number)
        # Visited today: no visit can be recorded, so nothing to say yet.
        assert passes.pass_view(passes.get_pass(p.number))["next_visit_bonus"] == ""
        clock.plus(1)
        msg = passes.pass_view(passes.get_pass(p.number))["next_visit_bonus"]
        assert "visit 2 of 2" in msg and "load 40 arcade credits" in msg and "Intercard" in msg
        v2 = visit(p.number, intercard_receipt="IC-1").visit
        passes.void_visit(p.number, v2.id, "Wrong family", by="manager")
        clock.plus(1)
        # Visit 2 is due again, but its credits were already loaded this month.
        view = passes.pass_view(passes.get_pass(p.number))
        assert view["can_redeem"] and view["next_visit_bonus"] == ""

    def test_redeem_view_says_whether_this_visit_gets_the_bonus(self, clock):
        p = sell()
        rv = passes.redeem_view(passes.get_pass(p.number))
        assert (rv["visit_number"], rv["bonus"], rv["blocked"], rv["max_bowlers"]) == (1, False, "", 6)
        assert rv["default_time"] == "18:00" and rv["extra_price"] == "$5.00"
        visit(p.number)
        clock.plus(1)
        rv = passes.redeem_view(passes.get_pass(p.number))
        assert (rv["visit_number"], rv["bonus"], rv["visit_label"]) == (2, True, "Visit 2 of 2")


class TestVoid:
    def test_void_needs_a_reason_and_frees_the_visit(self, clock, data_dir):
        p = sell()
        v = visit(p.number).visit
        with pytest.raises(passes.FormError) as e:
            passes.void_visit(p.number, v.id, "  ", by="manager")
        assert set(e.value.errors) == {"reason"}
        passes.void_visit(p.number, v.id, "Recorded on the wrong pass", by="manager")
        view = passes.pass_view(passes.get_pass(p.number))
        assert view["visits_left"] == 2 and view["visits"][0]["voided"] is True
        assert view["visits"][0]["void_reason"] == "Recorded on the wrong pass"
        assert visit(p.number).ok                           # the day is free again
        with pytest.raises(passes.PassError, match="already voided"):
            passes.void_visit(p.number, v.id, "again", by="manager")
        with pytest.raises(passes.NotFound):
            passes.void_visit(p.number, "nope", "x", by="manager")
        entry = [e for e in audit_lines(data_dir) if e["action"] == "pass_visit_voided"][0]
        assert entry["actor"] == "manager" and entry["pass_number"] == p.number


# --- Edit, cancel, reinstate --------------------------------------------------------

class TestEditCancel:
    def test_edit_logs_field_names_only(self, clock, data_dir):
        p = sell()
        passes.edit_pass(p.number, [{**JANE, "phone": "705-555-9999"}, JOHN], "VIP", COUNTER,
                         by="admin")
        p = passes.get_pass(p.number)
        assert p.adults[0].phone == "705-555-9999" and len(p.adults) == 2 and p.notes == "VIP"
        entry = [e for e in audit_lines(data_dir) if e["action"] == "pass_edited"][0]
        assert entry["fields"] == ["adult1.phone", "adult2", "notes"]
        assert "9999" not in json.dumps(entry)

    def test_edit_validates(self, clock):
        p = sell()
        with pytest.raises(passes.FormError) as e:
            passes.edit_pass(p.number, [{**JANE, "phone": ""}], "", AUTO, by="admin")
        assert set(e.value.errors) == {"adult1_phone", "renewal_mode"}

    def test_cancel_with_refund_then_reinstate(self, clock, data_dir):
        p = sell()
        queued = passes.renew(p.number, "R2", by="manager")
        with pytest.raises(passes.FormError):
            passes.cancel_pass(p.number, "", by="manager")
        cur = p.periods[0]
        passes.cancel_pass(p.number, "Moving away", [queued.id], by="manager")
        p = passes.get_pass(p.number)
        assert p.status == CANCELLED and p.cancel_reason == "Moving away"
        assert [x.status for x in p.periods] == [PAID, REFUNDED]
        assert p.periods[1].refund_reason == "Moving away" and p.periods[1].refunded_at
        assert passes.pass_view(p)["status"] == "Cancelled"
        assert passes.pass_view(p, signed_in=True)["refundable"] == []
        with pytest.raises(passes.PassError, match="already cancelled"):
            passes.cancel_pass(p.number, "again", by="manager")
        passes.reinstate_pass(p.number, by="manager")
        p = passes.get_pass(p.number)
        assert p.status == "active" and [x.status for x in p.periods] == [PAID, REFUNDED]
        assert passes.pass_state(p, passes.load_settings(), TUE).current.id == cur.id
        with pytest.raises(passes.PassError, match="isn't cancelled"):
            passes.reinstate_pass(p.number, by="manager")
        actions = [e["action"] for e in audit_lines(data_dir)]
        assert "pass_cancelled" in actions and "pass_reinstated" in actions

    def test_only_months_not_ended_can_be_refunded(self, clock):
        p = sell()
        old = p.periods[0]
        clock.at(date(2027, 2, 10))
        passes.renew(p.number, "R2", by="manager")
        with pytest.raises(passes.PassError, match="hasn't ended"):
            passes.cancel_pass(p.number, "x", [old.id], by="manager")
        assert [x.id for x in passes.refundable_periods(passes.get_pass(p.number),
                                                        date(2027, 2, 10))] != [old.id]


# --- Search ---------------------------------------------------------------------------

class TestSearch:
    @pytest.fixture
    def twelve(self, clock):
        no_cap()
        made = [sell([{**JANE, "first_name": f"Kid{i}", "last_name": "Smith",
                       "phone": f"705-555-{i:04d}"}]) for i in range(1, 12)]
        made.append(sell([JANE, JOHN]))
        return made

    @pytest.mark.parametrize("q", ["12", "fbp12", "FBP-0012", "fbp-12", " FBP 0012 ", "#12"])
    def test_number_is_tolerant(self, twelve, q):
        out = passes.search(q)
        assert out["exact"] == "FBP-0012"
        assert out["results"][0]["number"] == "FBP-0012"

    def test_wrong_prefix_doesnt_match(self, twelve):
        assert passes.search("XY12")["exact"] is None

    def test_name(self, twelve):
        out = passes.search("jane doe")
        assert [r["number"] for r in out["results"]] == ["FBP-0012"] and out["exact"] is None
        out = passes.search("JOHN")
        assert [r["number"] for r in out["results"]] == ["FBP-0012"]
        assert out["results"][0]["matched"] == ["name"]
        assert len(passes.search("smith")["results"]) == 11
        assert passes.search("j")["results"] == []          # too short to search names

    def test_phone_matches_but_is_never_shown(self, twelve):
        out = passes.search("555-0007")
        assert [r["number"] for r in out["results"]] == ["FBP-0007"]
        assert out["results"][0]["matched_labels"] == ["Phone"]
        assert out["exact"] is None
        assert "555" not in json.dumps(out["results"])
        # Under 4 digits there's no phone search ("012" is only pass 12).
        assert [(r["number"], r["matched"]) for r in passes.search("012")["results"]] == [
            ("FBP-0012", ["number"])]

    def test_digits_match_number_and_phone(self, twelve):
        # Signed in: 4+ digits anywhere in a phone.
        out = passes.search("0123", signed_in=True)  # no pass 123; the end of Jane's phone
        assert [r["number"] for r in out["results"]] == ["FBP-0012"]
        assert out["results"][0]["matched"] == ["phone"] and out["exact"] is None
        out = passes.search("0011", signed_in=True)  # pass 11 by number, and phone ...-0011
        assert out["results"][0]["number"] == "FBP-0011"
        assert out["results"][0]["matched"] == ["number", "phone"]
        assert out["exact"] == "FBP-0011"   # only that one pass matched
        # Without a sign-in those are pass numbers only.
        assert passes.search("0123")["results"] == []
        out = passes.search("0011")
        assert [(r["number"], r["matched"]) for r in out["results"]] == [("FBP-0011", ["number"])]

    def test_digits_number_and_someone_elses_phone(self, clock):
        no_cap()
        sell([{**JANE, "phone": "705-555-0003"}])          # FBP-0001, phone ends 0003
        sell()
        sell()                                               # FBP-0003
        out = passes.search("0003", signed_in=True)
        assert [r["number"] for r in out["results"]] == ["FBP-0003", "FBP-0001"]
        assert out["exact"] is None                          # two passes matched: list them
        assert passes.search("0003")["exact"] == "FBP-0003"  # no sign-in: the number only

    @pytest.mark.parametrize("q", ["7055550123", "(705) 555-0123", "1-705-555-0123",
                                   "+1 705 555 0123", "555-0123", "5550123", "55550123"])
    def test_whole_phone_or_its_last_7_digits_without_a_sign_in(self, twelve, q):
        out = passes.search(q)
        assert [(r["number"], r["matched"]) for r in out["results"]] == [("FBP-0012", ["phone"])]

    @pytest.mark.parametrize("q", ["7055", "0555", "5550", "50123", "550123", "705555",
                                   "705-555", "7055550", "70555501", "705555012", "6055550123"])
    def test_part_of_a_phone_finds_nothing_without_a_sign_in(self, twelve, q):
        """Someone at the counter can't work out a family's number a digit
        at a time from which searches find them."""
        assert [r for r in passes.search(q)["results"] if "phone" in r["matched"]] == []

    def test_part_of_a_phone_with_a_sign_in(self, twelve):
        for q in ("7055", "5550123", "550123"):
            found = passes.search(q, signed_in=True)["results"]
            assert "FBP-0012" in [r["number"] for r in found if "phone" in r["matched"]], q
        assert passes.phone_query_matches("705", "705-555-0123", True) is False   # 4+ digits
        assert passes.phone_query_matches("7055550123", "", False) is False

    def test_blank_and_no_match(self, clock):
        assert passes.search("  ")["results"] == []
        assert passes.search("nobody")["results"] == []


# --- Report, exports ------------------------------------------------------------------

class TestReport:
    def test_pilot_report(self, clock):
        a = sell()                                              # Tue Jan 5
        visit(a.number)
        clock.at(date(2027, 1, 6))
        b = sell([{**JANE, "first_name": "Bea"}])
        clock.at(date(2027, 1, 7))
        visit(a.number, bowlers="6", intercard_receipt="IC1")   # 2 extra bowlers
        clock.at(FRI)
        visit(b.number, override_weekday="on", override_reason="Owner ok")
        clock.at(date(2027, 2, 3))
        passes.renew(a.number, "R3", by="manager")             # a's next month starts Feb 5
        clock.at(date(2027, 2, 20))                             # b lapsed after Feb 5
        rep = passes.report()
        assert [m["key"] for m in rep["months"]] == ["2027-02", "2027-01"]
        feb, jan = (m["figures"] for m in rep["months"])
        assert rep["months"][0]["partial"] and not rep["months"][1]["partial"]
        assert rep["months"][1]["label"] == "January 2027"
        assert (jan["active_max"], jan["active_end"], jan["new_passes"], jan["renewals"]) == (2, 2, 2, 0)
        assert (jan["visits"], jan["lane_hours"], jan["override_visits"]) == (3, 3, 1)
        assert (jan["credits_loaded"], jan["extra_bowlers"], jan["extra_revenue"]) == (40, 2, 1000)
        assert (jan["revenue"], jan["hst"], jan["net_revenue"]) == (11998, 1560, 11998)
        assert jan["revenue_per_lane_hour"] == 3999               # 119.98 / 3
        assert (feb["renewals"], feb["revenue"], feb["active_max"], feb["active_end"]) == (1, 5999, 2, 1)
        assert (feb["ended"], feb["renewed"], feb["two_visits"]) == (2, 1, 1)
        assert feb["revenue_per_lane_hour"] is None
        rows = {r["key"]: r for r in rep["rows"]}
        assert rows["renewal_rate"]["cells"] == ["50% (1 of 2)", "–"]
        assert rows["second_visit_rate"]["cells"] == ["50% (1 of 2)", "–"]
        assert rows["revenue"]["cells"] == ["$59.99", "$119.98"]
        assert rows["revenue"]["total"] == "$179.97"
        assert rows["revenue_per_lane_hour"]["cells"] == ["–", "$39.99"]
        assert rep["totals"]["active_end"] == 1 and rep["cap_text"] == "1 of 50"
        assert "POS" in rep["note"]

    def test_credits_loaded_on_a_voided_visit_still_count(self, clock):
        p = sell()
        q = sell([{**JANE, "first_name": "Bea"}])
        visit(p.number)                                             # Tue Jan 5
        clock.plus(1)
        v2 = visit(p.number, intercard_receipt="IC-1").visit       # 40 credits loaded
        passes.void_visit(p.number, v2.id, "Wrong family", by="manager")
        clock.plus(1)
        r = visit(p.number)
        assert r.ok and r.visit.credits == 0 and "already loaded" in r.note
        clock.at(date(2027, 1, 11))                                 # Monday
        visit(q.number)
        clock.plus(1)
        v = visit(q.number, credits_not_loaded="on").visit        # pending, then voided
        passes.void_visit(q.number, v.id, "Mistake", by="manager")
        jan = passes.report()["months"][0]["figures"]
        assert jan["credits_loaded"] == 40                          # on the card once
        assert (jan["visits"], jan["lane_hours"]) == (3, 3)         # voided visits don't count

    def test_refunds_by_month(self, clock):
        p = sell()
        clock.at(date(2027, 1, 20))
        passes.cancel_pass(p.number, "Refund", [p.periods[0].id], by="manager")
        jan = passes.report()["months"][0]["figures"]
        assert (jan["revenue"], jan["refunds"], jan["refunds_total"], jan["net_revenue"]) == (
            5999, 5999, 6779, 0)
        assert jan["active_max"] == 1 and jan["active_end"] == 0

    def test_empty_report(self, clock):
        rep = passes.report()
        assert rep["months"] == [] and rep["totals"]["visits"] == 0


class TestCsv:
    def test_formula_guard(self):
        assert [passes.csv_safe(x) for x in ("=1+1", "+1", "-2", "@SUM", "\tx", "ok", 5, None)] == [
            "'=1+1", "'+1", "'-2", "'@SUM", "'\tx", "ok", "5", ""]

    def test_exports(self, clock):
        p = sell([{**JANE, "first_name": "=HYPERLINK(\"x\")"}], notes="+call back")
        visit(p.number, staff="@sam")
        rows = list(csv.reader(io.StringIO(passes.passes_csv())))
        head, row = rows[0], dict(zip(rows[0], rows[1]))
        assert row["Adult 1 first name"] == "'=HYPERLINK(\"x\")" and row["Notes"] == "'+call back"
        assert row["Adult 1 phone"] == "705-555-0123" and row["Visits left"] == "1"
        assert head[0] == "Pass number"
        vrow = dict(zip(*list(csv.reader(io.StringIO(passes.visits_csv())))[:2]))
        assert vrow["Staff"] == "'@sam" and vrow["Extra charge (before HST)"] == "0.00"
        brow = dict(zip(*list(csv.reader(io.StringIO(passes.billing_csv())))[:2]))
        assert (brow["Price (before HST)"], brow["HST"], brow["Total"], brow["POS receipt"]) == (
            "59.99", "7.80", "67.79", "R100")
        assert set(passes.EXPORTS) == {"passes.csv", "visits.csv", "billing.csv"}


# --- Exclusions and settings ------------------------------------------------------------

class TestExclusions:
    def test_add_and_remove(self, clock, data_dir):
        x = passes.add_exclusion("2027-03-15", "2027-03-19", "March break")
        one = passes.add_exclusion(date(2027, 2, 1), "", "Staff party")
        s = passes.load_settings()
        assert [(e.start, e.end) for e in s.exclusions] == [("2027-02-01", "2027-02-01"),
                                                           ("2027-03-15", "2027-03-19")]
        assert passes.excluded_on(s, date(2027, 3, 19)).id == x.id
        assert passes.excluded_on(s, date(2027, 3, 20)) is None
        passes.remove_exclusion(one.id)
        assert [e.id for e in passes.load_settings().exclusions] == [x.id]
        with pytest.raises(passes.NotFound):
            passes.remove_exclusion(one.id)
        rows = passes.exclusion_rows(passes.load_settings(), TUE)
        assert rows[0]["dates"] == "Mar 15 – Mar 19, 2027" and rows[0]["past"] is False

    def test_bad_exclusions(self, clock):
        with pytest.raises(passes.FormError) as e:
            passes.add_exclusion("2027-03-19", "2027-03-15", "")
        assert set(e.value.errors) == {"end", "label"}
        with pytest.raises(passes.FormError) as e:
            passes.add_exclusion("March", "", "x")
        assert set(e.value.errors) == {"start"}

    def test_ontario_public_holidays(self, clock):
        passes.add_exclusion("2027-12-20", "2028-01-02", "Christmas break")
        added = passes.add_public_holidays(2027)
        labels = [x.label for x in added]
        assert "Family Day" in labels and "Good Friday" in labels
        assert "Christmas Day" not in labels and "Boxing Day" not in labels   # already covered
        assert len(added) == 7
        assert passes.add_public_holidays(2027) == []

    def test_slip_for_expired_and_cancelled_passes(self, clock):
        p = sell()
        slip = passes.slip_view(passes.get_pass(p.number))
        assert (slip["period_label"], slip["visits_label"]) == (
            "Membership month", "Visits left this month")
        clock.at(date(2027, 2, 10))                    # its month ended Feb 4
        slip = passes.slip_view(passes.get_pass(p.number))
        assert slip["status"] == "Expired Feb 4, 2027"
        assert (slip["period_label"], slip["period"]) == (
            "Last membership month", "Jan 5 – Feb 4, 2027")
        assert (slip["visits_label"], slip["visits_left"]) == ("Visits left", 0)
        # Cancelled with this month refunded but the renewal still paid.
        clock.at(TUE)
        q = sell([JANE, JOHN])
        passes.add_exclusion("2027-02-15", "2027-02-15", "Family Day")
        renewal = passes.renew(q.number, "R2", by="manager")
        passes.cancel_pass(q.number, "Moved", [q.periods[0].id], by="manager")
        slip = passes.slip_view(passes.get_pass(q.number))
        assert slip["status"] == "Cancelled" and slip["visits_left"] == 0
        assert slip["period"] == passes.period_text(renewal) and slip["queued"] == ""
        assert slip["exclusions"] == []
        # Not cancelled, only a later month paid: that month's visits.
        passes.reinstate_pass(q.number, by="manager")
        slip = passes.slip_view(passes.get_pass(q.number))
        assert (slip["period_label"], slip["visits_label"], slip["visits_left"]) == (
            "Next membership month", "Visits in that month", 2)
        assert [x["label"] for x in slip["exclusions"]] == ["Family Day"]

    def test_slip_lists_rules_and_exclusions_in_the_month(self, clock):
        p = sell([JANE, JOHN])
        passes.add_exclusion("2027-01-18", "2027-01-18", "Staff training")
        passes.add_exclusion("2027-06-01", "2027-06-01", "Later")
        slip = passes.slip_view(passes.get_pass(p.number))
        assert slip["names"] == ["Jane Doe", "John Doe"] and slip["number"] == "FBP-0001"
        assert slip["period"] == "Jan 5 – Feb 4, 2027" and slip["visits_left"] == 2
        assert [x["label"] for x in slip["exclusions"]] == ["Staff training"]
        text = " ".join(slip["rules"])
        assert "Monday to Thursday" in text and "7:00 PM" in text and "$5.00" in text
        assert "One visit per day" in text and "registered adults" in text
        assert "555" not in json.dumps(slip)


class TestSettings:
    def test_defaults(self, data_dir):
        s = passes.load_settings()
        assert s == default_settings()
        assert (s.product_name, s.number_prefix, s.price, s.hst_rate_bp) == (
            "Family Bowl Pass", "FBP-", 5999, 1300)
        assert (s.visits_per_period, s.bowlers_included, s.max_extra_bowlers,
                s.extra_bowler_price) == (2, 4, 2, 500)
        assert (s.bonus_credits, s.bonus_on_visit, s.allowed_weekdays, s.last_start) == (
            40, 2, [0, 1, 2, 3], "19:00")
        assert (s.household_cap, s.sales_start, s.sales_end, s.exclusions, s.expiring_days) == (
            50, None, None, [], 7)

    def test_form_round_trip(self, clock):
        form = passes.settings_form()
        assert (form["price"], form["hst_rate"], form["household_cap"]) == ("59.99", "13", "50")
        assert form["holiday_years"] == [2027, 2028]
        new, errors = passes.settings_from_form(form, passes.load_settings())
        assert errors == {} and new == passes.load_settings()

    def test_form_changes_and_audit(self, clock, data_dir):
        form = {**passes.settings_form(), "price": "64.99", "hst_rate": "13.5",
                "household_cap": "", "allowed_weekdays": None, "weekday_0": "on",
                "weekday_2": "on", "sales_start": "2027-01-01", "sales_end": "2027-03-31"}
        s = passes.update_settings(form, by="admin")
        assert (s.price, s.hst_rate_bp, s.household_cap, s.allowed_weekdays) == (
            6499, 1350, None, [0, 2])
        assert passes.load_settings() == s
        entry = [e for e in audit_lines(data_dir) if e["action"] == "pass_settings_saved"][0]
        assert set(entry["changed"]) == {"price", "hst_rate_bp", "household_cap",
                                         "allowed_weekdays", "sales_start", "sales_end"}

    def test_form_errors(self, clock):
        form = {**passes.settings_form(), "price": "", "hst_rate": "abc", "last_start": "7pm",
                "allowed_weekdays": [], "bonus_on_visit": "3", "sales_start": "2027-03-01",
                "sales_end": "2027-02-01", "number_prefix": "FBP1", "household_cap": "0",
                "product_name": " "}
        with pytest.raises(passes.FormError) as e:
            passes.update_settings(form)
        assert set(e.value.errors) == {"price", "hst_rate", "last_start", "allowed_weekdays",
                                       "bonus_on_visit", "sales_end", "number_prefix",
                                       "household_cap", "product_name"}
        assert passes.load_settings() == default_settings()

    @pytest.mark.parametrize("typed", ["\u00b2", "\u2460", "\u0662", "1\u00b2", "9" * 5000, "1.5",
                                       "-1", "+2"])
    def test_numbers_are_plain_digits(self, clock, typed):
        """"²".isdigit() is True but int() refuses it: an error, not a crash."""
        new, errors = passes.settings_from_form(
            {**passes.settings_form(), "visits_per_period": typed, "household_cap": typed},
            passes.load_settings())
        assert errors["visits_per_period"] == "Enter a whole number"
        assert errors["household_cap"] == "Enter a whole number"

    def test_allowed_weekdays_as_text(self, clock):
        new, errors = passes.settings_from_form(
            {**passes.settings_form(), "allowed_weekdays": "0,1,2,3,4"}, passes.load_settings())
        assert errors == {} and new.allowed_weekdays == [0, 1, 2, 3, 4]


# --- Billing framework ------------------------------------------------------------------

class FakeProvider(BillingProvider):
    id = "fakepay"
    label = "Fake processor"
    automatic = True

    def __init__(self, ok=True, boom=False):
        self.ok, self.boom, self.calls = ok, boom, []

    def charge(self, pass_, period):
        self.calls.append((pass_.number, period.start, period.total))
        if self.boom:
            raise RuntimeError("network down")
        if not self.ok:
            return ChargeResult(ok=False, message="Card declined")
        return ChargeResult(ok=True, provider_ref=f"ch_{len(self.calls)}")


@pytest.fixture
def fake_provider():
    made = []

    def install(**kw):
        p = FakeProvider(**kw)
        pass_billing.register(p)
        made.append(p)
        return p
    yield install
    pass_billing.unregister(FakeProvider.id)


class TestBilling:
    def test_only_the_counter_provider_now(self):
        assert [p.id for p in pass_billing.providers()] == ["counter"]
        assert pass_billing.automatic_available() is False
        assert pass_billing.provider_label("counter") == "Paid at the counter (POS)"
        assert pass_billing.provider_label("gone") == "gone"
        res = pass_billing.get_provider("counter").charge(None, None)
        assert res.ok is False

    def test_next_billing_date_and_due_to_renew(self, clock):
        no_cap()
        a = sell()                                              # ends Feb 4
        clock.at(date(2027, 1, 10))
        b = sell()                                              # ends Feb 9
        c = sell()
        passes.renew(c.number, "R", by="manager")              # queued: not due
        d_ = sell()
        passes.cancel_pass(d_.number, "x", by="manager")
        book = passes.load_book()
        get = lambda n: passes.find_pass(book, n)               # noqa: E731
        assert pass_billing.next_billing_date(get(a.number)) == date(2027, 2, 5)
        assert pass_billing.next_billing_date(get(c.number)) == date(2027, 3, 10)
        assert pass_billing.next_billing_date(get(d_.number)) is None
        due = pass_billing.due_to_renew(book.passes, date(2027, 2, 1), 8)   # to Feb 9
        assert [p.number for p in due] == [a.number, b.number]
        due = pass_billing.due_to_renew(book.passes, date(2027, 2, 1), 7)   # to Feb 8
        assert [p.number for p in due] == [a.number]
        assert pass_billing.due_to_renew(book.passes, date(2027, 2, 1), 2) == []

    def test_expiring_view(self, clock):
        a = sell()
        clock.at(date(2027, 1, 20))
        b = sell()
        clock.at(date(2027, 2, 1))
        out = passes.expiring_view()
        assert [r["number"] for r in out["due"]] == [a.number]
        assert out["due"][0]["contacts"][0]["phone"] == "705-555-0123"
        assert (out["due"][0]["days_left"], out["due"][0]["unused_visits"]) == (3, 2)
        clock.at(date(2027, 2, 15))                     # b ends Feb 19
        out = passes.expiring_view()
        assert [r["number"] for r in out["lapsed"]] == [a.number]
        assert [r["number"] for r in out["due"]] == [b.number]
        assert out["lapsed"][0]["days_since"] == 11
        clock.at(date(2027, 3, 8))                      # a ended 32 days ago: off the list
        assert [r["number"] for r in passes.expiring_view()["lapsed"]] == [b.number]

    def test_no_automatic_provider_does_nothing(self, clock):
        p = sell()
        assert pass_billing.run_automatic_renewals(date(2027, 2, 5)) == []
        assert len(passes.get_pass(p.number).periods) == 1

    def test_automatic_renewal_with_a_fake_provider(self, clock, data_dir, fake_provider):
        prov = fake_provider()
        assert pass_billing.automatic_available() is True
        auto = sell(renewal_mode=AUTO)
        counter = sell()
        assert pass_billing.run_automatic_renewals(date(2027, 2, 4)) == []   # not due yet
        out = pass_billing.run_automatic_renewals(date(2027, 2, 5))
        assert [(r["number"], r["ok"]) for r in out] == [(auto.number, True)]
        assert prov.calls == [(auto.number, "2027-02-05", 6779)]
        per = passes.get_pass(auto.number).periods[-1]
        assert (per.start, per.kind, per.provider, per.provider_ref, per.sold_by, per.pos_receipt) == (
            "2027-02-05", RENEWAL, "fakepay", "ch_1", "auto", "")
        assert len(passes.get_pass(counter.number).periods) == 1
        assert pass_billing.run_automatic_renewals(date(2027, 2, 5)) == []   # done for the month
        entry = [e for e in audit_lines(data_dir) if e["action"] == "pass_renewed"][-1]
        assert (entry["actor"], entry["provider"]) == ("auto", "fakepay")
        assert passes.billing_rows(passes.get_pass(auto.number))[0]["provider_label"] == "Fake processor"

    def test_late_run_starts_today_and_long_lapse_is_left(self, clock, fake_provider):
        fake_provider()
        p = sell(renewal_mode=AUTO)
        out = pass_billing.run_automatic_renewals(date(2027, 2, 8))
        assert out[0]["ok"] and passes.get_pass(p.number).periods[-1].start == "2027-02-08"
        q = sell(renewal_mode=AUTO)                           # due Feb 5, run Feb 20
        assert pass_billing.run_automatic_renewals(date(2027, 2, 20)) == []
        assert len(passes.get_pass(q.number).periods) == 1

    def test_cap_applies_to_a_lapsed_auto_pass_and_nothing_is_charged(self, clock, data_dir,
                                                                       fake_provider):
        prov = fake_provider()
        s = passes.load_settings()
        s.household_cap = 2
        passes.save_settings(s)
        a = sell(renewal_mode=AUTO)                     # Jan 5 - Feb 4
        clock.at(date(2027, 1, 20))
        sell()                                          # Jan 20 - Feb 19
        clock.at(date(2027, 2, 7))                      # a has lapsed: its place is free...
        sell()                                          # ...and a new household takes it
        with pytest.raises(passes.CapReached):          # as at the counter
            passes.renew(a.number, "R9", by="manager")
        out = pass_billing.run_automatic_renewals(date(2027, 2, 7))
        assert [(r["number"], r["ok"]) for r in out] == [(a.number, False)]
        assert "All 2 passes are taken" in out[0]["message"]
        assert prov.calls == []                         # nobody charged
        assert len(passes.get_pass(a.number).periods) == 1
        assert passes.active_households(passes.load_book(), date(2027, 2, 7)) == 2
        entry = [e for e in audit_lines(data_dir) if e["action"] == "pass_auto_renewal_failed"][-1]
        assert entry["pass_number"] == a.number and "All 2 passes" in entry["message"]

    def test_the_last_place_goes_to_one_auto_pass_only(self, clock, fake_provider):
        prov = fake_provider()
        s = passes.load_settings()
        s.household_cap = 2
        passes.save_settings(s)
        a, b = sell(renewal_mode=AUTO), sell(renewal_mode=AUTO)   # both end Feb 4
        clock.at(date(2027, 2, 5))
        sell()                                    # a new household before the run: 1 of 2
        out = pass_billing.run_automatic_renewals(date(2027, 2, 5))
        assert [(r["number"], r["ok"]) for r in out] == [(a.number, True), (b.number, False)]
        assert [c[0] for c in prov.calls] == [a.number]           # b isn't charged
        assert passes.active_households(passes.load_book(), date(2027, 2, 5)) == 2

    def test_declined_and_failing_charges(self, clock, data_dir, fake_provider):
        fake_provider(ok=False)
        p = sell(renewal_mode=AUTO)
        out = pass_billing.run_automatic_renewals(date(2027, 2, 5))
        assert out == [{"number": p.number, "ok": False, "message": "Card declined",
                        "period_id": ""}]
        assert len(passes.get_pass(p.number).periods) == 1
        fake_provider(boom=True)
        out = pass_billing.run_automatic_renewals(date(2027, 2, 5))
        assert out[0]["ok"] is False and "network down" in out[0]["message"]
        assert sum(e["action"] == "pass_auto_renewal_failed" for e in audit_lines(data_dir)) == 2

    def test_cancelled_auto_pass_not_charged(self, clock, fake_provider):
        prov = fake_provider()
        p = sell(renewal_mode=AUTO)
        passes.cancel_pass(p.number, "Done", by="manager")
        assert pass_billing.run_automatic_renewals(date(2027, 2, 5)) == []
        assert prov.calls == []


# --- Pages' views and privacy -------------------------------------------------------------

class TestViewsAndPrivacy:
    def test_pass_view_without_login_has_no_contact_details(self, clock):
        p = sell([JANE, JOHN], notes="Call after 5")
        visit(p.number)
        view = passes.pass_view(passes.get_pass(p.number))
        text = json.dumps(view)
        for secret in ("555", "jane@example.com", "P3A", "Call after 5"):
            assert secret not in text
        assert view["adults"] == [{"index": 0, "name": "Jane Doe"}, {"index": 1, "name": "John Doe"}]
        assert (view["status"], view["visits_left"], view["current"]["dates"]) == (
            "Active", 1, "Jan 5 – Feb 4, 2027")
        assert view["billing"] == [] and view["contacts"] == []

    def test_pass_view_signed_in(self, clock):
        p = sell([JANE, JOHN], notes="Call after 5")
        view = passes.pass_view(passes.get_pass(p.number), signed_in=True)
        assert view["contacts"][0]["phone"] == "705-555-0123" and view["notes"] == "Call after 5"
        assert view["billing"][0]["total"] == "$67.79" and view["billing"][0]["pos_receipt"] == "R100"
        assert view["can_renew"] and view["next_billing_date"] == "Feb 5, 2027"
        assert [r["id"] for r in view["refundable"]] == [p.periods[0].id]
        assert view["renewal_mode_label"] == "Renews at the counter"

    def test_audit_log_never_has_contact_details(self, clock, data_dir):
        p = sell([JANE, {**JOHN, "phone": "416-555-7777", "email": "john@example.org",
                         "postal_code": "M5V 2T6"}])
        visit(p.number)
        passes.edit_pass(p.number, [{**JANE, "email": "new@example.com"}], "", COUNTER,
                         by="manager")
        passes.cancel_pass(p.number, "Moved", by="manager")
        log = (data_dir / "audit.log").read_text("utf-8")
        for secret in ("555", "example", "P3A", "M5V", "7777"):
            assert secret not in log
        assert p.number in log

    def test_home_and_today(self, clock):
        p = sell()
        visit(p.number, time="17:30")
        home = passes.home_view()
        assert (home["cap_text"], home["active"], home["full"], home["sales_block"]) == (
            "1 of 50", 1, False, "")
        assert [(r["number"], r["time_text"]) for r in home["visits_today"]] == [(p.number, "5:30 PM")]

    def test_sale_and_edit_views(self, clock):
        v = passes.sale_view()
        assert (v["price_text"], v["hst_text"], v["total_text"], v["period"]) == (
            "$59.99", "$7.80", "$67.79", "Jan 5 – Feb 4, 2027")
        assert v["auto_available"] is False and v["auto_unavailable"] == passes.AUTO_UNAVAILABLE
        assert [m["disabled"] for m in v["renewal_modes"]] == [False, True]
        p = sell()
        ev = passes.edit_view(passes.get_pass(p.number))
        assert ev["form"]["adult1_first_name"] == "Jane" and ev["form"]["renewal_mode"] == COUNTER

    def test_get_pass(self, clock):
        p = sell()
        assert passes.get_pass("fbp-0001").id == p.id
        with pytest.raises(passes.NotFound):
            passes.get_pass("FBP-0099")


# --- Files: paths, the data README, the daily backup --------------------------------------

class TestFiles:
    def test_paths(self, data_dir):
        assert paths.passes_dir() == data_dir / "passes"
        assert paths.passes_settings_file() == data_dir / "passes" / "settings.json"
        assert paths.passes_file() == data_dir / "passes" / "passes.json"

    def test_data_readme_describes_passes(self, data_dir):
        datainfo.ensure_data_readme()
        text = (data_dir / "README.md").read_text("utf-8")
        assert "### passes/" in text and "passes/passes.json" in text

    def test_daily_backup_includes_passes(self, data_dir, clock, tmp_path, monkeypatch):
        monkeypatch.setattr("tempfile.gettempdir", lambda: str(tmp_path / "temp"))
        monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "local"))
        sell()
        passes.save_settings(passes.load_settings())
        backup.ensure_daily_backup()
        for root in backup.backup_roots():
            snap = root / f"backup-{date.today().isoformat()}"
            saved = json.loads((snap / "passes" / "passes.json").read_text("utf-8"))
            assert saved["passes"][0]["number"] == "FBP-0001"
            assert (snap / "passes" / "settings.json").exists()
