"""
Cash count math (app/cash_calc.py): the worked examples from the count-sheet
spec, with exact values in cents, plus parsing, formatting and business date.
"""

from __future__ import annotations

import random
from dataclasses import dataclass
from datetime import datetime, time

import pytest

from app import cash_calc as cc
from app.cash_calc import TenderIn


@dataclass(frozen=True)
class D:
    id: str
    value: int


# Canadian denominations, no pennies; rolls entered as a number of rolls.
DENOMS = [
    D("b100", 10000), D("b50", 5000), D("b20", 2000), D("b10", 1000), D("b5", 500),
    D("c2", 200), D("c1", 100), D("c025", 25), D("c010", 10), D("c005", 5),
    D("r2", 5000), D("r1", 2500), D("r025", 1000), D("r010", 500), D("r005", 200),
]


def count(**qty) -> int:
    return cc.counted_total(qty, DENOMS)


def run(*, float_amount, counted_cash, items=(), pos_cash, pos_grand, tenders,
        net_of_paid_outs=False, tolerance=0, threshold=100):
    totals = cc.line_item_totals(items)
    return cc.compute_count(
        float_amount=float_amount, counted_cash=counted_cash,
        to_safe=totals[cc.TO_SAFE], spent=totals[cc.SPENT], cash_in=totals[cc.CASH_IN],
        pos_cash_entered=pos_cash, pos_grand_total=pos_grand, tenders=tenders,
        pos_cash_net_of_paid_outs=net_of_paid_outs, tolerance=tolerance,
        mis_tender_threshold=threshold,
    )


def assert_invariant(r: cc.CountResult) -> None:
    assert r.counted_cash + r.to_safe == r.bank_deposit + r.change_fund_return


class TestExampleA:
    """Balanced bar drawer (POS cash is not net of paid-outs)."""

    @pytest.fixture
    def result(self):
        counted = count(b100=2, b50=4, b20=7, b10=3, b5=4, c2=3, c1=5, c025=12, c010=10, c005=0)
        return run(
            float_amount=20000, counted_cash=counted,
            items=[(cc.TO_SAFE, 25000), (cc.TO_SAFE, 15000), (cc.SPENT, 4500)],
            pos_cash=85000, pos_grand=282550,
            tenders=[
                TenderIn("interac", "Interac", pos=124000, actual=124000),
                TenderIn("credit", "Credit card", pos=61050, actual=61050),
                TenderIn("gift", "Gift certificates", pos=2500, actual=cc.tender_actual([2500])),
                TenderIn("booking", "Booking deposits", pos=10000,
                         actual=cc.tender_actual([10000])),
            ],
        )

    def test_counted_cash(self, result):
        assert result.counted_cash == 60500

    def test_expected_and_variance(self, result):
        assert result.expected_cash == 60500
        assert result.cash_variance == 0
        assert result.cash_status == cc.BALANCED

    def test_every_tender_balances(self, result):
        assert [t.variance for t in result.tenders] == [0, 0, 0, 0]
        assert {t.status for t in result.tenders} == {cc.BALANCED}

    def test_pos_check_and_grand(self, result):
        assert result.pos_check == 0
        assert result.grand_variance == 0
        assert cc.POS_CHECK_WARNING not in result.warnings

    def test_no_mis_tender(self, result):
        assert result.mis_tender is False
        assert result.offsetting == ()
        assert result.warnings == ()

    def test_deposit_and_change_fund(self, result):
        assert result.bank_deposit == 80500
        assert result.change_fund_return == 20000
        assert_invariant(result)


class TestExampleB:
    """An Interac sale rung as cash."""

    @pytest.fixture
    def result(self):
        counted = count(b100=2, b50=4, b20=4)
        return run(
            float_amount=20000, counted_cash=counted, pos_cash=30000, pos_grand=80000,
            tenders=[
                TenderIn("interac", "Interac", pos=50000, actual=52000),
                TenderIn("credit", "Credit card", pos=0, actual=0),
                TenderIn("gift", "Gift certificates", pos=0, actual=cc.tender_actual([])),
                TenderIn("booking", "Booking deposits", pos=0, actual=cc.tender_actual([])),
            ],
        )

    def test_counted_cash(self, result):
        assert result.counted_cash == 48000

    def test_cash_short(self, result):
        assert result.expected_cash == 50000
        assert result.cash_variance == -2000
        assert result.cash_status == cc.SHORT

    def test_interac_over(self, result):
        interac = result.tenders[0]
        assert interac.variance == 2000
        assert interac.status == cc.OVER

    def test_pos_check_and_grand(self, result):
        assert result.pos_check == 0
        assert result.grand_variance == 0

    def test_mis_tender_warning(self, result):
        assert result.mis_tender is True
        assert cc.MIS_TENDER_WARNING in result.warnings
        assert [(o.name, o.variance, o.status) for o in result.offsetting] == [
            ("Cash", -2000, cc.SHORT), ("Interac", 2000, cc.OVER)]

    def test_deposit_and_change_fund(self, result):
        assert result.bank_deposit == 28000
        assert result.change_fund_return == 20000
        assert_invariant(result)


