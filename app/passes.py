"""
The Passes tab's data and rules: membership passes (the "Family Bowl Pass").

A household buys a month of visits at the counter: two one-hour visits on
one lane for up to four bowlers, a bonus of arcade credits on the second
visit, and unused visits expire when the month ends. Up to two adults are
registered; one of them has to come to each visit. Staff find a pass by its
number (or an adult's name or phone) and record each visit here.

Who can do what (the pages check the sign-in; this module takes the
signed-in role as ``by``: "admin", "manager", or "" for nobody):

* Anyone at the main PC, without a login: find a pass, see it, record a
  visit, record a late Intercard receipt, print the pass slip. Those pages
  show names, status, dates, visits left and the visit history, never the
  phone, email or postal code (search by phone works but never shows it).
* A manager or admin: sell a pass, renew, edit a family's details, cancel
  (with refunds) and reinstate, void a visit, and the Expiring soon list,
  the pilot report and the CSV exports (which include contact details).
* Admin only: the pass settings (see settings_from_form / update_settings).

This app is the register, not the till: payment is taken in the POS
(Brunswick Sync) and its receipt number is recorded with each sale and
renewal. The price before HST, the HST and the total are worked out here
from the settings (integer cents; HST rounds half up).

Storage: data/passes/settings.json and data/passes/passes.json, both
through storage.py (atomic, serialized writes). Every change reads the pass
book and writes it back under the storage lock, so two counters can't both
record "the second visit" of the same month.

Rules a visit is checked against (redeem): hard blocks that can't be
overridden (cancelled, no paid month covering today, the month's visits all
used, already a visit today, more bowlers than allowed, an adult who isn't
registered) and warnings staff can allow anyway with a typed reason (not
one of the pass's days, after the last start time, a holiday or school
break). The reason is stored on the visit and in the audit log.

Privacy: phone, email and postal code never go into the audit log; entries
name the pass by its number. Errors are PassError subclasses with a message
written for staff.
"""

from __future__ import annotations

import calendar
import csv
import io
import re
import uuid
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import Iterable, Mapping, Optional

from . import audit, cash_calc as cc, pass_billing, paths, storage
from .pass_models import (
    ACTIVE, AUTO, CANCELLED, COUNTER, NEW, OVERRIDE_CODES, OVERRIDE_EXCLUDED, OVERRIDE_LATE,
    OVERRIDE_WEEKDAY, PAID, REFUNDED, RENEWAL, RENEWAL_MODES, Adult, Exclusion, Pass, PassBook,
    PassSettings, Period, Visit, default_settings,
)
from .timeutil import format_ampm, now_local, parse_hhmm, parse_iso, to_iso

# --- Limits and labels ---------------------------------------------------------

MAX_NAME = 60
MAX_EMAIL = 120
MAX_NOTE = 2000
MAX_REF = 60            # POS and Intercard receipt numbers
MAX_REASON = 300
MAX_LABEL = 80          # an exclusion's label
MAX_LANE = 10
MAX_STAFF = 60
MAX_PRODUCT = 60
MAX_PREFIX = 10
MAX_QUERY = 80
MAX_ADULTS = 2
LAPSED_DAYS = 30        # the Expiring soon page lists passes that lapsed this recently

ADULT_FIELDS = ("first_name", "last_name", "phone", "email", "postal_code")
CONTACT_FIELDS = ("phone", "email", "postal_code")   # login-only, never in the audit log

# A pass's state on a date (see pass_state).
STATE_ACTIVE = "active"         # a paid month covers the date
STATE_UPCOMING = "upcoming"     # its paid month starts later
STATE_EXPIRED = "expired"       # its last paid month has ended
STATE_NONE = "none"             # no paid month at all (e.g. all refunded)
STATE_CANCELLED = "cancelled"
STATE_TONES = {STATE_ACTIVE: "ok", STATE_UPCOMING: "info", STATE_EXPIRED: "muted",
               STATE_NONE: "muted", STATE_CANCELLED: "bad"}
_STATE_ORDER = {STATE_ACTIVE: 0, STATE_UPCOMING: 1, STATE_EXPIRED: 2, STATE_NONE: 3,
                STATE_CANCELLED: 4}

# Hard blocks on a visit (VisitBlocked.code).
BLOCK_CANCELLED = "cancelled"
BLOCK_NO_PERIOD = "no_period"
BLOCK_USED_UP = "used_up"
BLOCK_TODAY = "already_today"

OVERRIDE_LABELS = {
    OVERRIDE_WEEKDAY: "Not a pass day",
    OVERRIDE_LATE: "After the last start time",
    OVERRIDE_EXCLUDED: "Holiday or school break",
}
RENEWAL_MODE_LABELS = {COUNTER: "Renews at the counter", AUTO: "Automatic monthly billing"}
AUTO_UNAVAILABLE = "Automatic billing isn't set up yet"
KIND_LABELS = {NEW: "New pass", RENEWAL: "Renewal"}
PERIOD_STATUS_LABELS = {PAID: "Paid", REFUNDED: "Refunded"}
MATCH_LABELS = {"number": "Pass number", "name": "Name", "phone": "Phone"}

PAYMENT_NOTE = ("Take the payment in the POS first. This only records the sale and its POS "
                "receipt number.")
EXTRA_PRICE_NOTE = ("Extra bowlers are recorded at the price before HST, like the pass price. "
                    "Take their payment in the POS.")
REPORT_POS_NOTE = ("Arcade reloads, food sales and customer waits are tracked in the POS, "
                   "not here.")

WEEKDAY_NAMES = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")

_TIME_RE = re.compile(r"^([01][0-9]|2[0-3]):[0-5][0-9]$")
_POSTAL_RE = re.compile(r"^[A-Z][0-9][A-Z][0-9][A-Z][0-9]$")
_PREFIX_RE = re.compile(r"^[A-Za-z0-9-]*$")
_NUMBER_HEAD_RE = re.compile(r"^[A-Za-z0-9#\s-]*$")
_PERCENT_RE = re.compile(r"^[0-9]{1,3}(\.[0-9]{0,2})?$")
# Plain 0-9 only: str.isdigit() also takes "²" or "①", which int() refuses.
_WHOLE_RE = re.compile(r"[0-9]{1,7}")


# --- Errors --------------------------------------------------------------------

class PassError(Exception):
    """Something that can't be done, with a message for staff."""


class NotFound(PassError):
    """No pass (or visit, or exclusion) with that number or id."""


class SalesClosed(PassError):
    """Today is outside the pass sales window."""


class CapReached(PassError):
    """The cap on active households is reached: no new household can join."""


class VisitBlocked(PassError):
    """A hard block on recording a visit (can't be overridden). ``code`` is
    one of the BLOCK_ constants."""

    def __init__(self, message: str, code: str = ""):
        super().__init__(message)
        self.code = code


class FormError(PassError):
    """Fields that can't be accepted: ``errors`` is {form field name:
    message}, to show next to each field. str() is the one message when
    there is only one, for a flash message."""

    def __init__(self, errors: dict[str, str]):
        self.errors = dict(errors)
        msgs = list(self.errors.values())
        super().__init__(msgs[0] if len(msgs) == 1 else "Check the highlighted fields.")


# --- Small helpers -------------------------------------------------------------

def new_id() -> str:
    return uuid.uuid4().hex[:12]


def today() -> date:
    """The pass date: the calendar date of the PC's clock (visits are all
    before the evening, so there's no business-day cutoff)."""
    return now_local().date()


def _now_iso() -> str:
    return to_iso(now_local())


def _one_line(value, limit: int) -> str:
    """Text from a form field on one line: spaces collapsed, trimmed, cut to ``limit``."""
    return " ".join(str(value if value is not None else "").split())[:limit]


def _note(value, limit: int = MAX_NOTE) -> str:
    """Multi-line text (notes): trimmed, line breaks kept."""
    return str(value if value is not None else "").replace("\r\n", "\n").strip()[:limit]


def _truthy(value) -> bool:
    if isinstance(value, bool):
        return value
    return str(value or "").strip().lower() in ("1", "on", "true", "yes", "y")


def _d(text: str) -> date:
    return date.fromisoformat(text)


def _list_value(value) -> list:
    """A form value that may be a list, or one comma-separated string."""
    if value is None:
        return []
    if isinstance(value, (list, tuple, set)):
        return list(value)
    return [v for v in str(value).split(",") if v.strip()]


def money(cents: int) -> str:
    """Cents as "$59.99"."""
    return cc.format_cad(cents)


def hst_of(price: int, rate_bp: int) -> int:
    """The HST on a price (both cents), rounded half up: 5999 at 13% -> 780."""
    return (price * rate_bp + 5000) // 10000


def price_breakdown(price: int, rate_bp: int) -> dict:
    """{"price", "hst", "total"} in cents, and the same as text in
    "price_text", "hst_text", "total_text"."""
    hst = hst_of(price, rate_bp)
    return {"price": price, "hst": hst, "total": price + hst,
            "price_text": money(price), "hst_text": money(hst), "total_text": money(price + hst)}


def rate_text(rate_bp: int) -> str:
    """Basis points as a percent: 1300 -> "13%", 1350 -> "13.5%"."""
    whole, rest = divmod(rate_bp, 100)
    return f"{whole}%" if not rest else f"{whole}.{rest:02d}".rstrip("0") + "%"


def short_date(d: date) -> str:
    return f"{d:%a %b} {d.day}"


def date_text(d: date) -> str:
    """"Jan 15, 2027"."""
    return f"{d:%b} {d.day}, {d.year}"


def long_date(d: date) -> str:
    return f"{d:%A, %B} {d.day}, {d.year}"


def range_text(start: date, end: date) -> str:
    """"Jan 15 – Feb 14, 2027", or with both years when they differ."""
    if start == end:
        return date_text(start)
    if start.year == end.year:
        return f"{start:%b} {start.day} – {end:%b} {end.day}, {end.year}"
    return f"{date_text(start)} – {date_text(end)}"


def period_text(per: Period) -> str:
    return range_text(_d(per.start), _d(per.end))


def time_text(hhmm: str) -> str:
    """"19:00" -> "7:00 PM" ("" stays "")."""
    try:
        return format_ampm(parse_hhmm(hhmm))
    except (ValueError, AttributeError):
        return hhmm or ""


def _ts_text(iso: Optional[str]) -> str:
    """A stored timestamp as "Jan 15, 2027 6:05 PM"."""
    if not iso:
        return ""
    try:
        dt = parse_iso(iso)
    except ValueError:
        return iso
    return f"{date_text(dt.date())} {format_ampm(dt)}"


def ordinal(n: int) -> str:
    """1 -> "1st", 2 -> "2nd", 5 -> "5th", 11 -> "11th"."""
    if 10 <= n % 100 <= 20:
        return f"{n}th"
    return str(n) + {1: "st", 2: "nd", 3: "rd"}.get(n % 10, "th")


def weekdays_text(days: Iterable[int], short: bool = False) -> str:
    """[0, 1, 2, 3] -> "Monday to Thursday" ("Mon–Thu" when short); a list
    that isn't one run -> "Monday, Wednesday and Friday"."""
    days = sorted({d for d in days if 0 <= d <= 6})
    if not days:
        return "no days"
    names = [WEEKDAY_NAMES[d][:3] if short else WEEKDAY_NAMES[d] for d in days]
    if len(days) == 7:
        return "Every day"
    if len(days) >= 3 and days == list(range(days[0], days[-1] + 1)):
        return f"{names[0]}–{names[-1]}" if short else f"{names[0]} to {names[-1]}"
    if len(names) == 1:
        return names[0]
    return ", ".join(names[:-1]) + " and " + names[-1]


