"""
Cash count math: parsing and formatting money, the business date, and the
float-sheet and count-sheet formulas.

Pure functions over INTEGER CENTS: no floats, no files, no settings lookups.
Every page, printout, history row, CSV and test gets its numbers from here,
so there is exactly one place where the cash math lives. Passing a float (or
a bool) where cents are expected raises TypeError rather than quietly
rounding.

The count-sheet formulas, all in cents (see compute_count):

    posCashSales      = posCashEntered + (posCashNetOfPaidOuts ? spent : 0)
    expectedCash      = float + envelopeCash + posCashSales + cashIn - toSafe - spent
    cashVariance      = countedCash - expectedCash
    netActual[t]      = actual[t] - tips[t]
    tenderVariance[t] = netActual[t] - pos[t]
    posTenderSum      = posCashSales + sum(pos[t])
    posCheck          = posGrandTotal - posTenderSum
    cashCollected     = countedCash + toSafe + spent - cashIn - float - envelopeCash
    totalCollected    = cashCollected + sum(netActual[t])
    grandVariance     = totalCollected - posGrandTotal
    bankDeposit       = countedCash + toSafe - float - cashIn
    changeFundReturn  = float + cashIn
    nonCashDeposit    = sum(actual[t] for the tenders that go in the deposit)
    totalDeposit      = bankDeposit + nonCashDeposit

and countedCash + toSafe == bankDeposit + changeFundReturn always holds.
bankDeposit is the CASH for the bank; nonCashDeposit is what else goes in
the deposit bag with it (cheques), and totalDeposit is the bag's total.

envelopeCash is cash from booking deposits paid on an earlier day and used
today. The POS has the party's full price, so the whole deposit counts as a
payment (a tender), and the envelope's cash starts the day in the drawer with
the float. A deposit missing from its envelope (empty, with a note) is a
payment with no envelope cash, so the drawer is expected to hold that much
less. Envelope cash is today's sales money, so it's in the bank deposit and
not in the change fund.

Money taken today that isn't in the POS total (a booking deposit for another
day, a gift certificate sold) never arrives here: its cash is sealed in an
envelope, not counted, and a card payment is taken off that card's actual
amount first.

A tender entered per card terminal arrives here as one actual amount (the
terminals' sum): its POS figure is one total for the drawer.

The calculator (records off) has only the POS grand total, one per POS when
several share the drawer, so there is one over/short (see compute_by_total):

    posGrandTotal = sum(posGrandTotals)
    posCashSales  = posGrandTotal - sum(netActual[t])
    cashVariance  = grandVariance = totalCollected - posGrandTotal

with expectedCash worked out as above. It shows no deposit: all the cash is
collected and a new float is made up each time.

A shift change count covers one shift: from the opening float (or the cash
counted at the shift change before) to the handover (see compute_shift):

    posCashSales  = (posCashNow - posCashBefore) + (posCashNetOfPaidOuts ? spent : 0)
    expectedCash  = startCash + posCashSales + cashIn - toSafe - spent
    cashVariance  = countedCash - expectedCash

posCashNow is the POS cash total for the day so far, from a POS report run at
the handover; posCashBefore is the same figure at the shift change before (0
for the day's first shift). The closing count's own last shift is worked out
the same way. When each shift starts with the cash counted at the handover
before it, and the closing count has the day's float and all of the day's
line items, the shifts' cash variances add up exactly to the closing count's
cashVariance.
"""

from __future__ import annotations

import re
from dataclasses import asdict, dataclass, replace
from datetime import date, datetime, time, timedelta
from typing import Iterable, Mapping, Protocol, Sequence

# --- Line-item types ---------------------------------------------------------

TO_SAFE = "TO_SAFE"     # taken from the drawer to the safe; part of the bank deposit
SPENT = "SPENT"         # paid out of the drawer and gone (tip payouts, paid-outs)
CASH_IN = "CASH_IN"     # added to the drawer from the safe (a change top-up)
LINE_TYPES = (TO_SAFE, SPENT, CASH_IN)
LINE_TYPE_LABELS = {
    TO_SAFE: "To safe",
    SPENT: "Spent",
    CASH_IN: "Cash in",
}

