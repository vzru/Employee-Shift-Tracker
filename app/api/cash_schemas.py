"""
The shapes of the Cash API (api/cash.py), as app/cash.py and
app/cash_sheets.py make them.

Money never travels as a JSON number that means dollars. In a ``form`` an
amount is typed text ("12.50", "" for none) and a count is text too ("7"). In
a ``view``, and wherever else it's only shown, it's display text
("$1,234.50"). The whole numbers in a ``snapshot``, and in the summary's
``cells``, are cents.
"""

from __future__ import annotations

from datetime import date
from typing import Annotated, Any, Literal, Optional

from pydantic import ConfigDict, Field, PlainValidator, RootModel, SkipValidation

from ..cash import MAX_CASHIERS, MAX_POS, MAX_ROWS, MAX_TERMINALS
from ..cash_calc import NotText
from ..cash_models import CountSnapshot, FloatSnapshot, ShiftSnapshot
from .schemas import ApiModel, LocalTime

Status = Literal["draft", "final"]


# --- What's typed -----------------------------------------------------------------

def _typed(value: Any) -> str:
    """Text as it is. Anything else gets its own message on its own field
    (see NotText), so the rest of the form is still saved."""
    return value if isinstance(value, str) else NotText("not text")


class _Text:
    """What a typed field is in the schema. Made anew for each field: pydantic
    writes a field's default into what it gets, and with WithJsonSchema's one
    dict that would show on every other field of the type."""

    def __init__(self, description: str, *examples: str):
        self.description, self.examples = description, examples

    def __get_pydantic_json_schema__(self, _core, _handler) -> dict:
        return {"type": "string", "description": self.description,
                "examples": list(self.examples)}


Amount = Annotated[str, PlainValidator(_typed),
                   _Text("Dollars as typed; empty for none.", "12.50", "$1,234.50", "")]
Count = Annotated[str, PlainValidator(_typed),
                  _Text("A whole number as typed; empty for none.", "7", "")]
# A row's id: made by the device for a new row, and then kept. Errors name it.
RowId = Annotated[str, Field(pattern=r"^[A-Za-z0-9_-]{1,40}$")]


class CashLineItem(ApiModel):
    id: RowId
    category_id: str = ""
    amount: Amount = ""
    note: str = ""
    time: str = Field(default="", description="HH:MM, or empty.")


class CashTenderItem(ApiModel):
    id: RowId
    ref: str = ""
    amount: Amount = ""
    paid_by: str = Field(default="", description=(
        "Empty for cash, or the id of the card payment type it was paid with. For a deposit "
        "for today (role \"used\"): empty when its cash is in, \"missing\" when it isn't."))


class CashTerminal(ApiModel):
    id: str = ""
    name: str = ""


class CashTerminalAmounts(ApiModel):
    actual: Amount = ""
    tips: Amount = ""


class CashTenderForm(ApiModel):
    pos: Amount = ""
    actual: Amount = ""
    tips: Amount = ""
    items: list[CashTenderItem] = Field(default=[], max_length=MAX_ROWS)
    terminals: dict[str, CashTerminalAmounts] = {}


class CashCashier(ApiModel):
    id: str = ""
    float: Amount = ""
    counts: dict[str, Count] = {}


class CashCountForm(ApiModel):
    """A count sheet as typed. The calculator's has no ``pos_cash`` and no
    ``pos`` in its ``tenders``, and has ``more_pos``."""
    float: Amount = ""
    float_source: str = Field(default="", description=(
        "Send \"entered\" for a float typed over, \"auto\" to go back to the prefilled one, "
        "and otherwise what it was."))
    counts: dict[str, Count] = {}
    cashiers: list[CashCashier] = Field(default=[], max_length=MAX_CASHIERS - 1)
    line_items: list[CashLineItem] = Field(default=[], max_length=MAX_ROWS)
    pos_cash: Amount = ""
    pos_grand_total: Amount = ""
    more_pos: list[Amount] = Field(default=[], max_length=MAX_POS - 1)
    terminals: list[CashTerminal] = Field(default=[], max_length=MAX_TERMINALS)
    tenders: dict[str, CashTenderForm] = {}
    counted_by: str = ""
    second_person: str = ""
    notes: str = ""