def adult_name(a: Adult) -> str:
    return " ".join(p for p in (a.first_name, a.last_name) if p)


def names_text(p: Pass) -> str:
    """"Jane Doe & John Doe"."""
    return " & ".join(adult_name(a) for a in p.adults)


def pass_url(p_or_number) -> str:
    number = p_or_number.number if isinstance(p_or_number, Pass) else str(p_or_number)
    return f"/passes/p/{number}"


# --- Period dates --------------------------------------------------------------

def next_start(start: date) -> date:
    """The same day of the month a month later; if next month has no such
    day, the 1st of the month after it (Jan 31 -> Mar 1)."""
    y, m = (start.year + 1, 1) if start.month == 12 else (start.year, start.month + 1)
    if start.day <= calendar.monthrange(y, m)[1]:
        return date(y, m, start.day)
    y, m = (y + 1, 1) if m == 12 else (y, m + 1)
    return date(y, m, 1)


def period_end(start: date) -> date:
    """The last day (inclusive) of a membership month starting on ``start``:
    Jan 15 -> Feb 14, Jan 31 2027 -> Feb 28, Dec 15 -> Jan 14."""
    return next_start(start) - timedelta(days=1)


# --- Periods and visits on a pass ---------------------------------------------

def paid_periods(p: Pass) -> list[Period]:
    """Paid (not refunded) periods, by start date."""
    return sorted((x for x in p.periods if x.status == PAID), key=lambda x: x.start)


def current_period(p: Pass, d: date) -> Optional[Period]:
    """The paid period covering ``d`` (refunded ones grant nothing)."""
    iso = d.isoformat()
    return next((x for x in paid_periods(p) if x.start <= iso <= x.end), None)


def queued_period(p: Pass, d: date) -> Optional[Period]:
    """The next paid period starting after ``d``, if one is already bought."""
    iso = d.isoformat()
    return next((x for x in paid_periods(p) if x.start > iso), None)


def last_paid_period(p: Pass) -> Optional[Period]:
    paid = paid_periods(p)
    return max(paid, key=lambda x: x.end) if paid else None


def period_by_id(p: Pass, period_id: str) -> Optional[Period]:
    return next((x for x in p.periods if x.id == period_id), None)


def period_visits(p: Pass, period_id: str) -> list[Visit]:
    """A period's visits that count (not voided), in the order they happened."""
    return sorted((v for v in p.visits if v.period_id == period_id and not v.voided),
                  key=lambda v: (v.date, v.time, v.recorded_at))


def visit_by_id(p: Pass, visit_id: str) -> Optional[Visit]:
    return next((v for v in p.visits if v.id == visit_id), None)


def credits_given(p: Pass, period_id: str) -> bool:
    """True once a period's bonus credits are spoken for: a visit that
    counts has them (loaded or pending), or a voided one had them loaded
    (the credits are on the game card even though the visit was undone).
    Credits are loaded once per period."""
    for v in p.visits:
        if v.period_id != period_id or not v.credits:
            continue
        if not v.voided or not v.credits_pending:
            return True
    return False


def pending_credit_visits(p: Pass) -> list[Visit]:
    return [v for v in p.visits if v.credits_pending and not v.voided]


@dataclass
class PassState:
    """A pass on a date. ``label`` is what the status badge says."""
    code: str                       # STATE_ constants
    label: str                      # "Active", "Starts Jan 15, 2027", "Expired Feb 14, 2027"...
    tone: str                       # ok | info | muted | bad
    current: Optional[Period]
    queued: Optional[Period]
    last: Optional[Period]          # the latest paid period
    visits_used: int                # in the current period
    visits_left: int
    visited_today: bool


def pass_state(p: Pass, settings: PassSettings, d: date) -> PassState:
    cur, queued, last = current_period(p, d), queued_period(p, d), last_paid_period(p)
    used = len(period_visits(p, cur.id)) if cur else 0
    left = max(0, settings.visits_per_period - used) if cur else 0
    visited = any(v.date == d.isoformat() and not v.voided for v in p.visits)
    if p.status == CANCELLED:
        code, label = STATE_CANCELLED, "Cancelled"
    elif cur is not None:
        code, label = STATE_ACTIVE, "Active"
    elif queued is not None:
        code, label = STATE_UPCOMING, f"Starts {date_text(_d(queued.start))}"
    elif last is not None:
        code, label = STATE_EXPIRED, f"Expired {date_text(_d(last.end))}"
    else:
        code, label = STATE_NONE, "No paid month"
    if code == STATE_CANCELLED:
        left = 0
    return PassState(code=code, label=label, tone=STATE_TONES[code], current=cur, queued=queued,
                     last=last, visits_used=used, visits_left=left, visited_today=visited)


# --- Households and the sales window ------------------------------------------

def counts_as_active(p: Pass, d: date) -> bool:
    """For the cap: not cancelled, with a paid period covering ``d`` or
    starting later."""
    iso = d.isoformat()
    return p.status != CANCELLED and any(x.end >= iso for x in paid_periods(p))


def active_households(book: PassBook, d: date) -> int:
    return sum(1 for p in book.passes if counts_as_active(p, d))


def cap_text(count: int, cap: Optional[int]) -> str:
    """"12 of 50", or "12" with no cap."""
    return f"{count} of {cap}" if cap is not None else str(count)


def sales_block(settings: PassSettings, d: date) -> str:
    """Why passes can't be sold or renewed today ("" when they can)."""
    if settings.sales_start and d < _d(settings.sales_start):
        return f"Pass sales start {date_text(_d(settings.sales_start))}."
    if settings.sales_end and d > _d(settings.sales_end):
        return f"Pass sales ended {date_text(_d(settings.sales_end))}."
    return ""


def cap_block(book: PassBook, settings: PassSettings, d: date) -> str:
    """Why a new household can't join ("" when it can)."""
    cap = settings.household_cap
    if cap is None:
        return ""
    n = active_households(book, d)
    if n >= cap:
        return (f"All {cap} passes are taken ({n} active households). A new pass can be sold "
                "when one lapses or is cancelled.")
    return ""


def sell_block(book: PassBook, settings: PassSettings, d: date) -> str:
    return sales_block(settings, d) or cap_block(book, settings, d)


def renew_block(p: Pass, book: PassBook, settings: PassSettings, d: date,
                check_cap: bool = True) -> str:
    """Why this pass can't be renewed today ("" when it can). The cap only
    applies to a pass that isn't active today (it rejoins as a new household)."""
    msg = sales_block(settings, d)
    if msg:
        return msg
    if p.status == CANCELLED:
        return "This pass is cancelled. Reinstate it before renewing."
    q = queued_period(p, d)
    if q is not None:
        return (f"This pass is already renewed: its next month starts {date_text(_d(q.start))}. "
                "It can be renewed again once that month has started.")
    if check_cap and current_period(p, d) is None:
        return cap_block(book, settings, d)
    return ""


# --- Contact details -----------------------------------------------------------

def phone_digits(text: str) -> str:
    return re.sub(r"\D", "", text or "")


def normalize_phone(text) -> str:
    """A typed phone number as "705-555-0123" ("" when blank). Ten digits
    after dropping everything else; a leading 1 is allowed. ValueError
    (with a message for staff) otherwise."""
    if not str(text or "").strip():
        return ""
    digits = phone_digits(str(text))
    if len(digits) == 11 and digits.startswith("1"):
        digits = digits[1:]
    if len(digits) != 10:
        raise ValueError("Enter a 10-digit phone number, like 705-555-0123")
    return f"{digits[:3]}-{digits[3:6]}-{digits[6:]}"


def normalize_email(text) -> str:
    """A typed email, trimmed ("" when blank): one @, and a dot after it.
    ValueError otherwise."""
    s = str(text or "").strip()
    if not s:
        return ""
    if len(s) > MAX_EMAIL or any(c.isspace() for c in s) or s.count("@") != 1:
        raise ValueError("Enter an email address like name@example.com")
    local, domain = s.split("@")
    if not local or "." not in domain or domain.startswith(".") or domain.endswith("."):
        raise ValueError("Enter an email address like name@example.com")
    return s


def normalize_postal(text) -> str:
    """A Canadian postal code as "A1A 1A1" ("" when blank). ValueError otherwise."""
    s = re.sub(r"[\s-]", "", str(text or "")).upper()
    if not s:
        return ""
    if not _POSTAL_RE.match(s):
        raise ValueError("Enter a postal code like A1A 1A1")
    return f"{s[:3]} {s[3:]}"


def adult_field(n: int, name: str) -> str:
    """The form field for adult ``n`` (1 or 2): adult_field(1, "phone") -> "adult1_phone"."""
    return f"adult{n}_{name}"


def adults_from_form(form: Mapping) -> list[dict]:
    """The two adults' fields from a flat form (adult1_first_name ...
    adult2_postal_code), for validate_adults / sell / edit_pass."""
    return [{f: form.get(adult_field(n, f)) or "" for f in ADULT_FIELDS} for n in (1, 2)]


def adults_form(p: Optional[Pass] = None) -> dict[str, str]:
    """A pass's adults as the flat form fields (blank for a new pass)."""
    out = {adult_field(n, f): "" for n in (1, 2) for f in ADULT_FIELDS}
    for i, a in enumerate((p.adults if p else [])[:MAX_ADULTS]):
        for f in ADULT_FIELDS:
            out[adult_field(i + 1, f)] = getattr(a, f)
    return out


def validate_adults(raw: list) -> tuple[list[Adult], dict[str, str]]:
    """Check and normalise the adults as typed (a list of up to two dicts
    with ADULT_FIELDS). Adult 1 needs a first name, last name and phone;
    adult 2 is optional, but if anything is filled in it needs both names.
    Returns (adults, {field name: message})."""
    errors: dict[str, str] = {}
    adults: list[Adult] = []
    rows = list(raw or [])[:MAX_ADULTS]
    while len(rows) < 1:
        rows.append({})
    for i, row in enumerate(rows):
        n = i + 1
        row = row if isinstance(row, Mapping) else {}
        first = _one_line(row.get("first_name"), MAX_NAME)
        last = _one_line(row.get("last_name"), MAX_NAME)
        typed = {f: str(row.get(f) or "").strip() for f in ADULT_FIELDS}
        if i > 0 and not any(typed.values()):
            continue
        values = {"first_name": first, "last_name": last}
        for f, clean in (("phone", normalize_phone), ("email", normalize_email),
                         ("postal_code", normalize_postal)):
            try:
                values[f] = clean(typed[f])
            except ValueError as e:
                errors[adult_field(n, f)] = str(e)
                values[f] = ""
        if not first:
            errors[adult_field(n, "first_name")] = "Enter the first name"
        if not last:
            errors[adult_field(n, "last_name")] = "Enter the last name"
        if i == 0 and not typed["phone"]:
            errors[adult_field(n, "phone")] = "Enter a phone number"
        adults.append(Adult(**values))
    return adults, errors


# --- Settings ------------------------------------------------------------------

def load_settings() -> PassSettings:
    raw = storage.read_json(paths.passes_settings_file(), default=None)
    return PassSettings(**raw) if raw else default_settings()


def save_settings(settings: PassSettings) -> None:
    storage.write_json(paths.passes_settings_file(), settings.model_dump())


def max_bowlers(settings: PassSettings) -> int:
    return settings.bowlers_included + settings.max_extra_bowlers