# --- Variance status ---------------------------------------------------------

BALANCED = "Balanced"
OVER = "Over"
SHORT = "Short"

POS_CHECK_WARNING = ("POS payment totals don't add up to the grand total. "
                     "Check the POS numbers entered.")
MIS_TENDER_WARNING = ("The payment types don't match individually, but the total "
                      "balances. A sale was likely rung under the wrong payment type.")
NEGATIVE_DEPOSIT_WARNING = ("The bank deposit comes out below zero. Check the float, "
                            "the cash count and any cash added from the safe.")
FLOAT_WARNING = "The float doesn't match the target."
POS_CASH_DOWN_WARNING = ("The POS cash total is lower than at the shift change before. "
                         "Check the figure from the POS report.")


def _cents(value, what: str = "amount") -> int:
    """``value`` if it is an int of cents; TypeError for floats, bools, text."""
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError(f"{what} must be integer cents, not {type(value).__name__}")
    return value


# --- Parsing and formatting --------------------------------------------------

class InputError(ValueError):
    """A money amount or quantity that can't be accepted; the message is
    written for the person typing it."""


class NotText(str):
    """Stands in for a field the iPad and Mac app sent as something other than
    text (api/cash_schemas.py). Never read as an amount: a JSON 1250 could be
    dollars or cents, and 12.5 isn't exact."""


_MONEY_RE = re.compile(r"^\$?(?P<whole>[0-9]{1,3}(?:,[0-9]{3})+|[0-9]*)(?:\.(?P<frac>[0-9]*))?$")
_QTY_RE = re.compile(r"^[0-9]+$")
_MAX_MONEY_CHARS = 16       # "$9,999,999,999.99"
_MAX_QTY_DIGITS = 6


def parse_money(text) -> int:
    """
    Dollars typed by a person -> integer cents. Accepts "12", "12.3",
    "12.30", "$1,234.50", "0.05" and ".50"; an empty field is 0. Rejects
    negatives, more than 2 decimal places, misplaced commas and anything
    that isn't a number, with a message to show next to the field.
    """
    if isinstance(text, NotText):
        raise InputError("Send amounts as text, like 12.50")
    if isinstance(text, bool):
        raise InputError("Enter an amount, like 12.50")
    if isinstance(text, int):
        if text < 0:
            raise InputError("Can't be negative")
        return text * 100
    s = (text or "").strip()
    if not s:
        return 0
    if s.startswith(("-", "$-", "(", "−")):
        raise InputError("Can't be negative")
    if len(s) > _MAX_MONEY_CHARS:
        raise InputError("That amount is too large")
    m = _MONEY_RE.match(s)
    if not m:
        raise InputError("Enter an amount, like 12.50")
    whole, frac = m.group("whole"), m.group("frac")
    if not whole and not frac:
        raise InputError("Enter an amount, like 12.50")
    if frac is not None and len(frac) > 2:
        raise InputError("Use at most 2 decimal places")
    dollars = int(whole.replace(",", "")) if whole else 0
    cents = int((frac or "").ljust(2, "0"))
    return dollars * 100 + cents


def parse_quantity(text) -> int:
    """A count of bills, coins or rolls: a whole number, 0 or more. Empty is 0."""
    if isinstance(text, NotText):
        raise InputError("Send counts as text, like 12")
    if isinstance(text, bool):
        raise InputError("Enter a whole number, 0 or more")
    if isinstance(text, int):
        if text < 0:
            raise InputError("Enter a whole number, 0 or more")
        return text
    s = (text or "").strip()
    if not s:
        return 0
    if not _QTY_RE.match(s):
        raise InputError("Enter a whole number, 0 or more")
    if len(s) > _MAX_QTY_DIGITS:
        raise InputError("That number is too large")
    return int(s)


def format_cad(cents: int) -> str:
    """
    Cents -> the text Intl.NumberFormat('en-CA', {style: 'currency',
    currency: 'CAD'}) gives: "$1,234.50", "-$0.25", "$0.00". Done with
    integer arithmetic so it never rounds.
    """
    _cents(cents)
    sign = "-" if cents < 0 else ""
    dollars, rest = divmod(abs(cents), 100)
    return f"{sign}${dollars:,}.{rest:02d}"


