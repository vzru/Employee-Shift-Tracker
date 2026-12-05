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
from app.cash_models import ENTERED, FINAL, FROM_DEFAULT, FROM_FLOAT_SHEET

D = date(2026, 12, 4)


def example_a_form(**over) -> dict:
    """Example A from the spec, as typed into the count page."""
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
            "interac": {"pos": "1240", "actual": "1240"},
            "credit": {"pos": "610.50", "actual": "610.5"},
            "gift": {"pos": "25", "items": [{"id": "g1", "ref": "#1043", "amount": "25"}]},
            "booking": {"pos": "100", "items": [{"id": "k1", "ref": "Smith party", "amount": "100"}]},
        },
        "counted_by": "Jane D.", "second_person": "", "notes": "",
    }
    form.update(over)
    return form


class TestSettings:
    def test_seeded_defaults(self, data_dir):
        s = cash.load_settings()
        assert [d.name for d in s.drawers] == ["Bar 1", "Bar 2", "Bowling"]
        assert {d.default_float for d in s.drawers} == {20000}
        assert [(t.name, t.itemized) for t in s.tenders] == [
            ("Interac", False), ("Credit card", False), ("Gift certificates", True),
            ("Booking deposits", True)]
        assert [(c.name, c.type) for c in s.categories] == [
            ("Cash drop to safe", cc.TO_SAFE), ("Tip payout", cc.SPENT),
            ("Paid-out / petty cash", cc.SPENT), ("Other cash out", cc.SPENT),
            ("Change added from safe", cc.CASH_IN)]
        rolls = {d.label: d.value for d in s.denominations if d.kind == "roll"}
        assert rolls == {"$2 roll": 5000, "$1 roll": 2500, "25¢ roll": 1000,
                         "10¢ roll": 500, "5¢ roll": 200}
        assert (s.tolerance, s.mis_tender_threshold, s.day_cutoff) == (0, 100, "06:00")
        assert s.pos_cash_net_of_paid_outs is False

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
        form["drawers"][1]["name"] = "bar 1"
        form["denominations"][0]["value"] = "0"
        form["categories"][0]["type"] = "NOPE"
        new, errors = cash.settings_from_form(form, current)
        assert new is None
        assert set(errors) == {"tolerance", "day_cutoff", "drawers.1.name",
                               "denominations.0.value", "categories.0.type"}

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
        assert names == [("Bar 1", True), ("Bar 2", True), ("Patio", True), ("Bowling", False)]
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
        assert sheet["tenders"]["credit"]["actual"] == 61050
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
        s.drawers[1].active = False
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
        s.drawers[0].name = "Main bar"
        s.drawers[0].default_float = 30000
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
        assert [c["name"] for c in s["columns"]] == ["Bar 1", "Bar 2", "Bowling"]
        assert s["bank_deposit"] == "$1,085.00"       # 805.00 + 280.00
        assert s["drafts"] == ["Bar 2"]
        assert s["missing"] == ["Bowling"]
        cash_rows = dict((r["label"], r) for r in s["sections"][0][1])
        assert cash_rows["Cash over/short"]["cells_text"] == ["$0.00", "-$20.00", ""]
        assert cash_rows["Cash over/short"]["total_text"] == "-$20.00"
        assert cash_rows["Float"]["cells_text"][2] == ""
        interac = dict(s["sections"])["Interac"]
        assert interac[2]["cells_text"] == ["$0.00", "+$20.00", ""]
        assert any("wrong payment type" in w for _, w in s["warnings"])

    def test_history_filters(self, night):
        rows = cash.history(date(2026, 12, 1), date(2026, 12, 31))
        assert [(r["drawer"], r["sheet"]) for r in rows] == [
            ("Bar 1", "Count"), ("Bar 2", "Count"), ("Bowling", "Float")]
        assert [r["drawer"] for r in cash.history(D, D, drawer_id="bar2")] == ["Bar 2"]
        assert [r["sheet"] for r in cash.history(D, D, kind="float")] == ["Float"]
        assert cash.history(date(2026, 11, 1), date(2026, 11, 30)) == []

    def test_history_csv(self, night):
        text = cash.history_csv(cash.history(D, D))
        rows = list(csv.DictReader(io.StringIO(text)))
        assert rows[0]["Drawer"] == "Bar 1" and rows[0]["Bank deposit"] == "805.00"
        assert rows[1]["Cash over/short"] == "-20.00" and rows[1]["Cash status"] == "Short"
        assert rows[2]["Sheet"] == "Float" and rows[2]["Float sheet total"] == "200.00"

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