class TestExampleC:
    """POS cash net of paid-outs, a change top-up and card tips."""

    @pytest.fixture
    def result(self):
        counted = count(b100=2, b50=3, b20=3, b5=1, c2=2, c025=3)
        return run(
            float_amount=15000, counted_cash=counted,
            items=[(cc.TO_SAFE, 20000), (cc.SPENT, 3000), (cc.CASH_IN, 5000)],
            pos_cash=42000, pos_grand=75000, net_of_paid_outs=True,
            tenders=[
                TenderIn("interac", "Interac", pos=30000, actual=31500, tips=1500),
                TenderIn("credit", "Credit card", pos=0, actual=0),
                TenderIn("gift", "Gift certificates", pos=0, actual=0),
                TenderIn("booking", "Booking deposits", pos=0, actual=0),
            ],
        )

    def test_counted_cash(self, result):
        assert result.counted_cash == 41975

    def test_pos_cash_sales_adds_back_paid_outs(self, result):
        assert result.pos_cash_sales == 45000

    def test_cash_short_25_cents(self, result):
        assert result.expected_cash == 42000
        assert result.cash_variance == -25
        assert result.cash_status == cc.SHORT

    def test_interac_tips_taken_out(self, result):
        interac = result.tenders[0]
        assert interac.net_actual == 30000
        assert interac.variance == 0

    def test_pos_check_and_grand(self, result):
        assert result.pos_check == 0
        assert result.grand_variance == -25
        assert result.grand_status == cc.SHORT

    def test_no_mis_tender(self, result):
        # Cash is short but nothing is over.
        assert result.mis_tender is False
        assert cc.MIS_TENDER_WARNING not in result.warnings

    def test_deposit_and_change_fund(self, result):
        assert result.bank_deposit == 41975
        assert result.change_fund_return == 20000
        assert_invariant(result)


class TestExampleDFloatSheet:
    def test_exact_float(self):
        r = cc.compute_float(20000, {"b20": 2, "b10": 5, "b5": 10, "c2": 10, "c1": 20,
                                     "r025": 2}, DENOMS)
        assert (r.total, r.difference, r.warn) == (20000, 0, False)

    def test_short_float_warns(self):
        r = cc.compute_float(20000, {"b20": 2, "b10": 5, "b5": 10, "c2": 10, "c1": 15,
                                     "r025": 2}, DENOMS)
        assert (r.total, r.difference, r.warn) == (19500, -500, True)


class TestWarnings:
    def _base(self, **kw):
        args = dict(float_amount=20000, counted_cash=20000, pos_cash=0, pos_grand=0,
                    tenders=[TenderIn("interac", "Interac", 0, 0)])
        args.update(kw)
        return run(**args)

    def test_pos_check_warning(self):
        r = self._base(pos_grand=1000)
        assert r.pos_check == 1000
        assert cc.POS_CHECK_WARNING in r.warnings

    def test_negative_bank_deposit_warning(self):
        r = self._base(counted_cash=10000)
        assert r.bank_deposit == -10000
        assert cc.NEGATIVE_DEPOSIT_WARNING in r.warnings

    def test_mis_tender_needs_grand_within_threshold(self):
        # Cash short $20.00 and Interac over $18.50: the total is $1.50 short,
        # past the $1.00 threshold, so it isn't called a mis-tender.
        past = run(float_amount=0, counted_cash=8000, pos_cash=10000, pos_grand=20000,
                   tenders=[TenderIn("interac", "Interac", 10000, 11850)])
        assert (past.cash_status, past.tenders[0].status) == (cc.SHORT, cc.OVER)
        assert past.grand_variance == -150
        assert past.mis_tender is False
        # Interac over $19.00: $1.00 short in total, within the threshold.
        inside = run(float_amount=0, counted_cash=8000, pos_cash=10000, pos_grand=20000,
                     tenders=[TenderIn("interac", "Interac", 10000, 11900)])
        assert inside.grand_variance == -100
        assert inside.mis_tender is True

    def test_mis_tender_needs_an_over_and_a_short(self):
        r = run(float_amount=0, counted_cash=10000, pos_cash=10000, pos_grand=20000,
                tenders=[TenderIn("interac", "Interac", 10000, 9900)])
        assert (r.cash_status, r.tenders[0].status) == (cc.BALANCED, cc.SHORT)
        assert abs(r.grand_variance) <= 100
        assert r.mis_tender is False

    def test_tolerance_makes_small_variances_balanced(self):
        r = run(float_amount=0, counted_cash=9975, pos_cash=10000, pos_grand=10000,
                tenders=[], tolerance=25)
        assert r.cash_variance == -25
        assert r.cash_status == cc.BALANCED

    def test_variance_status(self):
        assert cc.variance_status(0, 0) == cc.BALANCED
        assert cc.variance_status(5, 0) == cc.OVER
        assert cc.variance_status(-5, 0) == cc.SHORT
        assert cc.variance_status(-5, 5) == cc.BALANCED


