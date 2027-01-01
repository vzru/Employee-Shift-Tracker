"""
The Cash tab's data: float sheets and closing count sheets.

* Storage: one JSON file per business date (see paths.cash_day_file) holding
  that date's float sheets and count sheets by drawer, plus the cash settings
  (drawers, payment types, line-item categories, denominations). Everything
  goes through storage.py, so writes are atomic and serialized.
* Snapshots: a sheet copies the settings it uses when it is first saved, so
  changing a setting never alters a saved sheet.
* Forms: the float and count pages send every field as typed on each
  autosave. Valid fields are saved; a field that can't be read (e.g.
  "12.345") keeps its last good value and comes back as an error to show.
* Finalize locks a count sheet. Reopening needs a reason, and while it is
  reopened every change is written to the sheet's edit log.
* Shift change counts: at a handover the person finishing counts the
  drawer, enters the POS cash total so far, and both people sign it off
  (two different names). Each one is checked on its own (its shift's
  over/short); the closing count still covers the whole day, taking in the
  shift changes' line items, and the day's first shift change holds the
  float. They are kept in order and signed off in order.

All money is integer cents and all math is in cash_calc; this module only
gathers its inputs and formats its results.
"""

from __future__ import annotations

import csv
import io
import re
import uuid
from dataclasses import asdict
from datetime import date, datetime, timedelta
from typing import Iterable, Optional

from . import audit, cash_calc as cc, changes, paths, repo, storage
from .cash_models import (
    BILL, COIN, DENOM_KINDS, DRAFT, ENTERED, FINAL, FROM_DEFAULT, FROM_FLOAT_SHEET,
    MISSING, NOT_IN_POS, PAYMENT, ROLL, TENDER_ROLES, USED_DEPOSIT,
    CalcSheet, CashDay, CashierCount, CashSettings, CountSheet, CountSnapshot, Denomination, Drawer,
    FloatSheet, FloatSnapshot, LineCategory, LineItem, LogEntry, ShiftCount, ShiftSnapshot, Tender,
    TenderEntry, TenderItem, Terminal, TerminalAmount, default_settings,
    upgrade_settings,
)
from .timeutil import now_local, to_iso

MAX_ROWS = 200          # line items, or item rows on one payment type
MAX_NAME = 80
MAX_NOTE = 2000
MAX_REF = 120
MAX_NAMES_KEPT = 100
MAX_SHIFTS = 10         # shift change counts per drawer per business date
MAX_TERMINALS = 10      # card terminals at one drawer
MAX_TERMINAL_NAME = 40
MAX_POS = 10            # POS grand totals added together in the calculator
MAX_CASHIERS = 3        # cashiers sharing one drawer's count (the first plus 2 more)

FLOAT_SOURCE_LABELS = {
    FROM_FLOAT_SHEET: "From the float sheet",
    FROM_DEFAULT: "Drawer's default float",
    ENTERED: "Entered",
}

_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,40}$")
_TIME_RE = re.compile(r"^([01][0-9]|2[0-3]):[0-5][0-9]$")


class CashError(Exception):
    """Something that can't be done, with a message for the person."""


class Conflict(CashError):
    """The sheet was saved from another window since this one loaded it."""


class ShiftGone(Conflict):
    """That drawer has no such shift change count that day (any more)."""


class Locked(CashError):
    """The sheet is final; it has to be reopened first."""


def new_id() -> str:
    return uuid.uuid4().hex[:12]


def _clean_id(value) -> str:
    value = str(value or "")
    return value if _ID_RE.match(value) else new_id()


def _text(value, limit: int) -> str:
    return str(value if value is not None else "").strip()[:limit]


def _now_iso() -> str:
    return to_iso(now_local())


# --- Settings ----------------------------------------------------------------

def load_settings() -> CashSettings:
    raw = storage.read_json(paths.cash_settings_file(), default=None)
    return CashSettings(**upgrade_settings(raw)) if raw else default_settings()


def save_settings(settings: CashSettings) -> None:
    storage.write_json(paths.cash_settings_file(), settings.model_dump())
    _ensure_readme()


def business_today(settings: Optional[CashSettings] = None,
                   now: Optional[datetime] = None) -> date:
    """Today's business date: before the cutoff (default 06:00) it is still
    yesterday's."""
    settings = settings or load_settings()
    return cc.business_date(now or now_local(), cc.parse_cutoff(settings.day_cutoff))


def drawer_by_id(settings: CashSettings, drawer_id: str) -> Optional[Drawer]:
    return next((d for d in settings.drawers if d.id == drawer_id), None)


def active_drawers(settings: CashSettings) -> list[Drawer]:
    return [d for d in settings.drawers if d.active]


def _active_denominations(settings: CashSettings) -> list[Denomination]:
    return [d.model_copy() for d in settings.denominations if d.active]


# --- Day files ---------------------------------------------------------------

def load_day(d: date) -> CashDay:
    raw = storage.read_json(paths.cash_day_file(d), default=None)
    return CashDay(**raw) if raw else CashDay()


def _write_day(d: date, day: CashDay) -> None:
    f = paths.cash_day_file(d)
    if not day.floats and not day.counts and not day.shifts:
        if f.exists():
            f.unlink()
            changes.saved(f)
        return
    storage.write_json(f, day.model_dump())
    _ensure_readme()


def day_files(start: date, end: date) -> list[date]:
    """Business dates from start to end (inclusive) that have a file."""
    root = paths.cash_dir()
    found = []
    for year in range(start.year, end.year + 1):
        ydir = root / f"{year:04d}"
        if not ydir.is_dir():
            continue
        for f in ydir.glob("*.json"):
            try:
                d = date.fromisoformat(f.stem)
            except ValueError:
                continue
            if start <= d <= end:
                found.append(d)
    return sorted(found)


# --- New sheets (snapshots) --------------------------------------------------

def new_float_sheet(d: date, drawer: Drawer, settings: CashSettings) -> FloatSheet:
    now = _now_iso()
    return FloatSheet(
        drawer_id=drawer.id, business_date=d.isoformat(),
        snapshot=FloatSnapshot(drawer_name=drawer.name, target=drawer.default_float,
                               denominations=_active_denominations(settings),
                               default_mix=dict(drawer.default_mix)),
        created_at=now, updated_at=now,
    )


def new_count_sheet(d: date, drawer: Drawer, settings: CashSettings,
                    cls: type[CountSheet] = CountSheet) -> CountSheet:
    now = _now_iso()
    tenders = [t.model_copy() for t in settings.tenders if t.active]
    return cls(
        drawer_id=drawer.id, business_date=d.isoformat(),
        snapshot=CountSnapshot(
            drawer_name=drawer.name, default_float=drawer.default_float,
            denominations=_active_denominations(settings), tenders=tenders,
            terminals=[Terminal(id=f"t{i}", name=n) for i, n in enumerate(drawer.terminals, 1)],
            extra_cashiers=drawer.extra_cashiers,
            categories=[c.model_copy() for c in settings.categories if c.active],
            pos_cash_net_of_paid_outs=settings.pos_cash_net_of_paid_outs,
            tolerance=settings.tolerance, mis_tender_threshold=settings.mis_tender_threshold,
            day_cutoff=settings.day_cutoff,
        ),
        float_amount=drawer.default_float, float_source=FROM_DEFAULT,
        tenders={t.id: TenderEntry() for t in tenders},
        created_at=now, updated_at=now,
    )


def new_calc_sheet(d: date, drawer: Drawer, settings: CashSettings) -> CalcSheet:
    """A blank sheet for the calculator (keep_records off)."""
    return new_count_sheet(d, drawer, settings, CalcSheet)


def _float_total(fs: FloatSheet) -> int:
    return cc.counted_total(fs.counts, fs.snapshot.denominations)


def _auto_float(sheet: CountSheet, day: CashDay) -> tuple[int, str]:
    """The float to prefill: the drawer's float sheet for the same business
    date if there is one, else the drawer's default float (as snapshotted)."""
    fs = day.floats.get(sheet.drawer_id)
    if fs is not None:
        return _float_total(fs), FROM_FLOAT_SHEET
    return sheet.snapshot.default_float, FROM_DEFAULT


def _follow_float(sheet: CountSheet, day: CashDay) -> None:
    """A draft that has never been finalized keeps following its prefill
    (the float sheet can be built or fixed after counting starts) until
    someone types over the float."""
    if sheet.status == DRAFT and not sheet.finalized_at and sheet.float_source != ENTERED:
        sheet.float_amount, sheet.float_source = _auto_float(sheet, day)


def _sync_float(sheet: CountSheet, day: CashDay) -> None:
    """A count sheet's float. Once the drawer has a shift change count that
    day, the float is the one on the first shift change (it's entered
    there, since that shift started with it); otherwise it follows the
    float sheet (see _follow_float)."""
    shifts = shifts_of(day, sheet.drawer_id)
    if shifts and sheet.status == DRAFT:
        sheet.float_amount, sheet.float_source = shifts[0].float_amount, shifts[0].float_source
    else:
        _follow_float(sheet, day)


def get_count(d: date, drawer_id: str) -> Optional[CountSheet]:
    day = load_day(d)
    sheet = day.counts.get(drawer_id)
    if sheet is not None:
        _sync_float(sheet, day)
    return sheet


def count_or_blank(d: date, drawer: Drawer, settings: CashSettings) -> tuple[CountSheet, bool]:
    """(the saved sheet, True) or (an unsaved blank one, False)."""
    day = load_day(d)
    sheet = day.counts.get(drawer.id)
    if sheet is not None:
        _sync_float(sheet, day)
        return sheet, True
    sheet = new_count_sheet(d, drawer, settings)
    _sync_float(sheet, day)
    return sheet, False


def float_or_blank(d: date, drawer: Drawer, settings: CashSettings) -> tuple[FloatSheet, bool]:
    sheet = load_day(d).floats.get(drawer.id)
    if sheet is not None:
        return sheet, True
    return new_float_sheet(d, drawer, settings), False


# --- Shift change counts -----------------------------------------------------

def new_shift_count(d: date, drawer: Drawer, settings: CashSettings, when: str) -> ShiftCount:
    now = _now_iso()
    return ShiftCount(
        id=new_id(), drawer_id=drawer.id, business_date=d.isoformat(),
        snapshot=ShiftSnapshot(
            drawer_name=drawer.name, default_float=drawer.default_float,
            denominations=_active_denominations(settings),
            categories=[c.model_copy() for c in settings.categories if c.active],
            pos_cash_net_of_paid_outs=settings.pos_cash_net_of_paid_outs,
            tolerance=settings.tolerance, day_cutoff=settings.day_cutoff,
        ),
        time=when, float_amount=drawer.default_float, float_source=FROM_DEFAULT,
        created_at=now, updated_at=now,
    )


def shifts_of(day: CashDay, drawer_id: str) -> list[ShiftCount]:
    """A drawer's shift change counts for the day, in handover order. The
    first one's float follows the float sheet the way a count sheet's does."""
    shifts = day.shifts.get(drawer_id) or []
    if shifts:
        _follow_float(shifts[0], day)
    return shifts


def _minutes_into_day(hhmm: str, cutoff: str) -> int:
    """A time's place in the business day: minutes after the cutoff (with
    06:00, 06:00 -> 0 and 05:59 -> 1439), so 01:30 comes after 23:00."""
    t, c = cc.parse_cutoff(hhmm), cc.parse_cutoff(cutoff)
    return ((t.hour * 60 + t.minute) - (c.hour * 60 + c.minute)) % (24 * 60)


def shift_status(sh: ShiftCount) -> str:
    if sh.status == FINAL:
        return "Signed off"
    return "Reopened" if sh.reopen_reason else "Draft"


def _shift_counted(sh: ShiftCount) -> int:
    return cc.counted_total(sh.counts, sh.snapshot.denominations)


