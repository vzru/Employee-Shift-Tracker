"""
Data models for the closing count sheets and float sheets (the Cash tab).

All money is integer cents. Settings (data/cash/settings.json) hold the
drawers, the non-cash payment types ("tenders"), the cash line-item
categories and the denominations. Each sheet takes a SNAPSHOT of the
settings it uses when it is created, so changing a setting later never
alters a saved sheet. Sheets are filed one JSON file per business date
(data/cash/<YYYY>/<YYYY-MM-DD>.json), holding that date's float sheets and
count sheets keyed by drawer id, plus its shift change counts (a list per
drawer, in handover order).
"""

from __future__ import annotations

from typing import Optional

from pydantic import BaseModel, Field

BILL, COIN, ROLL = "bill", "coin", "roll"
DENOM_KINDS = (BILL, COIN, ROLL)

DRAFT, FINAL = "draft", "final"

# Where a count sheet's float came from.
FROM_FLOAT_SHEET, FROM_DEFAULT, ENTERED = "float_sheet", "default", "entered"


class Denomination(BaseModel):
    id: str
    label: str              # "$20", "25¢", "$2 roll"
    value: int              # cents; a roll's value is the whole roll
    kind: str = BILL        # bill | coin | roll
    active: bool = True


class Drawer(BaseModel):
    id: str
    name: str
    default_float: int = 0                                  # cents
    default_mix: dict[str, int] = Field(default_factory=dict)  # denomination id -> quantity
    terminals: list[str] = Field(default_factory=list)      # card terminal names, in order
    extra_cashiers: bool = False    # a count can add a 2nd (3rd) cashier's float and count
    active: bool = True


# What a tender's amounts are, against the POS grand total.
PAYMENT = ""                # paid towards today's sales (Interac, cheques, certificates used)
USED_DEPOSIT = "used"       # booking deposits paid earlier for a party that's today: the POS has
                            # the full price, so they're payments. Each one's envelope has its
                            # cash, which is in the drawer, or it's MISSING (empty, with a note).
NOT_IN_POS = "taken"        # money taken today that isn't in the POS total: booking deposits for
                            # another day and gift certificates sold. Cash is sealed in an
                            # envelope; a card payment comes off that card's batch totals.
TENDER_ROLES = (PAYMENT, USED_DEPOSIT, NOT_IN_POS)

MISSING = "missing"         # a deposit for today with nothing in its envelope, however it was paid


class Tender(BaseModel):
    """A non-cash payment type: Interac, cheques, gift certificates... With a
    role other than PAYMENT or USED_DEPOSIT it isn't a payment towards today's
    sales, only money the sheet has to know about."""
    id: str
    name: str
    itemized: bool = False        # actual = sum of item rows (reference + amount)
    includes_tips: bool = False   # the actual amount includes tips (a tips field)
    per_terminal: bool = False    # actual = sum of one batch total per card terminal
    in_deposit: bool = False      # goes in the bank deposit with the cash (cheques)
    paid_by: bool = False         # itemized rows say how each was paid: cash, or a card
                                  # payment type (see TenderItem.paid_by)
    role: str = PAYMENT           # one of TENDER_ROLES
    active: bool = True

    @property
    def is_payment(self) -> bool:
        """Counts as paid towards the POS grand total."""
        return self.role in (PAYMENT, USED_DEPOSIT)


class Terminal(BaseModel):
    """A card terminal at a drawer, as a count sheet snapshots it. The id is
    its place in the drawer's list when the sheet was made ("t1", "t2"...)."""
    id: str
    name: str


class LineCategory(BaseModel):
    """A kind of cash line item: TO_SAFE, SPENT or CASH_IN (see cash_calc)."""
    id: str
    name: str
    type: str
    active: bool = True