class TestInvariant:
    def test_holds_for_random_sheets(self):
        rng = random.Random(1234)
        for _ in range(500):
            items = [(rng.choice(cc.LINE_TYPES), rng.randrange(0, 100000)) for _ in range(rng.randrange(5))]
            r = run(float_amount=rng.randrange(0, 50000), counted_cash=rng.randrange(0, 200000),
                    items=items, pos_cash=rng.randrange(0, 200000),
                    pos_grand=rng.randrange(0, 500000), net_of_paid_outs=rng.random() < .5,
                    tenders=[TenderIn("t", "T", rng.randrange(0, 90000), rng.randrange(0, 90000),
                                      rng.randrange(0, 900))])
            assert_invariant(r)


class TestNoFloats:
    def test_float_dollars_rejected(self):
        with pytest.raises(TypeError):
            cc.compute_count(float_amount=200.0, counted_cash=0, to_safe=0, spent=0, cash_in=0,
                             pos_cash_entered=0, pos_grand_total=0, tenders=[],
                             pos_cash_net_of_paid_outs=False, tolerance=0,
                             mis_tender_threshold=100)

    def test_float_in_tender_rejected(self):
        with pytest.raises(TypeError):
            run(float_amount=0, counted_cash=0, pos_cash=0, pos_grand=0,
                tenders=[TenderIn("t", "T", pos=10.5, actual=0)])

    def test_float_quantity_rejected(self):
        with pytest.raises(TypeError):
            cc.counted_total({"b5": 1.5}, DENOMS)


class TestParseMoney:
    @pytest.mark.parametrize("text, cents", [
        ("12", 1200), ("12.3", 1230), ("12.30", 1230), ("$1,234.50", 123450),
        ("0.05", 5), ("", 0), ("  ", 0), (None, 0), (".50", 50), ("12.", 1200),
        ("1,000,000", 100000000), (" 7.25 ", 725),
    ])
    def test_accepts(self, text, cents):
        assert cc.parse_money(text) == cents

    @pytest.mark.parametrize("text", [
        "12.345", "-5", "abc", "$", ".", "1,23", "12,34.5", "5-", "1.2.3", "$-5", "+5",
        "１２",  # full-width digits
    ])
    def test_rejects(self, text):
        with pytest.raises(cc.InputError):
            cc.parse_money(text)

    def test_messages(self):
        with pytest.raises(cc.InputError, match="2 decimal places"):
            cc.parse_money("12.345")
        with pytest.raises(cc.InputError, match="negative"):
            cc.parse_money("-5")


class TestParseQuantity:
    @pytest.mark.parametrize("text, n", [("12", 12), ("0", 0), ("", 0), (" 3 ", 3)])
    def test_accepts(self, text, n):
        assert cc.parse_quantity(text) == n

    @pytest.mark.parametrize("text", ["1.5", "-1", "abc", "1e3", "1,000"])
    def test_rejects(self, text):
        with pytest.raises(cc.InputError):
            cc.parse_quantity(text)


class TestFormat:
    @pytest.mark.parametrize("cents, text", [
        (0, "$0.00"), (5, "$0.05"), (123450, "$1,234.50"), (-25, "-$0.25"),
        (-200000, "-$2,000.00"), (100000000, "$1,000,000.00"),
    ])
    def test_format_cad(self, cents, text):
        assert cc.format_cad(cents) == text

    def test_plain_and_input(self):
        assert cc.plain_dollars(123450) == "1234.50"
        assert cc.plain_dollars(-5) == "-0.05"
        assert cc.input_dollars(0) == ""
        assert cc.input_dollars(1230) == "12.30"