def sheet_float(sheet: CountSheet) -> int:
    """The drawer's whole float: the first cashier's plus any others'."""
    return sheet.float_amount + sum(c.float_amount for c in sheet.cashiers)


def all_counts(sheet: CountSheet) -> dict[str, int]:
    """Every cashier's count added up, per denomination."""
    out = dict(sheet.counts)
    for c in sheet.cashiers:
        for k, n in c.counts.items():
            out[k] = out.get(k, 0) + n
    return out


def sheet_counted(sheet: CountSheet) -> int:
    return cc.counted_total(all_counts(sheet), sheet.snapshot.denominations)


def _items_totals(items: list[LineItem], categories: list[LineCategory]) -> dict[str, int]:
    types = {c.id: c.type for c in categories}
    return cc.line_item_totals((types[li.category_id], li.amount)
                               for li in items if li.category_id in types)


def shift_result(shifts: list[ShiftCount], i: int) -> cc.ShiftResult:
    """Shift change i: it started with the float (the first) or with the
    cash counted at the shift change before."""
    sh = shifts[i]
    if i == 0:
        start, before = sh.float_amount, 0
    else:
        start, before = _shift_counted(shifts[i - 1]), shifts[i - 1].pos_cash
    totals = _items_totals(sh.line_items, sh.snapshot.categories)
    return cc.compute_shift(
        start_cash=start, counted_cash=_shift_counted(sh), pos_cash_now=sh.pos_cash,
        pos_cash_before=before, to_safe=totals[cc.TO_SAFE], spent=totals[cc.SPENT],
        cash_in=totals[cc.CASH_IN], pos_cash_net_of_paid_outs=sh.snapshot.pos_cash_net_of_paid_outs,
        tolerance=sh.snapshot.tolerance,
    )


def closing_shift_result(sheet: CountSheet, shifts: list[ShiftCount]) -> Optional[cc.ShiftResult]:
    """The last shift of the day, from the last shift change to the close
    (None without shift changes: then the count sheet is the whole day)."""
    if not shifts:
        return None
    last, snap = shifts[-1], sheet.snapshot
    totals = _items_totals(sheet.line_items, snap.categories)
    # Another cashier's float joins the drawer in the last shift, and so does
    # the cash of the deposits for today: they're on the closing sheet only.
    return cc.compute_shift(
        start_cash=(_shift_counted(last) + sum(c.float_amount for c in sheet.cashiers)
                    + envelope_cash(sheet)),
        counted_cash=sheet_counted(sheet),
        pos_cash_now=sheet.pos_cash, pos_cash_before=last.pos_cash,
        to_safe=totals[cc.TO_SAFE], spent=totals[cc.SPENT], cash_in=totals[cc.CASH_IN],
        pos_cash_net_of_paid_outs=snap.pos_cash_net_of_paid_outs, tolerance=snap.tolerance,
    )


def shift_segments(sheet: Optional[CountSheet], shifts: list[ShiftCount]) -> list[dict]:
    """The day by shift, for showing: one row per shift change, then the
    last shift up to the close when there's a count sheet."""
    f = cc.format_cad
    rows, prev = [], ""

    def row(label, r, by, second, status, sid, final):
        return {"label": label, "id": sid, "by": by, "second": second, "status": status,
                "final": final, "start": f(r.start_cash), "counted": f(r.counted_cash),
                "expected": f(r.expected_cash), "variance": signed(r.cash_variance),
                "cash_status": r.cash_status}

    for i, sh in enumerate(shifts):
        rows.append(row(f"{prev or 'Opening'} to {sh.time or '?'}", shift_result(shifts, i),
                        sh.counted_by, sh.verified_by, shift_status(sh), sh.id, sh.status == FINAL))
        prev = sh.time
    if shifts and sheet is not None:
        rows.append(row(f"{prev or '?'} to close", closing_shift_result(sheet, shifts),
                        sheet.counted_by, sheet.second_person, status_label(sheet), None,
                        sheet.status == FINAL))
    return rows


def _shift_item_rows(shifts: list[ShiftCount]) -> list[dict]:
    """The shift changes' line items, as text, for the count sheet."""
    rows = []
    for sh in shifts:
        cats = {c.id: c for c in sh.snapshot.categories}
        for li in sh.line_items:
            cat = cats.get(li.category_id)
            rows.append({"shift": sh.time, "category": cat.name if cat else "",
                         "type": cc.LINE_TYPE_LABELS.get(cat.type, "") if cat else "",
                         "amount": cc.format_cad(li.amount), "note": li.note, "time": li.time})
    return rows


# --- Results -----------------------------------------------------------------

def tender_terminals(t: Tender, snap: CountSnapshot) -> list[Terminal]:
    """The card terminals a tender is entered per on this sheet: the
    drawer's terminals if the tender is per terminal and the drawer has two
    or more. With one (or none) its single actual field is the batch total."""
    if t.per_terminal and not t.itemized and len(snap.terminals) > 1:
        return list(snap.terminals)
    return []


def card_tenders(t: Tender, snap: CountSnapshot) -> list[Tender]:
    """The payment types a row of ``t`` can say it was paid with, when ``t``
    has paid_by: the sheet's other tenders that aren't itemized (Interac).
    None for deposits for today: how they were paid doesn't matter by then,
    only whether the cash is there (see row_choices)."""
    if not (t.paid_by and t.itemized) or t.role == USED_DEPOSIT:
        return []
    return [c for c in snap.tenders if c.id != t.id and not c.itemized]


def row_choices(t: Tender, snap: CountSnapshot) -> dict[str, str]:
    """What each row of ``t`` can say about its money, {paid_by: label}: a
    deposit for today has its cash in or missing, another tender with paid_by
    was paid in cash or by card. Empty when rows don't say."""
    if t.role == USED_DEPOSIT:
        return {"": "Cash in", MISSING: "Missing"}
    cards = card_tenders(t, snap)
    return {"": "Cash", **{c.id: c.name for c in cards}} if cards else {}


def card_rows(sheet: CountSheet) -> dict[str, int]:
    """{card tender id: total of other tenders' rows paid with it today}. A
    booking deposit for another day, or a gift certificate sold, that was paid
    by Interac is in the Interac batch totals, but it's no part of today's
    sales, so it comes off the Interac actual amount."""
    snap = sheet.snapshot
    out: dict[str, int] = {}
    for t in snap.tenders:
        cards = {c.id for c in card_tenders(t, snap)}
        e = sheet.tenders.get(t.id) or TenderEntry()
        for i in e.items:
            if i.paid_by in cards:
                out[i.paid_by] = out.get(i.paid_by, 0) + i.amount
    return out


def envelope_cash(sheet: CountSheet) -> int:
    """Cash that came out of deposit envelopes into the drawer: the deposits
    for today that have their cash in. The others' envelopes were empty."""
    return sum(i.amount for t in sheet.snapshot.tenders if t.role == USED_DEPOSIT
               for i in (sheet.tenders.get(t.id) or TenderEntry()).items if not i.paid_by)


def _tender_actual_tips(t: Tender, e: TenderEntry, snap: CountSnapshot) -> tuple[int, int]:
    """(actual, tips) for one tender as typed: summed over the item rows or
    the terminals where it has them, before card_rows comes off. Tips are 0
    unless the tender includes tips."""
    terms = tender_terminals(t, snap)
    if t.itemized:
        actual, tips = cc.tender_actual(i.amount for i in e.items), e.tips
    elif terms:
        amounts = [e.terminals.get(x.id) or TerminalAmount() for x in terms]
        actual = cc.tender_actual(a.actual for a in amounts)
        tips = cc.tender_actual(a.tips for a in amounts)
    else:
        actual, tips = e.actual, e.tips
    return actual, (tips if t.includes_tips else 0)


def count_result(sheet: CountSheet, shifts: Iterable[ShiftCount] = ()) -> cc.CountResult:
    """The whole day for one drawer. The shift changes' line items happened
    that day too, so they count here as well as on their own sheets."""
    snap = sheet.snapshot
    types = {c.id: c.type for c in snap.categories}
    items = [(types[li.category_id], li.amount) for li in sheet.line_items if li.category_id in types]
    for sh in shifts:
        stypes = {c.id: c.type for c in sh.snapshot.categories}
        items += [(stypes[li.category_id], li.amount) for li in sh.line_items
                  if li.category_id in stypes]
    totals = cc.line_item_totals(items)
    taken_off = card_rows(sheet)
    tenders = []
    for t in snap.tenders:
        if not t.is_payment:
            continue        # not in the POS total: only card_rows counts
        e = sheet.tenders.get(t.id) or TenderEntry()
        actual, tips = _tender_actual_tips(t, e, snap)
        tenders.append(cc.TenderIn(id=t.id, name=t.name, pos=e.pos,
                                   actual=actual - taken_off.get(t.id, 0), tips=tips,
                                   in_deposit=t.in_deposit))
    counted = dict(
        float_amount=sheet_float(sheet), counted_cash=sheet_counted(sheet),
        to_safe=totals[cc.TO_SAFE], spent=totals[cc.SPENT], cash_in=totals[cc.CASH_IN],
        tenders=tenders, tolerance=snap.tolerance, envelope_cash=envelope_cash(sheet),
    )
    if isinstance(sheet, CalcSheet):
        return cc.compute_by_total(
            pos_grand_totals=[sheet.pos_grand_total, *sheet.more_pos], **counted)
    return cc.compute_count(
        pos_cash_entered=sheet.pos_cash, pos_grand_total=sheet.pos_grand_total,
        pos_cash_net_of_paid_outs=snap.pos_cash_net_of_paid_outs,
        mis_tender_threshold=snap.mis_tender_threshold, **counted,
    )


def float_result(sheet: FloatSheet) -> cc.FloatResult:
    return cc.compute_float(sheet.snapshot.target, sheet.counts, sheet.snapshot.denominations)


def signed(cents: int) -> str:
    """A variance as text: "+$20.00", "-$0.25", "$0.00"."""
    return ("+" if cents > 0 else "") + cc.format_cad(cents)


def status_label(sheet: Optional[CountSheet]) -> str:
    if sheet is None:
        return "Not counted"
    if sheet.status == FINAL:
        return "Final"
    return "Reopened" if sheet.reopen_reason else "Draft"


# --- What the pages show -----------------------------------------------------

def _grouped(denominations: list[Denomination]) -> list[dict]:
    names = {BILL: "Bills", COIN: "Coins", ROLL: "Rolls"}
    return [{"kind": k, "title": names[k], "denoms": [d for d in denominations if d.kind == k]}
            for k in DENOM_KINDS if any(d.kind == k for d in denominations)]


def denomination_groups(denominations: list[Denomination]) -> list[dict]:
    return _grouped(denominations)


def float_form(sheet: FloatSheet) -> dict:
    return {
        "counts": {d.id: str(sheet.counts[d.id]) if sheet.counts.get(d.id) else ""
                   for d in sheet.snapshot.denominations},
        "built_by": sheet.built_by, "notes": sheet.notes,
    }


def float_view(sheet: FloatSheet) -> dict:
    r = float_result(sheet)
    return {
        "lines": {d.id: cc.format_cad(cc.line_total(sheet.counts.get(d.id, 0), d.value))
                  for d in sheet.snapshot.denominations},
        "group_totals": {g["kind"]: cc.format_cad(cc.counted_total(sheet.counts, g["denoms"]))
                         for g in _grouped(sheet.snapshot.denominations)},
        "total": cc.format_cad(r.total), "target": cc.format_cad(r.target),
        "difference": signed(r.difference), "warn": r.warn,
    }


def _counts_form(counts: dict[str, int], denominations: list[Denomination]) -> dict:
    return {d.id: str(counts[d.id]) if counts.get(d.id) else "" for d in denominations}


