"""
Billing for the membership passes: a ledger and a slot for a payment provider.

The ledger: every sale and renewal is a billing record, a pass_models.Period
(price before HST, HST, total, the provider that took the payment, the POS
receipt number or the provider's own reference, paid or refunded). Each pass
has a renewal mode ("counter" or "auto") and a next billing date (the day
after its last paid month ends), and due_to_renew lists the passes whose
month is ending soon with nothing bought after it (the Expiring soon page).

The provider slot: today the only provider is CounterProvider, "Paid at the
counter (POS)": the payment is taken in the POS (Brunswick Sync) and the POS
receipt number is the record, so it never charges anything and the renewal
mode "auto" can't be picked (automatic_available() is False).

How a card processor plugs in later
-----------------------------------
1. Subclass BillingProvider with its own ``id`` and ``label`` and
   ``automatic = True``, and implement ``charge(pass_, period)``: charge
   ``period.total`` (cents, HST included) for the month ``period.start`` to
   ``period.end``, using the reference the processor gave when the family
   signed up (kept in ``pass_.billing_ref``), and return
   ChargeResult(ok=True, provider_ref=<the processor's charge id>) or
   ChargeResult(ok=False, message=<why, for staff>). It must not raise for
   an ordinary decline; an exception is caught and treated as a failure.
2. ``register(MyProvider())`` when the app starts (app/main.py). The sell
   and edit pages then offer "Automatic monthly billing".
3. Call ``run_automatic_renewals()`` once a day: at app start-up (the
   lifespan in app/main.py) and from a daily thread like
   backup.start_daily_backup_thread. It isn't called anywhere yet.
4. Signing a family up (getting the card into the processor and its
   reference back into ``billing_ref``) happens on the processor's own
   hosted page or card terminal, never in this app.

Card data (PCI): card numbers, expiry dates and security codes must NEVER be
stored, logged or sent through this app. A provider keeps only the
processor's own opaque references: ``Pass.billing_ref`` (its customer or
token id) and ``Period.provider_ref`` (its charge id).
"""

from __future__ import annotations

import threading
from dataclasses import dataclass
from datetime import date, timedelta
from typing import Iterable, Optional

from .pass_models import AUTO, CANCELLED, PAID, Pass, Period

COUNTER_ID = "counter"


@dataclass
class ChargeResult:
    ok: bool
    provider_ref: str = ""      # the processor's charge id (never card data)
    message: str = ""           # for staff, when it didn't go through


class BillingProvider:
    """Something that takes the payment for a pass's month. ``automatic``
    providers can charge without anyone at the counter."""
    id: str = ""
    label: str = ""
    automatic: bool = False

    def charge(self, pass_: Pass, period: Period) -> ChargeResult:
        raise NotImplementedError


class CounterProvider(BillingProvider):
    """Paid at the counter in the POS. It charges nothing itself: the POS
    receipt number recorded with the sale or renewal is the record."""
    id = COUNTER_ID
    label = "Paid at the counter (POS)"
    automatic = False

    def charge(self, pass_: Pass, period: Period) -> ChargeResult:
        return ChargeResult(ok=False, message="Take the payment in the POS and record its "
                                              "receipt number.")


_PROVIDERS: dict[str, BillingProvider] = {}
_RUN_LOCK = threading.Lock()        # one automatic renewal run at a time


def register(provider: BillingProvider) -> None:
    """Add (or replace) a provider, by its id."""
    if not provider.id:
        raise ValueError("A billing provider needs an id")
    _PROVIDERS[provider.id] = provider


def unregister(provider_id: str) -> None:
    """Take a provider back out (the counter provider always stays)."""
    if provider_id != COUNTER_ID:
        _PROVIDERS.pop(provider_id, None)


def providers() -> list[BillingProvider]:
    return list(_PROVIDERS.values())


def get_provider(provider_id: str) -> Optional[BillingProvider]:
    return _PROVIDERS.get(provider_id)


def provider_label(provider_id: str) -> str:
    """A provider's label for the billing history ("Paid at the counter
    (POS)"); its id if it isn't registered any more."""
    p = _PROVIDERS.get(provider_id)
    return p.label if p else provider_id


def automatic_provider() -> Optional[BillingProvider]:
    """The provider that charges "auto" passes: the first automatic one
    registered (only one is expected), or None."""
    return next((p for p in _PROVIDERS.values() if p.automatic), None)


def automatic_available() -> bool:
    """Whether "Automatic monthly billing" can be picked. False until a
    processor is registered."""
    return automatic_provider() is not None


register(CounterProvider())


# --- The ledger ----------------------------------------------------------------