class CashFloatForm(ApiModel):
    counts: dict[str, Count] = {}
    built_by: str = ""
    notes: str = ""


class CashShiftForm(ApiModel):
    time: str = Field(default="", description="The handover, HH:MM, or empty.")
    float: Amount = ""
    float_source: str = ""
    counts: dict[str, Count] = {}
    line_items: list[CashLineItem] = Field(default=[], max_length=MAX_ROWS)
    pos_cash: Amount = ""
    counted_by: str = ""
    verified_by: str = ""
    notes: str = ""


# --- Requests -----------------------------------------------------------------------

Rev = Annotated[int, Field(strict=True, ge=0, description=(
    "The rev this was made from: of the last answer, or 0 for a sheet never saved."))]


class CashCountSave(ApiModel):
    rev: Rev
    form: CashCountForm


class CashCountCalculate(ApiModel):
    form: CashCountForm


class CashFloatSave(ApiModel):
    rev: Rev
    form: CashFloatForm


class CashShiftSave(ApiModel):
    rev: Rev
    form: CashShiftForm


class CashReopen(ApiModel):
    reason: str = Field(default="", description="Required, and kept in the edit log.")


class CashMove(ApiModel):
    new_date: str = Field(json_schema_extra={"format": "date"}, examples=["2027-01-02"])


# --- Around a sheet --------------------------------------------------------------------

class CashTab(ApiModel):
    id: str
    name: str
    status: str


class CashStep(ApiModel):
    id: str = Field(description="A shift change count's id, or \"count\" for the closing count.")
    label: str
    status: str


class CashSteps(ApiModel):
    items: list[CashStep]
    current: str
    # A shift change can be started (one that's open already is another thing).
    can_start: bool
    has_shifts: bool


class CashLogRow(ApiModel):
    ts: str = Field(description="Display text, in the main PC's time: 2026-12-04 22:10.")
    kind: str
    field: str
    old: str
    new: str
    reason: str
    by: str


class CashSegment(ApiModel):
    """One shift of the day: from the opening, or the shift change before, to
    a shift change or the close (``id`` null)."""
    label: str
    id: Optional[str]
    by: str
    second: str
    status: str
    final: bool
    start: str
    counted: str
    expected: str
    variance: str
    cash_status: str


class CashShiftItem(ApiModel):
    """A line item from a shift change count."""
    shift: str
    category: str
    type: str
    amount: str
    note: str
    time: str


class CashNamedAmount(ApiModel):
    name: str
    amount: str


# --- The day -------------------------------------------------------------------------------

class CashFloatCard(ApiModel):
    total: str
    difference: str
    warn: bool
    built_by: str


class CashOpenShift(ApiModel):
    id: str
    time: str


class CashCard(ApiModel):
    """A drawer on the Cash home. The last five are there only once it has a
    count sheet."""
    id: str
    name: str
    count_status: str
    tonight: Optional[CashFloatCard]
    tomorrow: Optional[CashFloatCard]
    active: bool
    shifts: list[CashSegment]
    open_shift: Optional[CashOpenShift]
    can_start_shift: bool
    cash_variance: str = ""
    cash_status: str = ""
    grand_variance: str = ""
    grand_status: str = ""
    counted_cash: str = ""


class CashDayAnswer(ApiModel):
    date: date
    # Today's business date: before the day cutoff it's still yesterday.
    business_today: date
    label: str
    cards: list[CashCard]


# --- A count sheet's figures ------------------------------------------------------------------

class CashTenderView(ApiModel):
    id: str
    name: str
    itemized: bool
    includes_tips: bool
    # False for money taken today that isn't in the POS total.
    payment: bool
    # Only on a payment.
    missing: str = ""
    pos: str
    actual: str
    tips: str
    net: str
    variance: str
    status: str
    typed: str
    taken_off: str
    taken_off_label: str
    split: list[CashNamedAmount]