def excluded_on(settings: PassSettings, d: date) -> Optional[Exclusion]:
    iso = d.isoformat()
    return next((x for x in sorted(settings.exclusions, key=lambda x: x.start)
                 if x.start <= iso <= x.end), None)


def exclusions_between(settings: PassSettings, start: date, end: date) -> list[Exclusion]:
    """Exclusions overlapping start..end (inclusive), by start date."""
    a, b = start.isoformat(), end.isoformat()
    return sorted((x for x in settings.exclusions if x.start <= b and x.end >= a),
                  key=lambda x: x.start)


def exclusion_rows(settings: PassSettings, d: Optional[date] = None) -> list[dict]:
    """The exclusions for the settings page, by start date: {"id", "start",
    "end", "label", "dates" (text), "past" (ended before ``d``)}."""
    d = d or today()
    return [{"id": x.id, "start": x.start, "end": x.end, "label": x.label,
             "dates": range_text(_d(x.start), _d(x.end)), "past": x.end < d.isoformat()}
            for x in sorted(settings.exclusions, key=lambda x: (x.start, x.end))]


def rules_lines(settings: PassSettings) -> list[str]:
    """The pass rules in plain words, from the settings (for the slip and pages)."""
    s = settings
    words = ("", "One", "Two", "Three", "Four", "Five", "Six", "Seven", "Eight", "Nine", "Ten")
    visits = words[s.visits_per_period] if s.visits_per_period < len(words) else str(
        s.visits_per_period)
    lines = [
        f"{visits} one-hour visit{'s' if s.visits_per_period != 1 else ''} each membership "
        f"month on one lane, for up to {s.bowlers_included} bowlers. Shoes included.",
        f"{weekdays_text(s.allowed_weekdays)}, last start {time_text(s.last_start)}. Walk in or "
        "call the same day; subject to lane availability.",
        "One visit per day. One of the registered adults must come to each visit.",
    ]
    if s.max_extra_bowlers:
        extra = [ordinal(s.bowlers_included + k) for k in range(1, s.max_extra_bowlers + 1)]
        who = extra[0] if len(extra) == 1 else ", ".join(extra[:-1]) + " and " + extra[-1]
        lines.append(f"A {who} bowler can join for {money(s.extra_bowler_price)} each per visit "
                     "(plus HST), shoes included.")
    if s.bonus_credits:
        lines.append(f"On the {ordinal(s.bonus_on_visit)} visit each month, {s.bonus_credits} "
                     "arcade credits are loaded onto your game card.")
    lines.append("Unused visits expire at the end of each membership month.")
    if s.exclusions:
        lines.append("Not valid on holidays and school breaks.")
    return lines


def _int(errors: dict, key: str, raw, lo: int, hi: int, *, blank=None, required=True):
    text = str(raw if raw is not None else "").strip()
    if not text:
        if required:
            errors[key] = "Enter a number"
        return blank
    if not _WHOLE_RE.fullmatch(text):
        errors[key] = "Enter a whole number"
        return blank
    n = int(text)
    if not lo <= n <= hi:
        errors[key] = f"Enter a number from {lo} to {hi}"
        return blank
    return n


def _money_field(errors: dict, key: str, raw) -> int:
    try:
        return cc.parse_money(raw)
    except cc.InputError as e:
        errors[key] = str(e)
        return 0


def _date_field(errors: dict, key: str, raw) -> Optional[str]:
    text = str(raw or "").strip()
    if not text:
        return None
    try:
        return date.fromisoformat(text).isoformat()
    except ValueError:
        errors[key] = "Enter a date like 2027-01-04"
        return None


def _weekdays_from_form(data: Mapping) -> list[int]:
    picked = _list_value(data.get("allowed_weekdays"))
    picked += [str(i) for i in range(7) if _truthy(data.get(f"weekday_{i}"))]
    out = set()
    for v in picked:
        try:
            i = int(str(v).strip())
        except ValueError:
            continue
        if 0 <= i <= 6:
            out.add(i)
    return sorted(out)


def settings_form(settings: Optional[PassSettings] = None, d: Optional[date] = None) -> dict:
    """The settings as the settings page's inputs show them (text), with
    the exclusions (exclusion_rows) and the years to offer the "Add Ontario
    public holidays" button for (this year and next)."""
    s = settings or load_settings()
    d = d or today()
    return {
        "product_name": s.product_name, "number_prefix": s.number_prefix,
        "price": cc.plain_dollars(s.price),
        "hst_rate": rate_text(s.hst_rate_bp).rstrip("%"),
        "visits_per_period": str(s.visits_per_period),
        "bowlers_included": str(s.bowlers_included),
        "max_extra_bowlers": str(s.max_extra_bowlers),
        "extra_bowler_price": cc.plain_dollars(s.extra_bowler_price),
        "bonus_credits": str(s.bonus_credits), "bonus_on_visit": str(s.bonus_on_visit),
        "allowed_weekdays": list(s.allowed_weekdays),
        "weekdays": [{"value": i, "name": WEEKDAY_NAMES[i], "checked": i in s.allowed_weekdays}
                     for i in range(7)],
        "last_start": s.last_start,
        "household_cap": "" if s.household_cap is None else str(s.household_cap),
        "sales_start": s.sales_start or "", "sales_end": s.sales_end or "",
        "expiring_days": str(s.expiring_days),
        "exclusions": exclusion_rows(s, d),
        "holiday_years": [d.year, d.year + 1],
        "price_preview": price_breakdown(s.price, s.hst_rate_bp),
    }


def settings_from_form(data: Mapping, current: PassSettings) -> tuple[Optional[PassSettings], dict]:
    """The settings page's fields -> (settings, {}) or (None, {field: message}).

    Fields (all text): product_name, number_prefix, price and
    extra_bowler_price (dollars), hst_rate (a percent, "13"),
    visits_per_period, bowlers_included, max_extra_bowlers, bonus_credits,
    bonus_on_visit, last_start ("HH:MM"), household_cap (blank = no cap),
    sales_start / sales_end (YYYY-MM-DD or blank), expiring_days, and the
    pass days as allowed_weekdays (a list, or "0,1,2,3") and/or checkboxes
    weekday_0 .. weekday_6 (Monday = 0). Exclusions are kept as they are
    (add_exclusion / remove_exclusion change them)."""
    errors: dict[str, str] = {}
    product = _one_line(data.get("product_name"), MAX_PRODUCT)
    if not product:
        errors["product_name"] = "Enter the pass's name"
    prefix = str(data.get("number_prefix") or "").strip()
    if len(prefix) > MAX_PREFIX or not _PREFIX_RE.match(prefix):
        errors["number_prefix"] = f"Up to {MAX_PREFIX} letters, digits or dashes, like FBP-"
    elif prefix and prefix[-1].isdigit():
        errors["number_prefix"] = "End the prefix with a letter or a dash, like FBP-"
    price = _money_field(errors, "price", data.get("price"))
    if not price and "price" not in errors:
        errors["price"] = "Enter the price before HST"
    rate_raw = str(data.get("hst_rate") or "").strip().rstrip("%").strip()
    rate_bp = current.hst_rate_bp
    if not _PERCENT_RE.match(rate_raw):
        errors["hst_rate"] = "Enter the HST rate as a percent, like 13"
    else:
        whole, _, frac = rate_raw.partition(".")
        rate_bp = int(whole) * 100 + int((frac or "0").ljust(2, "0"))
        if rate_bp > 10000:
            errors["hst_rate"] = "Enter a percent from 0 to 100"
    visits = _int(errors, "visits_per_period", data.get("visits_per_period"), 1, 31, blank=1)
    included = _int(errors, "bowlers_included", data.get("bowlers_included"), 1, 20, blank=1)
    extra = _int(errors, "max_extra_bowlers", data.get("max_extra_bowlers"), 0, 20, blank=0)
    extra_price = _money_field(errors, "extra_bowler_price", data.get("extra_bowler_price"))
    bonus = _int(errors, "bonus_credits", data.get("bonus_credits"), 0, 100000, blank=0)
    bonus_on = _int(errors, "bonus_on_visit", data.get("bonus_on_visit"), 1, max(visits, 1),
                    blank=1)
    days = _weekdays_from_form(data)
    if not days:
        errors["allowed_weekdays"] = "Pick at least one day"
    last_start = str(data.get("last_start") or "").strip()
    if not _TIME_RE.match(last_start):
        errors["last_start"] = "Use a time like 19:00"
    cap = _int(errors, "household_cap", data.get("household_cap"), 1, 100000, required=False)
    sales_start = _date_field(errors, "sales_start", data.get("sales_start"))
    sales_end = _date_field(errors, "sales_end", data.get("sales_end"))
    if sales_start and sales_end and sales_end < sales_start:
        errors["sales_end"] = "Has to be on or after the first day of sales"
    expiring = _int(errors, "expiring_days", data.get("expiring_days"), 1, 60, blank=7)
    if errors:
        return None, errors
    return PassSettings(
        product_name=product, number_prefix=prefix, price=price, hst_rate_bp=rate_bp,
        visits_per_period=visits, bowlers_included=included, max_extra_bowlers=extra,
        extra_bowler_price=extra_price, bonus_credits=bonus, bonus_on_visit=bonus_on,
        allowed_weekdays=days, last_start=last_start, household_cap=cap,
        sales_start=sales_start, sales_end=sales_end,
        exclusions=[x.model_copy() for x in current.exclusions], expiring_days=expiring,
    ), {}


def update_settings(data: Mapping, by: str = "admin") -> PassSettings:
    """Save the settings page (see settings_from_form). FormError if a field
    can't be accepted. Audited as pass_settings_saved with the names of the
    settings that changed."""
    with storage.locked():
        current = load_settings()
        new, errors = settings_from_form(data, current)
        if errors:
            raise FormError(errors)
        before, after = current.model_dump(), new.model_dump()
        changed = [k for k in after if before.get(k) != after[k]]
        save_settings(new)
    audit.log("pass_settings_saved", by or "kiosk", changed=changed)
    return new


def add_exclusion(start, end, label: str, by: str = "admin") -> Exclusion:
    """Add exclusion dates (start..end inclusive; ``end`` blank = one day).
    FormError on bad dates or a missing label."""
    errors: dict[str, str] = {}
    s = _date_field(errors, "start", start if not isinstance(start, date) else start.isoformat())
    e = _date_field(errors, "end", end if not isinstance(end, date) else end.isoformat())
    if s is None and "start" not in errors:
        errors["start"] = "Enter the first date"
    e = e or s
    if s and e and e < s:
        errors["end"] = "Has to be on or after the first date"
    text = _one_line(label, MAX_LABEL)
    if not text:
        errors["label"] = "Enter what it is, like Christmas break"
    if errors:
        raise FormError(errors)
    x = Exclusion(id=new_id(), start=s, end=e, label=text)
    with storage.locked():
        settings = load_settings()
        settings.exclusions.append(x)
        settings.exclusions.sort(key=lambda r: (r.start, r.end))
        save_settings(settings)
    audit.log("pass_settings_saved", by or "kiosk", changed=["exclusions"], added=x.label,
              start=x.start, end=x.end)
    return x


def remove_exclusion(exclusion_id: str, by: str = "admin") -> Exclusion:
    with storage.locked():
        settings = load_settings()
        x = next((r for r in settings.exclusions if r.id == exclusion_id), None)
        if x is None:
            raise NotFound("Those exclusion dates were already removed.")
        settings.exclusions = [r for r in settings.exclusions if r.id != exclusion_id]
        save_settings(settings)
    audit.log("pass_settings_saved", by or "kiosk", changed=["exclusions"], removed=x.label,
              start=x.start, end=x.end)
    return x