def _lines_form(items: list[LineItem]) -> list[dict]:
    return [{"id": li.id, "category_id": li.category_id, "amount": cc.input_dollars(li.amount),
             "note": li.note, "time": li.time} for li in items]


def count_form(sheet: CountSheet) -> dict:
    snap = sheet.snapshot
    tenders = {}
    for t in snap.tenders:
        e = sheet.tenders.get(t.id) or TenderEntry()
        tenders[t.id] = {
            "pos": cc.input_dollars(e.pos), "actual": cc.input_dollars(e.actual),
            "tips": cc.input_dollars(e.tips),
            "items": [{"id": i.id, "ref": i.ref, "amount": cc.input_dollars(i.amount),
                       "paid_by": i.paid_by} for i in e.items],
            "terminals": {x.id: {"actual": cc.input_dollars(a.actual),
                                 "tips": cc.input_dollars(a.tips)}
                          for x in tender_terminals(t, snap)
                          for a in [e.terminals.get(x.id) or TerminalAmount()]},
        }
    form = {
        "float": cc.plain_dollars(sheet.float_amount), "float_source": sheet.float_source,
        "counts": _counts_form(sheet.counts, snap.denominations),
        "cashiers": [{"id": c.id, "float": cc.plain_dollars(c.float_amount),
                      "counts": _counts_form(c.counts, snap.denominations)}
                     for c in sheet.cashiers],
        "line_items": _lines_form(sheet.line_items),
        "pos_cash": cc.input_dollars(sheet.pos_cash),
        "pos_grand_total": cc.input_dollars(sheet.pos_grand_total),
        "terminals": [{"id": x.id, "name": x.name} for x in snap.terminals],
        "tenders": tenders,
        "counted_by": sheet.counted_by, "second_person": sheet.second_person,
        "notes": sheet.notes,
    }
    if isinstance(sheet, CalcSheet):
        # Only the grand total, with one more for each other POS.
        del form["pos_cash"]
        for entry in tenders.values():
            del entry["pos"]
        form["more_pos"] = [cc.input_dollars(p) for p in sheet.more_pos]
    return form


def card_sources(sheet: CountSheet) -> dict[str, list[tuple[str, int]]]:
    """What card_rows takes off each card tender, by where it was typed in:
    {card tender id: [(payment type's name, amount), ...]}."""
    snap = sheet.snapshot
    out: dict[str, list[tuple[str, int]]] = {}
    for t in snap.tenders:
        rows = (sheet.tenders.get(t.id) or TenderEntry()).items
        for c in card_tenders(t, snap):
            if amount := sum(i.amount for i in rows if i.paid_by == c.id):
                out.setdefault(c.id, []).append((t.name, amount))
    return out


def calc_steps(sheet: CalcSheet, r: cc.CountResult) -> list[dict]:
    """How the calculator gets from the float to the expected cash, as
    display text: each amount added or taken off, and what it's made of.
    The POS total and what was paid without cash are always there, the rest
    only when there's something in them. An "under" part explains the one
    above it, so it isn't added up with the others."""
    snap, f = sheet.snapshot, cc.format_cad
    used_ids = {t.id for t in snap.tenders if t.role == USED_DEPOSIT}
    sources = card_sources(sheet)

    def part(name: str, amount: str, under: bool = False) -> dict:
        return {"name": name, "amount": amount, "under": under}

    pos = [sheet.pos_grand_total, *sheet.more_pos]
    paid, paid_parts = 0, []
    for o in r.tenders:
        if o.id in used_ids:
            continue
        paid += o.net_actual
        paid_parts.append(part(o.name, f(o.net_actual)))
        off = sources.get(o.id, [])
        less = off + ([("tips", o.tips)] if o.tips else [])
        if less:
            paid_parts.append(part("Entered", f(o.actual + sum(a for _, a in off)), under=True))
            paid_parts += [part(f"Less {name.lower()}", f"−{f(a)}", under=True) for name, a in less]
    missing = sum(o.net_actual for o in r.tenders if o.id in used_ids) - r.envelope_cash

    def line_parts(kind: str) -> list[dict]:
        totals = [(c.name, sum(li.amount for li in sheet.line_items if li.category_id == c.id))
                  for c in snap.categories if c.type == kind]
        return [part(name, f(amount)) for name, amount in totals if amount]

    steps = [
        ("+", "POS total", r.pos_grand_total,
         [part(f"POS {k}", f(p)) for k, p in enumerate(pos, 1)] if len(pos) > 1 else []),
        ("−", "Paid without cash", paid, paid_parts),
    ] + [s for s in (
        ("−", "Missing deposits", missing, []),
        ("+", "Cash in (from safe)", r.cash_in, line_parts(cc.CASH_IN)),
        ("−", "To safe", r.to_safe, line_parts(cc.TO_SAFE)),
        ("−", "Spent", r.spent, line_parts(cc.SPENT)),
    ) if s[2]]
    return [{"sign": sign, "name": name, "amount": f(amount), "parts": parts}
            for sign, name, amount, parts in steps]


def drawer_steps(r: cc.CountResult, used: int) -> list[dict]:
    """How the calculator gets from the drawer total (the counted cash and
    what was paid without cash) to r.total_collected, which should match the
    POS total. It's the same sum as calc_steps from the other end, so the
    over/short is the same. ``used`` is every deposit for today; the ones
    with their cash in are in the count already."""
    steps = [("−", "Float", r.float_amount)] + [s for s in (
        ("+", "Missing deposits", used - r.envelope_cash),
        ("−", "Cash in (from safe)", r.cash_in),
        ("+", "To safe", r.to_safe),
        ("+", "Spent", r.spent),
    ) if s[2]]
    return [{"sign": sign, "name": name, "amount": cc.format_cad(amount), "parts": []}
            for sign, name, amount in steps]


def count_view(sheet: CountSheet, shifts: list[ShiftCount] = ()) -> dict:
    """The live figures for the count page, as display text. ``shifts`` are
    the drawer's shift change counts that day (see shifts_of)."""
    snap = sheet.snapshot
    shifts = list(shifts)
    r = count_result(sheet, shifts)
    f = cc.format_cad
    taken_off = card_rows(sheet)
    names = {t.id: t.name for t in snap.tenders}
    sources = card_sources(sheet)
    tenders = []
    outs = {out.id: out for out in r.tenders}
    for t in snap.tenders:
        e = sheet.tenders.get(t.id) or TenderEntry()
        # A paid_by tender's rows by what they say: cash first.
        split, by = [], {}
        if t.paid_by and t.itemized:
            choices = row_choices(t, snap)
            for i in e.items:
                key = i.paid_by if i.paid_by in choices else ""
                by[key] = by.get(key, 0) + i.amount
            used = t.role == USED_DEPOSIT
            split = [{"name": "Cash in, counted in the drawer" if used else "Cash, sealed envelopes",
                      "amount": f(by.get("", 0))}] + [
                {"name": "Missing" if used else f"By {names[k]}", "amount": f(v)}
                for k, v in by.items() if k]
        out = outs.get(t.id)
        if out is None:         # not a payment: only what was typed
            total = f(_tender_actual_tips(t, e, snap)[0])
            tenders.append({
                "id": t.id, "name": t.name, "itemized": t.itemized, "includes_tips": False,
                "payment": False, "pos": "", "actual": total, "tips": "", "net": total,
                "variance": "", "status": "", "typed": total, "taken_off": "",
                "taken_off_label": "", "split": split,
            })
            continue
        tenders.append({
            "id": t.id, "name": t.name, "itemized": t.itemized, "includes_tips": t.includes_tips,
            "payment": True, "missing": f(by.get(MISSING, 0)),
            "pos": f(out.pos), "actual": f(out.actual), "tips": f(out.tips),
            "net": f(out.net_actual), "variance": signed(out.variance), "status": out.status,
            "typed": f(out.actual + taken_off.get(t.id, 0)),
            "taken_off": f(taken_off[t.id]) if taken_off.get(t.id) else "",
            "taken_off_label": (f"Less {' and '.join(n.lower() for n, _ in sources[t.id])}"
                                if taken_off.get(t.id) else ""),
            "split": split,
        })
    non_cash_variance = sum(out.variance for out in r.tenders)
    non_cash = {
        "pos": f(sum(out.pos for out in r.tenders)),
        "actual": f(sum(out.actual for out in r.tenders)),
        "net": f(sum(out.net_actual for out in r.tenders)),
        "tips": f(sum(out.tips for out in r.tenders)),
        "has_tips": any(t.includes_tips for t in snap.tenders),
        "variance": signed(non_cash_variance),
        "status": cc.variance_status(non_cash_variance, snap.tolerance),
    }
    # The calculator shows deposits for today apart from today's payments
    # (see calc_steps), and only the missing ones: one with its cash in is in
    # the drawer count, so it comes and goes.
    used = sum(o.net_actual for o in r.tenders
               if any(t.id == o.id and t.role == USED_DEPOSIT for t in snap.tenders))
    paid = sum(o.net_actual for o in r.tenders) - used
    # What goes in the deposit bag, when that's more than the cash.
    deposit_parts = []
    if any(out.in_deposit for out in r.tenders):
        deposit_parts = [{"name": "Cash", "amount": f(r.bank_deposit)}] + [
            {"name": out.name, "amount": f(out.actual)} for out in r.tenders if out.in_deposit]
    counts = all_counts(sheet)
    return {
        "lines": {d.id: f(cc.line_total(counts.get(d.id, 0), d.value))
                  for d in snap.denominations},
        "group_totals": {g["kind"]: f(cc.counted_total(counts, g["denoms"]))
                         for g in _grouped(snap.denominations)},
        # With more than one cashier: each one's counted cash and float.
        "cashier_counted": [f(cc.counted_total(c, snap.denominations))
                            for c in [sheet.counts] + [x.counts for x in sheet.cashiers]],
        "first_float": f(sheet.float_amount),
        "line_totals": {cc.TO_SAFE: f(r.to_safe), cc.SPENT: f(r.spent), cc.CASH_IN: f(r.cash_in)},
        "float_source": sheet.float_source,
        "float_source_label": (f"From the {shifts[0].time or 'first'} shift change count"
                               if shifts else FLOAT_SOURCE_LABELS.get(sheet.float_source, "")),
        "float_text": cc.plain_dollars(sheet.float_amount),
        "float_locked": bool(shifts),
        "shift_items": _shift_item_rows(shifts),
        "shifts": shift_segments(sheet, shifts),
        "summary": {
            "float": f(r.float_amount), "envelope_cash": f(r.envelope_cash),
            "counted_cash": f(r.counted_cash),
            "to_safe": f(r.to_safe), "spent": f(r.spent), "cash_in": f(r.cash_in),
            "pos_cash_entered": f(r.pos_cash_entered), "pos_cash_sales": f(r.pos_cash_sales),
            "pos_net": snap.pos_cash_net_of_paid_outs,
            "expected_cash": f(r.expected_cash),
            "cash_variance": signed(r.cash_variance), "cash_status": r.cash_status,
            "tenders": tenders, "non_cash": non_cash,
            "paid_today": f(paid),
            "steps": calc_steps(sheet, r) if isinstance(sheet, CalcSheet) else [],
            "drawer_total": f(r.counted_cash + paid),
            "drawer_steps": drawer_steps(r, used) if isinstance(sheet, CalcSheet) else [],
            "pos_tender_sum": f(r.pos_tender_sum), "pos_grand_total": f(r.pos_grand_total),
            "pos_check": signed(r.pos_check), "pos_check_ok": r.pos_check == 0,
            "cash_collected": f(r.cash_collected), "total_collected": f(r.total_collected),
            "grand_variance": signed(r.grand_variance), "grand_status": r.grand_status,
            "bank_deposit": f(r.bank_deposit), "bank_negative": r.bank_deposit < 0,
            "total_deposit": f(r.total_deposit), "deposit_parts": deposit_parts,
            "change_fund_return": f(r.change_fund_return),
            "tolerance": f(snap.tolerance),
            "warnings": list(r.warnings), "mis_tender": r.mis_tender,
            "offsetting": [{"name": o.name, "variance": signed(o.variance), "status": o.status}
                           for o in r.offsetting],
        },
    }