def _paid(p: Pass) -> list[Period]:
    return [x for x in p.periods if x.status == PAID]


def next_billing_date(pass_: Pass) -> Optional[date]:
    """The day after the last paid month ends: when the next month would
    start if it's renewed on time. None for a cancelled pass or one with no
    paid month."""
    if pass_.status == CANCELLED:
        return None
    paid = _paid(pass_)
    if not paid:
        return None
    return date.fromisoformat(max(x.end for x in paid)) + timedelta(days=1)


def due_to_renew(passes: Iterable[Pass], today: date, within_days: int) -> list[Pass]:
    """Passes not cancelled whose current month ends within ``within_days``
    days of ``today`` and that have no next month bought yet; soonest first."""
    iso, limit = today.isoformat(), (today + timedelta(days=within_days)).isoformat()
    out = []
    for p in passes:
        if p.status == CANCELLED:
            continue
        paid = _paid(p)
        cur = next((x for x in paid if x.start <= iso <= x.end), None)
        if cur is None or cur.end > limit:
            continue
        if any(x.start > iso for x in paid):
            continue
        out.append((cur.end, p.number, p))
    return [p for _, _, p in sorted(out, key=lambda t: (t[0], t[1]))]


def run_automatic_renewals(today: Optional[date] = None, grace_days: int = 7) -> list[dict]:
    """Charge and renew the "auto" passes that are due.

    For each pass with renewal mode "auto", not cancelled, whose next
    billing date is today or up to ``grace_days`` days before (the app may
    have been closed; a pass lapsed longer than that renews at the
    counter), the automatic provider's charge() is called for the month
    that would be added and, when it goes through, the month is added as a
    renewal with the provider and its reference (passes.renew). Does
    nothing without an automatic provider. The charge is made outside the
    data lock (a processor can be slow); runs never overlap.

    The cap on active households applies as it does at the counter: a due
    pass's last month has already ended, so it isn't active today and
    rejoins as a new household (passes.renew_block). When the cap is full,
    or anything else blocks the renewal, nothing is charged.

    Returns one {"number", "ok", "message", "period_id"} per pass tried.
    Audited as pass_renewed (actor "auto") or pass_auto_renewal_failed.
    """
    provider = automatic_provider()
    if provider is None:
        return []
    from . import audit, passes        # passes imports this module
    today = today or passes.today()
    results = []
    with _RUN_LOCK:
        for number in [p.number for p in passes.load_book().passes]:
            # Read again for each pass: a month added for the one before
            # counts toward the cap for this one.
            settings, book = passes.load_settings(), passes.load_book()
            p = passes.find_pass(book, number)
            nb = next_billing_date(p) if p is not None else None
            if p is None or p.renewal_mode != AUTO or nb is None or not (
                    today - timedelta(days=grace_days) <= nb <= today):
                continue
            # Checked before charging, so nobody pays for a month that
            # can't be recorded (the cap is full, sales are closed...).
            block = passes.renew_block(p, book, settings, today)
            if block:
                results.append({"number": p.number, "ok": False, "message": block,
                                "period_id": ""})
                audit.log("pass_auto_renewal_failed", "auto", pass_number=p.number,
                          provider=provider.id, message=block)
                continue
            # Due means the last month has ended, so the new one starts
            # today (on the billing date itself when the run is on time).
            period = passes.new_period(settings, today, passes.RENEWAL, "auto",
                                       provider=provider.id)
            try:
                charged = provider.charge(p, period)
            except Exception as e:      # a processor error must not stop the run
                charged = ChargeResult(ok=False, message=f"The charge failed: {e}")
            if not charged.ok:
                results.append({"number": p.number, "ok": False, "message": charged.message,
                                "period_id": ""})
                audit.log("pass_auto_renewal_failed", "auto", pass_number=p.number,
                          provider=provider.id, message=charged.message)
                continue
            try:
                added = passes.renew(p.number, by="auto", d=today, provider=provider.id,
                                     provider_ref=charged.provider_ref)
            except passes.PassError as e:
                # Charged but not recorded (e.g. renewed at the counter, or
                # the last place taken by a sale, in the meantime): staff
                # have to refund it in the processor.
                msg = (f"Charged ({charged.provider_ref}) but not recorded: {e} Refund it in "
                       "the payment processor.")
                results.append({"number": p.number, "ok": False, "message": msg,
                                "period_id": ""})
                audit.log("pass_auto_renewal_failed", "auto", pass_number=p.number,
                          provider=provider.id, provider_ref=charged.provider_ref, message=msg)
                continue
            results.append({"number": p.number, "ok": True, "message": "",
                            "period_id": added.id})
    return results
