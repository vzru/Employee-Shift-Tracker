"""
The Cash tab's storage and rules (app/cash.py): snapshots, the float
prefill, typed forms, finalize / reopen and the edit log, moving sheets,
the daily summary, history and settings.
"""

from __future__ import annotations

import csv
import io
import json
from datetime import date, datetime

import pytest

from app import cash, cash_calc as cc
from app.cash_models import (
    ENTERED, FINAL, FROM_DEFAULT, FROM_FLOAT_SHEET, NOT_IN_POS, PAYMENT, USED_DEPOSIT,
)

D = date(2026, 12, 4)


@pytest.fixture(autouse=True)
def _examples(cash_examples):
    """Every test here starts from the settings its numbers assume."""


def example_a_form(**over) -> dict:
    """Example A from the spec, as typed into the count page. There's no
    separate credit card: the spec's credit $610.50 is in the Interac total.
    The booking deposit is one for today with nothing in its envelope: a
    payment, with no cash in the drawer for it."""
    form = {
        "float_source": "default",
        "counts": {"b100": "2", "b50": "4", "b20": "7", "b10": "3", "b5": "4",
                   "c2": "3", "c1": "5", "c025": "12", "c010": "10", "c005": "0"},
        "line_items": [
            {"id": "l1", "category_id": "drop", "amount": "250", "note": "", "time": "21:00"},
            {"id": "l2", "category_id": "drop", "amount": "150.00", "note": "", "time": "23:30"},
            {"id": "l3", "category_id": "tips", "amount": "$45", "note": "Sam", "time": "01:10"},
        ],
        "pos_cash": "850", "pos_grand_total": "$2,825.50",
        "tenders": {
            "interac": {"pos": "1850.50", "actual": "1850.5"},
            "gift": {"pos": "25", "items": [{"id": "g1", "ref": "#1043", "amount": "25"}]},
            "booking": {"pos": "100", "items": [
                {"id": "k1", "ref": "Smith party", "amount": "100", "paid_by": "missing"}]},
        },
        "counted_by": "Jane D.", "second_person": "", "notes": "",
    }
    form.update(over)
    return form


class TestSettings:
    def test_seeded_defaults(self, data_dir):
        (data_dir / "cash" / "settings.json").unlink()      # as on first run
        s = cash.load_settings()
        assert [d.name for d in s.drawers] == ["Bowling", "Bar 1", "Bar 2"]   # Bowling goes live first
        assert {d.default_float for d in s.drawers} == {30000}
        assert [(t.name, t.itemized, t.per_terminal, t.in_deposit, t.paid_by) for t in s.tenders] == [
            ("Interac", False, True, False, False), ("Cheques", True, False, True, False),
            ("Gift certificates used", True, False, False, False),
            ("Deposits for today", True, False, False, True),
            ("Deposits for another day", True, False, False, True),
            ("Gift certificates sold", True, False, False, True)]
        assert [t.role for t in s.tenders] == [
            PAYMENT, PAYMENT, PAYMENT, USED_DEPOSIT, NOT_IN_POS, NOT_IN_POS]
        assert [d.terminals for d in s.drawers] == [
            ["Terminal 1", "Terminal 2"], ["Terminal 1"], ["Terminal 1"]]
        assert [d.extra_cashiers for d in s.drawers] == [True, False, False]   # Bowling only
        assert [(c.name, c.type) for c in s.categories] == [
            ("Cash drop to safe", cc.TO_SAFE), ("Tip payout", cc.SPENT),
            ("Paid-out / petty cash", cc.SPENT), ("Other cash out", cc.SPENT),
            ("Change added from safe", cc.CASH_IN)]
        rolls = {d.label: d.value for d in s.denominations if d.kind == "roll"}
        assert rolls == {"$2 roll": 5000, "$1 roll": 2500, "25¢ roll": 1000,
                         "10¢ roll": 500, "5¢ roll": 200}
        assert (s.tolerance, s.mis_tender_threshold, s.day_cutoff) == (0, 100, "06:00")
        assert s.pos_cash_net_of_paid_outs is False
        assert s.keep_records is False          # only a calculator for now

    def test_business_today_uses_cutoff(self, data_dir):
        s = cash.load_settings()
        assert cash.business_today(s, datetime(2026, 12, 5, 1, 30)) == date(2026, 12, 4)
        s.day_cutoff = "01:00"
        assert cash.business_today(s, datetime(2026, 12, 5, 1, 30)) == date(2026, 12, 5)

    def test_form_round_trip(self, data_dir):
        current = cash.load_settings()
        new, errors = cash.settings_from_form(cash.settings_form(current), current)
        assert errors == {}
        assert new == current

    def test_validation(self, data_dir):
        current = cash.load_settings()
        form = cash.settings_form(current)
        form["tolerance"] = "1.234"
        form["day_cutoff"] = "25:00"
        form["drawers"][2]["name"] = "bar 1"
        form["denominations"][0]["value"] = "0"
        form["categories"][0]["type"] = "NOPE"
        new, errors = cash.settings_from_form(form, current)
        assert new is None
        assert set(errors) == {"tolerance", "day_cutoff", "drawers.2.name",
                               "denominations.0.value", "categories.0.type"}

    def test_terminals_and_tender_flags(self, data_dir):
        current = cash.load_settings()
        form = cash.settings_form(current)
        assert form["drawers"][0]["terminals"] == "Terminal 1, Terminal 2, Terminal 3"
        form["drawers"][0]["terminals"] = " Front desk ,, Snack bar, "
        form["drawers"][1]["terminals"] = ""
        form["tenders"][1]["per_terminal"] = False
        new, errors = cash.settings_from_form(form, current)
        assert errors == {}
        assert new.drawers[0].terminals == ["Front desk", "Snack bar"]
        assert new.drawers[1].terminals == []
        form["drawers"][0]["terminals"] = "Front desk, front DESK"
        form["drawers"][2]["terminals"] = ", ".join(f"T{i}" for i in range(11))
        form["tenders"][1]["per_terminal"] = True      # Cheques are itemized
        new, errors = cash.settings_from_form(form, current)
        assert new is None
        assert errors == {"drawers.0.terminals": "Two terminals have the same name",
                          "drawers.2.terminals": "At most 10 terminals",
                          "tenders.1.per_terminal": "Itemized or per terminal, not both"}

    def test_cash_or_card_needs_itemized_rows(self, data_dir):
        current = cash.load_settings()
        form = cash.settings_form(current)
        assert [t["paid_by"] for t in form["tenders"]] == [False, False, False, True, True, True]
        form["tenders"][0]["paid_by"] = True        # Interac isn't itemized
        new, errors = cash.settings_from_form(form, current)
        assert new is None
        assert errors == {"tenders.0.paid_by": "Only itemized rows can say how they were paid"}

    def test_roles(self, data_dir):
        current = cash.load_settings()
        form = cash.settings_form(current)
        form["tenders"][1]["role"] = "nonsense"
        form["tenders"][4]["paid_by"] = False       # these always say how they were paid
        form["tenders"][5]["paid_by"] = False
        new, errors = cash.settings_from_form(form, current)
        assert errors == {} and new == current
        form["tenders"][0]["role"] = NOT_IN_POS     # Interac isn't itemized
        new, errors = cash.settings_from_form(form, current)
        assert new is None and errors == {"tenders.0.role": "Only itemized types can be this"}

    def old_settings(self, data_dir, edit=lambda tenders: None) -> None:
        """Settings as they were saved before payment types had roles."""
        raw = cash.default_settings().model_dump()
        raw["tenders"] = raw["tenders"][:4]
        raw["tenders"][2]["name"] = "Gift certificates"
        raw["tenders"][3]["name"] = "Booking deposits"
        for t in raw["tenders"]:
            del t["role"]
        edit(raw["tenders"])
        (data_dir / "cash" / "settings.json").write_text(json.dumps(raw), encoding="utf-8")

    def test_older_settings_get_the_new_lists(self, data_dir):
        self.old_settings(data_dir)
        s = cash.load_settings()
        assert s.tenders == cash.default_settings().tenders
        cash.save_settings(s)
        assert cash.load_settings() == s            # upgraded once

    def test_the_first_names_are_brought_up_to_date(self, data_dir):
        raw = cash.default_settings().model_dump()
        raw["tenders"][3]["name"] = "Booking deposits used today"
        raw["tenders"][4]["name"] = "Party deposits"
        (data_dir / "cash" / "settings.json").write_text(json.dumps(raw), encoding="utf-8")
        assert [t.name for t in cash.load_settings().tenders[3:5]] == [
            "Deposits for today", "Party deposits"]

    def test_older_settings_keep_what_was_changed(self, data_dir):
        def edit(tenders):
            tenders[2]["active"] = False
            tenders[3]["name"] = "Party deposits"
        self.old_settings(data_dir, edit)
        assert [(t.name, t.role, t.active) for t in cash.load_settings().tenders][2:] == [
            ("Gift certificates used", PAYMENT, False), ("Party deposits", USED_DEPOSIT, True),
            ("Deposits for another day", NOT_IN_POS, True),
            ("Gift certificates sold", NOT_IN_POS, False)]

    def test_certificates_sold_are_no_longer_in_the_pos_total(self, data_dir):
        """They were first saved with a role of their own, "sold"."""
        raw = cash.default_settings().model_dump()
        raw["tenders"][5].update(role="sold", paid_by=False, name="Certificates out", active=False)
        (data_dir / "cash" / "settings.json").write_text(json.dumps(raw), encoding="utf-8")
        t = cash.load_settings().tenders[5]
        assert (t.role, t.paid_by, t.name, t.active) == (NOT_IN_POS, True, "Certificates out", False)

    def test_saved_rows_are_kept_inactive_not_deleted(self, data_dir):
        current = cash.load_settings()
        form = cash.settings_form(current)
        form["drawers"] = form["drawers"][:2]
        form["drawers"].append({"id": "", "name": "Patio", "default_float": "150",
                                "default_mix": {"b20": "5", "c2": "x"}, "active": True})
        new, errors = cash.settings_from_form(form, current)
        assert "drawers.2.mix.c2" in errors
        form["drawers"][2]["default_mix"] = {"b20": "5", "b10": "0"}
        new, errors = cash.settings_from_form(form, current)
        assert errors == {}
        names = [(d.name, d.active) for d in new.drawers]
        assert names == [("Bowling", True), ("Bar 1", True), ("Patio", True), ("Bar 2", False)]
        assert new.drawers[2].default_float == 15000
        assert new.drawers[2].default_mix == {"b20": 5}


