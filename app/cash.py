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

All money is integer cents and all math is in cash_calc; this module only
gathers its inputs and formats its results.
"""

from __future__ import annotations

import csv
import io
import re
import uuid
from datetime import date, datetime, timedelta
from typing import Iterable, Optional

from . import audit, cash_calc as cc, paths, repo, storage
from .cash_models import (
    BILL, COIN, DENOM_KINDS, DRAFT, ENTERED, FINAL, FROM_DEFAULT, FROM_FLOAT_SHEET, ROLL,
    CashDay, CashSettings, CountSheet, CountSnapshot, Denomination, Drawer, FloatSheet,
    FloatSnapshot, LineCategory, LineItem, LogEntry, Tender, TenderEntry, TenderItem,
    default_settings,
)
from .timeutil import now_local, to_iso

MAX_ROWS = 200          # line items, or item rows on one payment type
MAX_NAME = 80
MAX_NOTE = 2000
MAX_REF = 120
MAX_NAMES_KEPT = 100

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
    return CashSettings(**raw) if raw else default_settings()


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
    if not day.floats and not day.counts:
        if f.exists():
            f.unlink()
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


def new_count_sheet(d: date, drawer: Drawer, settings: CashSettings) -> CountSheet:
    now = _now_iso()
    tenders = [t.model_copy() for t in settings.tenders if t.active]
    return CountSheet(
        drawer_id=drawer.id, business_date=d.isoformat(),
        snapshot=CountSnapshot(
            drawer_name=drawer.name, default_float=drawer.default_float,
            denominations=_active_denominations(settings), tenders=tenders,
            categories=[c.model_copy() for c in settings.categories if c.active],
            pos_cash_net_of_paid_outs=settings.pos_cash_net_of_paid_outs,
            tolerance=settings.tolerance, mis_tender_threshold=settings.mis_tender_threshold,
            day_cutoff=settings.day_cutoff,
        ),
        float_amount=drawer.default_float, float_source=FROM_DEFAULT,
        tenders={t.id: TenderEntry() for t in tenders},
        created_at=now, updated_at=now,
    )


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


def get_count(d: date, drawer_id: str) -> Optional[CountSheet]:
    day = load_day(d)
    sheet = day.counts.get(drawer_id)
    if sheet is not None:
        _follow_float(sheet, day)
    return sheet


def count_or_blank(d: date, drawer: Drawer, settings: CashSettings) -> tuple[CountSheet, bool]:
    """(the saved sheet, True) or (an unsaved blank one, False)."""
    day = load_day(d)
    sheet = day.counts.get(drawer.id)
    if sheet is not None:
        _follow_float(sheet, day)
        return sheet, True
    sheet = new_count_sheet(d, drawer, settings)
    _follow_float(sheet, day)
    return sheet, False


def float_or_blank(d: date, drawer: Drawer, settings: CashSettings) -> tuple[FloatSheet, bool]:
    sheet = load_day(d).floats.get(drawer.id)
    if sheet is not None:
        return sheet, True
    return new_float_sheet(d, drawer, settings), False


# --- Results -----------------------------------------------------------------

def count_result(sheet: CountSheet) -> cc.CountResult:
    snap = sheet.snapshot
    types = {c.id: c.type for c in snap.categories}
    totals = cc.line_item_totals(
        (types[li.category_id], li.amount) for li in sheet.line_items if li.category_id in types)
    tenders = []
    for t in snap.tenders:
        e = sheet.tenders.get(t.id) or TenderEntry()
        actual = cc.tender_actual(i.amount for i in e.items) if t.itemized else e.actual
        tenders.append(cc.TenderIn(id=t.id, name=t.name, pos=e.pos, actual=actual,
                                   tips=e.tips if t.includes_tips else 0))
    return cc.compute_count(
        float_amount=sheet.float_amount,
        counted_cash=cc.counted_total(sheet.counts, snap.denominations),
        to_safe=totals[cc.TO_SAFE], spent=totals[cc.SPENT], cash_in=totals[cc.CASH_IN],
        pos_cash_entered=sheet.pos_cash, pos_grand_total=sheet.pos_grand_total,
        tenders=tenders, pos_cash_net_of_paid_outs=snap.pos_cash_net_of_paid_outs,
        tolerance=snap.tolerance, mis_tender_threshold=snap.mis_tender_threshold,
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


def count_form(sheet: CountSheet) -> dict:
    snap = sheet.snapshot
    tenders = {}
    for t in snap.tenders:
        e = sheet.tenders.get(t.id) or TenderEntry()
        tenders[t.id] = {
            "pos": cc.input_dollars(e.pos), "actual": cc.input_dollars(e.actual),
            "tips": cc.input_dollars(e.tips),
            "items": [{"id": i.id, "ref": i.ref, "amount": cc.input_dollars(i.amount)}
                      for i in e.items],
        }
    return {
        "float": cc.plain_dollars(sheet.float_amount), "float_source": sheet.float_source,
        "counts": {d.id: str(sheet.counts[d.id]) if sheet.counts.get(d.id) else ""
                   for d in snap.denominations},
        "line_items": [{"id": li.id, "category_id": li.category_id,
                        "amount": cc.input_dollars(li.amount), "note": li.note, "time": li.time}
                       for li in sheet.line_items],
        "pos_cash": cc.input_dollars(sheet.pos_cash),
        "pos_grand_total": cc.input_dollars(sheet.pos_grand_total),
        "tenders": tenders,
        "counted_by": sheet.counted_by, "second_person": sheet.second_person,
        "notes": sheet.notes,
    }


def count_view(sheet: CountSheet) -> dict:
    """The live figures for the count page, as display text."""
    snap = sheet.snapshot
    r = count_result(sheet)
    f = cc.format_cad
    tenders = []
    for t, out in zip(snap.tenders, r.tenders):
        tenders.append({
            "id": t.id, "name": t.name, "itemized": t.itemized, "includes_tips": t.includes_tips,
            "pos": f(out.pos), "actual": f(out.actual), "tips": f(out.tips),
            "net": f(out.net_actual), "variance": signed(out.variance), "status": out.status,
        })
    return {
        "lines": {d.id: f(cc.line_total(sheet.counts.get(d.id, 0), d.value))
                  for d in snap.denominations},
        "group_totals": {g["kind"]: f(cc.counted_total(sheet.counts, g["denoms"]))
                         for g in _grouped(snap.denominations)},
        "line_totals": {cc.TO_SAFE: f(r.to_safe), cc.SPENT: f(r.spent), cc.CASH_IN: f(r.cash_in)},
        "float_source": sheet.float_source,
        "float_source_label": FLOAT_SOURCE_LABELS.get(sheet.float_source, ""),
        "float_text": cc.plain_dollars(sheet.float_amount),
        "summary": {
            "float": f(r.float_amount), "counted_cash": f(r.counted_cash),
            "to_safe": f(r.to_safe), "spent": f(r.spent), "cash_in": f(r.cash_in),
            "pos_cash_entered": f(r.pos_cash_entered), "pos_cash_sales": f(r.pos_cash_sales),
            "pos_net": snap.pos_cash_net_of_paid_outs,
            "expected_cash": f(r.expected_cash),
            "cash_variance": signed(r.cash_variance), "cash_status": r.cash_status,
            "tenders": tenders,
            "pos_tender_sum": f(r.pos_tender_sum), "pos_grand_total": f(r.pos_grand_total),
            "pos_check": signed(r.pos_check), "pos_check_ok": r.pos_check == 0,
            "cash_collected": f(r.cash_collected), "total_collected": f(r.total_collected),
            "grand_variance": signed(r.grand_variance), "grand_status": r.grand_status,
            "bank_deposit": f(r.bank_deposit), "bank_negative": r.bank_deposit < 0,
            "change_fund_return": f(r.change_fund_return),
            "tolerance": f(snap.tolerance),
            "warnings": list(r.warnings), "mis_tender": r.mis_tender,
            "offsetting": [{"name": o.name, "variance": signed(o.variance), "status": o.status}
                           for o in r.offsetting],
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
                 denominations: list[Denomination]) -> dict[str, int]:
    out = {}
    for d in denominations:
        n = rd.qty(f"counts.{d.id}", raw.get(d.id), current.get(d.id, 0))
        if n:
            out[d.id] = n
    return out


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

    categories = {c.id for c in snap.categories}
    old_items = {li.id: li for li in sheet.line_items}
    items = []
    for row in _list(form.get("line_items"))[:MAX_ROWS]:
        row = _dict(row)
        lid = _clean_id(row.get("id"))
        prev = old_items.get(lid)
        cat = str(row.get("category_id") or "")
        if cat not in categories:
            rd.errors[f"line.{lid}.category_id"] = "Pick a category"
            cat = prev.category_id if prev else (snap.categories[0].id if snap.categories else "")
        when = _text(row.get("time"), 5)
        if when and not _TIME_RE.match(when):
            rd.errors[f"line.{lid}.time"] = "Use a time like 23:15"
            when = prev.time if prev else ""
        items.append(LineItem(
            id=lid, category_id=cat,
            amount=rd.money(f"line.{lid}.amount", row.get("amount"), prev.amount if prev else 0),
            note=_text(row.get("note"), MAX_REF), time=when,
        ))
    sheet.line_items = [li for li in items if li.category_id]

    sheet.pos_cash = rd.money("pos_cash", form.get("pos_cash"), sheet.pos_cash)
    sheet.pos_grand_total = rd.money("pos_grand_total", form.get("pos_grand_total"),
                                     sheet.pos_grand_total)

    raw_tenders = _dict(form.get("tenders"))
    for t in snap.tenders:
        raw = _dict(raw_tenders.get(t.id))
        e = sheet.tenders.get(t.id) or TenderEntry()
        e.pos = rd.money(f"tender.{t.id}.pos", raw.get("pos"), e.pos)
        if t.itemized:
            old_rows = {i.id: i for i in e.items}
            rows = []
            for item in _list(raw.get("items"))[:MAX_ROWS]:
                item = _dict(item)
                iid = _clean_id(item.get("id"))
                prev = old_rows.get(iid)
                rows.append(TenderItem(
                    id=iid, ref=_text(item.get("ref"), MAX_REF),
                    amount=rd.money(f"titem.{t.id}.{iid}.amount", item.get("amount"),
                                    prev.amount if prev else 0),
                ))
            e.items = rows
        else:
            e.actual = rd.money(f"tender.{t.id}.actual", raw.get("actual"), e.actual)
        if t.includes_tips:
            e.tips = rd.money(f"tender.{t.id}.tips", raw.get("tips"), e.tips)
        sheet.tenders[t.id] = e

    sheet.counted_by = _text(form.get("counted_by"), MAX_NAME)
    sheet.second_person = _text(form.get("second_person"), MAX_NAME)
    sheet.notes = _text(form.get("notes"), MAX_NOTE)
    return rd.errors


# --- Edit log ----------------------------------------------------------------

def _fields(sheet: CountSheet) -> dict[str, tuple[str, str]]:
    """Every editable value as {key: (label, text)}, for the edit log."""
    snap = sheet.snapshot
    f = cc.format_cad
    cats = {c.id: c.name for c in snap.categories}
    out: dict[str, tuple[str, str]] = {
        "business_date": ("Business date", sheet.business_date),
        "float": ("Float", f(sheet.float_amount)),
    }
    for d in snap.denominations:
        out[f"count.{d.id}"] = (f"Cash count: {d.label}", str(sheet.counts.get(d.id, 0)))
    for li in sheet.line_items:
        parts = [cats.get(li.category_id, li.category_id), f(li.amount)]
        parts += [p for p in (li.time, li.note) if p]
        out[f"line.{li.id}"] = ("Cash line item", ", ".join(parts))
    out["pos_cash"] = ("POS cash total", f(sheet.pos_cash))
    out["pos_grand_total"] = ("POS grand total", f(sheet.pos_grand_total))
    for t in snap.tenders:
        e = sheet.tenders.get(t.id) or TenderEntry()
        out[f"tender.{t.id}.pos"] = (f"{t.name}: POS", f(e.pos))
        if t.itemized:
            for i in e.items:
                out[f"titem.{t.id}.{i.id}"] = (f"{t.name}: item",
                                               ", ".join(p for p in (i.ref, f(i.amount)) if p))
        else:
            out[f"tender.{t.id}.actual"] = (f"{t.name}: actual", f(e.actual))
        if t.includes_tips:
            out[f"tender.{t.id}.tips"] = (f"{t.name}: tips", f(e.tips))
    out["counted_by"] = ("Counted by", sheet.counted_by)
    out["second_person"] = ("Second person", sheet.second_person)
    out["notes"] = ("Notes", sheet.notes)
    return out


def _log_changes(sheet: CountSheet, before: dict, after: dict, by: str) -> None:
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
        # A draft count for the same date follows its float sheet.
        if drawer_id in day.counts:
            _follow_float(day.counts[drawer_id], day)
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
    _follow_float(sheet, day)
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
        if not errors and not sheet.counted_by:
            errors = {"counted_by": "Enter who counted the drawer"}
        if not errors:
            sheet.status = FINAL
            sheet.finalized_at = _now_iso()
            sheet.summary = count_result(sheet).as_dict()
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
        target = load_day(new_d)
        if drawer_id in target.counts:
            raise CashError(f"{sheet.snapshot.drawer_name} already has a count sheet for "
                            f"{long_date(new_d)}.")
        before = _fields(sheet) if sheet.reopen_reason else None
        sheet.business_date = new_d.isoformat()
        _follow_float(sheet, target)
        if before is not None:
            _log_changes(sheet, before, _fields(sheet), by)
        sheet.rev += 1
        sheet.updated_at = _now_iso()
        del day.counts[drawer_id]
        target.counts[drawer_id] = sheet
        _write_day(new_d, target)
        _write_day(d, day)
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
        target = load_day(new_d)
        if drawer_id in target.floats:
            raise CashError(f"{sheet.snapshot.drawer_name} already has a float sheet for "
                            f"{long_date(new_d)}.")
        sheet.business_date = new_d.isoformat()
        sheet.rev += 1
        sheet.updated_at = _now_iso()
        del day.floats[drawer_id]
        target.floats[drawer_id] = sheet
        for dday in (day, target):
            if drawer_id in dday.counts:
                _follow_float(dday.counts[drawer_id], dday)
        _write_day(new_d, target)
        _write_day(d, day)
    audit.log("cash_sheet_moved", by or "kiosk", sheet="float", drawer=sheet.snapshot.drawer_name,
              old_date=d.isoformat(), new_date=new_d.isoformat())
    return sheet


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
        for sheets in (day.counts, day.floats):
            for did, s in sheets.items():
                if did not in seen:
                    seen.add(did)
                    cols.append((did, s.snapshot.drawer_name))
    return cols


def home_cards(d: date, settings: CashSettings) -> list[dict]:
    today, tomorrow = load_day(d), load_day(d + timedelta(days=1))
    cards = []
    for did, name in _drawer_columns(settings, (today, tomorrow)):
        count = today.counts.get(did)
        if count is not None:
            _follow_float(count, today)
        card = {"id": did, "name": name, "count_status": status_label(count),
                "tonight": _float_card(today.floats.get(did)),
                "tomorrow": _float_card(tomorrow.floats.get(did)),
                "active": drawer_by_id(settings, did) is not None
                and drawer_by_id(settings, did).active}
        if count is not None:
            r = count_result(count)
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
    for did, name in _drawer_columns(settings, [day]):
        sheet = day.counts.get(did)
        if sheet is not None:
            _follow_float(sheet, day)
        cols.append({"id": did, "name": name, "sheet": sheet,
                     "result": count_result(sheet) if sheet else None,
                     "status": status_label(sheet)})
    counted = [c for c in cols if c["result"] is not None]

    # Payment types: in settings order, then any only found on old sheets.
    order = {t.id: i for i, t in enumerate(settings.tenders)}
    names: dict[str, str] = {}
    for c in counted:
        for t in c["sheet"].snapshot.tenders:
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
    sections.append(("Totals", [
        row("POS grand total", lambda c: c["result"].pos_grand_total),
        row("Total collected", lambda c: c["result"].total_collected),
        row("Grand total over/short", lambda c: c["result"].grand_variance, "variance", True),
        row("Change fund return", lambda c: c["result"].change_fund_return),
        row("Bank deposit", lambda c: c["result"].bank_deposit, "money", True),
    ]))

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
        for li in c["sheet"].line_items:
            cat = cats.get(li.category_id)
            line_items.append({"drawer": c["name"], "category": cat.name if cat else "",
                               "type": cc.LINE_TYPE_LABELS.get(cat.type, "") if cat else "",
                               "amount": f(li.amount), "note": li.note, "time": li.time})

    deposit = sum(c["result"].bank_deposit for c in counted)
    return {
        "date": d, "columns": cols, "sections": sections, "line_items": line_items,
        "bank_deposit": f(deposit), "bank_negative": deposit < 0,
        "drafts": [c["name"] for c in cols if c["sheet"] is not None and c["sheet"].status != FINAL],
        "missing": [c["name"] for c in cols if c["sheet"] is None],
        "warnings": [(c["name"], w) for c in counted for w in c["result"].warnings],
    }


HISTORY_KINDS = ("count", "float")


def history(start: date, end: date, drawer_id: str = "", kind: str = "") -> list[dict]:
    """Count and float sheets from start to end (inclusive), newest first."""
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
                _follow_float(s, day)
                r = count_result(s)
                group.append({
                    "date": d, "drawer_id": did, "drawer": s.snapshot.drawer_name,
                    "kind": "count", "sheet": "Count", "status": status_label(s),
                    "by": s.counted_by, "second": s.second_person,
                    "result": r, "float_result": None,
                    "url": f"/cash/count?date={d.isoformat()}&drawer={did}",
                })
        if kind in ("", "float"):
            for did, s in day.floats.items():
                if drawer_id and did != drawer_id:
                    continue
                group.append({
                    "date": d, "drawer_id": did, "drawer": s.snapshot.drawer_name,
                    "kind": "float", "sheet": "Float", "status": "Built",
                    "by": s.built_by, "second": "", "result": None,
                    "float_result": float_result(s),
                    "url": f"/cash/float?date={d.isoformat()}&drawer={did}",
                })
        group.sort(key=lambda r: (order.get(r["drawer_id"], len(order)), r["drawer"].lower(),
                                  r["kind"] != "count"))
        rows.extend(group)
    return rows


def history_csv(rows: list[dict]) -> str:
    """The history rows as CSV; money as plain dollars (1234.50)."""
    p = cc.plain_dollars
    out = io.StringIO()
    w = csv.writer(out)
    w.writerow(["Business date", "Drawer", "Sheet", "Status", "Counted / built by",
                "Second person", "Float", "Counted cash", "To safe", "Spent", "Cash in",
                "Expected cash", "Cash over/short", "Cash status", "POS grand total",
                "Total collected", "Grand total over/short", "Grand status", "Bank deposit",
                "Change fund return", "Float sheet total", "Float target", "Float difference"])
    for r in rows:
        base = [r["date"].isoformat(), r["drawer"], r["sheet"], r["status"], r["by"], r["second"]]
        if r["result"] is not None:
            c = r["result"]
            w.writerow(base + [
                p(c.float_amount), p(c.counted_cash), p(c.to_safe), p(c.spent), p(c.cash_in),
                p(c.expected_cash), p(c.cash_variance), c.cash_status, p(c.pos_grand_total),
                p(c.total_collected), p(c.grand_variance), c.grand_status, p(c.bank_deposit),
                p(c.change_fund_return), "", "", ""])
        else:
            fr = r["float_result"]
            w.writerow(base + [""] * 14 + [p(fr.total), p(fr.target), p(fr.difference)])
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
        drawers.append(Drawer(id=_clean_id(raw.get("id")), name=raw["_name"],
                              default_float=rd.money(f"drawers.{i}.default_float",
                                                     raw.get("default_float"), 0),
                              default_mix=mix, active=bool(raw.get("active", True))))

    tenders = [Tender(id=_clean_id(raw.get("id")), name=raw["_name"],
                      itemized=bool(raw.get("itemized")), includes_tips=bool(raw.get("includes_tips")),
                      active=bool(raw.get("active", True)))
               for raw in rows_of("tenders")]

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
        denominations=keep_missing(denoms, current.denominations),
        drawers=keep_missing(drawers, current.drawers),
        tenders=keep_missing(tenders, current.tenders),
        categories=keep_missing(categories, current.categories),
        pos_cash_net_of_paid_outs=bool(data.get("pos_cash_net_of_paid_outs")),
        tolerance=tolerance, mis_tender_threshold=threshold, day_cutoff=cutoff,
    ), {}


def settings_form(settings: CashSettings) -> dict:
    """Settings as the settings page edits them (money as typed text)."""
    p = cc.plain_dollars
    return {
        "day_cutoff": settings.day_cutoff,
        "pos_cash_net_of_paid_outs": settings.pos_cash_net_of_paid_outs,
        "tolerance": p(settings.tolerance),
        "mis_tender_threshold": p(settings.mis_tender_threshold),
        "denominations": [{"id": d.id, "label": d.label, "value": p(d.value), "kind": d.kind,
                           "active": d.active, "saved": True} for d in settings.denominations],
        "drawers": [{"id": d.id, "name": d.name, "default_float": p(d.default_float),
                     "default_mix": {k: str(v) for k, v in d.default_mix.items()},
                     "mix_total": (cc.format_cad(cc.counted_total(d.default_mix,
                                                                  settings.denominations))
                                   if d.default_mix else ""),
                     "active": d.active, "saved": True} for d in settings.drawers],
        "tenders": [{"id": t.id, "name": t.name, "itemized": t.itemized,
                     "includes_tips": t.includes_tips, "active": t.active, "saved": True}
                    for t in settings.tenders],
        "categories": [{"id": c.id, "name": c.name, "type": c.type, "active": c.active,
                        "saved": True} for c in settings.categories],
    }


# --- README in data/cash -----------------------------------------------------

CASH_README = """\
# Cash folder - closing count sheets and float sheets

Written by the Cash tab of Employee Shift Tracker. Plain JSON; all money is
in CENTS (20000 = $200.00).

settings.json         drawers, payment types ("tenders"), cash line-item
                      categories (TO_SAFE, SPENT, CASH_IN), denominations,
                      tolerance, mis-tender threshold, business-day cutoff.
names.json            names typed on earlier sheets (for suggestions).
<YYYY>/<date>.json    one business date: {"floats": {drawer id: sheet},
                      "counts": {drawer id: sheet}}. Each sheet keeps a
                      "snapshot" of the settings it was made with, so changing
                      a setting never changes a saved sheet. A count sheet's
                      "summary" is the computed result stored when it was
                      finalized; "log" is its edit log (changes made after it
                      was reopened, with the reason).

Backups of this folder are zips in ../cash-backups (see the Cash > Backups
page, which can also restore one).
"""


def _ensure_readme() -> None:
    f = paths.cash_dir() / "README.md"
    if not f.exists():
        storage.ensure_dir(f.parent)
        f.write_text(CASH_README, encoding="utf-8")