def shift_form(sh: ShiftCount) -> dict:
    return {
        "time": sh.time,
        "float": cc.plain_dollars(sh.float_amount), "float_source": sh.float_source,
        "counts": _counts_form(sh.counts, sh.snapshot.denominations),
        "line_items": _lines_form(sh.line_items),
        "pos_cash": cc.input_dollars(sh.pos_cash),
        "counted_by": sh.counted_by, "verified_by": sh.verified_by, "notes": sh.notes,
    }


def shift_view(shifts: list[ShiftCount], i: int) -> dict:
    """The live figures for shift change count i, as display text."""
    sh, f = shifts[i], cc.format_cad
    snap = sh.snapshot
    r = shift_result(shifts, i)
    prev = shifts[i - 1] if i else None
    return {
        "lines": {d.id: f(cc.line_total(sh.counts.get(d.id, 0), d.value))
                  for d in snap.denominations},
        "group_totals": {g["kind"]: f(cc.counted_total(sh.counts, g["denoms"]))
                         for g in _grouped(snap.denominations)},
        "line_totals": {cc.TO_SAFE: f(r.to_safe), cc.SPENT: f(r.spent), cc.CASH_IN: f(r.cash_in)},
        "float_source": sh.float_source,
        "float_source_label": FLOAT_SOURCE_LABELS.get(sh.float_source, ""),
        "float_text": cc.plain_dollars(sh.float_amount),
        "summary": {
            "start_cash": f(r.start_cash),
            "start_label": ("Float" if prev is None
                            else f"Counted at the {prev.time} shift change"),
            "before_label": "" if prev is None else prev.time,
            "pos_cash_now": f(r.pos_cash_now), "pos_cash_before": f(r.pos_cash_before),
            "pos_cash_entered": f(r.pos_cash_entered), "pos_cash_sales": f(r.pos_cash_sales),
            "pos_net": snap.pos_cash_net_of_paid_outs,
            "to_safe": f(r.to_safe), "spent": f(r.spent), "cash_in": f(r.cash_in),
            "expected_cash": f(r.expected_cash), "counted_cash": f(r.counted_cash),
            "cash_variance": signed(r.cash_variance), "cash_status": r.cash_status,
            "warnings": list(r.warnings), "tolerance": f(snap.tolerance),
        },
    }


# --- Reading the forms -------------------------------------------------------

class _Reader:
    """Parses typed fields, collecting a message per field it can't read."""

    def __init__(self):
        self.errors: dict[str, str] = {}

    def money(self, key: str, raw, current: int) -> int:
        try:
            return cc.parse_money(raw)
        except cc.InputError as e:
            self.errors[key] = str(e)
            return current

    def qty(self, key: str, raw, current: int) -> int:
        try:
            return cc.parse_quantity(raw)
        except cc.InputError as e:
            self.errors[key] = str(e)
            return current


def _dict(value) -> dict:
    return value if isinstance(value, dict) else {}


def _list(value) -> list:
    return value if isinstance(value, list) else []


def _read_counts(rd: _Reader, raw: dict, current: dict[str, int],
                 denominations: list[Denomination], prefix: str = "counts") -> dict[str, int]:
    out = {}
    for d in denominations:
        n = rd.qty(f"{prefix}.{d.id}", raw.get(d.id), current.get(d.id, 0))
        if n:
            out[d.id] = n
    return out


def _read_line_items(rd: _Reader, rows, current: list[LineItem],
                     categories: list[LineCategory]) -> list[LineItem]:
    cat_ids = {c.id for c in categories}
    old_items = {li.id: li for li in current}
    items = []
    for row in _list(rows)[:MAX_ROWS]:
        row = _dict(row)
        lid = _clean_id(row.get("id"))
        prev = old_items.get(lid)
        cat = str(row.get("category_id") or "")
        if cat not in cat_ids:
            rd.errors[f"line.{lid}.category_id"] = "Pick a category"
            cat = prev.category_id if prev else (categories[0].id if categories else "")
        when = _text(row.get("time"), 5)
        if when and not _TIME_RE.match(when):
            rd.errors[f"line.{lid}.time"] = "Use a time like 23:15"
            when = prev.time if prev else ""
        items.append(LineItem(
            id=lid, category_id=cat,
            amount=rd.money(f"line.{lid}.amount", row.get("amount"), prev.amount if prev else 0),
            note=_text(row.get("note"), MAX_REF), time=when,
        ))
    return [li for li in items if li.category_id]


def apply_float_form(sheet: FloatSheet, form: dict) -> dict[str, str]:
    rd = _Reader()
    sheet.counts = _read_counts(rd, _dict(form.get("counts")), sheet.counts,
                                sheet.snapshot.denominations)
    sheet.built_by = _text(form.get("built_by"), MAX_NAME)
    sheet.notes = _text(form.get("notes"), MAX_NOTE)
    return rd.errors


def apply_count_form(sheet: CountSheet, form: dict, auto_float: tuple[int, str]) -> dict[str, str]:
    """Copy the typed form onto the sheet; returns {field key: message} for
    fields that couldn't be read (they keep their last good value)."""
    rd = _Reader()
    snap = sheet.snapshot

    source = form.get("float_source")
    if source == ENTERED:
        sheet.float_amount = rd.money("float", form.get("float"), sheet.float_amount)
        sheet.float_source = ENTERED
    elif source == "auto":
        sheet.float_amount, sheet.float_source = auto_float

    sheet.counts = _read_counts(rd, _dict(form.get("counts")), sheet.counts, snap.denominations)
    raw_cashiers = form.get("cashiers")
    if isinstance(raw_cashiers, list) and snap.extra_cashiers:
        # Their place on the sheet is their id: "c2", "c3".
        cashiers = []
        for k, raw in enumerate(raw_cashiers[:MAX_CASHIERS - 1]):
            raw, cid = _dict(raw), f"c{k + 2}"
            prev = sheet.cashiers[k] if k < len(sheet.cashiers) else CashierCount(
                id=cid, float_amount=snap.default_float)
            cashiers.append(CashierCount(
                id=cid,
                float_amount=(rd.money(f"cashier.{cid}.float", raw["float"], prev.float_amount)
                              if "float" in raw else prev.float_amount),
                counts=_read_counts(rd, _dict(raw.get("counts")), prev.counts, snap.denominations,
                                    f"cashier.{cid}.counts"),
            ))
        sheet.cashiers = cashiers
    sheet.line_items = _read_line_items(rd, form.get("line_items"), sheet.line_items,
                                        snap.categories)

    by_total = isinstance(sheet, CalcSheet)     # only the POS grand total is typed
    sheet.pos_grand_total = rd.money("pos_grand_total", form.get("pos_grand_total"),
                                     sheet.pos_grand_total)
    if by_total:
        sheet.more_pos = [rd.money(f"more_pos.{k}", raw, 0)
                          for k, raw in enumerate(_list(form.get("more_pos"))[:MAX_POS - 1])]
    else:
        sheet.pos_cash = rd.money("pos_cash", form.get("pos_cash"), sheet.pos_cash)

    # Terminals added (or taken back off) on this sheet. Only the count
    # comes from the form; the names are the sheet's own or "Terminal N".
    raw_x = form.get("terminals")
    if isinstance(raw_x, list):
        n = min(len(raw_x), MAX_TERMINALS)
        snap.terminals = [snap.terminals[k] if k < len(snap.terminals)
                          else Terminal(id=f"t{k + 1}", name=f"Terminal {k + 1}")
                          for k in range(max(n, min(len(snap.terminals), 1)))]

    raw_tenders = _dict(form.get("tenders"))
    for t in snap.tenders:
        raw = _dict(raw_tenders.get(t.id))
        e = sheet.tenders.get(t.id) or TenderEntry()
        if not by_total and t.is_payment:
            e.pos = rd.money(f"tender.{t.id}.pos", raw.get("pos"), e.pos)
        if t.itemized:
            old_rows = {i.id: i for i in e.items}
            choices = row_choices(t, snap)
            rows = []
            for item in _list(raw.get("items"))[:MAX_ROWS]:
                item = _dict(item)
                iid = _clean_id(item.get("id"))
                prev = old_rows.get(iid)
                paid_by = str(item.get("paid_by") or "")
                if t.role == USED_DEPOSIT and paid_by:
                    paid_by = MISSING
                rows.append(TenderItem(
                    id=iid, ref=_text(item.get("ref"), MAX_REF),
                    amount=rd.money(f"titem.{t.id}.{iid}.amount", item.get("amount"),
                                    prev.amount if prev else 0),
                    paid_by=paid_by if paid_by in choices else "",
                ))
            e.items = rows
            if t.includes_tips:
                e.tips = rd.money(f"tender.{t.id}.tips", raw.get("tips"), e.tips)
        elif terms := tender_terminals(t, snap):
            raw_terms = _dict(raw.get("terminals"))
            e.terminals = {k: v for k, v in e.terminals.items() if any(x.id == k for x in terms)}
            for x in terms:
                raw_x = _dict(raw_terms.get(x.id))
                a = e.terminals.get(x.id) or TerminalAmount()
                a.actual = rd.money(f"tterm.{t.id}.{x.id}.actual", raw_x.get("actual"), a.actual)
                if t.includes_tips:
                    a.tips = rd.money(f"tterm.{t.id}.{x.id}.tips", raw_x.get("tips"), a.tips)
                e.terminals[x.id] = a
        else:
            e.terminals = {}        # back to one field: any terminals were taken off
            e.actual = rd.money(f"tender.{t.id}.actual", raw.get("actual"), e.actual)
            if t.includes_tips:
                e.tips = rd.money(f"tender.{t.id}.tips", raw.get("tips"), e.tips)
        sheet.tenders[t.id] = e

    sheet.counted_by = _text(form.get("counted_by"), MAX_NAME)
    sheet.second_person = _text(form.get("second_person"), MAX_NAME)
    sheet.notes = _text(form.get("notes"), MAX_NOTE)
    return rd.errors


def calc_count(d: date, drawer_id: str, form: dict) -> tuple[CalcSheet, dict[str, str]]:
    """The calculator (keep_records off): a fresh count sheet from the
    current settings with the typed form on it, worked out and never
    written anywhere. The float is the drawer's default unless typed."""
    settings = load_settings()
    drawer = drawer_by_id(settings, drawer_id)
    if drawer is None or not drawer.active:
        raise CashError("That drawer isn't set up. Reload the page.")
    sheet = new_calc_sheet(d, drawer, settings)
    errors = apply_count_form(sheet, form, (drawer.default_float, FROM_DEFAULT))
    return sheet, errors


def apply_shift_form(sh: ShiftCount, form: dict, auto_float: tuple[int, str], first: bool,
                     prev_time: str = "", next_time: str = "") -> dict[str, str]:
    """Copy a shift change count's typed form onto it, like apply_count_form.
    The handover time has to fall between the shift changes either side."""
    rd = _Reader()
    snap = sh.snapshot

    def place(t: str) -> int:
        return _minutes_into_day(t, snap.day_cutoff)

    when = _text(form.get("time"), 5)
    if not when:
        sh.time = ""
    elif not _TIME_RE.match(when):
        rd.errors["time"] = "Use a time like 15:30"
    elif prev_time and place(when) <= place(prev_time):
        rd.errors["time"] = f"Has to be after the shift change before it ({prev_time})"
    elif next_time and place(when) >= place(next_time):
        rd.errors["time"] = f"Has to be before the next shift change ({next_time})"
    else:
        sh.time = when

    if first:
        source = form.get("float_source")
        if source == ENTERED:
            sh.float_amount = rd.money("float", form.get("float"), sh.float_amount)
            sh.float_source = ENTERED
        elif source == "auto":
            sh.float_amount, sh.float_source = auto_float

    sh.counts = _read_counts(rd, _dict(form.get("counts")), sh.counts, snap.denominations)
    sh.line_items = _read_line_items(rd, form.get("line_items"), sh.line_items, snap.categories)
    sh.pos_cash = rd.money("pos_cash", form.get("pos_cash"), sh.pos_cash)
    sh.counted_by = _text(form.get("counted_by"), MAX_NAME)
    sh.verified_by = _text(form.get("verified_by"), MAX_NAME)
    sh.notes = _text(form.get("notes"), MAX_NOTE)
    return rd.errors