def add_public_holidays(year: int, by: str = "admin") -> list[Exclusion]:
    """Add Ontario's public holidays for ``year`` as one-day exclusions,
    skipping dates an exclusion already covers. Returns the ones added."""
    from .payroll import ontario_public_holidays   # payroll is heavy; only needed here
    if not 2000 <= int(year) <= 2100:
        raise PassError("Pick a year from 2000 to 2100.")
    added: list[Exclusion] = []
    with storage.locked():
        settings = load_settings()
        for day, name in ontario_public_holidays(int(year)):
            if excluded_on(settings, day) is not None:
                continue
            x = Exclusion(id=new_id(), start=day.isoformat(), end=day.isoformat(), label=name)
            settings.exclusions.append(x)
            added.append(x)
        if added:
            settings.exclusions.sort(key=lambda r: (r.start, r.end))
            save_settings(settings)
    if added:
        audit.log("pass_settings_saved", by or "kiosk", changed=["exclusions"],
                  holidays_added=len(added), year=int(year))
    return added


# --- The pass book -------------------------------------------------------------

def load_book() -> PassBook:
    raw = storage.read_json(paths.passes_file(), default=None)
    return PassBook(**raw) if raw else PassBook()


def _save_book(book: PassBook) -> None:
    storage.write_json(paths.passes_file(), book.model_dump())


def format_number(prefix: str, n: int) -> str:
    """The prefix and the number, at least 4 digits: ("FBP-", 12) -> "FBP-0012"."""
    return f"{prefix}{n:04d}"


def _split_number(text: str) -> Optional[tuple[str, int]]:
    """"FBP-0012" / "fbp12" / "12" -> ("FBP", 12) / ("FBP", 12) / ("", 12);
    None when it doesn't look like a pass number."""
    m = re.match(r"^(.*?)([0-9]{1,9})$", (text or "").strip())
    if not m or not _NUMBER_HEAD_RE.match(m.group(1)):
        return None
    return re.sub(r"[^A-Za-z0-9]", "", m.group(1)).upper(), int(m.group(2))


def number_matches(number: str, query: str) -> bool:
    """A typed pass number, tolerantly: case-insensitive, the prefix and
    leading zeros optional ("12", "fbp12" and "FBP-0012" all match FBP-0012)."""
    q, n = _split_number(query), _split_number(number)
    if q is None or n is None:
        return False
    return q[1] == n[1] and (not q[0] or q[0] == n[0])


def find_pass(book: PassBook, number: str) -> Optional[Pass]:
    """The pass with exactly this number (case-insensitive)."""
    key = (number or "").strip().casefold()
    return next((p for p in book.passes if p.number.casefold() == key), None)


def get_pass(number: str, book: Optional[PassBook] = None) -> Pass:
    """The pass with this number; NotFound if there isn't one."""
    p = find_pass(book or load_book(), number)
    if p is None:
        raise NotFound(f"There's no pass {(number or '').strip()[:20]}.")
    return p


# --- Pages: what they show -----------------------------------------------------

def summary_row(p: Pass, settings: PassSettings, d: date) -> dict:
    """One pass as a list row, without contact details: {"number", "url",
    "names", "adult_names", "state", "status", "tone", "period" (the
    current, else queued, else last paid period's dates, as text),
    "visits_left", "visits_per_period"}."""
    st = pass_state(p, settings, d)
    per = st.current or st.queued or st.last
    return {"number": p.number, "url": pass_url(p), "names": names_text(p),
            "adult_names": [adult_name(a) for a in p.adults],
            "state": st.code, "status": st.label, "tone": st.tone,
            "period": period_text(per) if per else "",
            "visits_left": st.visits_left, "visits_per_period": settings.visits_per_period}


def _contact_rows(p: Pass) -> list[dict]:
    return [{"index": i, "name": adult_name(a), "first_name": a.first_name,
             "last_name": a.last_name, "phone": a.phone, "email": a.email,
             "postal_code": a.postal_code} for i, a in enumerate(p.adults)]


def _period_row(per: Period, p: Pass, settings: PassSettings) -> dict:
    used = len(period_visits(p, per.id))
    return {"id": per.id, "start": per.start, "end": per.end,
            "start_text": date_text(_d(per.start)), "end_text": date_text(_d(per.end)),
            "dates": period_text(per), "kind": per.kind, "kind_label": KIND_LABELS.get(per.kind, per.kind),
            "visits_used": used, "visits_left": max(0, settings.visits_per_period - used),
            "status": per.status}


def billing_rows(p: Pass) -> list[dict]:
    """The pass's billing history (login only), newest first."""
    rows = []
    for per in sorted(p.periods, key=lambda x: (x.start, x.paid_at), reverse=True):
        rows.append({
            "id": per.id, "kind": per.kind, "kind_label": KIND_LABELS.get(per.kind, per.kind),
            "dates": period_text(per), "start": per.start, "end": per.end,
            "price": money(per.price), "hst": money(per.hst), "total": money(per.total),
            "provider": per.provider, "provider_label": pass_billing.provider_label(per.provider),
            "pos_receipt": per.pos_receipt, "provider_ref": per.provider_ref,
            "paid_at": _ts_text(per.paid_at), "sold_by": per.sold_by,
            "status": per.status, "status_label": PERIOD_STATUS_LABELS.get(per.status, per.status),
            "refunded_at": _ts_text(per.refunded_at), "refund_reason": per.refund_reason,
        })
    return rows


def visit_row(p: Pass, v: Visit, settings: PassSettings) -> dict:
    per = period_by_id(p, v.period_id)
    return {
        "id": v.id, "period_id": v.period_id, "period": period_text(per) if per else "",
        "date": v.date, "date_text": short_date(_d(v.date)) + f", {_d(v.date).year}",
        "time": v.time, "time_text": time_text(v.time),
        "number": v.number, "label": f"Visit {v.number} of {settings.visits_per_period}",
        "adult_name": v.adult_name, "bowlers": v.bowlers, "extra_bowlers": v.extra_bowlers,
        "extra_charge": money(v.extra_charge) if v.extra_charge else "",
        "lane": v.lane, "staff": v.staff,
        "credits": v.credits, "intercard_receipt": v.intercard_receipt,
        "credits_pending": v.credits_pending and not v.voided,
        "overrides": [OVERRIDE_LABELS.get(c, c) for c in v.overrides],
        "override_reason": v.override_reason, "recorded_at": _ts_text(v.recorded_at),
        "voided": v.voided, "void_reason": v.void_reason, "voided_at": _ts_text(v.voided_at),
        "voided_by": v.voided_by,
    }


def visit_blocks(p: Pass, settings: PassSettings, d: date) -> Optional[tuple[str, str]]:
    """The hard block on a visit today, as (BLOCK_ code, message), or None."""
    if p.status == CANCELLED:
        return BLOCK_CANCELLED, "This pass is cancelled."
    cur = current_period(p, d)
    if cur is None:
        q, last = queued_period(p, d), last_paid_period(p)
        if q is not None:
            return BLOCK_NO_PERIOD, f"This pass's month starts {date_text(_d(q.start))}."
        if last is not None:
            return BLOCK_NO_PERIOD, (f"This pass expired on {date_text(_d(last.end))}. "
                                     "Renew it to book visits.")
        return BLOCK_NO_PERIOD, "This pass has no paid month."
    used = len(period_visits(p, cur.id))
    if used >= settings.visits_per_period:
        n = settings.visits_per_period
        what = {1: "this month's visit is", 2: "both visits this month are"}.get(
            n, f"all {n} visits this month are")
        return BLOCK_USED_UP, (f"No visits left: {what} used. This month ends "
                               f"{date_text(_d(cur.end))}.")
    if any(v.date == d.isoformat() and not v.voided for v in p.visits):
        return BLOCK_TODAY, "This pass was already used today. It's one visit per day."
    return None


def visit_warnings(settings: PassSettings, d: date, hhmm: str) -> list[dict]:
    """What staff can allow anyway, for a visit on ``d`` starting at
    ``hhmm``: [{"code", "label", "message"}] (codes: OVERRIDE_CODES)."""
    out = []
    if d.weekday() not in settings.allowed_weekdays:
        out.append({"code": OVERRIDE_WEEKDAY, "label": OVERRIDE_LABELS[OVERRIDE_WEEKDAY],
                    "message": f"Passes are for {weekdays_text(settings.allowed_weekdays)}. "
                               f"Today is {WEEKDAY_NAMES[d.weekday()]}."})
    if _TIME_RE.match(hhmm or "") and _TIME_RE.match(settings.last_start) \
            and hhmm > settings.last_start:
        out.append({"code": OVERRIDE_LATE, "label": OVERRIDE_LABELS[OVERRIDE_LATE],
                    "message": f"The last start time for a pass visit is "
                               f"{time_text(settings.last_start)}; this one starts at "
                               f"{time_text(hhmm)}."})
    x = excluded_on(settings, d)
    if x is not None:
        out.append({"code": OVERRIDE_EXCLUDED, "label": OVERRIDE_LABELS[OVERRIDE_EXCLUDED],
                    "message": f"{x.label or 'Exclusion dates'} "
                               f"({range_text(_d(x.start), _d(x.end))}): passes aren't for "
                               "these dates."})
    return out


def _bonus_due(p: Pass, settings: PassSettings, cur: Period) -> tuple[bool, str]:
    """(this next visit gets the bonus credits, a note when it would have
    but they were already loaded this month)."""
    number = len(period_visits(p, cur.id)) + 1
    if not settings.bonus_credits or number != settings.bonus_on_visit:
        return False, ""
    if credits_given(p, cur.id):
        # Spoken for but maybe not loaded yet: an earlier visit can hold
        # them pending (it became visit 1 when the visit before it was
        # voided), and "already loaded" would tell staff not to load them.
        pending = next((v for v in period_visits(p, cur.id) if v.credits and v.credits_pending),
                       None)
        if pending is not None:
            return False, (f"This month's {pending.credits} bonus credits went with the visit on "
                           f"{date_text(_d(pending.date))} and are still to load: load them and "
                           "record the Intercard receipt on the pass. None are due on this visit.")
        return False, (f"The {settings.bonus_credits} bonus credits were already loaded this "
                       "month, so none are due on this visit.")
    return True, ""