def plain_dollars(cents: int) -> str:
    """Cents -> "1234.50" (no $ or commas): for input fields and CSV files."""
    _cents(cents)
    sign = "-" if cents < 0 else ""
    dollars, rest = divmod(abs(cents), 100)
    return f"{sign}{dollars}.{rest:02d}"


def input_dollars(cents: int) -> str:
    """Cents -> what an empty-means-zero input field shows: "" for 0."""
    return "" if cents == 0 else plain_dollars(cents)


# --- Business date -----------------------------------------------------------

def parse_cutoff(text: str) -> time:
    """"HH:MM" -> time; anything unreadable falls back to 06:00."""
    try:
        hh, mm = (text or "").strip().split(":")
        return time(int(hh), int(mm))
    except (ValueError, TypeError):
        return time(6, 0)


def business_date(moment: datetime, cutoff: time) -> date:
    """
    The business date a moment belongs to: its calendar date, or the day
    before when it is earlier than the cutoff (closing runs past midnight).
    2026-12-05 01:30 with a 06:00 cutoff -> 2026-12-04.
    """
    d = moment.date()
    return d - timedelta(days=1) if moment.time() < cutoff else d


# --- Denomination counts -----------------------------------------------------

class Denom(Protocol):
    id: str
    value: int


def line_total(quantity: int, value: int) -> int:
    """quantity x denomination value (a roll's value is the whole roll)."""
    return _cents(quantity, "quantity") * _cents(value, "denomination value")


def counted_total(quantities: Mapping[str, int], denominations: Iterable[Denom]) -> int:
    """Sum of quantity x value over the denominations (missing = 0)."""
    return sum(line_total(quantities.get(d.id, 0), d.value) for d in denominations)


def line_item_totals(items: Iterable[tuple[str, int]]) -> dict[str, int]:
    """(type, amount) pairs -> {TO_SAFE: .., SPENT: .., CASH_IN: ..}."""
    totals = {t: 0 for t in LINE_TYPES}
    for kind, amount in items:
        if kind not in totals:
            raise ValueError(f"unknown line-item type {kind!r}")
        totals[kind] += _cents(amount)
    return totals


def variance_status(variance: int, tolerance: int) -> str:
    """Balanced when |v| <= tolerance, else Over (v > 0) or Short (v < 0)."""
    _cents(variance)
    if abs(variance) <= _cents(tolerance, "tolerance"):
        return BALANCED
    return OVER if variance > 0 else SHORT


# --- Float sheet -------------------------------------------------------------

@dataclass(frozen=True)
class FloatResult:
    total: int
    target: int
    difference: int      # total - target
    warn: bool           # difference != 0


def compute_float(target: int, quantities: Mapping[str, int],
                  denominations: Iterable[Denom]) -> FloatResult:
    total = counted_total(quantities, denominations)
    diff = total - _cents(target, "target")
    return FloatResult(total=total, target=target, difference=diff, warn=diff != 0)


# --- Count sheet -------------------------------------------------------------

@dataclass(frozen=True)
class TenderIn:
    """One non-cash payment type's figures. ``actual`` is already the sum of
    the item rows for an itemized tender, or of the terminals' batch totals;
    ``tips`` is 0 unless the tender includes tips. ``in_deposit``: it goes
    in the bank deposit with the cash (cheques)."""
    id: str
    name: str
    pos: int
    actual: int
    tips: int = 0
    in_deposit: bool = False


@dataclass(frozen=True)
class TenderOut:
    id: str
    name: str
    pos: int
    actual: int
    tips: int
    net_actual: int
    variance: int
    status: str
    in_deposit: bool = False


@dataclass(frozen=True)
class Offset:
    """A variance that's part of a likely mis-tender."""
    name: str
    variance: int
    status: str