class TestCountSheet:
    def test_example_a_from_typed_form(self, data_dir):
        sheet, errors = cash.save_count(D, "bar1", example_a_form(), 0)
        assert errors == {}
        r = cash.count_result(sheet)
        assert (r.counted_cash, r.expected_cash, r.cash_variance) == (60500, 60500, 0)
        assert (r.pos_check, r.grand_variance) == (0, 0)
        assert (r.bank_deposit, r.change_fund_return) == (80500, 20000)
        assert r.warnings == ()
        view = cash.count_view(sheet)
        assert view["summary"]["bank_deposit"] == "$805.00"
        assert view["summary"]["cash_status"] == "Balanced"
        assert view["lines"]["b20"] == "$140.00"
        assert view["line_totals"][cc.TO_SAFE] == "$400.00"

    def test_file_keeps_cents(self, data_dir):
        cash.save_count(D, "bar1", example_a_form(), 0)
        raw = json.loads((data_dir / "cash" / "2026" / "2026-12-04.json").read_text("utf-8"))
        sheet = raw["counts"]["bar1"]
        assert sheet["pos_grand_total"] == 282550
        assert sheet["tenders"]["interac"]["actual"] == 185050
        assert sheet["counts"]["c025"] == 12
        assert "c005" not in sheet["counts"]     # zeros aren't stored

    def test_bad_field_keeps_last_good_value(self, data_dir):
        sheet, _ = cash.save_count(D, "bar1", example_a_form(), 0)
        sheet, errors = cash.save_count(D, "bar1", example_a_form(pos_cash="850.555"), sheet.rev)
        assert errors == {"pos_cash": "Use at most 2 decimal places"}
        assert sheet.pos_cash == 85000
        form = example_a_form()
        form["line_items"][0]["amount"] = "-5"
        form["line_items"][1]["time"] = "9pm"
        form["counts"]["b5"] = "1.5"
        sheet, errors = cash.save_count(D, "bar1", form, sheet.rev)
        assert set(errors) == {"line.l1.amount", "line.l2.time", "counts.b5"}
        assert sheet.line_items[0].amount == 25000
        assert sheet.line_items[1].time == "23:30"
        assert sheet.counts["b5"] == 4

    def test_stale_window_is_refused(self, data_dir):
        sheet, _ = cash.save_count(D, "bar1", example_a_form(), 0)
        cash.save_count(D, "bar1", example_a_form(notes="newer"), sheet.rev)
        with pytest.raises(cash.Conflict):
            cash.save_count(D, "bar1", example_a_form(notes="older"), sheet.rev)
        with pytest.raises(cash.Conflict):      # a second "new" page for the same drawer
            cash.save_count(D, "bar1", example_a_form(), 0)

    def test_inactive_drawer_gets_no_new_sheets(self, data_dir):
        cash.save_count(D, "bar2", example_a_form(), 0)
        s = cash.load_settings()
        cash.drawer_by_id(s, "bar2").active = False
        cash.save_settings(s)
        with pytest.raises(cash.CashError):
            cash.save_count(date(2026, 12, 5), "bar2", example_a_form(), 0)
        # The old one is still there and still editable.
        old = cash.get_count(D, "bar2")
        cash.save_count(D, "bar2", example_a_form(notes="x"), old.rev)

    def test_settings_changes_never_alter_saved_sheets(self, data_dir):
        sheet, _ = cash.save_count(D, "bar1", example_a_form(), 0)
        before = cash.count_view(sheet)
        s = cash.load_settings()
        s.tenders[0].name = "Debit"
        s.tenders[0].includes_tips = True
        cash.drawer_by_id(s, "bar1").name = "Main bar"
        cash.drawer_by_id(s, "bar1").default_float = 30000
        s.tolerance = 500
        s.pos_cash_net_of_paid_outs = True
        s.denominations[0].value = 1
        cash.save_settings(s)
        again = cash.get_count(D, "bar1")
        assert cash.count_view(again) == before
        assert again.snapshot.drawer_name == "Bar 1"
        assert again.snapshot.tenders[0].name == "Interac"


class TestFloatPrefill:
    def test_default_then_float_sheet_then_entered(self, data_dir):
        sheet, _ = cash.save_count(D, "bar1", {"float_source": "default"}, 0)
        assert (sheet.float_amount, sheet.float_source) == (20000, FROM_DEFAULT)

        cash.save_float(D, "bar1", {"counts": {"b20": "5", "c2": "10"}}, 0)
        sheet = cash.get_count(D, "bar1")
        assert (sheet.float_amount, sheet.float_source) == (12000, FROM_FLOAT_SHEET)

        sheet, _ = cash.save_count(D, "bar1", {"float_source": ENTERED, "float": "195.50"}, sheet.rev)
        assert (sheet.float_amount, sheet.float_source) == (19550, ENTERED)
        fs = cash.load_day(D).floats["bar1"]
        cash.save_float(D, "bar1", {"counts": {"b20": "10"}}, fs.rev)
        assert cash.get_count(D, "bar1").float_amount == 19550     # typed value stays

        sheet, _ = cash.save_count(D, "bar1", {"float_source": "auto"}, cash.get_count(D, "bar1").rev)
        assert (sheet.float_amount, sheet.float_source) == (20000, FROM_FLOAT_SHEET)

    def test_final_sheet_doesnt_follow_float_sheet(self, data_dir):
        cash.save_float(D, "bar1", {"counts": {"b20": "10"}}, 0)
        sheet, errors = cash.finalize_count(D, "bar1", example_a_form(float_source="float_sheet"), 0)
        assert sheet.status == FINAL and sheet.float_amount == 20000
        fs = cash.load_day(D).floats["bar1"]
        cash.save_float(D, "bar1", {"counts": {"b20": "9"}}, fs.rev)
        assert cash.get_count(D, "bar1").float_amount == 20000

    def test_float_sheet_result(self, data_dir):
        fs, errors = cash.save_float(D, "bar1", {"counts": {"b20": "2", "b10": "5", "b5": "10",
                                                           "c2": "10", "c1": "15", "r025": "2"},
                                                "built_by": "Sam K."}, 0)
        view = cash.float_view(fs)
        assert (view["total"], view["difference"], view["warn"]) == ("$195.00", "-$5.00", True)
        assert "Sam K." in cash.name_suggestions()


class TestFinalizeAndReopen:
    def test_needs_counted_by(self, data_dir):
        sheet, errors = cash.finalize_count(D, "bar1", example_a_form(counted_by=""), 0)
        assert errors == {"counted_by": "Enter who counted the drawer"}
        assert sheet.status != FINAL

    def test_not_with_errors(self, data_dir):
        sheet, errors = cash.finalize_count(D, "bar1", example_a_form(pos_cash="abc"), 0)
        assert "pos_cash" in errors
        assert cash.get_count(D, "bar1").status != FINAL

    def test_final_is_locked_and_summary_stored(self, data_dir):
        sheet, errors = cash.finalize_count(D, "bar1", example_a_form(), 0)
        assert errors == {} and sheet.status == FINAL
        assert sheet.summary["bank_deposit"] == 80500
        assert sheet.summary["grand_variance"] == 0
        with pytest.raises(cash.Locked):
            cash.save_count(D, "bar1", example_a_form(notes="sneaky"), sheet.rev)
        with pytest.raises(cash.Locked):
            cash.move_count(D, "bar1", date(2026, 12, 5))
        assert cash.get_count(D, "bar1").notes == ""

    def test_reopen_needs_reason_and_logs_changes(self, data_dir):
        sheet, _ = cash.finalize_count(D, "bar1", example_a_form(), 0)
        with pytest.raises(cash.CashError):
            cash.reopen_count(D, "bar1", "  ", "manager")
        sheet = cash.reopen_count(D, "bar1", "Found a drop slip", "manager")
        assert sheet.status != FINAL and sheet.reopen_reason == "Found a drop slip"

        # Typing 8, 86, 860 into POS cash (a save per keystroke) is one log
        # line, $850.00 -> $860.00, not three.
        rev = sheet.rev
        for typed in ("8", "86", "860"):
            sheet, _ = cash.save_count(D, "bar1", example_a_form(pos_cash=typed), rev, "manager")
            rev = sheet.rev
        form = example_a_form(pos_cash="860")
        form["line_items"].append({"id": "l4", "category_id": "drop", "amount": "20",
                                   "note": "slip", "time": "02:00"})
        sheet, _ = cash.save_count(D, "bar1", form, rev, "manager")
        sheet, errors = cash.finalize_count(D, "bar1", form, sheet.rev, "manager")
        assert errors == {} and sheet.status == FINAL

        kinds = [(e.kind, e.field, e.old, e.new, e.reason) for e in sheet.log]
        assert kinds == [
            ("finalized", "Finalized", "", "", ""),
            ("reopened", "Reopened", "", "", "Found a drop slip"),
            ("change", "POS cash total", "$850.00", "$860.00", "Found a drop slip"),
            ("change", "Cash line item added", "", "Cash drop to safe, $20.00, 02:00, slip",
             "Found a drop slip"),
            ("finalized", "Finalized", "", "", "Found a drop slip"),
        ]
        assert sheet.reopen_reason == ""
        assert sheet.log[2].by == "manager"

    def test_typing_back_to_the_old_value_drops_the_line(self, data_dir):
        sheet, _ = cash.finalize_count(D, "bar1", example_a_form(), 0)
        sheet = cash.reopen_count(D, "bar1", "check", "admin")
        sheet, _ = cash.save_count(D, "bar1", example_a_form(pos_cash="85"), sheet.rev)
        sheet, _ = cash.save_count(D, "bar1", example_a_form(pos_cash="850"), sheet.rev)
        assert [e.kind for e in sheet.log] == ["finalized", "reopened"]

    def test_cant_reopen_a_draft(self, data_dir):
        cash.save_count(D, "bar1", example_a_form(), 0)
        with pytest.raises(cash.CashError):
            cash.reopen_count(D, "bar1", "why", "admin")


