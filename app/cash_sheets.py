"""
What the Cash tab's sheets show, and saving them, as data: the same for the
web pages (routes/cash.py), which add their own addresses, and for the iPad
and Mac app (api/cash.py).

app/cash.py has the sheets and their rules. This is the layer above it: a
whole sheet as a screen needs it (with the drawer tabs, the day's steps, the
edit log and the names to suggest), and the answer to each save, which makes
the Cash backup when a sheet becomes final.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, timedelta
from typing import Optional

from . import audit, cash, cash_backup, cash_calc as cc
from .cash_models import (
    ENTERED, FINAL, CashDay, CashSettings, CountSheet, CountSnapshot, Drawer, FloatSheet,
    ShiftCount,
)
from .timeutil import format_ampm, now_local

CALC_ONLY_MESSAGE = ("Saving is turned off: the Cash tab is only a calculator for now "
                     "(Cash settings, Keep records). Reload the page.")


def missing_message(what: str, d: date) -> str:
    """Why there's no ``what`` ("count sheet") to show for a drawer."""
    return (f"That drawer isn't set up (or is no longer active) and has no {what} for "
            f"{cash.long_date(d)}. The admin sets up drawers in Admin > Settings > Cash settings.")


def saved_at() -> str:
    return format_ampm(now_local().time())


# --- Around a sheet -----------------------------------------------------------

def tabs(settings: CashSettings, day: CashDay, kind: str) -> list[dict]:
    """The drawer tabs across the top of a float or count page."""
    out = []
    for did, name in cash._drawer_columns(settings, [day]):
        if kind == "count":
            status = cash.status_label(day.counts.get(did))
        else:
            status = "Built" if did in day.floats else "Not built"
        out.append({"id": did, "name": name, "status": status})
    return out


def steps(day: CashDay, drawer_id: str, current: str) -> dict:
    """The drawer's counts for the day, in order: each shift change count,
    then the closing count. ``current`` is a shift id or "count"."""
    shifts = cash.shifts_of(day, drawer_id)
    closing = day.counts.get(drawer_id)
    items = [{"id": sh.id, "label": f"Shift change {sh.time}".rstrip(),
              "status": cash.shift_status(sh)} for sh in shifts]
    items.append({"id": "count", "label": "Closing count", "status": cash.status_label(closing)})
    open_shift = next((sh for sh in shifts if sh.status != FINAL), None)
    return {
        "items": items, "current": current,
        "can_start": (open_shift is None and len(shifts) < cash.MAX_SHIFTS
                      and (closing is None or closing.status != FINAL)),
        "has_shifts": bool(shifts),
    }


def log_rows(sheet: CountSheet | ShiftCount) -> list[dict]:
    """A sheet's edit log as it's shown."""
    return [{"ts": e.ts[:16].replace("T", " "), "kind": e.kind, "field": e.field,
             "old": e.old, "new": e.new, "reason": e.reason,
             "by": {"admin": "Admin", "manager": "Manager"}.get(e.by, "")}
            for e in sheet.log]


def limits(snap: CountSnapshot, drawer: Optional[Drawer]) -> dict:
    """What a count page needs to add cashiers, card terminals and (in the
    calculator) other POS totals to a sheet."""
    return {
        "max_cashiers": cash.MAX_CASHIERS, "max_terminals": cash.MAX_TERMINALS,
        "base_terminals": len(drawer.terminals) if drawer is not None else 0,
        "default_float": cc.plain_dollars(snap.default_float),
        "per_terminal": [t.id for t in snap.tenders if t.per_terminal and not t.itemized],
        "max_pos": cash.MAX_POS,
    }


def pick(settings: CashSettings, day: CashDay, drawer_id: str, kind: str):
    """(drawer id, drawer name, saved sheet or None, Drawer or None) for the
    page; drawer_id empty picks the first drawer. None if there's no such
    drawer to show."""
    sheets = day.counts if kind == "count" else day.floats
    if not drawer_id:
        cols = cash._drawer_columns(settings, [day])
        if not cols:
            return None
        drawer_id = cols[0][0]
    sheet = sheets.get(drawer_id)
    drawer = cash.drawer_by_id(settings, drawer_id)
    if sheet is None and (drawer is None or not drawer.active):
        return None
    name = sheet.snapshot.drawer_name if sheet else drawer.name
    return drawer_id, name, sheet, drawer