def pass_view(p: Pass, signed_in: bool = False, d: Optional[date] = None,
              settings: Optional[PassSettings] = None, book: Optional[PassBook] = None) -> dict:
    """Everything the pass page shows. Without ``signed_in`` there are no
    contact details, notes or billing (the keys are still there, empty)."""
    settings = settings or load_settings()
    d = d or today()
    st = pass_state(p, settings, d)
    block = visit_blocks(p, settings, d)
    bonus_next = ""
    if block is None and st.current is not None and _bonus_due(p, settings, st.current)[0]:
        bonus_next = (f"The next visit, visit {st.visits_used + 1} of "
                      f"{settings.visits_per_period}, gets the bonus: load "
                      f"{settings.bonus_credits} arcade credits onto the family's Intercard game "
                      "card and note the receipt number.")
    out = {
        "number": p.number, "id": p.id, "url": pass_url(p), "product_name": settings.product_name,
        "names": names_text(p),
        "adults": [{"index": i, "name": adult_name(a)} for i, a in enumerate(p.adults)],
        "state": st.code, "status": st.label, "tone": st.tone,
        "cancelled": p.status == CANCELLED,
        "current": _period_row(st.current, p, settings) if st.current else None,
        "queued": _period_row(st.queued, p, settings) if st.queued else None,
        "last": _period_row(st.last, p, settings) if st.last else None,
        "visits_used": st.visits_used, "visits_left": st.visits_left,
        "visits_per_period": settings.visits_per_period, "visited_today": st.visited_today,
        "can_redeem": block is None, "redeem_block": block[1] if block else "",
        "next_visit_bonus": bonus_next,
        "pending_credits": [
            {"visit_id": v.id, "date_text": date_text(_d(v.date)), "credits": v.credits,
             "message": f"{v.credits} credits pending — record the Intercard receipt"}
            for v in pending_credit_visits(p)],
        "visits": [visit_row(p, v, settings)
                   for v in sorted(p.visits, key=lambda v: (v.date, v.time, v.recorded_at),
                                   reverse=True)],
        "signed_in": signed_in,
        "contacts": [], "notes": "", "billing": [], "renewal_mode": "", "renewal_mode_label": "",
        "next_billing_date": "", "created": "", "cancel_reason": "", "cancelled_at": "",
        "cancelled_by": "", "can_renew": False, "renew_block": "", "refundable": [],
    }
    if signed_in:
        book = book or load_book()
        nb = pass_billing.next_billing_date(p)
        rblock = renew_block(p, book, settings, d)
        out.update({
            "contacts": _contact_rows(p), "notes": p.notes, "billing": billing_rows(p),
            "renewal_mode": p.renewal_mode,
            "renewal_mode_label": RENEWAL_MODE_LABELS.get(p.renewal_mode, p.renewal_mode),
            "next_billing_date": date_text(nb) if nb else "",
            "created": f"{_ts_text(p.created_at)} by {p.created_by or 'staff'}".strip(),
            "cancel_reason": p.cancel_reason, "cancelled_at": _ts_text(p.cancelled_at),
            "cancelled_by": p.cancelled_by,
            "can_renew": not rblock, "renew_block": rblock,
            "refundable": ([] if p.status == CANCELLED else
                           [_period_row(x, p, settings) for x in refundable_periods(p, d)]),
        })
    return out


def redeem_view(p: Pass, now: Optional[datetime] = None,
                settings: Optional[PassSettings] = None) -> dict:
    """What the redeem form needs: {"blocked" (message, "" when a visit can
    be recorded), "block_code", "adults" [{"index", "name"}], "default_time"
    ("HH:MM", now), "max_bowlers", "bowlers_included", "max_extra_bowlers",
    "extra_price" (text), "extra_price_note", "visit_number", "visit_label",
    "visits_left", "bonus" (this visit gets the credits), "bonus_credits",
    "bonus_note", "warnings" (for now; see visit_warnings), "override_labels"}."""
    settings = settings or load_settings()
    now = now or now_local()
    d = now.date()
    block = visit_blocks(p, settings, d)
    st = pass_state(p, settings, d)
    bonus, note = (_bonus_due(p, settings, st.current) if st.current is not None
                   else (False, ""))
    number = st.visits_used + 1
    return {
        "number": p.number, "names": names_text(p), "status": st.label, "tone": st.tone,
        "blocked": block[1] if block else "", "block_code": block[0] if block else "",
        "adults": [{"index": i, "name": adult_name(a)} for i, a in enumerate(p.adults)],
        "default_time": f"{now:%H:%M}",
        "max_bowlers": max_bowlers(settings), "bowlers_included": settings.bowlers_included,
        "max_extra_bowlers": settings.max_extra_bowlers,
        "extra_price": money(settings.extra_bowler_price), "extra_price_note": EXTRA_PRICE_NOTE,
        "visit_number": number,
        "visit_label": f"Visit {number} of {settings.visits_per_period}",
        "visits_left": st.visits_left,
        "bonus": bonus, "bonus_credits": settings.bonus_credits, "bonus_note": note,
        "warnings": visit_warnings(settings, d, f"{now:%H:%M}") if not block else [],
        "override_labels": dict(OVERRIDE_LABELS),
    }


def slip_view(p: Pass, d: Optional[date] = None, settings: Optional[PassSettings] = None) -> dict:
    """The printable pass slip (no contact details): {"product_name",
    "number", "names" (list), "status", "tone", "period_label" and
    "period" (text: the current month, else the next one, else the last
    one; "" with none), "visits_label", "visits_left", "visits_per_period",
    "queued" (text or ""), "rules" (lines), "exclusions" [{"label",
    "dates"}] falling in the month(s) still to come, "printed" (long
    date)}. Like the pass page: a cancelled pass has no visits left and an
    expired one shows its last month."""
    settings = settings or load_settings()
    d = d or today()
    st = pass_state(p, settings, d)
    cancelled = st.code == STATE_CANCELLED
    if st.current is not None:
        shown, period_label = st.current, "Membership month"
    elif st.queued is not None:
        shown, period_label = st.queued, "Next membership month"
    elif st.last is not None:
        shown, period_label = st.last, "Last membership month"
    else:
        shown, period_label = None, "Membership month"
    if cancelled or st.current is None and st.queued is None:
        visits_left, visits_label = 0, "Visits left"
    elif st.current is not None:
        visits_left, visits_label = st.visits_left, "Visits left this month"
    else:       # only a month that starts later
        visits_left, visits_label = settings.visits_per_period, "Visits in that month"
    excl: list[Exclusion] = []
    if not cancelled and (st.current or st.queued) is not None:
        start = st.current or st.queued
        excl = exclusions_between(settings, _d(start.start), _d((st.queued or start).end))
    return {
        "product_name": settings.product_name, "number": p.number,
        "names": [adult_name(a) for a in p.adults], "status": st.label, "tone": st.tone,
        "period_label": period_label, "period": period_text(shown) if shown else "",
        "visits_label": visits_label, "visits_left": visits_left,
        "visits_per_period": settings.visits_per_period,
        "queued": (period_text(st.queued)
                   if (st.current and st.queued and not cancelled) else ""),
        "rules": rules_lines(settings),
        "exclusions": [{"label": x.label, "dates": range_text(_d(x.start), _d(x.end))}
                       for x in excl],
        "printed": long_date(d),
    }


def todays_visits(d: Optional[date] = None, book: Optional[PassBook] = None,
                  settings: Optional[PassSettings] = None) -> list[dict]:
    """Visits recorded for ``d`` (not voided), by time: {"number", "url",
    "names", "adult_name", "time", "time_text", "bowlers", "extra_bowlers",
    "label", "credits", "credits_pending", "overrides"}."""
    d = d or today()
    book = book or load_book()
    settings = settings or load_settings()
    iso = d.isoformat()
    rows = []
    for p in book.passes:
        for v in p.visits:
            if v.date == iso and not v.voided:
                rows.append({"number": p.number, "url": pass_url(p), "names": names_text(p),
                             "adult_name": v.adult_name, "time": v.time,
                             "time_text": time_text(v.time), "bowlers": v.bowlers,
                             "extra_bowlers": v.extra_bowlers,
                             "label": f"Visit {v.number} of {settings.visits_per_period}",
                             "credits": v.credits, "credits_pending": v.credits_pending,
                             "overrides": [OVERRIDE_LABELS.get(c, c) for c in v.overrides]})
    return sorted(rows, key=lambda r: (r["time"], r["number"]))


def home_view(d: Optional[date] = None) -> dict:
    """The Passes home page: {"product_name", "today_text", "active",
    "cap" (None = no cap), "cap_text" ("12 of 50"), "full", "sales_block",
    "visits_today" (todays_visits), "pending_credits" (passes with credits
    still to load: [{"number", "url", "names"}])}."""
    d = d or today()
    settings, book = load_settings(), load_book()
    n = active_households(book, d)
    return {
        "product_name": settings.product_name, "today_text": long_date(d),
        "active": n, "cap": settings.household_cap, "cap_text": cap_text(n, settings.household_cap),
        "full": bool(cap_block(book, settings, d)), "sales_block": sales_block(settings, d),
        "visits_today": todays_visits(d, book, settings),
        "pending_credits": [{"number": p.number, "url": pass_url(p), "names": names_text(p)}
                            for p in book.passes if pending_credit_visits(p)],
    }


def sale_view(d: Optional[date] = None) -> dict:
    """The Sell a pass form: {"product_name", "blocked" (message or ""),
    "period_start", "period_end", "period" (text), the price breakdown
    ("price_text", "hst_text", "total_text", "hst_rate_text"), "cap_text",
    "auto_available", "auto_unavailable" (message), "renewal_modes" [{"value",
    "label", "disabled"}], "payment_note", "rules", "form" (blank adults_form)}."""
    d = d or today()
    settings, book = load_settings(), load_book()
    pb = price_breakdown(settings.price, settings.hst_rate_bp)
    auto_ok = pass_billing.automatic_available()
    return {
        "product_name": settings.product_name, "blocked": sell_block(book, settings, d),
        "period_start": d.isoformat(), "period_end": period_end(d).isoformat(),
        "period": range_text(d, period_end(d)),
        **{k: pb[k] for k in ("price_text", "hst_text", "total_text")},
        "hst_rate_text": rate_text(settings.hst_rate_bp),
        "cap_text": cap_text(active_households(book, d), settings.household_cap),
        "auto_available": auto_ok, "auto_unavailable": "" if auto_ok else AUTO_UNAVAILABLE,
        "renewal_modes": _renewal_mode_options(),
        "payment_note": PAYMENT_NOTE, "rules": rules_lines(settings), "form": adults_form(None),
    }


def _renewal_mode_options(current: str = COUNTER) -> list[dict]:
    auto_ok = pass_billing.automatic_available()
    return [{"value": m, "label": RENEWAL_MODE_LABELS[m],
             "disabled": m == AUTO and not auto_ok and current != AUTO,
             "note": AUTO_UNAVAILABLE if m == AUTO and not auto_ok else ""}
            for m in RENEWAL_MODES]


def edit_view(p: Pass) -> dict:
    """The Edit form: {"form" (adults_form plus "notes" and "renewal_mode"),
    "renewal_modes"}."""
    return {"form": {**adults_form(p), "notes": p.notes, "renewal_mode": p.renewal_mode},
            "renewal_modes": _renewal_mode_options(p.renewal_mode)}


def renewal_view(p: Pass, d: Optional[date] = None, settings: Optional[PassSettings] = None,
                 book: Optional[PassBook] = None) -> dict:
    """The Renew confirm page: {"blocked" (message or ""), "start", "end",
    "period" (text), "extends" (True: starts the day after the current month
    ends), "when_note", the price breakdown texts, "unused_note",
    "payment_note"}."""
    d = d or today()
    settings = settings or load_settings()
    book = book or load_book()
    cur = current_period(p, d)
    start = _d(cur.end) + timedelta(days=1) if cur else d
    end = period_end(start)
    pb = price_breakdown(settings.price, settings.hst_rate_bp)
    unused = ""
    if cur is not None:
        left = max(0, settings.visits_per_period - len(period_visits(p, cur.id)))
        if left:
            unused = (f"{left} unused visit{'s' if left != 1 else ''} in the current month "
                      f"(to {date_text(_d(cur.end))}) can still be used before it ends; "
                      "they don't carry over.")
    return {
        "number": p.number, "names": names_text(p),
        "blocked": renew_block(p, book, settings, d),
        "start": start.isoformat(), "end": end.isoformat(), "period": range_text(start, end),
        "extends": cur is not None,
        "when_note": (f"Starts the day after the current month ends ({date_text(_d(cur.end))}), "
                      "so no days are lost." if cur else "Starts today."),
        **{k: pb[k] for k in ("price_text", "hst_text", "total_text")},
        "hst_rate_text": rate_text(settings.hst_rate_bp),
        "unused_note": unused, "payment_note": PAYMENT_NOTE,
    }