@dataclass(frozen=True)
class CountResult:
    float_amount: int
    counted_cash: int
    to_safe: int
    spent: int
    cash_in: int
    pos_cash_entered: int
    pos_cash_sales: int
    expected_cash: int
    cash_variance: int
    cash_status: str
    tenders: tuple[TenderOut, ...]
    pos_tender_sum: int
    pos_grand_total: int
    pos_check: int
    cash_collected: int
    total_collected: int
    grand_variance: int
    grand_status: str
    bank_deposit: int
    change_fund_return: int
    non_cash_deposit: int
    total_deposit: int
    mis_tender: bool
    offsetting: tuple[Offset, ...]
    warnings: tuple[str, ...]
    envelope_cash: int = 0      # earlier booking deposits' cash, in the drawer with the float

    def as_dict(self) -> dict:
        return asdict(self)


def tender_actual(item_amounts: Iterable[int]) -> int:
    """An itemized tender's actual amount: the sum of its rows."""
    return sum(_cents(a) for a in item_amounts)


def compute_count(*, float_amount: int, counted_cash: int, to_safe: int, spent: int,
                  cash_in: int, pos_cash_entered: int, pos_grand_total: int,
                  tenders: Sequence[TenderIn], pos_cash_net_of_paid_outs: bool,
                  tolerance: int, mis_tender_threshold: int,
                  envelope_cash: int = 0) -> CountResult:
    """Everything the count sheet's summary shows, from its inputs."""
    for value, what in ((float_amount, "float"), (counted_cash, "counted cash"),
                        (to_safe, "to safe"), (spent, "spent"), (cash_in, "cash in"),
                        (pos_cash_entered, "POS cash"), (pos_grand_total, "POS grand total"),
                        (tolerance, "tolerance"), (mis_tender_threshold, "mis-tender threshold"),
                        (envelope_cash, "envelope cash")):
        _cents(value, what)

    pos_cash_sales = pos_cash_entered + (spent if pos_cash_net_of_paid_outs else 0)
    expected_cash = (float_amount + envelope_cash + pos_cash_sales + cash_in
                     - to_safe - spent)
    cash_variance = counted_cash - expected_cash
    cash_status = variance_status(cash_variance, tolerance)

    outs = []
    for t in tenders:
        net = _cents(t.actual, t.name) - _cents(t.tips, t.name)
        var = net - _cents(t.pos, t.name)
        outs.append(TenderOut(id=t.id, name=t.name, pos=t.pos, actual=t.actual, tips=t.tips,
                              net_actual=net, variance=var,
                              status=variance_status(var, tolerance),
                              in_deposit=bool(t.in_deposit)))

    pos_tender_sum = pos_cash_sales + sum(t.pos for t in outs)
    pos_check = pos_grand_total - pos_tender_sum

    cash_collected = counted_cash + to_safe + spent - cash_in - float_amount - envelope_cash
    total_collected = cash_collected + sum(t.net_actual for t in outs)
    grand_variance = total_collected - pos_grand_total
    grand_status = variance_status(grand_variance, tolerance)

    bank_deposit = counted_cash + to_safe - float_amount - cash_in
    change_fund_return = float_amount + cash_in
    non_cash_deposit = sum(t.actual for t in outs if t.in_deposit)
    total_deposit = bank_deposit + non_cash_deposit

    variances = [Offset("Cash", cash_variance, cash_status)] + [
        Offset(t.name, t.variance, t.status) for t in outs]
    any_over = any(v.status == OVER for v in variances)
    any_short = any(v.status == SHORT for v in variances)
    mis_tender = any_over and any_short and abs(grand_variance) <= mis_tender_threshold
    offsetting = tuple(v for v in variances if v.status != BALANCED) if mis_tender else ()

    warnings = []
    if pos_check != 0:
        warnings.append(POS_CHECK_WARNING)
    if mis_tender:
        warnings.append(MIS_TENDER_WARNING)
    if bank_deposit < 0:
        warnings.append(NEGATIVE_DEPOSIT_WARNING)

    return CountResult(
        float_amount=float_amount, counted_cash=counted_cash, to_safe=to_safe, spent=spent,
        cash_in=cash_in, pos_cash_entered=pos_cash_entered, pos_cash_sales=pos_cash_sales,
        expected_cash=expected_cash, cash_variance=cash_variance, cash_status=cash_status,
        tenders=tuple(outs), pos_tender_sum=pos_tender_sum, pos_grand_total=pos_grand_total,
        pos_check=pos_check, cash_collected=cash_collected, total_collected=total_collected,
        grand_variance=grand_variance, grand_status=grand_status, bank_deposit=bank_deposit,
        change_fund_return=change_fund_return, non_cash_deposit=non_cash_deposit,
        total_deposit=total_deposit, mis_tender=mis_tender, offsetting=offsetting,
        warnings=tuple(warnings), envelope_cash=envelope_cash,
    )