class TestBusinessDate:
    def test_before_cutoff_is_previous_day(self):
        assert cc.business_date(datetime(2026, 12, 5, 1, 30), time(6, 0)).isoformat() == "2026-12-04"

    def test_after_cutoff_is_same_day(self):
        assert cc.business_date(datetime(2026, 12, 5, 7, 0), time(6, 0)).isoformat() == "2026-12-05"

    def test_exactly_at_cutoff_is_same_day(self):
        assert cc.business_date(datetime(2026, 12, 5, 6, 0), time(6, 0)).isoformat() == "2026-12-05"

    def test_parse_cutoff(self):
        assert cc.parse_cutoff("04:30") == time(4, 30)
        assert cc.parse_cutoff("nonsense") == time(6, 0)


class TestDeposit:
    def test_cheques_add_to_the_deposit_not_the_cash(self):
        r = cc.compute_count(float_amount=20000, counted_cash=70000, to_safe=10000, spent=0,
                          cash_in=0, pos_cash_entered=60000, pos_grand_total=75000,
                          tenders=[TenderIn("interac", "Interac", 3000, 3000),
                                   TenderIn("cheque", "Cheques", 12000, 12000, in_deposit=True)],
                          pos_cash_net_of_paid_outs=False, tolerance=0, mis_tender_threshold=100)
        assert (r.bank_deposit, r.non_cash_deposit, r.total_deposit) == (60000, 12000, 72000)
        assert r.counted_cash + r.to_safe == r.bank_deposit + r.change_fund_return
        assert [t.in_deposit for t in r.tenders] == [False, True]
        assert (r.grand_variance, r.pos_check) == (0, 0)

    def test_deposit_counts_what_is_in_the_bag(self):
        """A cheque short of the POS figure: the bag holds what was received."""
        r = cc.compute_count(float_amount=0, counted_cash=0, to_safe=0, spent=0, cash_in=0,
                          pos_cash_entered=0, pos_grand_total=12000,
                          tenders=[TenderIn("cheque", "Cheques", 12000, 10000, in_deposit=True)],
                          pos_cash_net_of_paid_outs=False, tolerance=0, mis_tender_threshold=100)
        assert (r.total_deposit, r.tenders[0].variance, r.tenders[0].status) == (10000, -2000, cc.SHORT)


class TestByTotal:
    """The calculator: only the POS grand total, from one POS or two."""

    def run(self, *totals, counted=60500, tolerance=0, tenders=None, to_safe=40000, spent=4500):
        return cc.compute_by_total(
            float_amount=20000, counted_cash=counted, to_safe=to_safe, spent=spent, cash_in=0,
            pos_grand_totals=totals, tolerance=tolerance,
            tenders=tenders if tenders is not None else [
                cc.TenderIn("interac", "Interac", pos=0, actual=185050),
                cc.TenderIn("gift", "Gift", pos=0, actual=12500)])

    def test_one_over_short_against_the_grand_total(self):
        r = self.run(282550)            # Example A's figures
        assert (r.pos_cash_sales, r.expected_cash) == (85000, 60500)
        assert (r.cash_variance, r.grand_variance, r.cash_status) == (0, 0, cc.BALANCED)
        assert (r.bank_deposit, r.change_fund_return) == (80500, 20000)
        assert_invariant(r)

    @pytest.mark.parametrize("counted, variance, status", [
        (60000, -500, cc.SHORT), (61025, 525, cc.OVER)])
    def test_cash_and_grand_variance_are_the_same(self, counted, variance, status):
        r = self.run(282550, counted=counted)
        assert (r.cash_variance, r.grand_variance) == (variance, variance)
        assert (r.cash_status, r.grand_status) == (status, status)

    def test_two_pos_are_added_together(self):
        assert self.run(200000, 82550) == self.run(282550)

    def test_tips_come_off_and_the_payment_types_never_warn(self):
        tenders = [cc.TenderIn("interac", "Interac", pos=999, actual=190050, tips=5000),
                   cc.TenderIn("gift", "Gift", pos=1, actual=12500)]
        r = self.run(282550, tenders=tenders)       # any pos passed in is ignored
        assert r.cash_variance == 0
        assert [t.variance for t in r.tenders] == [0, 0]
        assert (r.pos_check, r.mis_tender, r.warnings) == (0, False, ())

    def test_only_whole_cents(self):
        with pytest.raises(TypeError):
            self.run(2825.50)

    def test_envelope_cash_starts_the_day_with_the_float(self):
        """A $300.00 party that paid a $100.00 cash deposit earlier and the
        rest by Interac today, on a $200.00 float."""
        def party(**over):
            args = dict(float_amount=20000, counted_cash=30000, to_safe=0, spent=0, cash_in=0,
                        pos_grand_totals=[30000], tolerance=0, envelope_cash=10000,
                        tenders=[cc.TenderIn("interac", "Interac", pos=0, actual=20000),
                                 cc.TenderIn("booking", "Deposits", pos=0, actual=10000)])
            return cc.compute_by_total(**{**args, **over})
        r = party()
        assert (r.expected_cash, r.cash_variance, r.grand_variance) == (30000, 0, 0)
        assert (r.bank_deposit, r.change_fund_return) == (10000, 20000)
        assert_invariant(r)
        # Paid by Interac instead: the envelope is empty and only the float is left.
        r = party(envelope_cash=0, counted_cash=20000)
        assert (r.expected_cash, r.cash_variance, r.bank_deposit) == (20000, 0, 0)
        with pytest.raises(TypeError):
            party(envelope_cash=100.0)