class TestMove:
    def test_move_count(self, data_dir):
        cash.save_count(D, "bar1", example_a_form(), 0)
        moved = cash.move_count(D, "bar1", date(2026, 12, 3))
        assert moved.business_date == "2026-12-03"
        assert cash.get_count(D, "bar1") is None
        assert not (data_dir / "cash" / "2026" / "2026-12-04.json").exists()
        assert cash.get_count(date(2026, 12, 3), "bar1").pos_cash == 85000

    def test_move_onto_an_existing_sheet_is_refused(self, data_dir):
        cash.save_count(D, "bar1", example_a_form(), 0)
        cash.save_count(date(2026, 12, 3), "bar1", example_a_form(), 0)
        with pytest.raises(cash.CashError, match="already has a count sheet"):
            cash.move_count(D, "bar1", date(2026, 12, 3))

    def test_save_after_move_from_old_page_is_refused(self, data_dir):
        sheet, _ = cash.save_count(D, "bar1", example_a_form(), 0)
        cash.move_count(D, "bar1", date(2026, 12, 3))
        with pytest.raises(cash.Conflict):
            cash.save_count(D, "bar1", example_a_form(), sheet.rev)

    def test_move_float(self, data_dir):
        cash.save_float(D, "bar1", {"counts": {"b20": "10"}}, 0)
        cash.move_float(D, "bar1", date(2026, 12, 5))
        assert "bar1" in cash.load_day(date(2026, 12, 5)).floats


class TestSummaryAndHistory:
    @pytest.fixture
    def night(self, data_dir):
        cash.finalize_count(D, "bar1", example_a_form(), 0)
        b = {"float_source": "default", "counts": {"b100": "2", "b50": "4", "b20": "4"},
             "pos_cash": "300", "pos_grand_total": "800",
             "tenders": {"interac": {"pos": "500", "actual": "520"}}, "counted_by": "Lee"}
        cash.save_count(D, "bar2", b, 0)
        cash.save_float(D, "bowling", {"counts": {"b20": "10"}, "built_by": "Sam K."}, 0)

    def test_daily_summary(self, night):
        s = cash.daily_summary(D)
        assert [c["name"] for c in s["columns"]] == ["Bowling", "Bar 1", "Bar 2"]
        assert s["bank_deposit"] == "$1,085.00"       # 805.00 + 280.00
        assert s["drafts"] == ["Bar 2"]
        assert s["missing"] == ["Bowling"]
        cash_rows = dict((r["label"], r) for r in s["sections"][0][1])
        assert cash_rows["Cash over/short"]["cells_text"] == ["", "$0.00", "-$20.00"]
        assert cash_rows["Cash over/short"]["total_text"] == "-$20.00"
        assert cash_rows["Float"]["cells_text"][0] == ""
        interac = dict(s["sections"])["Interac"]
        assert interac[2]["cells_text"] == ["", "$0.00", "+$20.00"]
        assert any("wrong payment type" in w for _, w in s["warnings"])

    def test_history_filters(self, night):
        rows = cash.history(date(2026, 12, 1), date(2026, 12, 31))
        assert [(r["drawer"], r["sheet"]) for r in rows] == [
            ("Bowling", "Float"), ("Bar 1", "Count"), ("Bar 2", "Count")]
        assert [r["drawer"] for r in cash.history(D, D, drawer_id="bar2")] == ["Bar 2"]
        assert [r["sheet"] for r in cash.history(D, D, kind="float")] == ["Float"]
        assert cash.history(date(2026, 11, 1), date(2026, 11, 30)) == []

    def test_history_csv(self, night):
        text = cash.history_csv(cash.history(D, D))
        rows = list(csv.DictReader(io.StringIO(text)))
        assert rows[0]["Sheet"] == "Float" and rows[0]["Float sheet total"] == "200.00"
        assert rows[1]["Drawer"] == "Bar 1" and rows[1]["Bank deposit"] == "805.00"
        assert rows[2]["Cash over/short"] == "-20.00" and rows[2]["Cash status"] == "Short"

    def test_home_cards(self, night):
        cards = {c["name"]: c for c in cash.home_cards(D, cash.load_settings())}
        assert cards["Bar 1"]["count_status"] == "Final"
        assert cards["Bar 2"]["count_status"] == "Draft"
        assert cards["Bar 2"]["cash_status"] == "Short"
        assert cards["Bowling"]["count_status"] == "Not counted"
        assert cards["Bowling"]["tonight"]["total"] == "$200.00"
        assert cards["Bowling"]["tomorrow"] is None


class TestNames:
    def test_past_names_then_employees(self, data_dir, make_employee):
        make_employee("e1", "Jane", "Doe")
        make_employee("e2", "Ranveer", "Joshi", preferred_name="Rob")
        make_employee("e3", "Old", "Timer", active=False)
        cash.save_count(D, "bar1", example_a_form(counted_by="Pat Q.", second_person="Jane D."), 0)
        names = cash.name_suggestions()
        assert names == ["Pat Q.", "Jane D.", "Rob J."]


# --- Shift change counts ------------------------------------------------------

def shift_form(**over) -> dict:
    form = {"time": "15:00", "float_source": "default", "counts": {}, "line_items": [],
            "pos_cash": "", "counted_by": "Alex P.", "verified_by": "Sam K.", "notes": ""}
    form.update(over)
    return form


# A Bowling day with two handovers. Float 200.00 (the default).
#   Opening to 15:00: 300.00 cash sales, 100.00 drop -> 400.00 expected, 395.00 counted: -5.00
#   15:00 to 19:00: 200.00 cash sales, 20.00 tip payout -> 575.00 expected, 577.00: +2.00
#   19:00 to close: 300.00 cash sales, 300.00 drop -> 577.00 expected, 577.00: 0.00
# Whole day: 200 + 800 - 400 - 20 = 580.00 expected, 577.00 counted: -3.00 = -5 + 2 + 0.
SHIFT1 = dict(time="15:00", counts={"b20": "19", "b10": "1", "b5": "1"}, pos_cash="300",
              line_items=[{"id": "s1", "category_id": "drop", "amount": "100", "note": "",
                           "time": "13:00"}])
SHIFT2 = dict(time="19:00", counts={"b100": "5", "b20": "3", "b10": "1", "b5": "1", "c2": "1"},
              pos_cash="500", counted_by="Sam K.", verified_by="Lee",
              line_items=[{"id": "s2", "category_id": "tips", "amount": "20", "note": "Kim",
                           "time": "18:00"}])
CLOSE = {"float_source": "default",
         "counts": {"b100": "5", "b20": "3", "b10": "1", "b5": "1", "c2": "1"},
         "line_items": [{"id": "c1", "category_id": "drop", "amount": "300", "note": "",
                         "time": "23:00"}],
         "pos_cash": "800", "pos_grand_total": "800", "counted_by": "Lee"}