# --- A whole sheet --------------------------------------------------------------

@dataclass(frozen=True)
class FloatPage:
    drawer_id: str
    drawer_name: str
    sheet: FloatSheet
    saved: bool
    tabs: list[dict]

    @property
    def form(self) -> dict:
        return cash.float_form(self.sheet)

    @property
    def view(self) -> dict:
        return cash.float_view(self.sheet)

    @property
    def mix(self) -> dict[str, str]:
        return {k: str(v) for k, v in self.sheet.snapshot.default_mix.items()}

    @property
    def updated_at(self) -> str:
        return self.sheet.updated_at if self.saved else ""


def float_page(settings: CashSettings, d: date, drawer_id: str) -> Optional[FloatPage]:
    """A drawer's float sheet for the day, blank if it has none yet. None
    when there's no such drawer to show."""
    day = cash.load_day(d)
    picked = pick(settings, day, drawer_id, "float")
    if picked is None:
        return None
    did, name, sheet, drawer = picked
    return FloatPage(drawer_id=did, drawer_name=name,
                     sheet=sheet or cash.new_float_sheet(d, drawer, settings),
                     saved=sheet is not None, tabs=tabs(settings, day, "float"))


@dataclass(frozen=True)
class CountPage:
    drawer_id: str
    drawer_name: str
    drawer: Optional[Drawer]    # None: no longer in the settings
    sheet: CountSheet           # a CalcSheet for the calculator
    saved: bool
    shifts: list[ShiftCount]
    tabs: list[dict]
    steps: Optional[dict]       # None for the calculator

    @property
    def final(self) -> bool:
        return self.sheet.status == FINAL

    @property
    def status_label(self) -> str:
        return cash.status_label(self.sheet if self.saved else None)

    @property
    def can_move(self) -> bool:
        return self.steps is not None and not self.shifts

    @property
    def form(self) -> dict:
        return cash.count_form(self.sheet)

    @property
    def view(self) -> dict:
        return cash.count_view(self.sheet, self.shifts)

    @property
    def limits(self) -> dict:
        return limits(self.sheet.snapshot, self.drawer)


def count_page(settings: CashSettings, d: date, drawer_id: str) -> Optional[CountPage]:
    """A drawer's count sheet for the day, blank if it has none yet. None
    when there's no such drawer to show."""
    day = cash.load_day(d)
    picked = pick(settings, day, drawer_id, "count")
    if picked is None:
        return None
    did, name, sheet, drawer = picked
    saved = sheet is not None
    if sheet is None:
        sheet, _ = cash.count_or_blank(d, drawer, settings)
    else:
        cash._sync_float(sheet, day)
    return CountPage(drawer_id=did, drawer_name=name, drawer=drawer, sheet=sheet, saved=saved,
                     shifts=cash.shifts_of(day, did), tabs=tabs(settings, day, "count"),
                     steps=steps(day, did, "count"))


def calc_page(settings: CashSettings, d: date, drawer_id: str) -> Optional[CountPage]:
    """The calculator (records off): always a blank sheet from the current
    settings. It never looks at the sheets saved for the day."""
    picked = pick(settings, CashDay(), drawer_id, "count")
    if picked is None:
        return None
    did, name, _, drawer = picked
    return CountPage(drawer_id=did, drawer_name=name, drawer=drawer,
                     sheet=cash.new_calc_sheet(d, drawer, settings), saved=False, shifts=[],
                     tabs=[{**t, "status": ""} for t in tabs(settings, CashDay(), "count")],
                     steps=None)


@dataclass(frozen=True)
class ShiftPage:
    shifts: list[ShiftCount]    # the drawer's, in order
    i: int                      # which of them this is
    tabs: list[dict]
    steps: dict

    @property
    def shift(self) -> ShiftCount:
        return self.shifts[self.i]

    @property
    def first(self) -> bool:
        """The day's first has the float on it."""
        return self.i == 0

    @property
    def final(self) -> bool:
        return self.shift.status == FINAL

    @property
    def can_delete(self) -> bool:
        return cash.can_delete(self.shift)

    @property
    def form(self) -> dict:
        return cash.shift_form(self.shift)

    @property
    def view(self) -> dict:
        return cash.shift_view(self.shifts, self.i)