class CashNonCash(ApiModel):
    pos: str
    actual: str
    net: str
    tips: str
    has_tips: bool
    variance: str
    status: str


class CashStepPart(ApiModel):
    name: str
    amount: str
    # Explains the one above it; not added up with the others.
    under: bool


class CashCalcStep(ApiModel):
    sign: str
    name: str
    amount: str
    parts: list[CashStepPart]


class CashOffset(ApiModel):
    name: str
    variance: str
    status: str


class CashCountSummary(ApiModel):
    float: str
    envelope_cash: str
    counted_cash: str
    to_safe: str
    spent: str
    cash_in: str
    pos_cash_entered: str
    pos_cash_sales: str
    pos_net: bool
    expected_cash: str
    cash_variance: str
    cash_status: str
    tenders: list[CashTenderView]
    non_cash: CashNonCash
    paid_today: str
    # From the float to the expected cash; only the calculator has them.
    steps: list[CashCalcStep]
    # Counted cash and paid_today together, and from there to
    # total_collected, which should match the POS total (the steps are only
    # the calculator's).
    drawer_total: str
    drawer_steps: list[CashCalcStep]
    pos_tender_sum: str
    pos_grand_total: str
    pos_check: str
    pos_check_ok: bool
    cash_collected: str
    total_collected: str
    grand_variance: str
    grand_status: str
    bank_deposit: str
    bank_negative: bool
    total_deposit: str
    deposit_parts: list[CashNamedAmount]
    change_fund_return: str
    tolerance: str
    warnings: list[str]
    mis_tender: bool
    offsetting: list[CashOffset]


class CashCountView(ApiModel):
    """The figures, worked out by the main PC, as display text."""
    lines: dict[str, str]
    group_totals: dict[str, str]
    cashier_counted: list[str]
    first_float: str
    line_totals: dict[str, str]
    float_source: str
    float_source_label: str
    float_text: str
    # The day's first shift change count has the float, so it isn't typed here.
    float_locked: bool
    shift_items: list[CashShiftItem]
    shifts: list[CashSegment]
    summary: CashCountSummary


class CashLimits(ApiModel):
    max_cashiers: int
    max_terminals: int
    base_terminals: int
    default_float: str
    per_terminal: list[str]
    max_pos: int


class CashCountAnswer(ApiModel):
    date: date
    drawer: str
    drawer_name: str
    rev: int
    status: Status
    final: bool
    saved: bool
    status_label: Literal["Not counted", "Draft", "Reopened", "Final"]
    finalized_at: Optional[LocalTime]
    reopen_reason: str
    # False: this is the calculator, a blank sheet nothing of is ever saved.
    keep_records: bool
    snapshot: CountSnapshot
    form: CashCountForm
    view: CashCountView
    tabs: list[CashTab]
    steps: Optional[CashSteps]
    can_move: bool
    log: list[CashLogRow]
    names: list[str]
    limits: CashLimits


class CashCountSaved(ApiModel):
    """``errors`` has a message for each field that couldn't be read, which
    kept its last good value; the rest was saved."""
    rev: int
    errors: dict[str, str]
    view: CashCountView
    status: Status
    saved_at: str
    float_text: str = Field(default="", description=(
        "The prefilled float. The key is left out once the float is typed over."))


# --- A float sheet --------------------------------------------------------------------------------

class CashFloatView(ApiModel):
    lines: dict[str, str]
    group_totals: dict[str, str]
    total: str
    target: str
    difference: str
    warn: bool


class CashFloatAnswer(ApiModel):
    date: date
    drawer: str
    drawer_name: str
    rev: int
    saved: bool
    updated_at: str = Field(description="A date-time with its offset; empty if never saved.")
    snapshot: FloatSnapshot
    form: CashFloatForm
    view: CashFloatView
    mix: dict[str, str]
    tabs: list[CashTab]
    names: list[str]


class CashFloatSaved(ApiModel):
    rev: int
    errors: dict[str, str]
    view: CashFloatView
    saved_at: str


# --- A shift change count -------------------------------------------------------------------------