class CashSettings(BaseModel):
    """Lists are kept in their display order. With keep_records off the Cash
    tab is only a calculator: a count is worked out as it's typed and
    nothing is saved (no float sheets, shift change counts, sign-offs,
    history, daily summary or backups)."""
    keep_records: bool = False
    denominations: list[Denomination] = Field(default_factory=list)
    drawers: list[Drawer] = Field(default_factory=list)
    tenders: list[Tender] = Field(default_factory=list)
    categories: list[LineCategory] = Field(default_factory=list)
    pos_cash_net_of_paid_outs: bool = False
    tolerance: int = 0                  # cents; |variance| up to this is Balanced
    mis_tender_threshold: int = 100     # cents
    day_cutoff: str = "06:00"           # before this time it's still yesterday's business date


# --- Snapshots ---------------------------------------------------------------

class FloatSnapshot(BaseModel):
    drawer_name: str
    target: int
    denominations: list[Denomination]
    default_mix: dict[str, int] = Field(default_factory=dict)


class CountSnapshot(BaseModel):
    drawer_name: str
    default_float: int
    denominations: list[Denomination]
    tenders: list[Tender]
    terminals: list[Terminal] = Field(default_factory=list)
    extra_cashiers: bool = False
    categories: list[LineCategory]
    pos_cash_net_of_paid_outs: bool
    tolerance: int
    mis_tender_threshold: int
    day_cutoff: str


# --- Sheets ------------------------------------------------------------------

class FloatSheet(BaseModel):
    drawer_id: str
    business_date: str                          # YYYY-MM-DD the float is FOR
    snapshot: FloatSnapshot
    counts: dict[str, int] = Field(default_factory=dict)   # denomination id -> quantity
    built_by: str = ""
    notes: str = ""
    created_at: str = ""
    updated_at: str = ""
    rev: int = 0                                # bumped on every save (stale-tab check)


class LineItem(BaseModel):
    id: str
    category_id: str
    amount: int = 0
    note: str = ""
    time: str = ""          # "HH:MM"


class TenderItem(BaseModel):
    id: str
    ref: str = ""           # certificate #, booking name or #
    amount: int = 0
    # For a tender with paid_by: "" means paid in cash (sealed in an
    # envelope right away, so never in the drawer); otherwise the
    # id of the card tender it was paid with. A card row is in that tender's
    # batch totals, so it is taken off that tender's actual amount.
    # For a deposit for today (USED_DEPOSIT): "" means its cash is in the
    # drawer, and MISSING that its envelope was empty.
    paid_by: str = ""


class CashierCount(BaseModel):
    """Another cashier working the same drawer (busy nights at Bowling),
    with their own float and cash count. Their cash is added to the
    first cashier's: one set of POS figures, one over/short. The id is
    their place on the sheet ("c2", "c3")."""
    id: str
    float_amount: int = 0
    counts: dict[str, int] = Field(default_factory=dict)


class TerminalAmount(BaseModel):
    """One card terminal's batch total for a tender (and its tips)."""
    actual: int = 0
    tips: int = 0


class TenderEntry(BaseModel):
    pos: int = 0            # one POS figure for the drawer, whatever the terminals
    actual: int = 0         # ignored for an itemized or per-terminal tender (a sum)
    tips: int = 0           # ignored unless the tender includes tips
    items: list[TenderItem] = Field(default_factory=list)
    terminals: dict[str, TerminalAmount] = Field(default_factory=dict)  # terminal id ->


class LogEntry(BaseModel):
    """One line of a count sheet's edit log. kind: reopened | change |
    finalized | moved. Changes are only logged while a sheet is reopened."""
    ts: str
    kind: str
    key: str = ""           # stable field key, to merge repeated edits of one field
    field: str = ""         # what changed, for people
    old: str = ""
    new: str = ""
    reason: str = ""
    by: str = ""            # "admin", "manager" or "" (not signed in)