class TestShiftChanges:
    @pytest.fixture
    def at(self, monkeypatch):
        """Set the clock: at(15, 5) makes it 15:05 on business date D."""
        def set_clock(hh, mm=0):
            monkeypatch.setattr(cash, "now_local", lambda: datetime(D.year, D.month, D.day, hh, mm))
        return set_clock

    def sign(self, at, hh, form):
        at(hh)
        sh = cash.start_shift(D, "bowling")
        shifts, i, errors = cash.finalize_shift(D, "bowling", sh.id, form, sh.rev)
        assert errors == {}
        return shifts

    def two_shift_day(self, at):
        self.sign(at, 15, shift_form(**SHIFT1))
        return self.sign(at, 19, shift_form(**SHIFT2))

    def test_start_is_timed_now_and_starts_with_the_float(self, data_dir, at):
        at(15, 5)
        sh = cash.start_shift(D, "bowling")
        assert (sh.time, sh.float_amount, sh.float_source, sh.rev) == ("15:05", 20000, FROM_DEFAULT, 1)
        assert cash.start_shift(D, "bowling").id == sh.id      # still open: the same one
        raw = json.loads((data_dir / "cash" / "2026" / "2026-12-04.json").read_text("utf-8"))
        assert [s["id"] for s in raw["shifts"]["bowling"]] == [sh.id]

    def test_first_shift_float_follows_the_float_sheet(self, data_dir, at):
        at(15)
        sh = cash.start_shift(D, "bowling")
        cash.save_float(D, "bowling", {"counts": {"b20": "9"}}, 0)
        first = cash.shifts_of(cash.load_day(D), "bowling")[0]
        assert (first.float_amount, first.float_source) == (18000, FROM_FLOAT_SHEET)
        shifts, i, _ = cash.save_shift(D, "bowling", sh.id, shift_form(float_source=ENTERED,
                                                                       float="190"), first.rev)
        assert shifts[0].float_amount == 19000
        cash.save_float(D, "bowling", {"counts": {"b20": "10"}}, 1)
        assert cash.shifts_of(cash.load_day(D), "bowling")[0].float_amount == 19000

    def test_one_shift_result(self, data_dir, at):
        at(15)
        sh = cash.start_shift(D, "bowling")
        shifts, i, errors = cash.save_shift(D, "bowling", sh.id, shift_form(**SHIFT1), sh.rev)
        assert errors == {}
        view = cash.shift_view(shifts, i)["summary"]
        assert (view["start_label"], view["start_cash"]) == ("Float", "$200.00")
        assert (view["expected_cash"], view["counted_cash"]) == ("$400.00", "$395.00")
        assert (view["cash_variance"], view["cash_status"]) == ("-$5.00", "Short")
        assert cash.shift_view(shifts, i)["line_totals"][cc.TO_SAFE] == "$100.00"

    def test_sign_off_needs_a_time_and_two_different_people(self, data_dir, at):
        at(15)
        sh = cash.start_shift(D, "bowling")
        _, _, errors = cash.finalize_shift(D, "bowling", sh.id,
                                           shift_form(time="", counted_by="", verified_by=""), 1)
        assert set(errors) == {"time", "counted_by", "verified_by"}
        _, _, errors = cash.finalize_shift(D, "bowling", sh.id,
                                           shift_form(counted_by="alex  p.", verified_by="Alex P."), 2)
        assert errors == {"verified_by": "Has to be someone other than the person handing over"}
        shifts, i, errors = cash.finalize_shift(D, "bowling", sh.id, shift_form(), 3)
        assert errors == {} and shifts[i].status == FINAL
        assert shifts[i].summary["start_cash"] == 20000
        with pytest.raises(cash.Locked):
            cash.save_shift(D, "bowling", sh.id, shift_form(notes="later"), shifts[i].rev)
        assert {"Alex P.", "Sam K."} <= set(cash.name_suggestions())

    def test_two_shift_changes_and_the_close_add_up(self, data_dir, at):
        shifts = self.two_shift_day(at)
        r2 = cash.shift_result(shifts, 1)
        assert (r2.start_cash, r2.pos_cash_sales, r2.expected_cash) == (39500, 20000, 57500)
        assert (r2.cash_variance, r2.cash_status) == (200, "Over")

        sheet, errors = cash.save_count(D, "bowling", CLOSE, 0)
        assert errors == {}
        r = cash.count_result(sheet, shifts)      # the whole day, shift line items included
        assert (r.float_amount, r.to_safe, r.spent) == (20000, 40000, 2000)
        assert (r.expected_cash, r.counted_cash, r.cash_variance) == (58000, 57700, -300)
        last = cash.closing_shift_result(sheet, shifts)
        assert (last.start_cash, last.pos_cash_sales, last.cash_variance) == (57700, 30000, 0)

        segs = cash.shift_segments(sheet, shifts)
        assert [(s["label"], s["variance"], s["by"], s["second"]) for s in segs] == [
            ("Opening to 15:00", "-$5.00", "Alex P.", "Sam K."),
            ("15:00 to 19:00", "+$2.00", "Sam K.", "Lee"),
            ("19:00 to close", "$0.00", "Lee", ""),
        ]
        view = cash.count_view(sheet, shifts)
        assert [i["category"] for i in view["shift_items"]] == ["Cash drop to safe", "Tip payout"]
        assert view["line_totals"][cc.TO_SAFE] == "$400.00"

        sheet, errors = cash.finalize_count(D, "bowling", CLOSE, sheet.rev)
        assert errors == {} and sheet.summary["cash_variance"] == -300
        assert sheet.summary["last_shift"]["cash_variance"] == 0

    def test_a_second_cashier_at_the_close_still_adds_up(self, data_dir, at):
        shifts = self.two_shift_day(at)
        close = {**CLOSE, "cashiers": [{"float": "500", "counts": {"b100": "5"}}]}
        sheet, errors = cash.save_count(D, "bowling", close, 0)
        assert errors == {}
        r = cash.count_result(sheet, shifts)
        assert (r.float_amount, r.expected_cash, r.counted_cash, r.cash_variance) == (
            70000, 108000, 107700, -300)
        last = cash.closing_shift_result(sheet, shifts)     # their float joined in the last shift
        assert (last.start_cash, last.cash_variance) == (107700, 0)

    def test_later_shift_waits_and_times_stay_in_order(self, data_dir, at):
        at(15)
        first = cash.start_shift(D, "bowling")
        at(16)
        assert cash.start_shift(D, "bowling").id == first.id
        cash.finalize_shift(D, "bowling", first.id, shift_form(), first.rev)
        at(14)                          # a clock earlier than the last handover
        sh = cash.start_shift(D, "bowling")
        assert sh.time == ""
        shifts, i, errors = cash.save_shift(D, "bowling", sh.id, shift_form(time="14:30"), sh.rev)
        assert errors == {"time": "Has to be after the shift change before it (15:00)"}
        shifts, i, errors = cash.save_shift(D, "bowling", sh.id, shift_form(time="3pm"), shifts[i].rev)
        assert errors == {"time": "Use a time like 15:30"}
        # After midnight is later in the business day (cutoff 06:00).
        shifts, i, errors = cash.save_shift(D, "bowling", sh.id, shift_form(time="01:30"), shifts[i].rev)
        assert errors == {} and shifts[i].time == "01:30"

    def test_pos_total_going_down_warns(self, data_dir, at):
        self.sign(at, 15, shift_form(**SHIFT1))
        at(19)
        sh = cash.start_shift(D, "bowling")
        shifts, i, _ = cash.save_shift(D, "bowling", sh.id, shift_form(time="19:00", pos_cash="250"), sh.rev)
        assert cash.shift_view(shifts, i)["summary"]["warnings"] == [cc.POS_CASH_DOWN_WARNING]

    def test_closing_count_waits_for_the_shift_change(self, data_dir, at):
        at(15)
        cash.start_shift(D, "bowling")
        sheet, errors = cash.finalize_count(D, "bowling", CLOSE, 0)
        assert errors["_finalize"].startswith("Sign off the shift change count at 15:00 first")
        assert sheet.status != FINAL

    def test_no_shift_change_after_the_close(self, data_dir, at):
        cash.finalize_count(D, "bowling", CLOSE, 0)
        at(15)
        with pytest.raises(cash.CashError, match="is final"):
            cash.start_shift(D, "bowling")

    def test_closing_float_is_the_first_shift_changes(self, data_dir, at):
        cash.save_count(D, "bowling", dict(CLOSE, float_source=ENTERED, float="250"), 0)
        at(15)
        sh = cash.start_shift(D, "bowling")
        assert (sh.float_amount, sh.float_source) == (25000, ENTERED)
        sheet = cash.get_count(D, "bowling")
        sheet, _ = cash.save_count(D, "bowling", dict(CLOSE, float_source=ENTERED, float="300"), sheet.rev)
        assert sheet.float_amount == 25000             # typed on the count sheet: ignored
        cash.save_shift(D, "bowling", sh.id, shift_form(float_source=ENTERED, float="210"), sh.rev)
        assert cash.get_count(D, "bowling").float_amount == 21000
        view = cash.count_view(cash.get_count(D, "bowling"), cash.shifts_of(cash.load_day(D), "bowling"))
        assert view["float_locked"] and view["float_source_label"] == "From the 15:00 shift change count"

    def test_delete_only_a_never_signed_off_draft(self, data_dir, at):
        at(15)
        sh = cash.start_shift(D, "bowling")
        cash.delete_shift(D, "bowling", sh.id)
        assert cash.load_day(D).shifts == {}
        assert not (data_dir / "cash" / "2026" / "2026-12-04.json").exists()
        shifts = self.sign(at, 15, shift_form())
        with pytest.raises(cash.CashError, match="never signed off"):
            cash.delete_shift(D, "bowling", shifts[0].id)
        cash.reopen_shift(D, "bowling", shifts[0].id, "Recount", "manager")
        with pytest.raises(cash.CashError, match="never signed off"):
            cash.delete_shift(D, "bowling", shifts[0].id)
        with pytest.raises(cash.Conflict):
            cash.delete_shift(D, "bowling", "nope")

    def test_reopen_rules_and_edit_log(self, data_dir, at):
        shifts = self.two_shift_day(at)
        first, second = shifts
        with pytest.raises(cash.CashError, match="Reopen that one first"):
            cash.reopen_shift(D, "bowling", first.id, "Recount", "manager")
        with pytest.raises(cash.CashError, match="Enter why"):
            cash.reopen_shift(D, "bowling", second.id, " ", "manager")
        sh = cash.reopen_shift(D, "bowling", second.id, "Missed a payout", "manager")
        assert cash.shift_status(sh) == "Reopened"
        with pytest.raises(cash.CashError, match="already open"):
            cash.reopen_shift(D, "bowling", second.id, "again", "manager")
        form = shift_form(**SHIFT2)
        form["pos_cash"] = "510"
        shifts, i, _ = cash.save_shift(D, "bowling", second.id, form, sh.rev, "manager")
        shifts, i, errors = cash.finalize_shift(D, "bowling", second.id, form, shifts[i].rev, "manager")
        assert errors == {}
        log = [(e.kind, e.field, e.old, e.new, e.reason) for e in shifts[i].log]
        assert log == [
            ("finalized", "Signed off", "", "", ""),
            ("reopened", "Reopened", "", "", "Missed a payout"),
            ("change", "POS cash total so far", "$500.00", "$510.00", "Missed a payout"),
            ("finalized", "Signed off", "", "", "Missed a payout"),
        ]
        cash.finalize_count(D, "bowling", CLOSE, 0)
        with pytest.raises(cash.CashError, match="closing count for this drawer is final"):
            cash.reopen_shift(D, "bowling", second.id, "Recount", "manager")

    def test_count_sheet_stays_on_its_date(self, data_dir, at):
        cash.save_count(D, "bowling", CLOSE, 0)
        self.sign(at, 15, shift_form())
        with pytest.raises(cash.CashError, match="has to stay on this date"):
            cash.move_count(D, "bowling", date(2026, 12, 3))

    def test_summary_history_and_home(self, data_dir, at):
        self.two_shift_day(at)
        cash.save_count(D, "bowling", CLOSE, 0)
        s = cash.daily_summary(D)
        assert [(r["drawer"], r["label"], r["variance"]) for r in s["shift_rows"]] == [
            ("Bowling", "Opening to 15:00", "-$5.00"), ("Bowling", "15:00 to 19:00", "+$2.00"),
            ("Bowling", "19:00 to close", "$0.00")]
        assert s["drafts"] == ["Bowling"]
        assert [li["shift"] for li in s["line_items"]] == ["15:00", "19:00", ""]

        rows = cash.history(D, D)
        assert [(r["sheet"], r["status"]) for r in rows] == [
            ("Shift change 15:00", "Signed off"), ("Shift change 19:00", "Signed off"),
            ("Count", "Draft")]
        assert [r["sheet"] for r in cash.history(D, D, kind="shift")] == [
            "Shift change 15:00", "Shift change 19:00"]
        csv_rows = list(csv.DictReader(io.StringIO(cash.history_csv(rows))))
        assert [(r["Shift start cash"], r["Cash over/short"]) for r in csv_rows] == [
            ("200.00", "-5.00"), ("395.00", "2.00"), ("", "-3.00")]

        card = {c["name"]: c for c in cash.home_cards(D, cash.load_settings())}["Bowling"]
        assert [x["label"] for x in card["shifts"]] == ["Opening to 15:00", "15:00 to 19:00"]
        assert card["can_start_shift"] and card["open_shift"] is None
        assert card["cash_variance"] == "-$3.00"