# --- Edit log ----------------------------------------------------------------

def _fields(sheet: CountSheet) -> dict[str, tuple[str, str]]:
    """Every editable value as {key: (label, text)}, for the edit log."""
    snap = sheet.snapshot
    f = cc.format_cad
    out: dict[str, tuple[str, str]] = {
        "business_date": ("Business date", sheet.business_date),
        "float": ("Float", f(sheet.float_amount)),
    }
    out.update(_count_and_line_fields(sheet.counts, sheet.line_items, snap))
    for c in sheet.cashiers:
        who = f"Cashier {c.id[1:]}"
        out[f"cashier.{c.id}.float"] = (f"{who}: float", f(c.float_amount))
        for d in snap.denominations:
            out[f"cashier.{c.id}.count.{d.id}"] = (f"{who}: {d.label}", str(c.counts.get(d.id, 0)))
    out["pos_cash"] = ("POS cash total", f(sheet.pos_cash))
    out["pos_grand_total"] = ("POS grand total", f(sheet.pos_grand_total))
    for t in snap.tenders:
        e = sheet.tenders.get(t.id) or TenderEntry()
        if t.is_payment:
            out[f"tender.{t.id}.pos"] = (f"{t.name}: POS", f(e.pos))
        terms = tender_terminals(t, snap)
        if t.itemized:
            paid = row_choices(t, snap) or {"": "Cash"}
            for i in e.items:
                how = paid.get(i.paid_by, "") if t.paid_by else ""
                out[f"titem.{t.id}.{i.id}"] = (f"{t.name}: item",
                                               ", ".join(p for p in (i.ref, f(i.amount), how) if p))
        elif terms:
            for x in terms:
                a = e.terminals.get(x.id) or TerminalAmount()
                out[f"tterm.{t.id}.{x.id}.actual"] = (f"{t.name}, {x.name}: actual", f(a.actual))
                if t.includes_tips:
                    out[f"tterm.{t.id}.{x.id}.tips"] = (f"{t.name}, {x.name}: tips", f(a.tips))
        else:
            out[f"tender.{t.id}.actual"] = (f"{t.name}: actual", f(e.actual))
        if t.includes_tips and not terms:
            out[f"tender.{t.id}.tips"] = (f"{t.name}: tips", f(e.tips))
    out["counted_by"] = ("Counted by", sheet.counted_by)
    out["second_person"] = ("Second person", sheet.second_person)
    out["notes"] = ("Notes", sheet.notes)
    return out


def _count_and_line_fields(counts: dict[str, int], items: list[LineItem],
                           snap) -> dict[str, tuple[str, str]]:
    f = cc.format_cad
    cats = {c.id: c.name for c in snap.categories}
    out = {}
    for d in snap.denominations:
        out[f"count.{d.id}"] = (f"Cash count: {d.label}", str(counts.get(d.id, 0)))
    for li in items:
        parts = [cats.get(li.category_id, li.category_id), f(li.amount)]
        parts += [p for p in (li.time, li.note) if p]
        out[f"line.{li.id}"] = ("Cash line item", ", ".join(parts))
    return out


def _shift_fields(sh: ShiftCount, first: bool) -> dict[str, tuple[str, str]]:
    """A shift change count's editable values, for its edit log."""
    f = cc.format_cad
    out: dict[str, tuple[str, str]] = {"time": ("Shift change time", sh.time)}
    if first:
        out["float"] = ("Float", f(sh.float_amount))
    out.update(_count_and_line_fields(sh.counts, sh.line_items, sh.snapshot))
    out["pos_cash"] = ("POS cash total so far", f(sh.pos_cash))
    out["counted_by"] = ("Handed over by", sh.counted_by)
    out["verified_by"] = ("Taken over by", sh.verified_by)
    out["notes"] = ("Notes", sh.notes)
    return out


def _log_changes(sheet, before: dict, after: dict, by: str) -> None:
    """Add a log line per changed value. Saving as someone types gives many
    small saves, so a change to the field the last line is about updates
    that line instead (one "12 -> 125" line, not "12 -> 125" in steps)."""
    ts = _now_iso()
    keys = list(after) + [k for k in before if k not in after]
    for key in keys:
        label, old = before.get(key, (after.get(key, ("", ""))[0], ""))
        new = after.get(key, (label, ""))[1]
        if old == new:
            continue
        last = sheet.log[-1] if sheet.log else None
        if last is not None and last.kind == "change" and last.key == key:
            last.new, last.ts = new, ts
            if last.old == last.new:
                sheet.log.pop()
            continue
        if key.startswith(("line.", "titem.")):
            label = label + (" added" if not old else " removed" if not new else "")
        sheet.log.append(LogEntry(ts=ts, kind="change", key=key, field=label, old=old, new=new,
                                  reason=sheet.reopen_reason, by=by))


# --- Saving ------------------------------------------------------------------

def _remember_names(*names: str) -> None:
    names = [n for n in names if n]
    if not names:
        return

    def mutate(current):
        current = [n for n in current if isinstance(n, str)]
        seen = {n.casefold() for n in names}
        return (list(dict.fromkeys(names)) + [n for n in current if n.casefold() not in seen]
                )[:MAX_NAMES_KEPT]

    storage.update_json(paths.cash_names_file(), [], mutate)


def name_suggestions() -> list[str]:
    """Names typed on earlier sheets (most recent first), then active
    employees as the kiosk shows them (first name and last initial)."""
    past = [n for n in storage.read_json(paths.cash_names_file(), default=[])
            if isinstance(n, str)]
    employees = sorted((e.short_name for e in repo.load_employees() if e.active), key=str.lower)
    seen: set[str] = set()
    out = []
    for n in past + employees:
        if n and n.casefold() not in seen:
            seen.add(n.casefold())
            out.append(n)
    return out


def _check_rev(rev, current: int) -> None:
    if rev is not None and rev != current:
        raise Conflict("This sheet was changed in another window. Reload the page to see "
                       "the latest before making more changes.")


def _check_gone(rev) -> None:
    """A page that had a saved sheet (rev > 0) finds none: it was moved to
    another date, or a backup was restored. Don't quietly start a new one."""
    if rev:
        raise Conflict("This sheet has been moved or replaced since the page was opened. "
                       "Reload the page.")


def save_float(d: date, drawer_id: str, form: dict, rev: Optional[int]) -> tuple[FloatSheet, dict]:
    settings = load_settings()
    with storage.locked():
        day = load_day(d)
        sheet = day.floats.get(drawer_id)
        if sheet is None:
            _check_gone(rev)
            drawer = drawer_by_id(settings, drawer_id)
            if drawer is None or not drawer.active:
                raise CashError("That drawer isn't set up in the cash settings.")
            sheet = new_float_sheet(d, drawer, settings)
        else:
            _check_rev(rev, sheet.rev)
        errors = apply_float_form(sheet, form)
        sheet.rev += 1
        sheet.updated_at = _now_iso()
        day.floats[drawer_id] = sheet
        # A draft count (or first shift change) for the same date follows
        # its float sheet.
        shifts_of(day, drawer_id)
        if drawer_id in day.counts:
            _sync_float(day.counts[drawer_id], day)
        _write_day(d, day)
    _remember_names(sheet.built_by)
    return sheet, errors


def _save_count_locked(d: date, drawer_id: str, form: dict, rev: Optional[int],
                       by: str) -> tuple[CashDay, CountSheet, dict]:
    settings = load_settings()
    day = load_day(d)
    sheet = day.counts.get(drawer_id)
    if sheet is None:
        _check_gone(rev)
        drawer = drawer_by_id(settings, drawer_id)
        if drawer is None or not drawer.active:
            raise CashError("That drawer isn't set up in the cash settings.")
        sheet = new_count_sheet(d, drawer, settings)
    else:
        _check_rev(rev, sheet.rev)
    if sheet.status == FINAL:
        raise Locked("This sheet is final. Reopen it to make changes.")
    before = _fields(sheet) if sheet.reopen_reason else None
    errors = apply_count_form(sheet, form, _auto_float(sheet, day))
    _sync_float(sheet, day)
    if before is not None:
        _log_changes(sheet, before, _fields(sheet), by)
    sheet.rev += 1
    sheet.updated_at = _now_iso()
    day.counts[drawer_id] = sheet
    return day, sheet, errors


def save_count(d: date, drawer_id: str, form: dict, rev: Optional[int],
               by: str = "") -> tuple[CountSheet, dict]:
    with storage.locked():
        day, sheet, errors = _save_count_locked(d, drawer_id, form, rev, by)
        _write_day(d, day)
    _remember_names(sheet.counted_by, sheet.second_person)
    return sheet, errors


def finalize_count(d: date, drawer_id: str, form: dict, rev: Optional[int],
                   by: str = "") -> tuple[CountSheet, dict]:
    """Save the form, then make the sheet final (read-only) if it is
    complete. Returns (sheet, errors); with errors it stays a draft."""
    with storage.locked():
        day, sheet, errors = _save_count_locked(d, drawer_id, form, rev, by)
        shifts = shifts_of(day, drawer_id)
        if not errors and not sheet.counted_by:
            errors = {"counted_by": "Enter who counted the drawer"}
        open_shift = next((s for s in shifts if s.status != FINAL), None)
        if not errors and open_shift is not None:
            errors = {"_finalize": f"Sign off the shift change count at {open_shift.time or '(no time)'} "
                                   "first, or delete it if it was started by mistake."}
        if not errors:
            sheet.status = FINAL
            sheet.finalized_at = _now_iso()
            sheet.summary = count_result(sheet, shifts).as_dict()
            if shifts:
                sheet.summary["last_shift"] = closing_shift_result(sheet, shifts).as_dict()
            sheet.log.append(LogEntry(ts=sheet.finalized_at, kind="finalized",
                                      field="Finalized", reason=sheet.reopen_reason, by=by))
            sheet.reopen_reason = ""
            sheet.rev += 1
        _write_day(d, day)
    _remember_names(sheet.counted_by, sheet.second_person)
    if not errors:
        audit.log("cash_count_finalized", by or "kiosk", business_date=d.isoformat(),
                  drawer=sheet.snapshot.drawer_name)
    return sheet, errors


def reopen_count(d: date, drawer_id: str, reason: str, by: str) -> CountSheet:
    reason = _text(reason, 300)
    if not reason:
        raise CashError("Enter why the sheet is being reopened.")
    with storage.locked():
        day = load_day(d)
        sheet = day.counts.get(drawer_id)
        if sheet is None:
            raise CashError("There's no count sheet to reopen.")
        if sheet.status != FINAL:
            raise CashError("This sheet isn't final, so it's already open for changes.")
        sheet.status = DRAFT
        sheet.reopen_reason = reason
        sheet.log.append(LogEntry(ts=_now_iso(), kind="reopened", field="Reopened",
                                  reason=reason, by=by))
        sheet.rev += 1
        _write_day(d, day)
    audit.log("cash_count_reopened", by or "kiosk", business_date=d.isoformat(),
              drawer=sheet.snapshot.drawer_name, reason=reason)
    return sheet