def refundable_periods(p: Pass, d: date) -> list[Period]:
    """Paid periods that haven't ended (the current one and any queued
    one): what a cancel can refund."""
    iso = d.isoformat()
    return [x for x in paid_periods(p) if x.end >= iso]


# --- Search --------------------------------------------------------------------

def phone_query_matches(query_digits: str, phone: str, signed_in: bool) -> bool:
    """Whether the digits typed in a search find this stored phone.

    Signed in (manager or admin): 4 or more digits anywhere in it. Without
    a sign-in only the whole number (10 digits, or 11 with a leading 1) or
    its last 7 to 9 digits: matching any 4 digits anywhere would let
    someone at the counter work out a family's number a digit at a time
    from the yes/no answers, and the phone is for the manager's eyes only."""
    stored = phone_digits(phone)
    q = query_digits
    if not stored or len(q) < 4:
        return False
    if signed_in:
        return q in stored
    if len(q) == 11 and q.startswith("1"):
        q = q[1:]
    if len(q) == 10:
        return q == stored
    return 7 <= len(q) <= 9 and stored.endswith(q)


def search(query: str, d: Optional[date] = None, signed_in: bool = False) -> dict:
    """Find passes by number, name or phone, for anyone at the counter.

    * Number: tolerant (see number_matches).
    * Name: case-insensitive part of either adult's "first last" (2+ letters).
    * Phone: a query with no letters: the whole number or its last 7+
      digits, or (``signed_in``) 4+ digits anywhere in it (see
      phone_query_matches). The phone itself is never in the results.

    Returns {"query", "exact" (a pass number to go straight to, or None),
    "results": [summary_row + "matched" (list of "number"/"name"/"phone")
    and "matched_labels"]}. "exact" is set when the number matched one pass
    and either the query had a prefix ("FBP-12", "fbp12") or nothing else
    matched (so digits that are a pass number and also part of a phone
    list both)."""
    d = d or today()
    q = _one_line(query, MAX_QUERY)
    out = {"query": q, "exact": None, "results": []}
    if not q:
        return out
    settings, book = load_settings(), load_book()
    parsed = _split_number(q)
    has_letters = any(c.isalpha() for c in q)
    needle = q.casefold()
    digits = phone_digits(q)
    hits: dict[str, set[str]] = {}
    for p in book.passes:
        why = set()
        if parsed is not None and number_matches(p.number, q):
            why.add("number")
        if has_letters and len(needle) >= 2 and any(
                needle in " ".join(adult_name(a).split()).casefold() for a in p.adults):
            why.add("name")
        if not has_letters and any(phone_query_matches(digits, a.phone, signed_in)
                                   for a in p.adults):
            why.add("phone")
        if why:
            hits[p.number] = why
    by_number = {p.number: p for p in book.passes}
    number_hits = [n for n, why in hits.items() if "number" in why]
    if len(number_hits) == 1 and (
            (parsed is not None and parsed[0]) or len(hits) == 1):
        out["exact"] = number_hits[0]
    rows = []
    for n, why in hits.items():
        row = summary_row(by_number[n], settings, d)
        row["matched"] = sorted(why, key=list(MATCH_LABELS).index)
        row["matched_labels"] = [MATCH_LABELS[m] for m in row["matched"]]
        rows.append(row)
    rows.sort(key=lambda r: ("number" not in r["matched"], _STATE_ORDER.get(r["state"], 9),
                             r["number"]))
    out["results"] = rows
    return out


# --- Selling, renewing ---------------------------------------------------------

def new_period(settings: PassSettings, start: date, kind: str, by: str, *, provider: str,
                pos_receipt: str = "", provider_ref: str = "") -> Period:
    pb = price_breakdown(settings.price, settings.hst_rate_bp)
    return Period(id=new_id(), start=start.isoformat(), end=period_end(start).isoformat(),
                  kind=kind, price=pb["price"], hst=pb["hst"], total=pb["total"],
                  provider=provider, pos_receipt=pos_receipt, paid_at=_now_iso(), sold_by=by,
                  provider_ref=provider_ref)


def _check_renewal_mode(mode: str, current: str = "") -> dict[str, str]:
    if mode not in RENEWAL_MODES:
        return {"renewal_mode": "Pick how the pass renews"}
    if mode == AUTO and current != AUTO and not pass_billing.automatic_available():
        return {"renewal_mode": AUTO_UNAVAILABLE}
    return {}


def sell(adults: list, pos_receipt: str, notes: str = "", renewal_mode: str = COUNTER,
         by: str = "", d: Optional[date] = None) -> Pass:
    """Sell a new pass, starting today, to a household.

    ``adults``: up to two dicts with ADULT_FIELDS (see adults_from_form).
    ``pos_receipt``: the POS receipt number (required: it's the record of
    payment). Raises SalesClosed (outside the sales window), CapReached (the
    cap on active households is reached), or FormError {field: message}
    (fields "adult1_first_name"..., "pos_receipt", "renewal_mode").
    Gives the pass the next number (never reused) and a "new" period."""
    d = d or today()
    adults_ok, errors = validate_adults(adults)
    receipt = _one_line(pos_receipt, MAX_REF)
    if not receipt:
        errors["pos_receipt"] = "Enter the POS receipt number"
    mode = str(renewal_mode or COUNTER)
    errors.update(_check_renewal_mode(mode))
    with storage.locked():
        settings, book = load_settings(), load_book()
        msg = sales_block(settings, d)
        if msg:
            raise SalesClosed(msg)
        msg = cap_block(book, settings, d)
        if msg:
            raise CapReached(msg)
        if errors:
            raise FormError(errors)
        n = max(book.next_number, 1)
        while find_pass(book, format_number(settings.number_prefix, n)) is not None:
            n += 1
        period = new_period(settings, d, NEW, by, provider="counter", pos_receipt=receipt)
        p = Pass(id=uuid.uuid4().hex, number=format_number(settings.number_prefix, n),
                 adults=adults_ok, notes=_note(notes), renewal_mode=mode,
                 created_at=period.paid_at, created_by=by, periods=[period])
        book.next_number = n + 1
        book.passes.append(p)
        _save_book(book)
    audit.log("pass_sold", by or "kiosk", pass_number=p.number, period_start=period.start,
              period_end=period.end, total=period.total, pos_receipt=receipt)
    return p


def renew(number: str, pos_receipt: str = "", by: str = "", d: Optional[date] = None, *,
          provider: str = "counter", provider_ref: str = "") -> Period:
    """Add the next paid month to a pass. While it's active the new month
    starts the day after the current one ends (no days lost); after it
    lapsed, it starts today. Unused visits never carry over. Only one future
    month can be queued.

    Raises NotFound, SalesClosed, CapReached (a lapsed pass rejoins as a new
    household; a pass active today always renews), PassError (cancelled, or
    already renewed), or FormError {"pos_receipt"} for a counter renewal
    without the POS receipt number. ``provider`` / ``provider_ref`` are for
    an automatic provider (see pass_billing.run_automatic_renewals); the
    cap applies to those renewals the same way."""
    d = d or today()
    receipt = _one_line(pos_receipt, MAX_REF)
    with storage.locked():
        settings, book = load_settings(), load_book()
        p = get_pass(number, book)
        msg = sales_block(settings, d)
        if msg:
            raise SalesClosed(msg)
        msg = renew_block(p, book, settings, d, check_cap=False)
        if msg:
            raise PassError(msg)
        if current_period(p, d) is None:
            msg = cap_block(book, settings, d)
            if msg:
                raise CapReached(msg)
        if provider == "counter" and not receipt:
            raise FormError({"pos_receipt": "Enter the POS receipt number"})
        cur = current_period(p, d)
        start = _d(cur.end) + timedelta(days=1) if cur else d
        period = new_period(settings, start, RENEWAL, by, provider=provider,
                             pos_receipt=receipt, provider_ref=_one_line(provider_ref, 200))
        p.periods.append(period)
        _save_book(book)
    audit.log("pass_renewed", by or "kiosk", pass_number=p.number, period_start=period.start,
              period_end=period.end, total=period.total, provider=provider,
              pos_receipt=receipt)
    return period


# --- Visits --------------------------------------------------------------------

@dataclass
class RedeemResult:
    """What redeem did. ``visit`` is set when the visit was recorded.
    Otherwise show the form again with ``errors`` ({field: message}) and,
    when ``warnings`` is not empty, each warning with an "Allow anyway"
    checkbox (field override_<code>) and a required reason
    (override_reason); submitting those records the visit. ``note`` is
    shown either way (e.g. bonus credits already loaded this month)."""
    visit: Optional[Visit] = None
    warnings: list[dict] = field(default_factory=list)
    errors: dict[str, str] = field(default_factory=dict)
    note: str = ""
    bonus: bool = False             # this visit gets (or got) the bonus credits

    @property
    def ok(self) -> bool:
        return self.visit is not None

    @property
    def needs_override(self) -> bool:
        return self.visit is None and bool(self.warnings)


def _overrides_from_form(form: Mapping) -> set[str]:
    picked = {str(c).strip() for c in _list_value(form.get("overrides"))}
    picked |= {c for c in OVERRIDE_CODES if _truthy(form.get(f"override_{c}"))}
    return picked & set(OVERRIDE_CODES)