def bowling_form(**over) -> dict:
    """A Bowling count: three Interac terminals and two cheques."""
    form = example_a_form(
        tenders={
            "interac": {"pos": "1850.50", "terminals": {
                "t1": {"actual": "1000"}, "t2": {"actual": "850.50"}, "t3": {"actual": ""}}},
            "cheque": {"pos": "120", "items": [{"id": "q1", "ref": "#204 Lee", "amount": "100"},
                                               {"id": "q2", "ref": "#88", "amount": "20"}]},
            "gift": {"pos": "25", "items": [{"id": "g1", "ref": "#1043", "amount": "25"}]},
            "booking": {"pos": "100", "items": [
                {"id": "k1", "ref": "Smith party", "amount": "100", "paid_by": "missing"}]},
        },
        pos_grand_total="2945.50")
    form.update(over)
    return form


class TestTerminalsAndCheques:
    def test_bowling_snapshots_its_terminals(self, data_dir):
        sheet, errors = cash.save_count(D, "bowling", bowling_form(), 0)
        assert errors == {}
        assert [(x.id, x.name) for x in sheet.snapshot.terminals] == [
            ("t1", "Terminal 1"), ("t2", "Terminal 2"), ("t3", "Terminal 3")]
        interac = sheet.snapshot.tenders[0]
        assert [x.id for x in cash.tender_terminals(interac, sheet.snapshot)] == ["t1", "t2", "t3"]
        assert sheet.tenders["interac"].terminals["t2"].actual == 85050
        assert cash.count_form(sheet)["tenders"]["interac"]["terminals"]["t1"] == {
            "actual": "1000.00", "tips": ""}

    def test_terminals_add_up_against_one_pos_figure(self, data_dir):
        sheet, _ = cash.save_count(D, "bowling", bowling_form(), 0)
        r = cash.count_result(sheet)
        interac = r.tenders[0]
        assert (interac.pos, interac.actual, interac.variance) == (185050, 185050, 0)
        assert (r.pos_check, r.grand_variance, r.cash_variance) == (0, 0, 0)
        sheet, _ = cash.save_count(D, "bowling", bowling_form(tenders={
            **bowling_form()["tenders"],
            "interac": {"pos": "1850.50", "terminals": {"t1": {"actual": "1000"},
                                                        "t2": {"actual": ""},
                                                        "t3": {"actual": "830.50"}}}}), sheet.rev)
        r = cash.count_result(sheet)
        assert sheet.tenders["interac"].terminals["t2"].actual == 0
        assert (r.tenders[0].actual, r.tenders[0].variance, r.tenders[0].status) == (
            183050, -2000, cc.SHORT)

    def test_bad_terminal_amount_keeps_last_good_value(self, data_dir):
        sheet, _ = cash.save_count(D, "bowling", bowling_form(), 0)
        form = bowling_form()
        form["tenders"]["interac"]["terminals"]["t2"]["actual"] = "85.505"
        sheet, errors = cash.save_count(D, "bowling", form, sheet.rev)
        assert errors == {"tterm.interac.t2.actual": "Use at most 2 decimal places"}
        assert sheet.tenders["interac"].terminals["t2"].actual == 85050

    def test_one_terminal_is_a_single_field(self, data_dir):
        sheet, _ = cash.save_count(D, "bar1", example_a_form(), 0)
        assert [x.name for x in sheet.snapshot.terminals] == ["Terminal 1"]
        assert cash.tender_terminals(sheet.snapshot.tenders[0], sheet.snapshot) == []
        assert cash.count_result(sheet).tenders[0].actual == 185050

    def test_tips_per_terminal(self, data_dir):
        s = cash.load_settings()
        s.tenders[0].includes_tips = True
        cash.save_settings(s)
        form = bowling_form()
        form["tenders"]["interac"]["terminals"] = {
            "t1": {"actual": "1010", "tips": "10"}, "t2": {"actual": "855.50", "tips": "5"}}
        sheet, errors = cash.save_count(D, "bowling", form, 0)
        assert errors == {}
        out = cash.count_result(sheet).tenders[0]
        assert (out.actual, out.tips, out.net_actual, out.variance) == (186550, 1500, 185050, 0)

    def test_cheques_go_in_the_deposit(self, data_dir):
        sheet, _ = cash.save_count(D, "bowling", bowling_form(), 0)
        r = cash.count_result(sheet)
        cheques = r.tenders[1]
        assert (cheques.name, cheques.actual, cheques.variance) == ("Cheques", 12000, 0)
        assert (r.bank_deposit, r.non_cash_deposit, r.total_deposit) == (80500, 12000, 92500)
        assert r.counted_cash + r.to_safe == r.bank_deposit + r.change_fund_return
        s = cash.count_view(sheet)["summary"]
        assert s["total_deposit"] == "$925.00"
        assert s["deposit_parts"] == [{"name": "Cash", "amount": "$805.00"},
                                      {"name": "Cheques", "amount": "$120.00"}]
        assert s["non_cash"] == {"pos": "$2,095.50", "actual": "$2,095.50", "net": "$2,095.50",
                                 "tips": "$0.00", "has_tips": False,
                                 "variance": "$0.00", "status": "Balanced"}

    def test_no_deposit_breakdown_without_a_deposit_tender(self, data_dir):
        s = cash.load_settings()
        s.tenders[1].in_deposit = False
        cash.save_settings(s)
        sheet, _ = cash.save_count(D, "bowling", bowling_form(), 0)
        view = cash.count_view(sheet)["summary"]
        assert view["deposit_parts"] == []
        assert view["total_deposit"] == view["bank_deposit"] == "$805.00"

    def test_edit_log_names_the_terminal(self, data_dir):
        sheet, _ = cash.finalize_count(D, "bowling", bowling_form(), 0)
        cash.reopen_count(D, "bowling", "Batch 2 reprinted", "manager")
        sheet = cash.get_count(D, "bowling")
        form = bowling_form()
        form["tenders"]["interac"]["terminals"]["t2"]["actual"] = "860.50"
        sheet, _ = cash.save_count(D, "bowling", form, sheet.rev)
        changes = [(e.field, e.old, e.new) for e in sheet.log if e.kind == "change"]
        assert changes == [("Interac, Terminal 2: actual", "$850.50", "$860.50")]

    def test_daily_summary_deposit(self, data_dir):
        cash.save_count(D, "bowling", bowling_form(), 0)
        cash.save_count(D, "bar1", example_a_form(), 0)
        s = cash.daily_summary(D)
        assert s["bank_deposit"] == "$1,730.00"         # 805 + 120 + 805
        assert s["deposit_parts"] == [("Cash", "$1,610.00"), ("Cheques", "$120.00")]
        totals = dict(s["sections"])["Totals"]
        assert [r["label"] for r in totals][-3:] == [
            "Cash for the bank", "Cheques for the bank", "Bank deposit"]
        assert totals[-1]["total_text"] == "$1,730.00"

    def test_csv_columns(self, data_dir):
        cash.save_count(D, "bowling", bowling_form(), 0)
        cash.save_float(D, "bar1", {"counts": {"b20": "10"}}, 0)
        rows = list(csv.reader(io.StringIO(cash.history_csv(cash.history(D, D)))))
        head = rows[0]
        assert all(len(r) == len(head) for r in rows)
        count = dict(zip(head, rows[1]))
        assert (count["Cash deposit"], count["Non-cash in deposit"], count["Bank deposit"]) == (
            "805.00", "120.00", "925.00")