def shift_page(settings: CashSettings, d: date, drawer_id: str, sid: str) -> Optional[ShiftPage]:
    """A shift change count, or None if that drawer has no such one that day."""
    day = cash.load_day(d)
    shifts = cash.shifts_of(day, drawer_id)
    i = next((n for n, sh in enumerate(shifts) if sh.id == sid), None)
    if i is None:
        return None
    return ShiftPage(shifts=shifts, i=i, tabs=tabs(settings, day, "count"),
                     steps=steps(day, drawer_id, sid))


# --- Saving: what each save answers ---------------------------------------------

def save_float(d: date, drawer_id: str, form: dict, rev: int) -> dict:
    sheet, errors = cash.save_float(d, drawer_id, form, rev)
    return {"rev": sheet.rev, "errors": errors, "view": cash.float_view(sheet),
            "saved_at": saved_at()}


def _saved_sheet(sheet: CountSheet | ShiftCount, errors: dict, view: dict, at: str,
                 has_float: bool = True) -> dict:
    """``float_text`` is the float it was prefilled with, so it's only there
    while nobody has typed over it."""
    out = {"rev": sheet.rev, "errors": errors, "view": view, "status": sheet.status,
           "saved_at": at}
    if has_float and sheet.float_source != ENTERED:
        out["float_text"] = cc.plain_dollars(sheet.float_amount)
    return out


def calculate(d: date, drawer_id: str, form: dict) -> dict:
    """Work out a count as typed, without saving anything."""
    sheet, errors = cash.calc_count(d, drawer_id, form)
    return _saved_sheet(sheet, errors, cash.count_view(sheet), "")


def save_count(d: date, drawer_id: str, form: dict, rev: int, by: str, finalize: bool) -> dict:
    """Save a count sheet, and make it final if asked to and it's complete.
    ``by`` is who is signed in: "admin", "manager" or ""."""
    save = cash.finalize_count if finalize else cash.save_count
    sheet, errors = save(d, drawer_id, form, rev, by)
    if finalize and sheet.status == FINAL:
        cash_backup.backup_quietly("finalize")
    shifts = cash.shifts_of(cash.load_day(d), drawer_id)
    return _saved_sheet(sheet, errors, cash.count_view(sheet, shifts), saved_at())


def save_shift(d: date, drawer_id: str, sid: str, form: dict, rev: int, by: str,
               finalize: bool) -> dict:
    """Save a shift change count, and sign it off if asked to and it's
    complete."""
    save = cash.finalize_shift if finalize else cash.save_shift
    shifts, i, errors = save(d, drawer_id, sid, form, rev, by)
    if finalize and shifts[i].status == FINAL:
        cash_backup.backup_quietly("finalize")
    return _saved_sheet(shifts[i], errors, cash.shift_view(shifts, i), saved_at(),
                        has_float=i == 0)


def save_settings(form: dict, current: CashSettings) -> tuple[Optional[CashSettings], dict]:
    """(the new settings, {}), or (None, errors) with nothing saved."""
    new, errors = cash.settings_from_form(form, current)
    if new is not None:
        cash.save_settings(new)
        audit.log("cash_settings_saved", "admin")
    return new, errors


# --- History --------------------------------------------------------------------

def history_filters(settings: CashSettings, start: Optional[date], end: Optional[date],
                    drawer: str, kind: str) -> dict:
    """What the history is asked for, with what's left out filled in: up to
    tomorrow (a float is built the day before), from 30 days earlier."""
    end = end or cash.business_today(settings) + timedelta(days=1)
    start = start or end - timedelta(days=30)
    if start > end:
        start, end = end, start
    return {"start": start, "end": end, "drawer": drawer,
            "kind": kind if kind in cash.HISTORY_KINDS else ""}


def history(asked: dict) -> list[dict]:
    return cash.history(asked["start"], asked["end"], asked["drawer"], asked["kind"])


def history_file(asked: dict) -> tuple[str, bytes]:
    """The history as a CSV file: its name and what's in it."""
    return (f"cash-history_{asked['start'].isoformat()}_to_{asked['end'].isoformat()}.csv",
            cash.history_csv(history(asked)).encode("utf-8-sig"))