def _write_move(d: date, day: CashDay, new_d: date, target: CashDay, before: CashDay) -> None:
    """Save both days of a move, the new one first so the sheet is never in
    neither. If the old day then can't be saved, the new one is put back as
    it was (``before``), so the sheet isn't left on both."""
    _write_day(new_d, target)
    try:
        _write_day(d, day)
    except BaseException:
        _write_day(new_d, before)
        raise


def move_count(d: date, drawer_id: str, new_d: date, by: str = "") -> CountSheet:
    """Give a count sheet a different business date."""
    with storage.locked():
        day = load_day(d)
        sheet = day.counts.get(drawer_id)
        if sheet is None:
            raise CashError("There's no count sheet to move.")
        if new_d == d:
            return sheet
        if sheet.status == FINAL:
            raise Locked("This sheet is final. Reopen it to change its date.")
        if day.shifts.get(drawer_id):
            raise CashError(f"{sheet.snapshot.drawer_name} has shift change counts on this date, so "
                            "its count sheet has to stay on this date too.")
        target, as_it_was = load_day(new_d), load_day(new_d)
        if drawer_id in target.counts:
            raise CashError(f"{sheet.snapshot.drawer_name} already has a count sheet for "
                            f"{long_date(new_d)}.")
        before = _fields(sheet) if sheet.reopen_reason else None
        sheet.business_date = new_d.isoformat()
        _sync_float(sheet, target)
        if before is not None:
            _log_changes(sheet, before, _fields(sheet), by)
        sheet.rev += 1
        sheet.updated_at = _now_iso()
        del day.counts[drawer_id]
        target.counts[drawer_id] = sheet
        _write_move(d, day, new_d, target, as_it_was)
    audit.log("cash_sheet_moved", by or "kiosk", sheet="count", drawer=sheet.snapshot.drawer_name,
              old_date=d.isoformat(), new_date=new_d.isoformat())
    return sheet


def move_float(d: date, drawer_id: str, new_d: date, by: str = "") -> FloatSheet:
    with storage.locked():
        day = load_day(d)
        sheet = day.floats.get(drawer_id)
        if sheet is None:
            raise CashError("There's no float sheet to move.")
        if new_d == d:
            return sheet
        target, as_it_was = load_day(new_d), load_day(new_d)
        if drawer_id in target.floats:
            raise CashError(f"{sheet.snapshot.drawer_name} already has a float sheet for "
                            f"{long_date(new_d)}.")
        sheet.business_date = new_d.isoformat()
        sheet.rev += 1
        sheet.updated_at = _now_iso()
        del day.floats[drawer_id]
        target.floats[drawer_id] = sheet
        for dday in (day, target):
            shifts_of(dday, drawer_id)
            if drawer_id in dday.counts:
                _sync_float(dday.counts[drawer_id], dday)
        _write_move(d, day, new_d, target, as_it_was)
    audit.log("cash_sheet_moved", by or "kiosk", sheet="float", drawer=sheet.snapshot.drawer_name,
              old_date=d.isoformat(), new_date=new_d.isoformat())
    return sheet


# --- Shift change counts: writes ---------------------------------------------

def can_delete(sh: ShiftCount) -> bool:
    """Only one that was never signed off, not even before being reopened."""
    return sh.status != FINAL and not sh.finalized_at


def _find_shift(day: CashDay, drawer_id: str, sid: str) -> tuple[list[ShiftCount], int]:
    shifts = shifts_of(day, drawer_id)
    for i, sh in enumerate(shifts):
        if sh.id == sid:
            return shifts, i
    raise ShiftGone("This shift change count has been deleted or replaced since the page was "
                    "opened. Reload the page.")


def _same_person(a: str, b: str) -> bool:
    return " ".join(a.split()).casefold() == " ".join(b.split()).casefold()


def start_shift(d: date, drawer_id: str) -> ShiftCount:
    """Start the drawer's next shift change count for the day, timed now.
    If one isn't signed off yet, that one is returned instead."""
    settings = load_settings()
    with storage.locked():
        day = load_day(d)
        shifts = shifts_of(day, drawer_id)
        open_shift = next((s for s in shifts if s.status != FINAL), None)
        if open_shift is not None:
            return open_shift
        closing = day.counts.get(drawer_id)
        if closing is not None and closing.status == FINAL:
            raise CashError(f"The closing count for {closing.snapshot.drawer_name} on "
                            f"{long_date(d)} is final, so a shift change can't be added. "
                            "Reopen the count sheet first.")
        if len(shifts) >= MAX_SHIFTS:
            raise CashError(f"A drawer can have at most {MAX_SHIFTS} shift changes a day.")
        drawer = drawer_by_id(settings, drawer_id)
        if drawer is None or not drawer.active:
            raise CashError("That drawer isn't set up in the cash settings.")
        when = f"{now_local():%H:%M}"
        if shifts and _minutes_into_day(when, settings.day_cutoff) <= _minutes_into_day(
                shifts[-1].time, settings.day_cutoff):
            when = ""       # e.g. filling in an earlier day: they type the time
        sh = new_shift_count(d, drawer, settings, when)
        if not shifts:
            # The first shift started with the day's float.
            if closing is not None:
                _sync_float(closing, day)
                sh.float_amount, sh.float_source = closing.float_amount, closing.float_source
            else:
                _follow_float(sh, day)
        sh.rev = 1
        day.shifts[drawer_id] = shifts + [sh]
        if closing is not None:
            _sync_float(closing, day)
        _write_day(d, day)
    return sh


def _save_shift_locked(d: date, drawer_id: str, sid: str, form: dict, rev: Optional[int],
                       by: str) -> tuple[CashDay, list[ShiftCount], int, dict]:
    day = load_day(d)
    shifts, i = _find_shift(day, drawer_id, sid)
    sh = shifts[i]
    _check_rev(rev, sh.rev)
    if sh.status == FINAL:
        raise Locked("This shift change count is signed off. Reopen it to make changes.")
    before = _shift_fields(sh, i == 0) if sh.reopen_reason else None
    prev_time = shifts[i - 1].time if i else ""
    next_time = shifts[i + 1].time if i + 1 < len(shifts) else ""
    errors = apply_shift_form(sh, form, _auto_float(sh, day), i == 0, prev_time, next_time)
    if i == 0:
        _follow_float(sh, day)
    if before is not None:
        _log_changes(sh, before, _shift_fields(sh, i == 0), by)
    sh.rev += 1
    sh.updated_at = _now_iso()
    if drawer_id in day.counts:
        _sync_float(day.counts[drawer_id], day)
    return day, shifts, i, errors


def save_shift(d: date, drawer_id: str, sid: str, form: dict, rev: Optional[int],
               by: str = "") -> tuple[list[ShiftCount], int, dict]:
    with storage.locked():
        day, shifts, i, errors = _save_shift_locked(d, drawer_id, sid, form, rev, by)
        _write_day(d, day)
    _remember_names(shifts[i].counted_by, shifts[i].verified_by)
    return shifts, i, errors


def _sign_off_problems(day: CashDay, shifts: list[ShiftCount], i: int) -> dict[str, str]:
    sh = shifts[i]
    errors = {}
    if not sh.time:
        errors["time"] = "Enter the time of the shift change"
    if not sh.counted_by:
        errors["counted_by"] = "Enter who is handing the drawer over"
    if not sh.verified_by:
        errors["verified_by"] = "Enter who is taking the drawer over"
    elif sh.counted_by and _same_person(sh.counted_by, sh.verified_by):
        errors["verified_by"] = "Has to be someone other than the person handing over"
    if errors:
        return errors
    open_before = next((s for s in shifts[:i] if s.status != FINAL), None)
    if open_before is not None:
        return {"_finalize": f"Sign off the shift change count at {open_before.time} first."}
    closing = day.counts.get(sh.drawer_id)
    if closing is not None and closing.status == FINAL:
        return {"_finalize": "The closing count for this drawer is final. Reopen it first."}
    return {}


def finalize_shift(d: date, drawer_id: str, sid: str, form: dict, rev: Optional[int],
                   by: str = "") -> tuple[list[ShiftCount], int, dict]:
    """Save the form, then sign the shift change count off (read-only) if
    it's complete: a time and two different names."""
    with storage.locked():
        day, shifts, i, errors = _save_shift_locked(d, drawer_id, sid, form, rev, by)
        sh = shifts[i]
        if not errors:
            errors = _sign_off_problems(day, shifts, i)
        if not errors:
            sh.status = FINAL
            sh.finalized_at = _now_iso()
            sh.summary = shift_result(shifts, i).as_dict()
            sh.log.append(LogEntry(ts=sh.finalized_at, kind="finalized", field="Signed off",
                                   reason=sh.reopen_reason, by=by))
            sh.reopen_reason = ""
            sh.rev += 1
            if drawer_id in day.counts:
                _sync_float(day.counts[drawer_id], day)
        _write_day(d, day)
    _remember_names(sh.counted_by, sh.verified_by)
    if not errors:
        audit.log("cash_shift_count_signed_off", by or "kiosk", business_date=d.isoformat(),
                  drawer=sh.snapshot.drawer_name, time=sh.time, handed_over_by=sh.counted_by,
                  taken_over_by=sh.verified_by)
    return shifts, i, errors


def reopen_shift(d: date, drawer_id: str, sid: str, reason: str, by: str) -> ShiftCount:
    reason = _text(reason, 300)
    if not reason:
        raise CashError("Enter why the shift change count is being reopened.")
    with storage.locked():
        day = load_day(d)
        shifts, i = _find_shift(day, drawer_id, sid)
        sh = shifts[i]
        if sh.status != FINAL:
            raise CashError("This shift change count isn't signed off, so it's already open for "
                            "changes.")
        closing = day.counts.get(drawer_id)
        if closing is not None and closing.status == FINAL:
            raise CashError("The closing count for this drawer is final. Reopen it first.")
        later = next((s for s in shifts[i + 1:] if s.status == FINAL), None)
        if later is not None:
            raise CashError(f"The shift change count at {later.time} comes after this one and is "
                            "signed off. Reopen that one first.")
        sh.status = DRAFT
        sh.reopen_reason = reason
        sh.log.append(LogEntry(ts=_now_iso(), kind="reopened", field="Reopened",
                               reason=reason, by=by))
        sh.rev += 1
        _write_day(d, day)
    audit.log("cash_shift_count_reopened", by or "kiosk", business_date=d.isoformat(),
              drawer=sh.snapshot.drawer_name, time=sh.time, reason=reason)
    return sh


def delete_shift(d: date, drawer_id: str, sid: str, by: str = "") -> None:
    """Delete a shift change count that was never signed off (started by
    mistake). One that was signed off stays; it can only be reopened."""
    with storage.locked():
        day = load_day(d)
        shifts, i = _find_shift(day, drawer_id, sid)
        sh = shifts[i]
        if not can_delete(sh):
            raise CashError("Only a shift change count that was never signed off can be deleted.")
        del shifts[i]
        if not shifts:
            day.shifts.pop(drawer_id, None)
        if drawer_id in day.counts:
            _sync_float(day.counts[drawer_id], day)
        _write_day(d, day)
    audit.log("cash_shift_count_deleted", by or "kiosk", business_date=d.isoformat(),
              drawer=sh.snapshot.drawer_name, time=sh.time)


# --- Home, daily summary, history -------------------------------------------

def long_date(d: date) -> str:
    return f"{d:%A, %B} {d.day}, {d.year}"


def short_date(d: date) -> str:
    return f"{d:%a %b} {d.day}"


