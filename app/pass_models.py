"""
Data models for the membership passes (the Passes tab, "Family Bowl Pass").

All money is integer cents; the HST rate is in basis points (1300 = 13%).
Dates are "YYYY-MM-DD" strings and times "HH:MM" (local), timestamps ISO
8601 like the rest of the app (see timeutil).

Two files under data/passes/ (see paths.passes_dir):

* settings.json - the PassSettings below (price, visits a month, bowlers,
  the days and hours a pass is for, exclusions, the household cap...).
* passes.json - the PassBook: every pass ever sold and the next pass number.
  Passes are cancelled, never deleted, and their numbers are never reused.

A pass holds its paid months ("periods") and its visits. A period is also
the billing record: what was charged (price before HST, the HST, the total),
how (the provider: "counter" = paid in the POS, the receipt number is the
record) and whether it was refunded. Visits snapshot what they need at the
time (the adult's name, the extra-bowler price, the bonus credits), so a
later change to the settings or the family's details never rewrites one.

Card numbers are never stored anywhere: a future automatic-billing provider
keeps only its own reference ("billing_ref" on the pass, "provider_ref" on a
period). See app/pass_billing.py.
"""

from __future__ import annotations

from typing import Optional

from pydantic import BaseModel, Field

# A pass's renewal mode.
COUNTER, AUTO = "counter", "auto"
RENEWAL_MODES = (COUNTER, AUTO)

# A period's kind and status.
NEW, RENEWAL = "new", "renewal"
PAID, REFUNDED = "paid", "refunded"

# A pass's own status (whether it's currently "on" depends on its periods).
ACTIVE, CANCELLED = "active", "cancelled"

# Warnings staff can override when recording a visit (stored on the visit).
OVERRIDE_WEEKDAY = "weekday"                # not one of the pass's days (Fri/Sat/Sun)
OVERRIDE_LATE = "after_last_start"          # starting after the last start time
OVERRIDE_EXCLUDED = "excluded"              # a holiday or school-break date
OVERRIDE_CODES = (OVERRIDE_WEEKDAY, OVERRIDE_LATE, OVERRIDE_EXCLUDED)


class Exclusion(BaseModel):
    """Dates the pass can't normally be used (a holiday, a school break)."""
    id: str
    start: str                  # YYYY-MM-DD
    end: str                    # YYYY-MM-DD, inclusive, on or after start
    label: str = ""


class PassSettings(BaseModel):
    product_name: str = "Family Bowl Pass"
    number_prefix: str = "FBP-"
    price: int = 5999                   # cents, before HST, per household per month
    hst_rate_bp: int = 1300             # basis points: 1300 = 13%
    visits_per_period: int = 2
    bowlers_included: int = 4
    max_extra_bowlers: int = 2          # the 5th and 6th bowler
    extra_bowler_price: int = 500       # cents each per visit, before HST
    bonus_credits: int = 40             # arcade credits loaded on the bonus visit (0 = none)
    bonus_on_visit: int = 2             # which visit of the month gets them
    allowed_weekdays: list[int] = Field(default_factory=lambda: [0, 1, 2, 3])  # Monday = 0
    last_start: str = "19:00"
    household_cap: Optional[int] = 50   # None = no cap
    sales_start: Optional[str] = None   # YYYY-MM-DD; None = no limit
    sales_end: Optional[str] = None
    exclusions: list[Exclusion] = Field(default_factory=list)
    expiring_days: int = 7              # the Expiring soon list looks this far ahead


class Adult(BaseModel):
    first_name: str
    last_name: str
    phone: str = ""             # stored formatted: 705-555-0123
    email: str = ""
    postal_code: str = ""       # stored A1A 1A1


class Period(BaseModel):
    """One paid membership month, and the billing record for it."""
    id: str
    start: str                  # YYYY-MM-DD
    end: str                    # YYYY-MM-DD, inclusive
    kind: str = NEW             # new | renewal
    price: int = 0              # cents before HST
    hst: int = 0
    total: int = 0
    provider: str = "counter"   # who took the payment (see pass_billing)
    pos_receipt: str = ""       # the POS receipt number (counter sales)
    paid_at: str = ""           # ISO timestamp
    sold_by: str = ""           # "admin" | "manager" | "auto"
    status: str = PAID          # paid | refunded
    refunded_at: Optional[str] = None
    refund_reason: str = ""
    provider_ref: str = ""      # a processor's charge id; never card data


class Visit(BaseModel):
    id: str
    period_id: str
    date: str                   # YYYY-MM-DD
    time: str                   # HH:MM
    number: int = 1             # which visit of its period (1..visits_per_period)
    adult: int = 0              # index into the pass's adults
    adult_name: str = ""        # snapshot of that adult's name
    bowlers: int = 1
    extra_bowlers: int = 0
    extra_charge: int = 0       # cents before HST: extra_bowlers x the price at the time
    lane: str = ""
    staff: str = ""
    credits: int = 0            # bonus arcade credits given on this visit (0 = none)
    intercard_receipt: str = ""
    credits_pending: bool = False   # credits due but not loaded yet
    credits_recorded_at: Optional[str] = None   # when a late Intercard receipt was entered
    overrides: list[str] = Field(default_factory=list)   # OVERRIDE_CODES allowed anyway
    override_reason: str = ""
    recorded_at: str = ""
    voided: bool = False
    void_reason: str = ""
    voided_at: Optional[str] = None
    voided_by: str = ""


class Pass(BaseModel):
    id: str                     # uuid hex
    number: str                 # "FBP-0001": unique, never reused
    adults: list[Adult] = Field(default_factory=list)   # 1 or 2
    notes: str = ""
    renewal_mode: str = COUNTER  # counter | auto
    billing_ref: str = ""       # a future provider's customer/token id; never card data
    created_at: str = ""
    created_by: str = ""
    status: str = ACTIVE        # active | cancelled
    cancelled_at: Optional[str] = None
    cancel_reason: str = ""
    cancelled_by: str = ""
    periods: list[Period] = Field(default_factory=list)
    visits: list[Visit] = Field(default_factory=list)


class PassBook(BaseModel):
    """The whole passes.json file."""
    next_number: int = 1
    passes: list[Pass] = Field(default_factory=list)


def default_settings() -> PassSettings:
    """First-run settings: the pilot from the business's handover."""
    return PassSettings()