class CountSheet(BaseModel):
    drawer_id: str
    business_date: str
    snapshot: CountSnapshot
    status: str = DRAFT
    float_amount: int = 0
    float_source: str = FROM_DEFAULT
    counts: dict[str, int] = Field(default_factory=dict)
    cashiers: list[CashierCount] = Field(default_factory=list)  # after the first (above)
    line_items: list[LineItem] = Field(default_factory=list)
    pos_cash: int = 0
    pos_grand_total: int = 0
    tenders: dict[str, TenderEntry] = Field(default_factory=dict)
    counted_by: str = ""
    second_person: str = ""
    notes: str = ""
    created_at: str = ""
    updated_at: str = ""
    finalized_at: Optional[str] = None
    reopen_reason: str = ""     # set while reopened; changes are logged with it
    summary: Optional[dict] = None  # the computed results, stored when finalized
    log: list[LogEntry] = Field(default_factory=list)
    rev: int = 0


class CalcSheet(CountSheet):
    """The calculator's sheet (keep_records off), never stored. From the POS
    it takes only the grand total, so pos_cash and the tenders' pos aren't
    used. Every other POS on the same drawer has its own grand total in
    more_pos, added to the first one's."""
    more_pos: list[int] = Field(default_factory=list)


class ShiftSnapshot(BaseModel):
    drawer_name: str
    default_float: int
    denominations: list[Denomination]
    categories: list[LineCategory]
    pos_cash_net_of_paid_outs: bool
    tolerance: int
    day_cutoff: str


class ShiftCount(BaseModel):
    """A count at a shift change. The person finishing counts the drawer
    and the person taking over checks the count and signs too; the drawer
    then carries on as it is. Only the day's first shift change uses its
    float fields (that shift started with the float); a later one starts
    with the cash counted at the shift change before it."""
    id: str
    drawer_id: str
    business_date: str
    snapshot: ShiftSnapshot
    time: str = ""              # the handover, "HH:MM"
    status: str = DRAFT         # draft | final (signed off)
    float_amount: int = 0
    float_source: str = FROM_DEFAULT
    counts: dict[str, int] = Field(default_factory=dict)
    line_items: list[LineItem] = Field(default_factory=list)   # during the shift that's ending
    pos_cash: int = 0           # the POS cash total for the day so far (from a POS report)
    counted_by: str = ""        # handing the drawer over
    verified_by: str = ""       # taking the drawer over
    notes: str = ""
    created_at: str = ""
    updated_at: str = ""
    finalized_at: Optional[str] = None
    reopen_reason: str = ""
    summary: Optional[dict] = None  # the computed results, stored when signed off
    log: list[LogEntry] = Field(default_factory=list)
    rev: int = 0


class CashDay(BaseModel):
    floats: dict[str, FloatSheet] = Field(default_factory=dict)   # drawer id -> sheet
    counts: dict[str, CountSheet] = Field(default_factory=dict)
    shifts: dict[str, list[ShiftCount]] = Field(default_factory=dict)  # drawer id -> handover order


# --- Seed settings -----------------------------------------------------------

def default_denominations() -> list[Denomination]:
    """Canadian money, no pennies. Rolls are entered as a number of rolls."""
    rows = [
        ("b100", "$100", 10000, BILL), ("b50", "$50", 5000, BILL), ("b20", "$20", 2000, BILL),
        ("b10", "$10", 1000, BILL), ("b5", "$5", 500, BILL),
        ("c2", "$2", 200, COIN), ("c1", "$1", 100, COIN), ("c025", "25¢", 25, COIN),
        ("c010", "10¢", 10, COIN), ("c005", "5¢", 5, COIN),
        ("r2", "$2 roll", 5000, ROLL), ("r1", "$1 roll", 2500, ROLL),
        ("r025", "25¢ roll", 1000, ROLL), ("r010", "10¢ roll", 500, ROLL),
        ("r005", "5¢ roll", 200, ROLL),
    ]
    return [Denomination(id=i, label=l, value=v, kind=k) for i, l, v, k in rows]