def _drawer_columns(settings: CashSettings, days: Iterable[CashDay]) -> list[tuple[str, str]]:
    """(drawer id, name): active drawers in settings order, then any other
    drawer that has a sheet on these days (e.g. since deactivated)."""
    cols = [(d.id, d.name) for d in active_drawers(settings)]
    seen = {i for i, _ in cols}
    for day in days:
        named = [(did, s.snapshot.drawer_name) for sheets in (day.counts, day.floats)
                 for did, s in sheets.items()]
        named += [(did, shifts[0].snapshot.drawer_name) for did, shifts in day.shifts.items()
                  if shifts]
        for did, name in named:
            if did not in seen:
                seen.add(did)
                cols.append((did, name))
    return cols


def home_cards(d: date, settings: CashSettings) -> list[dict]:
    today, tomorrow = load_day(d), load_day(d + timedelta(days=1))
    cards = []
    for did, name in _drawer_columns(settings, (today, tomorrow)):
        count = today.counts.get(did)
        shifts = shifts_of(today, did)
        if count is not None:
            _sync_float(count, today)
        drawer = drawer_by_id(settings, did)
        active = drawer is not None and drawer.active
        open_shift = next((s for s in shifts if s.status != FINAL), None)
        card = {"id": did, "name": name, "count_status": status_label(count),
                "tonight": _float_card(today.floats.get(did)),
                "tomorrow": _float_card(tomorrow.floats.get(did)),
                "active": active,
                "shifts": shift_segments(None, shifts),
                "open_shift": ({"id": open_shift.id, "time": open_shift.time}
                               if open_shift is not None else None),
                "can_start_shift": (active and open_shift is None and len(shifts) < MAX_SHIFTS
                                    and (count is None or count.status != FINAL))}
        if count is not None:
            r = count_result(count, shifts)
            card.update(cash_variance=signed(r.cash_variance), cash_status=r.cash_status,
                        grand_variance=signed(r.grand_variance), grand_status=r.grand_status,
                        counted_cash=cc.format_cad(r.counted_cash))
        cards.append(card)
    return cards


def _float_card(fs: Optional[FloatSheet]) -> Optional[dict]:
    if fs is None:
        return None
    r = float_result(fs)
    return {"total": cc.format_cad(r.total), "difference": signed(r.difference), "warn": r.warn,
            "built_by": fs.built_by}


def daily_summary(d: date) -> dict:
    """All drawers for one business date side by side, with totals."""
    settings = load_settings()
    day = load_day(d)
    f = cc.format_cad
    cols = []
    shift_rows = []
    for did, name in _drawer_columns(settings, [day]):
        sheet = day.counts.get(did)
        shifts = shifts_of(day, did)
        if sheet is not None:
            _sync_float(sheet, day)
        cols.append({"id": did, "name": name, "sheet": sheet, "shifts": shifts,
                     "result": count_result(sheet, shifts) if sheet else None,
                     "status": status_label(sheet)})
        shift_rows += [{"drawer": name, **seg} for seg in shift_segments(sheet, shifts)]
    counted = [c for c in cols if c["result"] is not None]

    # Payment types: in settings order, then any only found on old sheets.
    order = {t.id: i for i, t in enumerate(settings.tenders)}
    names: dict[str, str] = {}
    for c in counted:
        for t in c["sheet"].snapshot.tenders:
            if t.is_payment:
                names.setdefault(t.id, t.name)
    tender_ids = sorted(names, key=lambda tid: (order.get(tid, len(order)), names[tid].lower()))

    def row(label, getter, kind="money", strong=False):
        cells, total = [], 0
        for c in cols:
            v = getter(c) if c["result"] is not None else None
            cells.append(v)
            total += v or 0
        return {"label": label, "cells": cells, "total": total if counted else None,
                "kind": kind, "strong": strong}

    def tender_get(tid, field):
        def get(c):
            out = next((t for t in c["result"].tenders if t.id == tid), None)
            return getattr(out, field) if out else None
        return get

    sections = [
        ("Cash", [
            row("Float", lambda c: c["result"].float_amount),
            *([row("Deposits for today, cash in", lambda c: c["result"].envelope_cash)]
              if any(c["result"].envelope_cash for c in counted) else []),
            row("Counted cash", lambda c: c["result"].counted_cash),
            row("To safe (drops)", lambda c: c["result"].to_safe),
            row("Spent (payouts)", lambda c: c["result"].spent),
            row("Cash in (from safe)", lambda c: c["result"].cash_in),
            row("POS cash sales", lambda c: c["result"].pos_cash_sales),
            row("Expected cash", lambda c: c["result"].expected_cash),
            row("Cash over/short", lambda c: c["result"].cash_variance, "variance", True),
        ]),
    ]
    for tid in tender_ids:
        sections.append((names[tid], [
            row("POS", tender_get(tid, "pos")),
            row("Actual (less tips)", tender_get(tid, "net_actual")),
            row("Over/short", tender_get(tid, "variance"), "variance", True),
        ]))
    # Cheques and the like go in the deposit bag with the cash.
    deposit_ids = [tid for tid in tender_ids
                   if any(t.id == tid and t.in_deposit
                          for c in counted for t in c["sheet"].snapshot.tenders)]

    def deposit_get(tid):
        def get(c):
            out = next((t for t in c["result"].tenders if t.id == tid and t.in_deposit), None)
            return out.actual if out else None
        return get

    totals = [
        row("POS grand total", lambda c: c["result"].pos_grand_total),
        row("Total collected", lambda c: c["result"].total_collected),
        row("Grand total over/short", lambda c: c["result"].grand_variance, "variance", True),
        row("Change fund return", lambda c: c["result"].change_fund_return),
    ]
    if deposit_ids:
        totals.append(row("Cash for the bank", lambda c: c["result"].bank_deposit))
        totals += [row(f"{names[tid]} for the bank", deposit_get(tid)) for tid in deposit_ids]
    totals.append(row("Bank deposit", lambda c: c["result"].total_deposit, "money", True))
    sections.append(("Totals", totals))

    tolerance = settings.tolerance
    for _title, rows in sections:
        for r in rows:
            r["cells_text"] = [
                "" if v is None else (signed(v) if r["kind"] == "variance" else f(v))
                for v in r["cells"]]
            r["total_text"] = ("" if r["total"] is None else
                               signed(r["total"]) if r["kind"] == "variance" else f(r["total"]))
            r["statuses"] = [cc.variance_status(v, (c["sheet"].snapshot.tolerance))
                             if (v is not None and r["kind"] == "variance") else ""
                             for v, c in zip(r["cells"], cols)]
            r["total_status"] = (cc.variance_status(r["total"], tolerance)
                                 if r["total"] is not None and r["kind"] == "variance" else "")

    line_items = []
    for c in counted:
        cats = {cat.id: cat for cat in c["sheet"].snapshot.categories}
        for row in _shift_item_rows(c["shifts"]):
            line_items.append({"drawer": c["name"], **row})
        for li in c["sheet"].line_items:
            cat = cats.get(li.category_id)
            line_items.append({"drawer": c["name"], "category": cat.name if cat else "",
                               "type": cc.LINE_TYPE_LABELS.get(cat.type, "") if cat else "",
                               "amount": f(li.amount), "note": li.note, "time": li.time,
                               "shift": ""})

    cash_deposit = sum(c["result"].bank_deposit for c in counted)
    deposit = sum(c["result"].total_deposit for c in counted)
    deposit_parts = []
    if deposit_ids:
        deposit_parts = [("Cash", f(cash_deposit))] + [
            (names[tid], f(sum(deposit_get(tid)(c) or 0 for c in counted)))
            for tid in deposit_ids]
    return {
        "date": d, "columns": cols, "sections": sections, "line_items": line_items,
        "shift_rows": shift_rows,
        "bank_deposit": f(deposit), "bank_negative": cash_deposit < 0,
        "deposit_parts": deposit_parts,
        "drafts": [c["name"] for c in cols if c["sheet"] is not None and c["sheet"].status != FINAL]
        + [f"{c['name']} shift change {s.time}".rstrip() for c in cols for s in c["shifts"]
           if s.status != FINAL],
        "missing": [c["name"] for c in cols if c["sheet"] is None],
        "warnings": [(c["name"], w) for c in counted for w in c["result"].warnings],
    }


HISTORY_KINDS = ("count", "shift", "float")
_KIND_ORDER = {"shift": 0, "count": 1, "float": 2}


def history(start: date, end: date, drawer_id: str = "", kind: str = "") -> list[dict]:
    """Count, shift change and float sheets from start to end (inclusive),
    newest first. ``id`` is a shift change count's, None for the others."""
    settings = load_settings()
    order = {d.id: i for i, d in enumerate(settings.drawers)}
    rows = []
    for d in reversed(day_files(start, end)):
        day = load_day(d)
        group = []
        if kind in ("", "count"):
            for did, s in day.counts.items():
                if drawer_id and did != drawer_id:
                    continue
                _sync_float(s, day)
                r = count_result(s, shifts_of(day, did))
                group.append({
                    "date": d, "drawer_id": did, "drawer": s.snapshot.drawer_name, "id": None,
                    "kind": "count", "sheet": "Count", "status": status_label(s),
                    "by": s.counted_by, "second": s.second_person,
                    "result": r, "float_result": None, "shift_result": None, "seq": 0,
                    "url": f"/cash/count?date={d.isoformat()}&drawer={did}",
                })
        if kind in ("", "shift"):
            for did in list(day.shifts):
                if drawer_id and did != drawer_id:
                    continue
                shifts = shifts_of(day, did)
                for i, sh in enumerate(shifts):
                    group.append({
                        "date": d, "drawer_id": did, "drawer": sh.snapshot.drawer_name,
                        "id": sh.id, "kind": "shift", "sheet": f"Shift change {sh.time}".rstrip(),
                        "status": shift_status(sh), "by": sh.counted_by, "second": sh.verified_by,
                        "result": None, "float_result": None,
                        "shift_result": shift_result(shifts, i), "seq": i,
                        "url": f"/cash/shift?date={d.isoformat()}&drawer={did}&id={sh.id}",
                    })
        if kind in ("", "float"):
            for did, s in day.floats.items():
                if drawer_id and did != drawer_id:
                    continue
                group.append({
                    "date": d, "drawer_id": did, "drawer": s.snapshot.drawer_name, "id": None,
                    "kind": "float", "sheet": "Float", "status": "Built",
                    "by": s.built_by, "second": "", "result": None,
                    "float_result": float_result(s), "shift_result": None, "seq": 0,
                    "url": f"/cash/float?date={d.isoformat()}&drawer={did}",
                })
        group.sort(key=lambda r: (order.get(r["drawer_id"], len(order)), r["drawer"].lower(),
                                  _KIND_ORDER[r["kind"]], r["seq"]))
        rows.extend(group)
    return rows


# A result's amounts that are over or short by something, shown with a sign.
_SIGNED = {"cash_variance", "grand_variance", "variance", "pos_check", "difference"}


def result_text(result: cc.CountResult | cc.ShiftResult | cc.FloatResult) -> dict:
    """A count, shift or float sheet's result with its amounts as the pages
    show them: "$1,234.50", "+$20.00". The rest is left as it is."""
    def show(key: str, value):
        if isinstance(value, dict):
            return {k: show(k, v) for k, v in value.items()}
        if isinstance(value, (list, tuple)):
            return [show(key, v) for v in value]
        if isinstance(value, int) and not isinstance(value, bool):
            return signed(value) if key in _SIGNED else cc.format_cad(value)
        return value
    return show("", asdict(result))