def redeem(number: str, form: Mapping, by: str = "", now: Optional[datetime] = None) -> RedeemResult:
    """Record a visit today on the pass's current month.

    ``form`` fields: "adult" (index of the registered adult who came, "0"
    or "1"), "bowlers", "time" ("HH:MM"; blank = now), "lane", "staff",
    "intercard_receipt", "credits_not_loaded" (checkbox), the overrides as
    checkboxes override_weekday / override_after_last_start /
    override_excluded (or a list in "overrides"), and "override_reason".

    Raises NotFound, or VisitBlocked (a hard block: cancelled, no paid month
    today, the month's visits used, already a visit today). Everything else
    comes back in the RedeemResult: field errors (bowlers over the limit, an
    adult who isn't registered, a bad time, a missing Intercard receipt on
    the bonus visit, a missing reason) and warnings to allow anyway.
    """
    now = now or now_local()
    d = now.date()
    with storage.locked():
        settings, book = load_settings(), load_book()
        p = get_pass(number, book)
        block = visit_blocks(p, settings, d)
        if block:
            raise VisitBlocked(block[1], block[0])
        cur = current_period(p, d)
        errors: dict[str, str] = {}

        try:
            adult = int(str(form.get("adult", "0")).strip() or "0")
        except ValueError:
            adult = -1
        if not 0 <= adult < len(p.adults):
            errors["adult"] = "Pick the registered adult who is here"

        top = max_bowlers(settings)
        try:
            bowlers = int(str(form.get("bowlers") or "").strip())
        except ValueError:
            bowlers = 0
        if not 1 <= bowlers <= top:
            extra = (f": {settings.bowlers_included} on the pass and "
                     f"{settings.max_extra_bowlers} extra at {money(settings.extra_bowler_price)} "
                     "each" if settings.max_extra_bowlers else "")
            errors["bowlers"] = f"Enter 1 to {top} bowlers{extra}"

        when = _one_line(form.get("time"), 5) or f"{now:%H:%M}"
        if not _TIME_RE.match(when):
            errors["time"] = "Use a time like 18:30"

        bonus, note = _bonus_due(p, settings, cur)
        receipt = _one_line(form.get("intercard_receipt"), MAX_REF)
        not_loaded = _truthy(form.get("credits_not_loaded"))
        if bonus and not receipt and not not_loaded:
            errors["intercard_receipt"] = (f"Load the {settings.bonus_credits} credits and enter "
                                           "the Intercard receipt number, or tick "
                                           "\"Credits not loaded yet\"")

        warnings = visit_warnings(settings, d, when if "time" not in errors else f"{now:%H:%M}")
        codes = [w["code"] for w in warnings]
        allowed = _overrides_from_form(form)
        reason = _one_line(form.get("override_reason"), MAX_REASON)
        confirming = bool(allowed or reason)
        result = RedeemResult(warnings=warnings, errors=errors, note=note, bonus=bonus)
        if warnings and confirming:
            if any(c not in allowed for c in codes):
                errors["overrides"] = "Tick \"Allow anyway\" for each warning to record the visit"
            if not reason:
                errors["override_reason"] = "Enter why it's allowed"
        if errors or (warnings and not confirming):
            return result

        extra = max(0, bowlers - settings.bowlers_included)
        v = Visit(
            id=new_id(), period_id=cur.id, date=d.isoformat(), time=when,
            number=len(period_visits(p, cur.id)) + 1, adult=adult,
            adult_name=adult_name(p.adults[adult]), bowlers=bowlers, extra_bowlers=extra,
            extra_charge=extra * settings.extra_bowler_price,
            lane=_one_line(form.get("lane"), MAX_LANE), staff=_one_line(form.get("staff"), MAX_STAFF),
            credits=settings.bonus_credits if bonus else 0,
            intercard_receipt=receipt if bonus else "",
            credits_pending=bonus and not receipt,
            overrides=codes, override_reason=reason if codes else "",
            recorded_at=_now_iso(),
        )
        p.visits.append(v)
        _save_book(book)
    entry = dict(pass_number=p.number, visit_id=v.id, date=v.date, time=v.time,
                 visit_number=v.number, bowlers=v.bowlers, extra_bowlers=v.extra_bowlers,
                 credits=v.credits, credits_pending=v.credits_pending)
    if v.overrides:
        entry.update(overrides=v.overrides, override_reason=v.override_reason)
    audit.log("pass_visit", by or "kiosk", **entry)
    result.visit = v
    return result


def record_credits(number: str, visit_id: str, intercard_receipt: str, by: str = "") -> Visit:
    """Record the Intercard receipt for bonus credits loaded after the
    visit (open to everyone). FormError {"intercard_receipt"} when blank;
    PassError when the visit isn't waiting for credits."""
    receipt = _one_line(intercard_receipt, MAX_REF)
    if not receipt:
        raise FormError({"intercard_receipt": "Enter the Intercard receipt number"})
    with storage.locked():
        book = load_book()
        p = get_pass(number, book)
        v = visit_by_id(p, visit_id)
        if v is None:
            raise NotFound("That visit isn't on this pass. Reload the page.")
        if v.voided:
            raise PassError("That visit was voided, so no credits are due for it.")
        if not v.credits_pending:
            raise PassError("The credits for that visit are already recorded.")
        v.intercard_receipt = receipt
        v.credits_pending = False
        v.credits_recorded_at = _now_iso()
        _save_book(book)
    audit.log("pass_credits_recorded", by or "kiosk", pass_number=p.number, visit_id=v.id,
              credits=v.credits, intercard_receipt=receipt)
    return v


def void_visit(number: str, visit_id: str, reason: str, by: str = "") -> Visit:
    """Undo a visit (login): it no longer counts, but stays listed (struck
    through). The month's other visits are numbered again in order.
    FormError {"reason"} without a reason."""
    reason = _one_line(reason, MAX_REASON)
    if not reason:
        raise FormError({"reason": "Enter why the visit is being voided"})
    with storage.locked():
        book = load_book()
        p = get_pass(number, book)
        v = visit_by_id(p, visit_id)
        if v is None:
            raise NotFound("That visit isn't on this pass. Reload the page.")
        if v.voided:
            raise PassError("That visit is already voided.")
        v.voided, v.void_reason, v.voided_at, v.voided_by = True, reason, _now_iso(), by
        for i, other in enumerate(period_visits(p, v.period_id), 1):
            other.number = i
        _save_book(book)
    audit.log("pass_visit_voided", by or "kiosk", pass_number=p.number, visit_id=v.id,
              date=v.date, reason=reason)
    return v


# --- Editing, cancelling -------------------------------------------------------

def edit_pass(number: str, adults: list, notes: str, renewal_mode: str, by: str = "") -> Pass:
    """Change a family's details (login). FormError {field: message} as for
    sell. Audited as pass_edited with the names of the fields that changed
    ("adult1.phone", "adult2", "notes", "renewal_mode"), never the values."""
    adults_ok, errors = validate_adults(adults)
    notes = _note(notes)
    mode = str(renewal_mode or COUNTER)
    with storage.locked():
        book = load_book()
        p = get_pass(number, book)
        errors.update(_check_renewal_mode(mode, p.renewal_mode))
        if errors:
            raise FormError(errors)
        changed = []
        for i in range(MAX_ADULTS):
            old = p.adults[i] if i < len(p.adults) else None
            new = adults_ok[i] if i < len(adults_ok) else None
            if (old is None) != (new is None):
                changed.append(f"adult{i + 1}")
            elif old is not None:
                changed += [f"adult{i + 1}.{f}" for f in ADULT_FIELDS
                            if getattr(old, f) != getattr(new, f)]
        if notes != p.notes:
            changed.append("notes")
        if mode != p.renewal_mode:
            changed.append("renewal_mode")
        p.adults, p.notes, p.renewal_mode = adults_ok, notes, mode
        if changed:
            _save_book(book)
    if changed:
        audit.log("pass_edited", by or "kiosk", pass_number=p.number, fields=changed)
    return p


def cancel_pass(number: str, reason: str, refund_period_ids: Iterable[str] = (), by: str = "",
                d: Optional[date] = None) -> Pass:
    """Cancel a pass (login), optionally refunding its current and/or
    queued month (refundable_periods; ids from the form). Refunded months
    no longer grant visits. FormError {"reason"} without a reason;
    PassError if it's already cancelled or a month can't be refunded."""
    d = d or today()
    reason = _one_line(reason, MAX_REASON)
    if not reason:
        raise FormError({"reason": "Enter why the pass is being cancelled"})
    wanted = {str(x) for x in refund_period_ids if str(x)}
    with storage.locked():
        book = load_book()
        p = get_pass(number, book)
        if p.status == CANCELLED:
            raise PassError("This pass is already cancelled.")
        refundable = {x.id: x for x in refundable_periods(p, d)}
        if wanted - set(refundable):
            raise PassError("Only a month that hasn't ended can be refunded. Reload the page.")
        now = _now_iso()
        refunded = []
        for pid in wanted:
            per = refundable[pid]
            per.status, per.refunded_at, per.refund_reason = REFUNDED, now, reason
            refunded.append(per)
        p.status, p.cancelled_at, p.cancel_reason, p.cancelled_by = CANCELLED, now, reason, by
        _save_book(book)
    audit.log("pass_cancelled", by or "kiosk", pass_number=p.number, reason=reason,
              refunded=[{"period_start": x.start, "total": x.total} for x in refunded])
    return p


def reinstate_pass(number: str, by: str = "") -> Pass:
    """Undo a cancel (login). Refunded months stay refunded. The cap isn't
    checked: this puts back a household that was taken off by mistake."""
    with storage.locked():
        book = load_book()
        p = get_pass(number, book)
        if p.status != CANCELLED:
            raise PassError("This pass isn't cancelled.")
        was = p.cancel_reason
        p.status, p.cancelled_at, p.cancel_reason, p.cancelled_by = ACTIVE, None, "", ""
        _save_book(book)
    audit.log("pass_reinstated", by or "kiosk", pass_number=p.number, cancel_reason=was)
    return p


# --- Expiring soon -------------------------------------------------------------

def expiring_view(d: Optional[date] = None) -> dict:
    """The Expiring soon page (login; has contact details for reminder
    calls): {"within_days", "due": passes whose month ends within
    expiring_days with no renewal yet, "lapsed": passes whose last month
    ended in the last LAPSED_DAYS days}. Each row is summary_row plus
    "contacts", "ends" (text), "days_left" / "days_since", "unused_visits",
    "renewal_mode_label", "next_billing_date"."""
    d = d or today()
    settings, book = load_settings(), load_book()
    due_rows, lapsed_rows = [], []
    for p in pass_billing.due_to_renew(book.passes, d, settings.expiring_days):
        cur = current_period(p, d)
        nb = pass_billing.next_billing_date(p)
        due_rows.append({
            **summary_row(p, settings, d), "contacts": _contact_rows(p),
            "ends": date_text(_d(cur.end)), "days_left": (_d(cur.end) - d).days,
            "unused_visits": max(0, settings.visits_per_period - len(period_visits(p, cur.id))),
            "renewal_mode_label": RENEWAL_MODE_LABELS.get(p.renewal_mode, p.renewal_mode),
            "next_billing_date": date_text(nb) if nb else "",
        })
    since = (d - timedelta(days=LAPSED_DAYS)).isoformat()
    for p in book.passes:
        if p.status == CANCELLED or counts_as_active(p, d):
            continue
        last = last_paid_period(p)
        if last is None or not (since <= last.end < d.isoformat()):
            continue
        lapsed_rows.append({
            **summary_row(p, settings, d), "contacts": _contact_rows(p),
            "ends": date_text(_d(last.end)), "days_since": (d - _d(last.end)).days,
            "unused_visits": max(0, settings.visits_per_period - len(period_visits(p, last.id))),
            "renewal_mode_label": RENEWAL_MODE_LABELS.get(p.renewal_mode, p.renewal_mode),
            "next_billing_date": "",
        })
    lapsed_rows.sort(key=lambda r: (r["days_since"], r["number"]))
    return {"within_days": settings.expiring_days, "due": due_rows, "lapsed": lapsed_rows}


# --- Pilot report --------------------------------------------------------------

def _month_key(d: date) -> str:
    return f"{d.year:04d}-{d.month:02d}"


def _month_bounds(key: str) -> tuple[date, date]:
    y, m = int(key[:4]), int(key[5:7])
    return date(y, m, 1), date(y, m, calendar.monthrange(y, m)[1])


def _iso_date(ts: Optional[str]) -> Optional[date]:
    if not ts:
        return None
    try:
        return parse_iso(ts).date()
    except ValueError:
        return None


def _active_on(p: Pass, x: date) -> bool:
    """Had a paid month covering ``x`` and wasn't cancelled yet (history:
    a month refunded later still counts for the days before the refund)."""
    if p.status == CANCELLED:
        when = _iso_date(p.cancelled_at)
        if when is None or when <= x:
            return False
    iso = x.isoformat()
    for per in p.periods:
        if per.start <= iso <= per.end:
            if per.status == PAID:
                return True
            refunded = _iso_date(per.refunded_at)
            if refunded is not None and refunded > x:
                return True
    return False


def _paid_on(per: Period) -> date:
    return _iso_date(per.paid_at) or _d(per.start)


def _pct(n: int, of: int) -> str:
    return f"{(n * 100 + of // 2) // of}% ({n} of {of})" if of else "–"