class TestCalculator:
    """Records off: a count is worked out and nothing is written."""

    def test_works_out_without_writing(self, data_dir):
        before = {f: f.read_bytes() for f in data_dir.rglob("*") if f.is_file()}
        sheet, errors = cash.calc_count(D, "bowling", bowling_form())
        assert errors == {}
        r = cash.count_result(sheet)
        assert (r.cash_variance, r.total_deposit) == (0, 92500)
        assert (sheet.float_amount, sheet.float_source) == (20000, FROM_DEFAULT)
        after = {f: f.read_bytes() for f in data_dir.rglob("*") if f.is_file()}
        assert after == before      # no sheet, no names, nothing

    def test_uses_the_current_settings(self, data_dir):
        sheet, _ = cash.calc_count(D, "bar1", example_a_form())
        assert [t.name for t in sheet.snapshot.tenders] == [
            "Interac", "Cheques", "Gift certificates used", "Deposits for today",
            "Deposits for another day", "Gift certificates sold"]

    def test_typed_float_and_bad_fields(self, data_dir):
        sheet, errors = cash.calc_count(D, "bar1", example_a_form(
            float_source=ENTERED, float="150", pos_grand_total="85.555", more_pos=["x", "12"]))
        assert sheet.float_amount == 15000
        assert errors == {"pos_grand_total": "Use at most 2 decimal places",
                          "more_pos.0": "Enter an amount, like 12.50"}

    def test_only_the_grand_total_is_used(self, data_dir):
        """POS figures per payment type aren't asked for; any sent are ignored."""
        form = example_a_form(pos_cash="1")
        form["tenders"]["interac"]["pos"] = "2"
        sheet, errors = cash.calc_count(D, "bar1", form)
        assert errors == {} and (sheet.pos_cash, sheet.tenders["interac"].pos) == (0, 0)
        r = cash.count_result(sheet)
        assert (r.pos_grand_total, r.cash_variance, r.warnings) == (282550, 0, ())
        # The paid-outs setting is about the POS cash total, so it's no part of this.
        sheet.snapshot.pos_cash_net_of_paid_outs = True
        assert cash.count_result(sheet) == r

    @pytest.mark.parametrize("more", [["825.50"], ["800", "", "25.50"]])
    def test_every_pos_is_added_in(self, data_dir, more):
        sheet, errors = cash.calc_count(D, "bar1", example_a_form(
            pos_grand_total="2000", more_pos=more))
        assert errors == {}
        r = cash.count_result(sheet)
        assert (r.pos_grand_total, r.cash_variance) == (282550, 0)
        assert cash.count_view(sheet)["summary"]["pos_grand_total"] == "$2,825.50"

    def test_the_form(self, data_dir):
        sheet, _ = cash.calc_count(D, "bar1", example_a_form())
        form = cash.count_form(sheet)
        assert (form["pos_grand_total"], form["more_pos"]) == ("2825.50", [])
        assert "pos_cash" not in form and "pos" not in form["tenders"]["interac"]
        sheet, _ = cash.calc_count(D, "bar1", example_a_form(more_pos=["", "5"]))
        assert cash.count_form(sheet)["more_pos"] == ["", "5.00"]      # one not typed yet
        sheet, _ = cash.calc_count(D, "bar1", example_a_form(more_pos=["1"] * 50))
        assert len(sheet.more_pos) == cash.MAX_POS - 1

    def test_saved_sheets_keep_every_pos_figure(self, data_dir):
        sheet, _ = cash.save_count(D, "bar1", example_a_form(more_pos=["5"]), 0)
        form = cash.count_form(sheet)
        assert (form["pos_cash"], form["tenders"]["interac"]["pos"]) == ("850.00", "1850.50")
        assert "more_pos" not in form
        assert cash.count_result(sheet).pos_grand_total == 282550

    def test_unknown_or_inactive_drawer(self, data_dir):
        with pytest.raises(cash.CashError):
            cash.calc_count(D, "nope", {})
        s = cash.load_settings()
        s.drawers[1].active = False
        cash.save_settings(s)
        with pytest.raises(cash.CashError):
            cash.calc_count(D, "bar1", {})

    def test_no_automatic_backups(self, data_dir):
        from app import cash_backup
        cash.save_count(D, "bar1", example_a_form(), 0)    # data from before
        assert cash_backup.backup_quietly("start") is None
        assert cash_backup.list_backups() == []
        s = cash.load_settings()
        s.keep_records = True
        cash.save_settings(s)
        assert cash_backup.backup_quietly("start") is not None



def new_deposits_form(**over) -> dict:
    """Bowling, with two booking deposits taken today for another day: $50.00
    by Interac (so the batch totals are $50.00 more than today's sales) and
    $60.00 in cash (sealed in an envelope, not counted). Neither is in the
    POS total."""
    form = bowling_form()
    form["tenders"]["interac"]["terminals"]["t1"]["actual"] = "1050"
    form["tenders"]["booking_new"] = {"items": [
        {"id": "n1", "ref": "Jones", "amount": "50", "paid_by": "interac"},
        {"id": "n2", "ref": "Brown", "amount": "60", "paid_by": ""}]}
    form.update(over)
    return form


def by_id(sheet) -> dict:
    return {t["id"]: t for t in cash.count_view(sheet)["summary"]["tenders"]}


def steps(sheet) -> list[tuple]:
    return [(s["sign"], s["name"], s["amount"],
             [("  " * p["under"] + p["name"], p["amount"]) for p in s["parts"]])
            for s in cash.count_view(sheet)["summary"]["steps"]]


class TestCalculatorSummary:
    """What each amount in the expected cash is made of."""

    def test_every_amount_is_broken_down(self, data_dir):
        form = new_deposits_form(pos_grand_total="2000", more_pos=["945.50"])
        form["tenders"]["interac"]["terminals"]["t1"]["actual"] = "1125"
        form["tenders"]["gift_sold"] = {"items": [
            {"id": "s1", "ref": "#1101", "amount": "75", "paid_by": "interac"}]}
        form["line_items"].append(
            {"id": "l9", "category_id": "change", "amount": "20", "note": "", "time": ""})
        sheet, errors = cash.calc_count(D, "bowling", form)
        assert errors == {}
        got = steps(sheet)
        assert got == [
            ("+", "POS total", "$2,945.50", [("POS 1", "$2,000.00"), ("POS 2", "$945.50")]),
            ("−", "Paid without cash", "$1,995.50", [
                ("Interac", "$1,850.50"), ("  Entered", "$1,975.50"),
                ("  Less deposits for another day", "−$50.00"),
                ("  Less gift certificates sold", "−$75.00"),
                ("Cheques", "$120.00"), ("Gift certificates used", "$25.00")]),
            ("−", "Missing deposits", "$100.00", []),
            ("+", "Cash in (from safe)", "$20.00", [("Change added from safe", "$20.00")]),
            ("−", "To safe", "$400.00", [("Cash drop to safe", "$400.00")]),
            ("−", "Spent", "$45.00", [("Tip payout", "$45.00")])]
        # The steps add up to the expected cash, and the parts to their step.
        cents = lambda text: cc.parse_money(text.replace("−", "-").replace("$", ""))
        r = cash.count_result(sheet)
        assert r.float_amount + sum((1 if sign == "+" else -1) * cents(amount)
                                    for sign, _, amount, _ in got) == r.expected_cash
        for _, _, amount, parts in got:
            whole = [cents(a) for name, a in parts if not name.startswith(" ")]
            assert not whole or sum(whole) == cents(amount)
        # The drawer total is the cash and non-cash together. From there the
        # other steps lead to what should match the POS: off by the over/short.
        s = cash.count_view(sheet)["summary"]
        assert cents(s["drawer_total"]) == r.counted_cash + 199550
        assert [(x["sign"], x["name"], x["amount"]) for x in s["drawer_steps"]] == [
            ("−", "Float", "$200.00"), ("+", "Missing deposits", "$100.00"),
            ("−", "Cash in (from safe)", "$20.00"), ("+", "To safe", "$400.00"),
            ("+", "Spent", "$45.00")]
        assert cents(s["drawer_total"]) + sum(
            (1 if x["sign"] == "+" else -1) * cents(x["amount"])
            for x in s["drawer_steps"]) == r.total_collected
        assert r.total_collected - r.pos_grand_total == r.cash_variance

    def test_drawer_total_with_a_deposits_cash_in(self, data_dir):
        # $500 counted: the $200 float, a $100 envelope and $200 of sales. The
        # POS has the party's full price, so there's nothing more to add.
        sheet, errors = cash.calc_count(D, "bar1", {
            "counts": {"b100": "5"}, "pos_grand_total": "350",
            "tenders": {"interac": {"actual": "50"}, "booking": {"items": [
                {"id": "k1", "ref": "Jones", "amount": "100", "paid_by": ""}]}}})
        assert errors == {}
        s = cash.count_view(sheet)["summary"]
        assert (s["drawer_total"], s["total_collected"], s["cash_variance"]) == (
            "$550.00", "$350.00", "$0.00")
        assert [(x["sign"], x["name"]) for x in s["drawer_steps"]] == [("−", "Float")]

    def test_only_the_pos_and_payments_when_nothing_else_is_typed(self, data_dir):
        sheet, _ = cash.calc_count(D, "bar1", {"pos_grand_total": "100"})
        assert steps(sheet) == [
            ("+", "POS total", "$100.00", []),
            ("−", "Paid without cash", "$0.00", [
                ("Interac", "$0.00"), ("Cheques", "$0.00"), ("Gift certificates used", "$0.00")])]

    def test_tips_in_the_batch_total(self, data_dir):
        s = cash.load_settings()
        s.tenders[0].includes_tips = True
        cash.save_settings(s)
        sheet, _ = cash.calc_count(D, "bar1", {
            "pos_grand_total": "100", "tenders": {"interac": {"actual": "90", "tips": "10"}}})
        assert steps(sheet)[1][3][:3] == [
            ("Interac", "$80.00"), ("  Entered", "$90.00"), ("  Less tips", "−$10.00")]

    def test_saved_sheets_have_their_own_summary(self, data_dir):
        sheet, _ = cash.save_count(D, "bar1", example_a_form(), 0)
        assert steps(sheet) == []
        assert cash.count_view(sheet)["summary"]["drawer_steps"] == []