def history_csv(rows: list[dict]) -> str:
    """The history rows as CSV; money as plain dollars (1234.50)."""
    p = cc.plain_dollars
    out = io.StringIO()
    w = csv.writer(out)
    w.writerow(["Business date", "Drawer", "Sheet", "Status", "Counted / built by",
                "Second person", "Float", "Counted cash", "To safe", "Spent", "Cash in",
                "Expected cash", "Cash over/short", "Cash status", "POS grand total",
                "Total collected", "Grand total over/short", "Grand status", "Cash deposit",
                "Non-cash in deposit", "Bank deposit", "Change fund return",
                "Float sheet total", "Float target", "Float difference", "Shift start cash"])
    for r in rows:
        base = [r["date"].isoformat(), r["drawer"], r["sheet"], r["status"], r["by"], r["second"]]
        if r["result"] is not None:
            c = r["result"]
            w.writerow(base + [
                p(c.float_amount), p(c.counted_cash), p(c.to_safe), p(c.spent), p(c.cash_in),
                p(c.expected_cash), p(c.cash_variance), c.cash_status, p(c.pos_grand_total),
                p(c.total_collected), p(c.grand_variance), c.grand_status, p(c.bank_deposit),
                p(c.non_cash_deposit), p(c.total_deposit), p(c.change_fund_return),
                "", "", "", ""])
        elif r["shift_result"] is not None:
            sr = r["shift_result"]
            w.writerow(base + [
                "", p(sr.counted_cash), p(sr.to_safe), p(sr.spent), p(sr.cash_in),
                p(sr.expected_cash), p(sr.cash_variance), sr.cash_status]
                + [""] * 11 + [p(sr.start_cash)])
        else:
            fr = r["float_result"]
            w.writerow(base + [""] * 16 + [p(fr.total), p(fr.target), p(fr.difference), ""])
    return out.getvalue()


def all_drawer_options(settings: CashSettings) -> list[tuple[str, str]]:
    """(id, name) of every drawer in settings, inactive ones marked."""
    return [(d.id, d.name + ("" if d.active else " (inactive)")) for d in settings.drawers]


# --- Settings form -----------------------------------------------------------

def settings_from_form(data: dict, current: CashSettings) -> tuple[Optional[CashSettings], dict]:
    """The settings page's JSON -> (settings, {}), or (None, errors).
    A saved row can only be deactivated, never removed: one left out of the
    form is kept, inactive, so old ids still resolve."""
    rd = _Reader()
    errors = rd.errors

    cutoff = _text(data.get("day_cutoff"), 5)
    if not _TIME_RE.match(cutoff):
        errors["day_cutoff"] = "Use a time like 06:00"

    def unique_names(key, rows):
        seen = {}
        for i, r in enumerate(rows):
            name = r.get("_name", "")
            if not name:
                errors[f"{key}.{i}.name"] = "Enter a name"
            elif name.casefold() in seen:
                errors[f"{key}.{i}.name"] = "Two rows have this name"
            else:
                seen[name.casefold()] = i

    def rows_of(key):
        out, ids = [], set()
        for raw in _list(data.get(key))[:MAX_ROWS]:
            raw = _dict(raw)
            raw["_name"] = _text(raw.get("name") if key != "denominations" else raw.get("label"), 60)
            rid = _clean_id(raw.get("id"))
            while rid in ids:
                rid = new_id()
            ids.add(rid)
            raw["id"] = rid
            out.append(raw)
        unique_names(key, out)
        return out

    denoms = []
    for i, raw in enumerate(rows_of("denominations")):
        kind = raw.get("kind") if raw.get("kind") in DENOM_KINDS else BILL
        value = rd.money(f"denominations.{i}.value", raw.get("value"), 0)
        if not value and f"denominations.{i}.value" not in errors:
            errors[f"denominations.{i}.value"] = "Enter a value above 0"
        denoms.append(Denomination(id=_clean_id(raw.get("id")), label=raw["_name"], value=value,
                                   kind=kind, active=bool(raw.get("active", True))))
    denom_ids = {d.id for d in denoms} | {d.id for d in current.denominations}

    drawers = []
    for i, raw in enumerate(rows_of("drawers")):
        mix = {}
        for did, q in _dict(raw.get("default_mix")).items():
            if did in denom_ids:
                n = rd.qty(f"drawers.{i}.mix.{did}", q, 0)
                if n:
                    mix[did] = n
        terminals = _terminal_names(raw.get("terminals"))
        if len(terminals) > MAX_TERMINALS:
            errors[f"drawers.{i}.terminals"] = f"At most {MAX_TERMINALS} terminals"
        elif len({n.casefold() for n in terminals}) < len(terminals):
            errors[f"drawers.{i}.terminals"] = "Two terminals have the same name"
        drawers.append(Drawer(id=_clean_id(raw.get("id")), name=raw["_name"],
                              default_float=rd.money(f"drawers.{i}.default_float",
                                                     raw.get("default_float"), 0),
                              default_mix=mix, terminals=terminals,
                              extra_cashiers=bool(raw.get("extra_cashiers")),
                              active=bool(raw.get("active", True))))

    tenders = []
    for i, raw in enumerate(rows_of("tenders")):
        t = Tender(id=_clean_id(raw.get("id")), name=raw["_name"],
                   itemized=bool(raw.get("itemized")), includes_tips=bool(raw.get("includes_tips")),
                   per_terminal=bool(raw.get("per_terminal")),
                   in_deposit=bool(raw.get("in_deposit")), paid_by=bool(raw.get("paid_by")),
                   role=raw.get("role") if raw.get("role") in TENDER_ROLES else PAYMENT,
                   active=bool(raw.get("active", True)))
        if t.role != PAYMENT and not t.itemized:
            errors[f"tenders.{i}.role"] = "Only itemized types can be this"
        if t.role != PAYMENT:
            t.paid_by = t.itemized      # their rows always say where the money is
        if t.itemized and t.per_terminal:
            errors[f"tenders.{i}.per_terminal"] = "Itemized or per terminal, not both"
        if t.paid_by and not t.itemized:
            errors[f"tenders.{i}.paid_by"] = "Only itemized rows can say how they were paid"
        tenders.append(t)

    categories = []
    for i, raw in enumerate(rows_of("categories")):
        kind = raw.get("type")
        if kind not in cc.LINE_TYPES:
            errors[f"categories.{i}.type"] = "Pick a type"
            kind = cc.SPENT
        categories.append(LineCategory(id=_clean_id(raw.get("id")), name=raw["_name"], type=kind,
                                       active=bool(raw.get("active", True))))

    tolerance = rd.money("tolerance", data.get("tolerance"), current.tolerance)
    threshold = rd.money("mis_tender_threshold", data.get("mis_tender_threshold"),
                         current.mis_tender_threshold)
    if errors:
        return None, errors

    def keep_missing(new, old):
        ids = {x.id for x in new}
        return new + [x.model_copy(update={"active": False}) for x in old if x.id not in ids]

    return CashSettings(
        keep_records=bool(data.get("keep_records")),
        denominations=keep_missing(denoms, current.denominations),
        drawers=keep_missing(drawers, current.drawers),
        tenders=keep_missing(tenders, current.tenders),
        categories=keep_missing(categories, current.categories),
        pos_cash_net_of_paid_outs=bool(data.get("pos_cash_net_of_paid_outs")),
        tolerance=tolerance, mis_tender_threshold=threshold, day_cutoff=cutoff,
    ), {}


def _terminal_names(value) -> list[str]:
    """A drawer's card terminals as typed: names separated by commas."""
    if isinstance(value, list):
        parts = value
    else:
        parts = (value if isinstance(value, str) else "").split(",")
    names = [_text(p, MAX_TERMINAL_NAME) for p in parts[:MAX_TERMINALS + 1]]
    return [n for n in names if n]


def settings_form(settings: CashSettings) -> dict:
    """Settings as the settings page edits them (money as typed text)."""
    p = cc.plain_dollars
    return {
        "keep_records": settings.keep_records,
        "day_cutoff": settings.day_cutoff,
        "pos_cash_net_of_paid_outs": settings.pos_cash_net_of_paid_outs,
        "tolerance": p(settings.tolerance),
        "mis_tender_threshold": p(settings.mis_tender_threshold),
        "denominations": [{"id": d.id, "label": d.label, "value": p(d.value), "kind": d.kind,
                           "active": d.active, "saved": True} for d in settings.denominations],
        "drawers": [{"id": d.id, "name": d.name, "default_float": p(d.default_float),
                     "default_mix": {k: str(v) for k, v in d.default_mix.items()},
                     "terminals": ", ".join(d.terminals),
                     "extra_cashiers": d.extra_cashiers,
                     "mix_total": (cc.format_cad(cc.counted_total(d.default_mix,
                                                                  settings.denominations))
                                   if d.default_mix else ""),
                     "active": d.active, "saved": True} for d in settings.drawers],
        "tenders": [{"id": t.id, "name": t.name, "itemized": t.itemized,
                     "includes_tips": t.includes_tips, "per_terminal": t.per_terminal,
                     "in_deposit": t.in_deposit, "paid_by": t.paid_by, "role": t.role,
                     "active": t.active, "saved": True}
                    for t in settings.tenders],
        "categories": [{"id": c.id, "name": c.name, "type": c.type, "active": c.active,
                        "saved": True} for c in settings.categories],
    }


# --- README in data/cash -----------------------------------------------------

CASH_README = """\
# Cash folder - closing count sheets, shift change counts and float sheets

Written by the Cash tab of Employee Shift Tracker. Plain JSON; all money is
in CENTS (20000 = $200.00).

settings.json         drawers, payment types ("tenders"), cash line-item
                      categories (TO_SAFE, SPENT, CASH_IN), denominations,
                      tolerance, mis-tender threshold, business-day cutoff,
                      and "keep_records" (off: the Cash tab is only a
                      calculator and no sheets are written).
names.json            names typed on earlier sheets (for suggestions).
<YYYY>/<date>.json    one business date: {"floats": {drawer id: sheet},
                      "counts": {drawer id: sheet}, "shifts": {drawer id:
                      [shift change counts, in handover order]}}. Each sheet
                      keeps a "snapshot" of the settings it was made with, so
                      changing a setting never changes a saved sheet. A count sheet's
                      "summary" is the computed result stored when it was
                      finalized; "log" is its edit log (changes made after it
                      was reopened, with the reason).

                      A count sheet's "tenders" hold each payment type's POS
                      figure and actual amount; a per-terminal one (Interac)
                      has "terminals": {"t1": {"actual", "tips"}, ...}, keyed
                      by the snapshot's "terminals" (a sheet can add more
                      terminals than the drawer starts with). Cheques go in
                      the bank deposit ("in_deposit"); "bank_deposit" in a
                      summary is the cash and "total_deposit" includes them.
                      A payment type's "role" is "" for a payment towards
                      the day's sales, "used" for booking deposits from an
                      earlier day used that day (also payments) and "taken"
                      for money taken that day that isn't in the POS total:
                      booking deposits for another day and gift certificates
                      sold. A row's "paid_by" is "" when it was paid in cash
                      or the payment type it was paid with ("interac").
                      Taken: cash is sealed in an
                      envelope and never in the drawer, and a card row comes
                      off that payment type's actual amount, as it's in the
                      batch totals. Used: the envelope's cash is in the
                      drawer with the float ("envelope_cash" in a summary),
                      or "paid_by" is "missing" and the envelope was empty.
                      "cashiers" are any cashiers after the first sharing
                      the drawer (a drawer with "extra_cashiers"), each with
                      a "float_amount" and "counts"; their cash and floats
                      are added to the first cashier's.

                      A shift change count: "time" of the handover, the cash
                      "counts", "line_items" during the shift that ended,
                      "pos_cash" (the POS cash total for the day so far),
                      "counted_by" (handing over) and "verified_by" (taking
                      over). Only the day's first one uses its "float_amount".
                      The next shift starts with the cash it counted.

Backups of this folder are zips in ../cash-backups (see the Cash > Backups
page, which can also restore one).
"""


def _ensure_readme() -> None:
    f = paths.cash_dir() / "README.md"
    if not f.exists():
        storage.ensure_dir(f.parent)
        f.write_text(CASH_README, encoding="utf-8")