class CashShiftSummary(ApiModel):
    start_cash: str
    start_label: str
    before_label: str
    pos_cash_now: str
    pos_cash_before: str
    pos_cash_entered: str
    pos_cash_sales: str
    pos_net: bool
    to_safe: str
    spent: str
    cash_in: str
    expected_cash: str
    counted_cash: str
    cash_variance: str
    cash_status: str
    warnings: list[str]
    tolerance: str


class CashShiftView(ApiModel):
    lines: dict[str, str]
    group_totals: dict[str, str]
    line_totals: dict[str, str]
    float_source: str
    float_source_label: str
    float_text: str
    summary: CashShiftSummary


class CashShiftAnswer(ApiModel):
    date: date
    drawer: str
    drawer_name: str
    id: str
    time: str
    rev: int
    status: Status
    final: bool
    status_label: Literal["Draft", "Reopened", "Signed off"]
    # The day's first has the float on it.
    first: bool
    can_delete: bool
    reopen_reason: str
    snapshot: ShiftSnapshot
    form: CashShiftForm
    view: CashShiftView
    tabs: list[CashTab]
    steps: CashSteps
    log: list[CashLogRow]
    names: list[str]


class CashShiftSaved(ApiModel):
    """As CashCountSaved."""
    rev: int
    errors: dict[str, str]
    view: CashShiftView
    status: Status
    saved_at: str
    float_text: str = Field(default="", description=(
        "The prefilled float, on the day's first shift change only. The key is left out once "
        "the float is typed over."))


class CashOk(ApiModel):
    ok: Literal[True]


class CashMoved(ApiModel):
    date: date
    drawer: str


# --- The daily summary ----------------------------------------------------------------------------

class CashColumnSheet(ApiModel):
    counted_by: str
    second_person: str


class CashColumn(ApiModel):
    id: str
    name: str
    status: str
    # Null when the drawer wasn't counted.
    sheet: Optional[CashColumnSheet]


class CashSummaryRow(ApiModel):
    """A line of the summary: a cell for each column, in cents (null: not
    counted), and the same as display text."""
    label: str
    cells: list[Optional[int]]
    total: Optional[int]
    kind: Literal["money", "variance"]
    strong: bool
    cells_text: list[str]
    total_text: str
    statuses: list[str]
    total_status: str


class CashShiftRow(CashSegment):
    drawer: str


class CashSummaryItem(CashShiftItem):
    drawer: str


class CashSummary(ApiModel):
    date: date
    columns: list[CashColumn]
    sections: list[tuple[str, list[CashSummaryRow]]] = Field(
        description="Each is its title, then its rows.")
    line_items: list[CashSummaryItem]
    shift_rows: list[CashShiftRow]
    bank_deposit: str
    bank_negative: bool
    deposit_parts: list[tuple[str, str]] = Field(description="Each is a name, then its amount.")
    drafts: list[str]
    missing: list[str]
    warnings: list[tuple[str, str]] = Field(description="Each is a drawer, then its warning.")


# --- History --------------------------------------------------------------------------------------

class CashTenderResult(ApiModel):
    id: str
    name: str
    pos: str
    actual: str
    tips: str
    net_actual: str
    variance: str
    status: str
    in_deposit: bool


class CashCountResult(ApiModel):
    float_amount: str
    counted_cash: str
    to_safe: str
    spent: str
    cash_in: str
    pos_cash_entered: str
    pos_cash_sales: str
    expected_cash: str
    cash_variance: str
    cash_status: str
    tenders: list[CashTenderResult]
    pos_tender_sum: str
    pos_grand_total: str
    pos_check: str
    cash_collected: str
    total_collected: str
    grand_variance: str
    grand_status: str
    bank_deposit: str
    change_fund_return: str
    non_cash_deposit: str
    total_deposit: str
    mis_tender: bool
    offsetting: list[CashOffset]
    warnings: list[str]
    envelope_cash: str