REPORT_ROWS = (
    ("active_max", "Active households (most on one day)", "int"),
    ("active_end", "Active households at month end", "int"),
    ("new_passes", "New passes", "int"),
    ("renewals", "Renewals", "int"),
    ("renewal_rate", "Renewal rate (months that ended and were renewed)", "rate"),
    ("visits", "Visits", "int"),
    ("second_visit_rate", "Second-visit rate (ended months with 2 visits)", "rate"),
    ("override_visits", "Visits allowed anyway (warnings overridden)", "int"),
    ("credits_loaded", "Arcade credits loaded", "int"),
    ("extra_bowlers", "Extra bowlers", "int"),
    ("extra_revenue", "Extra bowler revenue (before HST)", "money"),
    ("revenue", "Pass revenue (before HST)", "money"),
    ("hst", "HST on passes", "money"),
    ("refunds", "Refunds (before HST)", "money"),
    ("net_revenue", "Net pass revenue (before HST)", "money"),
    ("lane_hours", "Lane-hours used", "int"),
    ("revenue_per_lane_hour", "Pass revenue per occupied lane-hour", "money"),
)


def _month_figures(book: PassBook, settings: PassSettings, start: date, end: date,
                   today_: date) -> dict:
    upto = min(end, today_)
    days = [start + timedelta(days=i) for i in range((upto - start).days + 1)] if upto >= start else []
    counts = [sum(1 for p in book.passes if _active_on(p, x)) for x in days]
    f = {"active_max": max(counts) if counts else 0, "active_end": counts[-1] if counts else 0,
         "new_passes": 0, "renewals": 0, "revenue": 0, "hst": 0, "refunds": 0,
         "refunds_total": 0, "visits": 0, "override_visits": 0, "credits_loaded": 0,
         "extra_bowlers": 0, "extra_revenue": 0,
         "ended": 0, "renewed": 0, "two_visits": 0}
    a, b, t = start.isoformat(), end.isoformat(), today_.isoformat()
    for p in book.passes:
        for per in p.periods:
            if start <= _paid_on(per) <= end:
                f["new_passes" if per.kind == NEW else "renewals"] += 1
                f["revenue"] += per.price
                f["hst"] += per.hst
            refunded = _iso_date(per.refunded_at) if per.status == REFUNDED else None
            if refunded is not None and start <= refunded <= end:
                f["refunds"] += per.price
                f["refunds_total"] += per.total
            if per.status == PAID and a <= per.end <= b and per.end < t:
                f["ended"] += 1
                if any(o.status == PAID and o.kind == RENEWAL and o.start > per.end
                       for o in p.periods):
                    f["renewed"] += 1
                if len(period_visits(p, per.id)) >= 2:
                    f["two_visits"] += 1
        for v in p.visits:
            if not a <= v.date <= b:
                continue
            # Credits loaded on a visit later voided are still on the game
            # card (credits_given counts them too); the rest of a voided
            # visit doesn't count.
            if v.credits and not v.credits_pending:
                f["credits_loaded"] += v.credits
            if v.voided:
                continue
            f["visits"] += 1
            f["override_visits"] += bool(v.overrides)
            f["extra_bowlers"] += v.extra_bowlers
            f["extra_revenue"] += v.extra_charge
    f["lane_hours"] = f["visits"]
    f["net_revenue"] = f["revenue"] - f["refunds"]
    f["revenue_per_lane_hour"] = ((f["net_revenue"] + f["lane_hours"] // 2) // f["lane_hours"]
                                  if f["lane_hours"] else None)
    return f


def _figure_text(key: str, kind: str, f: dict) -> str:
    if kind == "rate":
        if key == "renewal_rate":
            return _pct(f["renewed"], f["ended"])
        return _pct(f["two_visits"], f["ended"])
    v = f.get(key)
    if v is None:
        return "–"
    return money(v) if kind == "money" else str(v)


def report(d: Optional[date] = None) -> dict:
    """The pilot report by calendar month (login).

    Returns {"months": [{"key": "2027-01", "label": "January 2027",
    "partial": True for the month in progress, "figures": {...}}] newest
    first (months with any sale, refund, visit or paid month, up to this
    month), "rows": [{"key", "label", "cells": [text per month, same
    order], "total": text}] for a table, "totals": {...figures}, "note":
    REPORT_POS_NOTE, "active_now", "cap_text"}.

    Figures: active_max / active_end (households with a paid month that
    day; at month end, or today for this month), new_passes, renewals
    (by the day paid), revenue / hst (passes sold that month, before HST /
    the HST), refunds (before HST; refunds_total with HST) by the day
    refunded, net_revenue, visits (= lane_hours: every visit is one lane for
    an hour), override_visits, credits_loaded (with a receipt, voided
    visits' included: the credits stay on the game card), extra_bowlers,
    extra_revenue (before HST), revenue_per_lane_hour (net revenue / lane
    hours, None without visits), and for the rates: ended (paid months that
    ended that month, before today), renewed (of those, followed by a
    renewal), two_visits (of those, with 2+ visits).

    In "totals" the sums are over all the months, active_max is the most
    on one day over the whole report and active_end is the active households
    now (as the cap counts them, a renewed month starting later included)."""
    d = d or today()
    settings, book = load_settings(), load_book()
    this_month = _month_key(d)
    keys: set[str] = set()
    for p in book.passes:
        for per in p.periods:
            keys.add(_month_key(_paid_on(per)))
            refunded = _iso_date(per.refunded_at)
            if refunded:
                keys.add(_month_key(refunded))
            s, e = _d(per.start), min(_d(per.end), d)
            x = date(s.year, s.month, 1)
            while x <= e:
                keys.add(_month_key(x))
                x = date(x.year + (x.month == 12), x.month % 12 + 1, 1)
        for v in p.visits:
            keys.add(v.date[:7])
    keys = {k for k in keys if k <= this_month}
    months = []
    for key in sorted(keys, reverse=True):
        start, end = _month_bounds(key)
        months.append({"key": key, "label": f"{start:%B} {start.year}",
                       "partial": key == this_month,
                       "figures": _month_figures(book, settings, start, end, d)})
    sums = ("new_passes", "renewals", "revenue", "hst", "refunds", "refunds_total", "visits",
            "override_visits", "credits_loaded", "extra_bowlers", "extra_revenue", "ended",
            "renewed", "two_visits", "lane_hours", "net_revenue")
    totals = {k: sum(m["figures"][k] for m in months) for k in sums}
    totals["active_max"] = max((m["figures"]["active_max"] for m in months), default=0)
    totals["active_end"] = active_households(book, d)
    totals["revenue_per_lane_hour"] = (
        (totals["net_revenue"] + totals["lane_hours"] // 2) // totals["lane_hours"]
        if totals["lane_hours"] else None)
    rows = [{"key": key, "label": label,
             "cells": [_figure_text(key, kind, m["figures"]) for m in months],
             "total": _figure_text(key, kind, totals)}
            for key, label, kind in REPORT_ROWS]
    return {"months": months, "rows": rows, "totals": totals, "note": REPORT_POS_NOTE,
            "active_now": totals["active_end"],
            "cap_text": cap_text(totals["active_end"], settings.household_cap)}


# --- CSV exports (login) -------------------------------------------------------

_FORMULA_START = ("=", "+", "-", "@", "\t", "\r")


def csv_safe(value) -> str:
    """A cell for a CSV a spreadsheet will open: text starting with = + - @
    (or a tab / carriage return) gets a leading ' so it can't run as a
    formula."""
    text = "" if value is None else str(value)
    return "'" + text if text.startswith(_FORMULA_START) else text


def _csv(header: list[str], rows: Iterable[list]) -> str:
    out = io.StringIO()
    w = csv.writer(out)
    w.writerow([csv_safe(h) for h in header])
    for r in rows:
        w.writerow([csv_safe(c) for c in r])
    return out.getvalue()


def _adult_cells(p: Pass, i: int) -> list[str]:
    a = p.adults[i] if i < len(p.adults) else None
    return [getattr(a, f) if a else "" for f in ADULT_FIELDS]


def passes_csv(d: Optional[date] = None) -> str:
    """Every pass, one row each, with contact details (login only)."""
    d = d or today()
    settings, book = load_settings(), load_book()
    header = ["Pass number", "Status", "Status today"]
    for n in (1, 2):
        header += [f"Adult {n} first name", f"Adult {n} last name", f"Adult {n} phone",
                   f"Adult {n} email", f"Adult {n} postal code"]
    header += ["Renewal mode", "Current month start", "Current month end", "Visits left",
               "Next month start", "Next billing date", "Paid months", "Created at",
               "Created by", "Cancelled at", "Cancel reason", "Notes"]
    rows = []
    for p in sorted(book.passes, key=lambda p: p.number):
        st = pass_state(p, settings, d)
        nb = pass_billing.next_billing_date(p)
        rows.append([p.number, p.status, st.label, *_adult_cells(p, 0), *_adult_cells(p, 1),
                     p.renewal_mode, st.current.start if st.current else "",
                     st.current.end if st.current else "", st.visits_left,
                     st.queued.start if st.queued else "", nb.isoformat() if nb else "",
                     len(paid_periods(p)), p.created_at, p.created_by, p.cancelled_at or "",
                     p.cancel_reason, p.notes])
    return _csv(header, rows)


def visits_csv(d: Optional[date] = None) -> str:
    """Every visit (voided ones too, marked), oldest first; money as 5.00."""
    book = load_book()
    header = ["Pass number", "Visit id", "Date", "Time", "Month start", "Visit number", "Adult",
              "Bowlers", "Extra bowlers", "Extra charge (before HST)", "Lane", "Staff",
              "Credits", "Intercard receipt", "Credits pending", "Allowed anyway",
              "Override reason", "Recorded at", "Voided", "Void reason", "Voided at",
              "Voided by"]
    rows = []
    for p in book.passes:
        for v in p.visits:
            per = period_by_id(p, v.period_id)
            rows.append([p.number, v.id, v.date, v.time, per.start if per else "", v.number,
                         v.adult_name, v.bowlers, v.extra_bowlers, cc.plain_dollars(v.extra_charge),
                         v.lane, v.staff, v.credits, v.intercard_receipt,
                         "yes" if v.credits_pending else "", " ".join(v.overrides),
                         v.override_reason, v.recorded_at, "yes" if v.voided else "",
                         v.void_reason, v.voided_at or "", v.voided_by])
    rows.sort(key=lambda r: (r[2], r[3], r[0]))
    return _csv(header, rows)


def billing_csv(d: Optional[date] = None) -> str:
    """Every billing record (paid month), oldest first; money as 59.99."""
    book = load_book()
    p_ = cc.plain_dollars
    header = ["Pass number", "Record id", "Kind", "Month start", "Month end",
              "Price (before HST)", "HST", "Total", "Provider", "POS receipt", "Provider reference",
              "Paid at", "Sold by", "Status", "Refunded at", "Refund reason"]
    rows = []
    for p in book.passes:
        for per in p.periods:
            rows.append([p.number, per.id, per.kind, per.start, per.end, p_(per.price),
                         p_(per.hst), p_(per.total), per.provider, per.pos_receipt,
                         per.provider_ref, per.paid_at, per.sold_by, per.status,
                         per.refunded_at or "", per.refund_reason])
    rows.sort(key=lambda r: (r[11], r[0]))
    return _csv(header, rows)


# The exports by file name, for the download route: EXPORTS[name](d) -> CSV text.
EXPORTS = {"passes.csv": passes_csv, "visits.csv": visits_csv, "billing.csv": billing_csv}