class TestDepositsForAnotherDay:
    def test_interac_ones_come_off_and_cash_ones_change_nothing(self, data_dir):
        sheet, errors = cash.save_count(D, "bowling", new_deposits_form(), 0)
        assert errors == {}
        assert [i.paid_by for i in sheet.tenders["booking_new"].items] == ["interac", ""]
        assert cash.card_rows(sheet) == {"interac": 5000}
        r = cash.count_result(sheet)
        assert (r.tenders[0].actual, r.tenders[0].variance) == (185050, 0)
        assert "booking_new" not in [t.id for t in r.tenders]      # not a payment
        assert (r.cash_variance, r.grand_variance, r.pos_check) == (0, 0, 0)
        assert (r.envelope_cash, r.total_deposit) == (0, 92500)

    def test_the_calculator_balances_too(self, data_dir):
        sheet, _ = cash.calc_count(D, "bowling", new_deposits_form())
        r = cash.count_result(sheet)
        assert (r.pos_grand_total, r.cash_variance) == (294550, 0)
        form = new_deposits_form()
        del form["tenders"]["booking_new"]              # not typed in: it shows as over
        sheet, _ = cash.calc_count(D, "bowling", form)
        assert cash.count_result(sheet).cash_variance == 5000

    def test_view(self, data_dir):
        sheet, _ = cash.save_count(D, "bowling", new_deposits_form(), 0)
        tenders = by_id(sheet)
        assert (tenders["interac"]["typed"], tenders["interac"]["actual"]) == (
            "$1,900.50", "$1,850.50")
        assert (tenders["interac"]["taken_off"], tenders["interac"]["taken_off_label"]) == (
            "$50.00", "Less deposits for another day")
        new = tenders["booking_new"]
        assert (new["payment"], new["actual"], new["pos"], new["variance"]) == (
            False, "$110.00", "", "")
        assert new["split"] == [{"name": "Cash, sealed envelopes", "amount": "$60.00"},
                                {"name": "By Interac", "amount": "$50.00"}]
        assert tenders["gift"]["split"] == [] and tenders["gift"]["taken_off"] == ""
        fields = cash._fields(sheet)
        assert fields["titem.booking_new.n1"] == (
            "Deposits for another day: item", "Jones, $50.00, Interac")
        assert "tender.booking_new.pos" not in fields

    def test_a_single_interac_field_works_the_same(self, data_dir):
        form = new_deposits_form()
        del form["tenders"]["interac"]["terminals"]
        form["tenders"]["interac"]["actual"] = "1900.50"
        sheet, _ = cash.save_count(D, "bar1", form, 0)
        assert cash.count_result(sheet).tenders[0].actual == 185050

    def test_only_card_types_and_only_on_cash_or_card_rows(self, data_dir):
        form = new_deposits_form()
        form["tenders"]["booking_new"]["items"][0]["paid_by"] = "cheque"  # itemized: not a card
        form["tenders"]["gift"]["items"][0]["paid_by"] = "interac"        # gift isn't cash or card
        sheet, _ = cash.save_count(D, "bowling", form, 0)
        assert sheet.tenders["booking_new"].items[0].paid_by == ""
        assert sheet.tenders["gift"].items[0].paid_by == ""
        assert cash.card_rows(sheet) == {}

    def test_not_in_the_daily_summary_as_a_payment(self, data_dir):
        cash.save_count(D, "bowling", new_deposits_form(), 0)
        titles = [title for title, _ in cash.daily_summary(D)["sections"]]
        assert titles == ["Cash", "Interac", "Cheques", "Gift certificates used",
                          "Deposits for today", "Totals"]


class TestDepositsForToday:
    """Paid on an earlier day; the POS has the party's full price today."""

    def form(self, paid_by, twenties="7"):
        form = example_a_form()
        form["counts"]["b20"] = twenties
        form["tenders"]["booking"]["items"][0]["paid_by"] = paid_by
        return form

    def test_an_empty_envelope_means_less_cash_is_expected(self, data_dir):
        sheet, _ = cash.calc_count(D, "bar1", self.form("missing"))
        r = cash.count_result(sheet)
        assert (r.envelope_cash, r.expected_cash, r.cash_variance) == (0, 60500, 0)
        assert cash.card_rows(sheet) == {}              # it wasn't in today's batch totals
        form = self.form("missing")
        del form["tenders"]["booking"]                  # not typed in: it looks short
        sheet, _ = cash.calc_count(D, "bar1", form)
        assert cash.count_result(sheet).cash_variance == -10000

    @pytest.mark.parametrize("calc", [True, False])
    def test_an_envelopes_cash_is_in_the_drawer_with_the_float(self, data_dir, calc):
        form = self.form("", twenties="12")             # the envelope's $100.00 is counted
        sheet, _ = (cash.calc_count(D, "bar1", form) if calc
                    else cash.save_count(D, "bar1", form, 0))
        r = cash.count_result(sheet)
        assert (r.envelope_cash, r.expected_cash, r.counted_cash) == (10000, 70500, 70500)
        assert (r.cash_variance, r.grand_variance, r.warnings) == (0, 0, ())
        # It paid for today's sales, so it goes to the bank, not the change fund.
        assert (r.bank_deposit, r.change_fund_return) == (90500, 20000)

    def test_view(self, data_dir):
        form = self.form("", twenties="12")
        form["tenders"]["booking"]["items"].append(
            {"id": "k2", "ref": "Jones", "amount": "40", "paid_by": "missing"})
        sheet, _ = cash.calc_count(D, "bar1", form)
        assert cash.count_view(sheet)["summary"]["envelope_cash"] == "$100.00"
        booking = by_id(sheet)["booking"]
        assert (booking["payment"], booking["actual"]) == (True, "$140.00")
        assert booking["split"] == [
            {"name": "Cash in, counted in the drawer", "amount": "$100.00"},
            {"name": "Missing", "amount": "$40.00"}]
        assert by_id(sheet)["interac"]["taken_off_label"] == ""

    def test_the_calculator_shows_only_the_missing_deposits(self, data_dir):
        """Expected cash is what it lists: float + POS - paid without cash -
        missing deposits. One with its cash in comes and goes, so it isn't there."""
        form = self.form("missing")
        form["tenders"]["booking"]["items"].append(
            {"id": "k2", "ref": "Jones", "amount": "40", "paid_by": ""})
        sheet, _ = cash.calc_count(D, "bar1", form)
        s = cash.count_view(sheet)["summary"]
        assert (s["float"], s["pos_grand_total"], s["paid_today"]) == (
            "$200.00", "$2,825.50", "$1,875.50")
        assert ("−", "Missing deposits", "$100.00", []) in steps(sheet)
        assert (s["to_safe"], s["spent"], s["expected_cash"]) == ("$400.00", "$45.00", "$605.00")

    def test_how_it_was_paid_does_not_matter(self, data_dir):
        """Only whether the envelope has cash: no Interac needed, and an older
        page's "interac" means the same as missing."""
        s = cash.load_settings()
        s.tenders[0].active = False
        cash.save_settings(s)
        for said in ("missing", "interac"):
            sheet, _ = cash.calc_count(D, "bar1", self.form(said))
            assert sheet.tenders["booking"].items[0].paid_by == "missing"
            assert by_id(sheet)["booking"]["missing"] == "$100.00"
        assert cash._fields(sheet)["titem.booking.k1"] == (
            "Deposits for today: item", "Smith party, $100.00, Missing")

    def test_shifts_still_add_up_to_the_day(self, data_dir):
        shift = cash.start_shift(D, "bar1")
        form = {"time": "17:00", "float_source": "default", "counts": {"b20": "20"},
                "pos_cash": "200", "counted_by": "Jane D.", "verified_by": "Sam"}
        *_, errors = cash.finalize_shift(D, "bar1", shift.id, form, shift.rev)
        assert errors == {}
        sheet, _ = cash.save_count(D, "bar1", self.form(""), 0)
        shifts = cash.shifts_of(cash.load_day(D), "bar1")
        total = (cash.shift_result(shifts, 0).cash_variance
                 + cash.closing_shift_result(sheet, shifts).cash_variance)
        assert total == cash.count_result(sheet, shifts).cash_variance

    def test_daily_summary_lists_the_envelopes(self, data_dir):
        cash.save_count(D, "bar1", self.form("", twenties="12"), 0)
        rows = {r["label"]: r["total_text"] for r in dict(cash.daily_summary(D)["sections"])["Cash"]}
        assert rows["Deposits for today, cash in"] == "$100.00"