class TestShiftChange:
    """A shift change count: from the float (or the last handover) to a handover."""

    def shift(self, **over):
        args = dict(start_cash=20000, counted_cash=39500, pos_cash_now=30000, pos_cash_before=0,
                    to_safe=10000, spent=0, cash_in=0, pos_cash_net_of_paid_outs=False,
                    tolerance=0)
        args.update(over)
        return cc.compute_shift(**args)

    def test_first_shift(self):
        r = self.shift()
        # 200.00 float + 300.00 cash sales - 100.00 drop = 400.00 expected; 395.00 counted.
        assert (r.pos_cash_sales, r.expected_cash, r.cash_variance) == (30000, 40000, -500)
        assert r.cash_status == cc.SHORT and r.warnings == ()

    def test_later_shift_takes_the_pos_difference(self):
        r = self.shift(start_cash=39500, counted_cash=57700, pos_cash_now=50000,
                       pos_cash_before=30000, to_safe=0, spent=2000)
        assert (r.pos_cash_entered, r.pos_cash_sales) == (20000, 20000)
        assert (r.expected_cash, r.cash_variance, r.cash_status) == (57500, 200, cc.OVER)

    def test_pos_net_of_paid_outs_adds_spent_back(self):
        r = self.shift(to_safe=0, spent=2000, pos_cash_now=28000, counted_cash=48000,
                       pos_cash_net_of_paid_outs=True)
        assert (r.pos_cash_sales, r.expected_cash, r.cash_variance) == (30000, 48000, 0)
        assert r.cash_status == cc.BALANCED

    def test_tolerance(self):
        assert self.shift(tolerance=500).cash_status == cc.BALANCED
        assert self.shift(tolerance=499).cash_status == cc.SHORT

    def test_pos_total_going_down_warns(self):
        r = self.shift(pos_cash_now=10000, pos_cash_before=30000)
        assert r.pos_cash_entered == -20000
        assert r.warnings == (cc.POS_CASH_DOWN_WARNING,)

    def test_rejects_floats(self):
        with pytest.raises(TypeError):
            self.shift(start_cash=200.0)
        with pytest.raises(TypeError):
            self.shift(pos_cash_before=True)

    @pytest.mark.parametrize("net", [False, True])
    def test_shifts_add_up_to_the_closing_count(self, net):
        """Each shift starts with the cash counted at the handover before it.
        The day's float, all of the day's line items and the final POS total
        go on the closing count. Then the shifts' over/shorts add up exactly
        to the closing count's cash over/short, whatever the numbers."""
        rng = random.Random(7)
        for _ in range(200):
            float_amount = rng.randrange(0, 50000)
            start, pos_before, total = float_amount, 0, 0
            all_safe = all_spent = all_in = 0
            for _shift in range(rng.randrange(1, 5)):      # the last one is the close
                pos_now = pos_before + rng.randrange(0, 100000)
                safe, spent, cin = (rng.randrange(0, 30000) for _ in range(3))
                counted = rng.randrange(0, 150000)
                r = cc.compute_shift(start_cash=start, counted_cash=counted, pos_cash_now=pos_now,
                                     pos_cash_before=pos_before, to_safe=safe, spent=spent,
                                     cash_in=cin, pos_cash_net_of_paid_outs=net, tolerance=0)
                total += r.cash_variance
                all_safe, all_spent, all_in = all_safe + safe, all_spent + spent, all_in + cin
                start, pos_before = counted, pos_now
            day = cc.compute_count(
                float_amount=float_amount, counted_cash=start, to_safe=all_safe, spent=all_spent,
                cash_in=all_in, pos_cash_entered=pos_before, pos_grand_total=0, tenders=[],
                pos_cash_net_of_paid_outs=net, tolerance=0, mis_tender_threshold=100)
            assert total == day.cash_variance