def default_settings() -> CashSettings:
    """First-run settings. The drawers and floats are placeholders to change."""
    from .cash_calc import CASH_IN, SPENT, TO_SAFE
    return CashSettings(
        denominations=default_denominations(),
        drawers=[
            Drawer(id="bowling", name="Bowling", default_float=50000,
                   terminals=["Terminal 1", "Terminal 2"], extra_cashiers=True),
            Drawer(id="bar1", name="Bar 1", default_float=50000, terminals=["Terminal 1"]),
            Drawer(id="bar2", name="Bar 2", default_float=50000, terminals=["Terminal 1"]),
        ],
        # Credit cards go through the Interac terminals and are in its totals.
        # A count sheet can add more terminals than a drawer starts with.
        # The POS total has a party's full price, but not booking deposits
        # taken for another day or gift certificates sold.
        tenders=[
            Tender(id="interac", name="Interac", per_terminal=True),
            Tender(id="cheque", name="Cheques", itemized=True, in_deposit=True),
            Tender(id="gift", name="Gift certificates used", itemized=True),
            Tender(id="booking", name="Deposits for today", itemized=True, paid_by=True,
                   role=USED_DEPOSIT),
            Tender(id="booking_new", name="Deposits for another day", itemized=True,
                   paid_by=True, role=NOT_IN_POS),
            Tender(id="gift_sold", name="Gift certificates sold", itemized=True,
                   paid_by=True, role=NOT_IN_POS),
        ],
        categories=[
            LineCategory(id="drop", name="Cash drop to safe", type=TO_SAFE),
            LineCategory(id="tips", name="Tip payout", type=SPENT),
            LineCategory(id="paidout", name="Paid-out / petty cash", type=SPENT),
            LineCategory(id="other", name="Other cash out", type=SPENT),
            LineCategory(id="change", name="Change added from safe", type=CASH_IN),
        ],
    )


# Names these payment types were seeded with before.
_OLD_NAMES = {
    "gift": ("Gift certificates",),
    "booking": ("Booking deposits", "Booking deposits used today"),
    "booking_new": ("Booking deposits for another day",),
}


def upgrade_settings(raw: dict) -> dict:
    """Settings as read from the file, with the payment types brought up to
    date. Ones still called what they were first named get today's names. If
    they were saved before roles existed, the one booking deposits list
    becomes the deposits for today, with a new list for the ones taken for
    another day, and gift certificates sold get their own list too. Those
    first had a role of their own, "sold", as if they were in the POS total.
    A name or an off switch someone set is kept. Saved sheets aren't touched:
    they have their own snapshot."""
    tenders = raw.get("tenders") or []
    seeded = {t.id: t for t in default_settings().tenders}
    names = {str(t.get("name", "")).casefold() for t in tenders}

    def updated(t: dict) -> dict:
        if t.get("role") == "sold":
            t = {**t, "role": NOT_IN_POS, "paid_by": True}
        new = seeded.get(t.get("id"))
        if (new and t.get("name") in _OLD_NAMES.get(new.id, ())
                and new.name.casefold() not in names):
            return {**t, "name": new.name}
        return t

    tenders = [updated(t) for t in tenders]
    if not tenders or any("role" in t for t in tenders):
        return {**raw, "tenders": tenders}
    out, added = [], []
    for old in tenders:
        t = {**old, "role": PAYMENT}
        if t.get("id") in ("gift", "booking") and t.get("itemized"):
            new = seeded[t["id"]]
            t["role"] = new.role
            t["paid_by"] = new.paid_by
            extra = seeded["gift_sold" if t["id"] == "gift" else "booking_new"]
            if extra.name.casefold() not in names:
                added.append({**extra.model_dump(), "active": t.get("active", True)})
        out.append(t)
    order = list(seeded)
    return {**raw, "tenders": out + sorted(added, key=lambda t: order.index(t["id"]))}