class TestGiftCertificatesSold:
    """The same as deposits for another day: not in the POS total."""

    def sold(self, paid_by, form=None):
        form = form or example_a_form()
        form["tenders"]["gift_sold"] = {"items": [
            {"id": "s1", "ref": "#1101", "amount": "75", "paid_by": paid_by}]}
        return form

    def test_by_interac_it_comes_off_the_interac_total(self, data_dir):
        form = self.sold("interac")
        form["tenders"]["interac"]["actual"] = "1925.50"    # today's sales and the certificate
        sheet, errors = cash.calc_count(D, "bar1", form)
        assert errors == {}
        r = cash.count_result(sheet)
        assert (r.tenders[0].actual, r.expected_cash, r.cash_variance) == (185050, 60500, 0)
        tenders = by_id(sheet)
        assert (tenders["interac"]["taken_off"], tenders["interac"]["taken_off_label"]) == (
            "$75.00", "Less gift certificates sold")
        assert (tenders["gift_sold"]["actual"], tenders["gift_sold"]["payment"]) == ("$75.00", False)
        del form["tenders"]["gift_sold"]                    # not typed in: it shows as over
        sheet, _ = cash.calc_count(D, "bar1", form)
        assert cash.count_result(sheet).cash_variance == 7500

    def test_cash_in_an_envelope_changes_nothing(self, data_dir):
        plain, _ = cash.calc_count(D, "bar1", example_a_form())
        sheet, _ = cash.calc_count(D, "bar1", self.sold(""))
        assert cash.count_result(sheet) == cash.count_result(plain)

    def test_with_a_deposit_for_another_day(self, data_dir):
        form = self.sold("interac", new_deposits_form())
        form["tenders"]["interac"]["terminals"]["t1"]["actual"] = "1125"
        sheet, _ = cash.save_count(D, "bowling", form, 0)
        assert cash.card_rows(sheet) == {"interac": 12500}
        r = cash.count_result(sheet)
        assert (r.tenders[0].actual, r.cash_variance, r.grand_variance) == (185050, 0, 0)
        assert by_id(sheet)["interac"]["taken_off_label"] == (
            "Less deposits for another day and gift certificates sold")


class TestSheetsFromBeforeRoles:
    def test_a_saved_sheet_keeps_its_math(self, data_dir):
        """Its snapshot has one booking deposits list, all of them payments:
        the POS had them as their own payment type."""
        form = bowling_form(pos_grand_total="2995.50")
        form["tenders"]["interac"]["terminals"]["t1"]["actual"] = "1050"
        form["tenders"]["booking"] = {"pos": "150", "items": [
            {"id": "k1", "ref": "Smith party", "amount": "100", "paid_by": ""},
            {"id": "k2", "ref": "Jones", "amount": "50", "paid_by": "interac"}]}
        cash.save_count(D, "bowling", form, 0)
        f = next((data_dir / "cash").rglob("2026-12-04.json"))
        day = json.loads(f.read_text(encoding="utf-8"))
        tenders = day["counts"]["bowling"]["snapshot"]["tenders"][:4]
        for t in tenders:
            del t["role"]
        day["counts"]["bowling"]["snapshot"]["tenders"] = tenders
        day["counts"]["bowling"]["tenders"]["booking"]["items"][1]["paid_by"] = "interac"
        f.write_text(json.dumps(day), encoding="utf-8")
        r = cash.count_result(cash.get_count(D, "bowling"))
        assert (r.tenders[0].actual, r.tenders[3].actual, r.envelope_cash) == (185050, 15000, 0)
        assert (r.cash_variance, r.grand_variance, r.total_deposit) == (0, 0, 92500)


class TestTerminalsAddedOnTheSheet:
    def two(self):
        return [{"id": "t1", "name": "Terminal 1"}, {"id": "t2", "name": "Terminal 2"}]

    def test_a_bar_adds_a_second_terminal(self, data_dir):
        form = example_a_form(terminals=self.two())
        form["tenders"]["interac"] = {"pos": "1850.50", "terminals": {
            "t1": {"actual": "1000"}, "t2": {"actual": "850.50"}}}
        sheet, errors = cash.save_count(D, "bar1", form, 0)
        assert errors == {}
        assert [(x.id, x.name) for x in sheet.snapshot.terminals] == [
            ("t1", "Terminal 1"), ("t2", "Terminal 2")]
        assert cash.count_result(sheet).tenders[0].actual == 185050
        again = cash.get_count(D, "bar1")      # kept with the saved sheet
        assert len(cash.count_form(again)["terminals"]) == 2
        # Taken back off: one field again, and the terminals' amounts go.
        form = example_a_form(terminals=self.two()[:1])
        sheet, _ = cash.save_count(D, "bar1", form, sheet.rev)
        assert [x.id for x in sheet.snapshot.terminals] == ["t1"]
        assert sheet.tenders["interac"].terminals == {}
        assert cash.count_result(sheet).tenders[0].actual == 185050

    def test_names_are_the_sheets_own_and_there_is_a_limit(self, data_dir):
        form = bowling_form(terminals=[{"id": "x", "name": "Typed"}] * 4)
        sheet, _ = cash.save_count(D, "bowling", form, 0)
        assert [x.name for x in sheet.snapshot.terminals] == [
            "Terminal 1", "Terminal 2", "Terminal 3", "Terminal 4"]
        sheet, _ = cash.save_count(D, "bowling", bowling_form(terminals=[{}] * 50), sheet.rev)
        assert len(sheet.snapshot.terminals) == cash.MAX_TERMINALS
        sheet, _ = cash.save_count(D, "bowling", bowling_form(terminals=[]), sheet.rev)
        assert [x.id for x in sheet.snapshot.terminals] == ["t1"]       # never below one

    def test_in_the_calculator(self, data_dir):
        form = example_a_form(terminals=self.two())
        form["tenders"]["interac"] = {"pos": "1850.50", "terminals": {
            "t1": {"actual": "1000"}, "t2": {"actual": "850.50"}}}
        sheet, errors = cash.calc_count(D, "bar1", form)
        assert errors == {} and cash.count_result(sheet).tenders[0].actual == 185050


class TestExtraCashiers:
    """Busy nights at Bowling: a second (third) cashier on the same drawer,
    with their own float and count, added to the first cashier's."""

    def two(self, **over):
        form = example_a_form(cashiers=[{"id": "x", "float": "500",
                                         "counts": {"b20": "10", "c2": "5"}}])
        form.update(over)
        return form

    def test_float_and_count_are_added_in(self, data_dir):
        sheet, errors = cash.save_count(D, "bowling", self.two(), 0)
        assert errors == {}
        assert [(c.id, c.float_amount, c.counts) for c in sheet.cashiers] == [
            ("c2", 50000, {"b20": 10, "c2": 5})]
        r = cash.count_result(sheet)
        # Example A balances; cashier 2 counted $210.00 against their
        # $500.00 float, so the drawer is $290.00 short.
        assert (r.float_amount, r.counted_cash, r.cash_variance) == (70000, 60500 + 21000, -29000)
        view = cash.count_view(sheet)
        assert view["cashier_counted"] == ["$605.00", "$210.00"]
        assert (view["first_float"], view["summary"]["float"]) == ("$200.00", "$700.00")
        assert view["lines"]["b20"] == "$340.00"            # 7 + 10 twenties
        form = cash.count_form(sheet)["cashiers"]
        assert form == [{"id": "c2", "float": "500.00",
                         "counts": {**{d: "" for d in form[0]["counts"]}, "b20": "10", "c2": "5"}}]

    def test_taken_back_off(self, data_dir):
        sheet, _ = cash.save_count(D, "bowling", self.two(), 0)
        sheet, _ = cash.save_count(D, "bowling", example_a_form(cashiers=[]), sheet.rev)
        assert sheet.cashiers == [] and cash.count_result(sheet).cash_variance == 0

    def test_only_where_the_drawer_allows_and_at_most_three(self, data_dir):
        sheet, _ = cash.save_count(D, "bar1", self.two(), 0)
        assert sheet.cashiers == []
        form = example_a_form(cashiers=[{"float": "1"}] * 5)
        sheet, _ = cash.save_count(D, "bowling", form, 0)
        assert [c.id for c in sheet.cashiers] == ["c2", "c3"]

    def test_bad_fields_and_the_edit_log(self, data_dir):
        sheet, errors = cash.save_count(D, "bowling", self.two(), 0)
        form = self.two()
        form["cashiers"][0].update(float="5.555", counts={"b20": "ten"})
        sheet, errors = cash.save_count(D, "bowling", form, sheet.rev)
        assert errors == {"cashier.c2.float": "Use at most 2 decimal places",
                          "cashier.c2.counts.b20": "Enter a whole number, 0 or more"}
        assert (sheet.cashiers[0].float_amount, sheet.cashiers[0].counts["b20"]) == (50000, 10)
        fields = cash._fields(sheet)
        assert fields["cashier.c2.float"] == ("Cashier 2: float", "$500.00")
        assert fields["cashier.c2.count.b20"] == ("Cashier 2: $20", "10")

    def test_calculator_starts_a_new_cashier_on_the_default_float(self, data_dir):
        sheet, _ = cash.calc_count(D, "bowling", example_a_form(cashiers=[{"counts": {}}]))
        assert sheet.cashiers[0].float_amount == 20000      # the examples' default float

    def test_setting(self, data_dir):
        current = cash.load_settings()
        form = cash.settings_form(current)
        assert [d["extra_cashiers"] for d in form["drawers"]] == [True, False, False]
        form["drawers"][1]["extra_cashiers"] = True
        new, errors = cash.settings_from_form(form, current)
        assert errors == {} and [d.extra_cashiers for d in new.drawers] == [True, True, False]