class CashShiftResult(ApiModel):
    start_cash: str
    pos_cash_now: str
    pos_cash_before: str
    pos_cash_entered: str
    pos_cash_sales: str
    to_safe: str
    spent: str
    cash_in: str
    expected_cash: str
    counted_cash: str
    cash_variance: str
    cash_status: str
    warnings: list[str]


class CashFloatResult(ApiModel):
    total: str
    target: str
    difference: str
    warn: bool


class CashHistoryRow(ApiModel):
    """A sheet. Exactly one of the three results is there, for its kind; the
    others are null."""
    date: date
    drawer_id: str
    drawer: str
    kind: Literal["count", "shift", "float"]
    # A shift change count's, to open it; null for the others.
    id: Optional[str]
    sheet: str
    status: str
    by: str
    second: str
    result: Optional[CashCountResult]
    shift_result: Optional[CashShiftResult]
    float_result: Optional[CashFloatResult]


class CashDrawerOption(ApiModel):
    id: str
    name: str


class CashHistory(ApiModel):
    """``start``, ``end``, ``drawer`` and ``kind`` are the filters as used."""
    start: date
    end: date
    drawer: str
    kind: Literal["", "count", "shift", "float"]
    drawers: list[CashDrawerOption]
    rows: list[CashHistoryRow]


# --- The settings ---------------------------------------------------------------------------------
# A list is replaced whole, so a row needs everything that can be edited on
# it: left out, it would be reset (a drawer's float to $0.00). ``saved`` and
# ``mix_total`` are only for showing, and can be sent back or left out.

_NEW = Field(default="", pattern=r"^[A-Za-z0-9_-]{0,40}$", description="Empty for a new row.")
_SHOWN = Field(default=False, description="On a row from the main PC. Ignored when sent.")


class CashDenominationRow(ApiModel):
    id: str = _NEW
    label: str
    value: Amount
    kind: Literal["bill", "coin", "roll"]
    active: bool = Field(strict=True)
    saved: bool = _SHOWN


class CashDrawerRow(ApiModel):
    id: str = _NEW
    name: str
    default_float: Amount
    default_mix: dict[str, Count]
    terminals: str = Field(description="Names, with commas between them.")
    extra_cashiers: bool = Field(strict=True)
    mix_total: str = Field(default="", description="Display text. Ignored when sent.")
    active: bool = Field(strict=True)
    saved: bool = _SHOWN


class CashTenderRow(ApiModel):
    id: str = _NEW
    name: str
    itemized: bool = Field(strict=True)
    includes_tips: bool = Field(strict=True)
    per_terminal: bool = Field(strict=True)
    in_deposit: bool = Field(strict=True)
    paid_by: bool = Field(strict=True)
    role: Literal["", "used", "taken"]
    active: bool = Field(strict=True)
    saved: bool = _SHOWN


class CashCategoryRow(ApiModel):
    id: str = _NEW
    name: str
    type: Literal["TO_SAFE", "SPENT", "CASH_IN"]
    active: bool = Field(strict=True)
    saved: bool = _SHOWN


class CashSettingsForm(ApiModel):
    keep_records: bool = Field(strict=True)
    day_cutoff: str
    pos_cash_net_of_paid_outs: bool = Field(strict=True)
    tolerance: Amount
    mis_tender_threshold: Amount
    denominations: list[CashDenominationRow] = Field(max_length=MAX_ROWS)
    drawers: list[CashDrawerRow] = Field(max_length=MAX_ROWS)
    tenders: list[CashTenderRow] = Field(max_length=MAX_ROWS)
    categories: list[CashCategoryRow] = Field(max_length=MAX_ROWS)


class CashSettingsAnswer(CashSettingsForm):
    version: str


def _only_version_required(schema: dict) -> None:
    schema["required"] = ["version"]


class CashSettingsChanges(CashSettingsAnswer):
    """The version, and the fields that change."""
    model_config = ConfigDict(json_schema_extra=_only_version_required)


class CashSettingsPatch(RootModel):
    # Merged into the settings before it's checked (see edits.patched), so
    # only the schema says what's in it.
    root: Annotated[CashSettingsChanges, SkipValidation]