def compute_by_total(*, float_amount: int, counted_cash: int, to_safe: int, spent: int,
                     cash_in: int, pos_grand_totals: Iterable[int],
                     tenders: Sequence[TenderIn], tolerance: int,
                     envelope_cash: int = 0) -> CountResult:
    """A count checked against the POS grand total alone (one per POS, added
    up). What wasn't collected as another payment type should be cash, so
    each tender's POS figure is taken to be what was collected (any ``pos``
    passed in is ignored) and the cash variance is the whole over/short.
    No warnings: they're about the POS figures and deposit it doesn't have."""
    grand = sum(_cents(g, "POS grand total") for g in pos_grand_totals)
    matched = [replace(t, pos=_cents(t.actual, t.name) - _cents(t.tips, t.name)) for t in tenders]
    result = compute_count(
        float_amount=float_amount, counted_cash=counted_cash, to_safe=to_safe, spent=spent,
        cash_in=cash_in, pos_cash_entered=grand - sum(t.pos for t in matched),
        pos_grand_total=grand, tenders=matched, pos_cash_net_of_paid_outs=False,
        tolerance=tolerance, mis_tender_threshold=0, envelope_cash=envelope_cash)
    return replace(result, warnings=())


# --- Shift change count ------------------------------------------------------

@dataclass(frozen=True)
class ShiftResult:
    """One shift's cash, from its start (the float, or the cash counted at
    the shift change before) to its end (a handover, or the close)."""
    start_cash: int
    pos_cash_now: int
    pos_cash_before: int
    pos_cash_entered: int      # now - before: this shift's share of the POS cash total
    pos_cash_sales: int
    to_safe: int
    spent: int
    cash_in: int
    expected_cash: int
    counted_cash: int
    cash_variance: int
    cash_status: str
    warnings: tuple[str, ...]

    def as_dict(self) -> dict:
        return asdict(self)


def compute_shift(*, start_cash: int, counted_cash: int, pos_cash_now: int,
                  pos_cash_before: int, to_safe: int, spent: int, cash_in: int,
                  pos_cash_net_of_paid_outs: bool, tolerance: int) -> ShiftResult:
    """A shift's expected cash and over/short (see the module docstring)."""
    for value, what in ((start_cash, "start cash"), (counted_cash, "counted cash"),
                        (pos_cash_now, "POS cash now"), (pos_cash_before, "POS cash before"),
                        (to_safe, "to safe"), (spent, "spent"), (cash_in, "cash in"),
                        (tolerance, "tolerance")):
        _cents(value, what)
    pos_cash_entered = pos_cash_now - pos_cash_before
    pos_cash_sales = pos_cash_entered + (spent if pos_cash_net_of_paid_outs else 0)
    expected_cash = start_cash + pos_cash_sales + cash_in - to_safe - spent
    cash_variance = counted_cash - expected_cash
    return ShiftResult(
        start_cash=start_cash, pos_cash_now=pos_cash_now, pos_cash_before=pos_cash_before,
        pos_cash_entered=pos_cash_entered, pos_cash_sales=pos_cash_sales, to_safe=to_safe,
        spent=spent, cash_in=cash_in, expected_cash=expected_cash, counted_cash=counted_cash,
        cash_variance=cash_variance, cash_status=variance_status(cash_variance, tolerance),
        warnings=(POS_CASH_DOWN_WARNING,) if pos_cash_entered < 0 else (),
    )
