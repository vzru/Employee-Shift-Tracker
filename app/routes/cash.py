"""
The Cash tab: float sheets and closing count sheets for the cash drawers.

Who can use what:
* No login: the Cash home page, building float sheets, counting drawers,
  finalizing and printing a count sheet, and shift change counts (start,
  count, sign off, or delete one started by mistake). Anyone at the PC
  closes up.
* The manager or admin password: reopening a final sheet or a signed-off
  shift change count, the daily summary, history and its CSV, and backups
  (export and restore).
* The admin only: the cash settings (Admin > Settings > Cash settings).

The float and count pages save as you type: each change sends the whole form
(as typed) to /save, which keeps what it can read, recalculates with
app/cash_calc.py and sends back the figures to show. The browser never does
any of the money math itself.
"""

from __future__ import annotations

from datetime import date, timedelta
from typing import Optional
from urllib.parse import quote, quote_plus

from fastapi import APIRouter, Depends, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import JSONResponse, Response

from .. import audit, cash, cash_backup, cash_calc as cc, paths, security
from ..cash_models import (
    ENTERED, FINAL, USED_DEPOSIT, CashDay, TenderEntry, TerminalAmount,
)
from ..deps import _RedirectException, redirect, require_admin, templates

router = APIRouter()


# --- Helpers -----------------------------------------------------------------

def _role(request: Request) -> str:
    """"admin", "manager" or "" when nobody is signed in."""
    return security.session_role(request.session) or ""


def _login_url(request: Request, url: str = "") -> str:
    if not url:
        url = request.url.path + (f"?{request.url.query}" if request.url.query else "")
    return "/admin/login?next=" + quote(url, safe="")


async def require_staff_cash(request: Request) -> str:
    """The manager or the admin; anyone else goes to the login page and
    comes back here afterwards."""
    role = security.use_session(request.session)
    if role is None:
        raise _RedirectException(_login_url(request))
    audit.signed_in_as.set(role)
    return role


CALC_ONLY_MESSAGE = ("Saving is turned off: the Cash tab is only a calculator for now "
                     "(Cash settings, Keep records). Reload the page.")


def records_on(request: Request) -> None:
    """For everything that saves sheets or reads saved ones. While records
    are off (the Cash tab is only a calculator), a page goes to the count
    calculator and a write is refused."""
    if cash.load_settings().keep_records:
        return
    if request.method == "GET":
        raise _RedirectException("/cash/count")
    raise HTTPException(409, CALC_ONLY_MESSAGE)


def _parse_date(text: Optional[str], default: date) -> date:
    try:
        return date.fromisoformat((text or "").strip()) if text else default
    except ValueError:
        return default


def _error(message: str, status: int = 400, **extra) -> JSONResponse:
    return JSONResponse({"ok": False, "error": message, **extra}, status_code=status)


async def _json_body(request: Request) -> dict:
    try:
        body = await request.json()
    except ValueError:
        return {}
    return body if isinstance(body, dict) else {}


def _body_date(body: dict, key: str = "date") -> Optional[date]:
    try:
        return date.fromisoformat(str(body.get(key) or ""))
    except ValueError:
        return None


def _rev(body: dict) -> int:
    try:
        return int(body.get("rev") or 0)
    except (TypeError, ValueError):
        return 0


def _saved_at() -> str:
    from ..timeutil import format_ampm, now_local
    return format_ampm(now_local().time())


def _tabs(settings, day, d: date, kind: str) -> list[dict]:
    """The drawer tabs across the top of a float or count page."""
    tabs = []
    for did, name in cash._drawer_columns(settings, [day]):
        if kind == "count":
            sheet = day.counts.get(did)
            status = cash.status_label(sheet)
        else:
            status = "Built" if did in day.floats else "Not built"
        tabs.append({"id": did, "name": name, "status": status,
                     "url": f"/cash/{kind}?date={d.isoformat()}&drawer={quote_plus(did)}"})
    return tabs


def _steps(day, d: date, drawer_id: str, current: str) -> dict:
    """The drawer's counts for the day, in order: each shift change count,
    then the closing count. ``current`` is a shift id or "count"."""
    shifts = cash.shifts_of(day, drawer_id)
    closing = day.counts.get(drawer_id)
    base = f"date={d.isoformat()}&drawer={quote_plus(drawer_id)}"
    items = [{"id": sh.id, "label": f"Shift change {sh.time}".rstrip(),
              "status": cash.shift_status(sh), "url": f"/cash/shift?{base}&id={quote_plus(sh.id)}"}
             for sh in shifts]
    items.append({"id": "count", "label": "Closing count", "status": cash.status_label(closing),
                  "url": f"/cash/count?{base}"})
    open_shift = next((sh for sh in shifts if sh.status != FINAL), None)
    return {
        "items": items, "current": current, "date": d.isoformat(), "drawer": drawer_id,
        "can_start": (open_shift is None and len(shifts) < cash.MAX_SHIFTS
                      and (closing is None or closing.status != FINAL)),
        "has_shifts": bool(shifts),
    }


def _cash_context(request: Request, settings, section: str) -> dict:
    role = _role(request)
    return {"role": role, "signed_in": bool(role), "is_admin": role == security.ADMIN,
            "section": section, "business_today": cash.business_today(settings),
            "login_url": _login_url(request), "records": settings.keep_records}


# --- Home --------------------------------------------------------------------

@router.get("/cash")
def cash_home(request: Request, ok: str | None = None, err: str | None = None):
    settings = cash.load_settings()
    if not settings.keep_records:
        return redirect("/cash/count")
    today = cash.business_today(settings)
    d = _parse_date(request.query_params.get("date"), today)
    info = cash_backup.last_export()
    return templates.TemplateResponse(request, "cash_home.html", {
        **_cash_context(request, settings, "home"),
        "d": d, "today": today, "label": cash.long_date(d),
        "tomorrow": d + timedelta(days=1), "tomorrow_label": cash.short_date(d + timedelta(days=1)),
        "tonight_label": cash.short_date(d),
        "prev": d - timedelta(days=1), "next": d + timedelta(days=1),
        "cards": cash.home_cards(d, settings),
        "last_export": info, "export_stale": cash_backup.export_is_stale(info),
        "no_drawers": not cash.active_drawers(settings),
        "ok": ok, "err": err,
    })


# --- Float sheet -------------------------------------------------------------

def _pick(settings, day, drawer_id: str, kind: str):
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


@router.get("/cash/float", dependencies=[Depends(records_on)])
def float_page(request: Request, drawer: str = ""):
    settings = cash.load_settings()
    d = _parse_date(request.query_params.get("date"), cash.business_today(settings) + timedelta(days=1))
    day = cash.load_day(d)
    picked = _pick(settings, day, drawer, "float")
    ctx = _cash_context(request, settings, "float")
    if picked is None:
        return templates.TemplateResponse(request, "cash_missing.html", {
            **ctx, "what": "float sheet", "d": d}, status_code=404)
    did, name, sheet, drawer_obj = picked
    saved = sheet is not None
    if sheet is None:
        sheet = cash.new_float_sheet(d, drawer_obj, settings)
    snap = sheet.snapshot
    return templates.TemplateResponse(request, "cash_float.html", {
        **ctx, "d": d, "label": cash.long_date(d), "drawer_id": did, "drawer_name": name,
        "tabs": _tabs(settings, day, d, "float"), "saved": saved,
        "groups": cash.denomination_groups(snap.denominations),
        "cfg": {
            "date": d.isoformat(), "drawer": did, "rev": sheet.rev,
            "form": cash.float_form(sheet), "view": cash.float_view(sheet),
            "mix": {k: str(v) for k, v in snap.default_mix.items()},
            "saveUrl": "/cash/float/save", "moveUrl": "/cash/float/move",
            "pageUrl": "/cash/float", "loginUrl": ctx["login_url"],
        },
        "has_mix": bool(snap.default_mix), "names": cash.name_suggestions(),
        "updated_at": sheet.updated_at if saved else "",
    })


@router.post("/cash/float/save", dependencies=[Depends(records_on)])
async def float_save(request: Request):
    body = await _json_body(request)
    d = _body_date(body)
    if d is None:
        return _error("Choose a business date.")
    try:
        sheet, errors = cash.save_float(d, str(body.get("drawer") or ""),
                                        body.get("form") if isinstance(body.get("form"), dict) else {},
                                        _rev(body))
    except cash.Conflict as e:
        return _error(str(e), 409, conflict=True)
    except cash.CashError as e:
        return _error(str(e))
    return {"ok": True, "rev": sheet.rev, "errors": errors, "view": cash.float_view(sheet),
            "saved_at": _saved_at()}


@router.post("/cash/float/move", dependencies=[Depends(records_on)])
async def float_move(request: Request):
    body = await _json_body(request)
    d, new_d = _body_date(body), _body_date(body, "new_date")
    if d is None or new_d is None:
        return _error("Choose a business date.")
    drawer_id = str(body.get("drawer") or "")
    try:
        cash.move_float(d, drawer_id, new_d, _role(request))
    except cash.CashError as e:
        return _error(str(e))
    return {"ok": True, "url": f"/cash/float?date={new_d.isoformat()}&drawer={quote_plus(drawer_id)}"}


# --- Count sheet -------------------------------------------------------------

def _log_rows(sheet) -> list[dict]:
    rows = []
    for e in sheet.log:
        rows.append({"ts": e.ts[:16].replace("T", " "), "kind": e.kind, "field": e.field,
                     "old": e.old, "new": e.new, "reason": e.reason,
                     "by": {"admin": "Admin", "manager": "Manager"}.get(e.by, "")})
    return rows


@router.get("/cash/count")
def count_page(request: Request, drawer: str = "", err: str | None = None):
    settings = cash.load_settings()
    d = _parse_date(request.query_params.get("date"), cash.business_today(settings))
    if not settings.keep_records:
        return _calc_page(request, settings, d, drawer)
    day = cash.load_day(d)
    picked = _pick(settings, day, drawer, "count")
    ctx = _cash_context(request, settings, "count")
    if picked is None:
        return templates.TemplateResponse(request, "cash_missing.html", {
            **ctx, "what": "count sheet", "d": d}, status_code=404)
    did, name, sheet, drawer_obj = picked
    saved = sheet is not None
    if sheet is None:
        sheet, _ = cash.count_or_blank(d, drawer_obj, settings)
    else:
        cash._sync_float(sheet, day)
    shifts = cash.shifts_of(day, did)
    snap = sheet.snapshot
    final = sheet.status == FINAL
    return templates.TemplateResponse(request, "cash_count.html", {
        **ctx, "d": d, "label": cash.long_date(d), "drawer_id": did, "drawer_name": name,
        "tabs": _tabs(settings, day, d, "count"), "steps": _steps(day, d, did, "count"),
        "can_move": not shifts, "err": err, "saved": saved, "sheet": sheet,
        "final": final, "status": cash.status_label(sheet if saved else None),
        "groups": cash.denomination_groups(snap.denominations),
        "categories": snap.categories, "tenders": snap.tenders,
        "card_tenders": {t.id: cash.card_tenders(t, snap) for t in snap.tenders},
        "row_choices": {t.id: cash.row_choices(t, snap) for t in snap.tenders},
        "line_types": [(t, cc.LINE_TYPE_LABELS[t]) for t in cc.LINE_TYPES],
        "names": cash.name_suggestions(), "log": _log_rows(sheet),
        "pos_net_note": snap.pos_cash_net_of_paid_outs,
        "cfg": {
            "date": d.isoformat(), "drawer": did, "rev": sheet.rev,
            "final": final, "form": cash.count_form(sheet), "view": cash.count_view(sheet, shifts),
            "categories": [{"id": c.id, "name": c.name, "type": c.type} for c in snap.categories],
            "lineTypes": {t: cc.LINE_TYPE_LABELS[t] for t in cc.LINE_TYPES},
            "saveUrl": "/cash/count/save", "finalizeUrl": "/cash/count/finalize",
            "reopenUrl": "/cash/count/reopen", "moveUrl": "/cash/count/move",
            "pageUrl": "/cash/count", "loginUrl": ctx["login_url"],
            "signedIn": bool(_role(request)),
            **_terminal_cfg(snap, drawer_obj),
        },
    })


def _terminal_cfg(snap, drawer_obj) -> dict:
    """What the count page needs to add card terminals to a sheet."""
    return {
        "maxCashiers": cash.MAX_CASHIERS, "defaultFloat": cc.plain_dollars(snap.default_float),
        "perTerminal": [t.id for t in snap.tenders if t.per_terminal and not t.itemized],
        "maxTerminals": cash.MAX_TERMINALS, "maxPos": cash.MAX_POS,
        "baseTerminals": len(drawer_obj.terminals) if drawer_obj is not None else 0,
    }


def _calc_page(request: Request, settings, d: date, drawer: str):
    """The count page as a calculator: always a blank sheet from the
    current settings, worked out as it's typed and never saved."""
    ctx = _cash_context(request, settings, "count")
    picked = _pick(settings, CashDay(), drawer, "count")
    if picked is None:
        return templates.TemplateResponse(request, "cash_missing.html", {
            **ctx, "what": "count sheet", "d": d}, status_code=404)
    did, name, _, drawer_obj = picked
    sheet = cash.new_calc_sheet(d, drawer_obj, settings)
    snap = sheet.snapshot
    tabs = [{**t, "status": ""} for t in _tabs(settings, CashDay(), d, "count")]
    return templates.TemplateResponse(request, "cash_count.html", {
        **ctx, "d": d, "label": cash.long_date(d), "drawer_id": did, "drawer_name": name,
        "tabs": tabs, "steps": None, "can_move": False, "err": None, "saved": False,
        "sheet": sheet, "final": False, "status": "",
        "groups": cash.denomination_groups(snap.denominations),
        "categories": snap.categories, "tenders": snap.tenders,
        "card_tenders": {t.id: cash.card_tenders(t, snap) for t in snap.tenders},
        "row_choices": {t.id: cash.row_choices(t, snap) for t in snap.tenders},
        "line_types": [(t, cc.LINE_TYPE_LABELS[t]) for t in cc.LINE_TYPES],
        "names": [], "log": [],
        "cfg": {
            "date": d.isoformat(), "drawer": did, "rev": 0, "final": False, "calcOnly": True,
            "form": cash.count_form(sheet), "view": cash.count_view(sheet),
            "categories": [{"id": c.id, "name": c.name, "type": c.type} for c in snap.categories],
            "lineTypes": {t: cc.LINE_TYPE_LABELS[t] for t in cc.LINE_TYPES},
            "saveUrl": "/cash/count/calc", "pageUrl": "/cash/count",
            # Its deposits for another day are only the ones paid by card.
            "paidBy": {t.id: cards[0].id for t in snap.tenders
                       if (cards := cash.card_tenders(t, snap))},
            "loginUrl": ctx["login_url"], "signedIn": bool(_role(request)),
            **_terminal_cfg(snap, drawer_obj),
        },
    })


@router.post("/cash/count/calc")
async def count_calc(request: Request):
    """Work out a count as typed, without saving anything."""
    body = await _json_body(request)
    d = _body_date(body)
    if d is None:
        return _error("Choose a business date.")
    form = body.get("form") if isinstance(body.get("form"), dict) else {}
    try:
        sheet, errors = cash.calc_count(d, str(body.get("drawer") or ""), form)
    except cash.CashError as e:
        return _error(str(e))
    out = {"ok": True, "rev": 0, "errors": errors, "view": cash.count_view(sheet),
           "status": sheet.status, "saved_at": ""}
    if sheet.float_source != ENTERED:
        out["float_text"] = cc.plain_dollars(sheet.float_amount)
    return out


async def _count_write(request: Request, finalize: bool):
    body = await _json_body(request)
    d = _body_date(body)
    if d is None:
        return _error("Choose a business date.")
    form = body.get("form") if isinstance(body.get("form"), dict) else {}
    drawer_id = str(body.get("drawer") or "")
    by = _role(request)
    try:
        if finalize:
            sheet, errors = cash.finalize_count(d, drawer_id, form, _rev(body), by)
        else:
            sheet, errors = cash.save_count(d, drawer_id, form, _rev(body), by)
    except cash.Conflict as e:
        return _error(str(e), 409, conflict=True)
    except cash.Locked as e:
        return _error(str(e), 409, locked=True)
    except cash.CashError as e:
        return _error(str(e))
    if finalize and sheet.status == FINAL:
        cash_backup.backup_quietly("finalize")
    shifts = cash.shifts_of(cash.load_day(d), drawer_id)
    out = {"ok": True, "rev": sheet.rev, "errors": errors, "view": cash.count_view(sheet, shifts),
           "status": sheet.status, "saved_at": _saved_at()}
    if sheet.float_source != ENTERED:
        out["float_text"] = cc.plain_dollars(sheet.float_amount)
    return out


@router.post("/cash/count/save", dependencies=[Depends(records_on)])
async def count_save(request: Request):
    return await _count_write(request, finalize=False)


@router.post("/cash/count/finalize", dependencies=[Depends(records_on)])
async def count_finalize(request: Request):
    return await _count_write(request, finalize=True)


@router.post("/cash/count/reopen", dependencies=[Depends(records_on)])
async def count_reopen(request: Request):
    role = _role(request)
    if not role:
        return _error("Reopening a final sheet needs the manager or admin password.", 401,
                      login=True)
    audit.signed_in_as.set(role)
    body = await _json_body(request)
    d = _body_date(body)
    if d is None:
        return _error("Choose a business date.")
    try:
        cash.reopen_count(d, str(body.get("drawer") or ""), str(body.get("reason") or ""), role)
    except cash.CashError as e:
        return _error(str(e))
    return {"ok": True}


@router.post("/cash/count/move", dependencies=[Depends(records_on)])
async def count_move(request: Request):
    body = await _json_body(request)
    d, new_d = _body_date(body), _body_date(body, "new_date")
    if d is None or new_d is None:
        return _error("Choose a business date.")
    drawer_id = str(body.get("drawer") or "")
    try:
        cash.move_count(d, drawer_id, new_d, _role(request))
    except cash.CashError as e:
        return _error(str(e))
    return {"ok": True, "url": f"/cash/count?date={new_d.isoformat()}&drawer={quote_plus(drawer_id)}"}


@router.get("/cash/count/print", dependencies=[Depends(records_on)])
def count_print(request: Request, drawer: str = ""):
    settings = cash.load_settings()
    d = _parse_date(request.query_params.get("date"), cash.business_today(settings))
    day = cash.load_day(d)
    picked = _pick(settings, day, drawer, "count")
    if picked is None or picked[2] is None:
        return redirect(f"/cash/count?date={d.isoformat()}&drawer={quote_plus(drawer)}")
    did, name, sheet, _ = picked
    cash._sync_float(sheet, day)
    shifts = cash.shifts_of(day, did)
    snap = sheet.snapshot
    cats = {c.id: c for c in snap.categories}
    view = cash.count_view(sheet, shifts)
    return templates.TemplateResponse(request, "cash_count_print.html", {
        "d": d, "label": cash.long_date(d), "drawer_name": name, "sheet": sheet,
        "status": cash.status_label(sheet), "view": view,
        "groups": cash.denomination_groups(snap.denominations),
        "fmt": cc.format_cad, "line_total": cc.line_total,
        "lines": view["shift_items"] + [
            {"category": cats[li.category_id].name if li.category_id in cats else "",
             "type": cc.LINE_TYPE_LABELS.get(cats[li.category_id].type, "")
             if li.category_id in cats else "",
             "amount": cc.format_cad(li.amount), "note": li.note, "time": li.time, "shift": ""}
            for li in sheet.line_items],
        "tender_items": _tender_items(sheet),
        "log": _log_rows(sheet), "back": f"/cash/count?date={d.isoformat()}&drawer={quote_plus(did)}",
    })


def _tender_items(sheet) -> dict[str, list[tuple[str, str]]]:
    """For the printout: each tender's item rows, or its terminals' batch
    totals, as (label, amount)."""
    out = {}
    for t in sheet.snapshot.tenders:
        e = sheet.tenders.get(t.id) or TenderEntry()
        if t.itemized:
            said = {k: (f"by {label}" if k and t.role != USED_DEPOSIT else label.lower())
                    for k, label in cash.row_choices(t, sheet.snapshot).items()}
            out[t.id] = [(i.ref + (f" ({said[i.paid_by]})" if i.paid_by in said else ""),
                          cc.format_cad(i.amount)) for i in e.items]
        elif terms := cash.tender_terminals(t, sheet.snapshot):
            out[t.id] = [(x.name, cc.format_cad((e.terminals.get(x.id) or TerminalAmount()).actual))
                         for x in terms]
    return out


# --- Shift change counts -----------------------------------------------------

@router.post("/cash/shift/new", dependencies=[Depends(records_on)])
def shift_new(request: Request, date_: str = Form("", alias="date"), drawer: str = Form("")):
    """Start the drawer's next shift change count (or open the one that
    isn't signed off yet), then go to it."""
    settings = cash.load_settings()
    d = _parse_date(date_, cash.business_today(settings))
    try:
        sh = cash.start_shift(d, drawer)
    except cash.CashError as e:
        return redirect(f"/cash/count?date={d.isoformat()}&drawer={quote_plus(drawer)}"
                        f"&err={quote_plus(str(e))}")
    return redirect(f"/cash/shift?date={d.isoformat()}&drawer={quote_plus(drawer)}"
                    f"&id={quote_plus(sh.id)}")


@router.get("/cash/shift", dependencies=[Depends(records_on)])
def shift_page(request: Request, drawer: str = "", id: str = ""):
    settings = cash.load_settings()
    d = _parse_date(request.query_params.get("date"), cash.business_today(settings))
    day = cash.load_day(d)
    shifts = cash.shifts_of(day, drawer)
    i = next((n for n, sh in enumerate(shifts) if sh.id == id), None)
    if i is None:
        return redirect(f"/cash/count?date={d.isoformat()}&drawer={quote_plus(drawer)}")
    sh = shifts[i]
    snap = sh.snapshot
    ctx = _cash_context(request, settings, "count")
    final = sh.status == FINAL
    return templates.TemplateResponse(request, "cash_shift.html", {
        **ctx, "d": d, "label": cash.long_date(d), "drawer_id": drawer,
        "drawer_name": snap.drawer_name, "tabs": _tabs(settings, day, d, "count"),
        "steps": _steps(day, d, drawer, sh.id), "can_move": False,
        "shift": sh, "first": i == 0, "prev": shifts[i - 1] if i else None,
        "final": final, "status": cash.shift_status(sh),
        "groups": cash.denomination_groups(snap.denominations),
        "categories": snap.categories,
        "line_types": [(t, cc.LINE_TYPE_LABELS[t]) for t in cc.LINE_TYPES],
        "names": cash.name_suggestions(), "log": _log_rows(sh),
        "can_delete": not final and not sh.finalized_at,
        "cfg": {
            "date": d.isoformat(), "drawer": drawer, "id": sh.id, "rev": sh.rev,
            "final": final, "form": cash.shift_form(sh), "view": cash.shift_view(shifts, i),
            "categories": [{"id": c.id, "name": c.name, "type": c.type} for c in snap.categories],
            "lineTypes": {t: cc.LINE_TYPE_LABELS[t] for t in cc.LINE_TYPES},
            "saveUrl": "/cash/shift/save", "finalizeUrl": "/cash/shift/finalize",
            "reopenUrl": "/cash/shift/reopen", "deleteUrl": "/cash/shift/delete",
            "pageUrl": "/cash/shift", "loginUrl": ctx["login_url"],
            "countUrl": f"/cash/count?date={d.isoformat()}&drawer={quote_plus(drawer)}",
            "signedIn": bool(_role(request)),
        },
    })


async def _shift_write(request: Request, finalize: bool):
    body = await _json_body(request)
    d = _body_date(body)
    if d is None:
        return _error("Choose a business date.")
    form = body.get("form") if isinstance(body.get("form"), dict) else {}
    drawer_id, sid = str(body.get("drawer") or ""), str(body.get("id") or "")
    by = _role(request)
    try:
        if finalize:
            shifts, i, errors = cash.finalize_shift(d, drawer_id, sid, form, _rev(body), by)
        else:
            shifts, i, errors = cash.save_shift(d, drawer_id, sid, form, _rev(body), by)
    except cash.Conflict as e:
        return _error(str(e), 409, conflict=True)
    except cash.Locked as e:
        return _error(str(e), 409, locked=True)
    except cash.CashError as e:
        return _error(str(e))
    sh = shifts[i]
    if finalize and sh.status == FINAL:
        cash_backup.backup_quietly("finalize")
    out = {"ok": True, "rev": sh.rev, "errors": errors, "view": cash.shift_view(shifts, i),
           "status": sh.status, "saved_at": _saved_at()}
    if i == 0 and sh.float_source != ENTERED:
        out["float_text"] = cc.plain_dollars(sh.float_amount)
    return out


@router.post("/cash/shift/save", dependencies=[Depends(records_on)])
async def shift_save(request: Request):
    return await _shift_write(request, finalize=False)


@router.post("/cash/shift/finalize", dependencies=[Depends(records_on)])
async def shift_finalize(request: Request):
    return await _shift_write(request, finalize=True)


@router.post("/cash/shift/reopen", dependencies=[Depends(records_on)])
async def shift_reopen(request: Request):
    role = _role(request)
    if not role:
        return _error("Reopening a signed-off shift change count needs the manager or admin "
                      "password.", 401, login=True)
    audit.signed_in_as.set(role)
    body = await _json_body(request)
    d = _body_date(body)
    if d is None:
        return _error("Choose a business date.")
    try:
        cash.reopen_shift(d, str(body.get("drawer") or ""), str(body.get("id") or ""),
                          str(body.get("reason") or ""), role)
    except cash.CashError as e:
        return _error(str(e))
    return {"ok": True}


@router.post("/cash/shift/delete", dependencies=[Depends(records_on)])
async def shift_delete(request: Request):
    body = await _json_body(request)
    d = _body_date(body)
    if d is None:
        return _error("Choose a business date.")
    drawer_id = str(body.get("drawer") or "")
    try:
        cash.delete_shift(d, drawer_id, str(body.get("id") or ""), _role(request))
    except cash.CashError as e:
        return _error(str(e))
    return {"ok": True, "url": f"/cash/count?date={d.isoformat()}&drawer={quote_plus(drawer_id)}"}


# --- Daily summary, history (manager or admin) --------------------------------

@router.get("/cash/summary", dependencies=[Depends(records_on)])
def daily_summary(request: Request, _: str = Depends(require_staff_cash)):
    settings = cash.load_settings()
    d = _parse_date(request.query_params.get("date"), cash.business_today(settings))
    return templates.TemplateResponse(request, "cash_summary.html", {
        "s": cash.daily_summary(d), "label": cash.long_date(d), "d": d,
        "prev": d - timedelta(days=1), "next": d + timedelta(days=1),
    })


def _history_filters(request: Request, settings) -> dict:
    today = cash.business_today(settings)
    end = _parse_date(request.query_params.get("end"), today + timedelta(days=1))
    start = _parse_date(request.query_params.get("start"), end - timedelta(days=30))
    if start > end:
        start, end = end, start
    drawer = request.query_params.get("drawer", "")
    kind = request.query_params.get("kind", "")
    if kind not in cash.HISTORY_KINDS:
        kind = ""
    return {"start": start, "end": end, "drawer": drawer, "kind": kind}


@router.get("/cash/history", dependencies=[Depends(records_on)])
def history_page(request: Request, _: str = Depends(require_staff_cash)):
    settings = cash.load_settings()
    f = _history_filters(request, settings)
    rows = cash.history(f["start"], f["end"], f["drawer"], f["kind"])
    query = (f"start={f['start'].isoformat()}&end={f['end'].isoformat()}"
             f"&drawer={quote_plus(f['drawer'])}&kind={f['kind']}")
    return templates.TemplateResponse(request, "cash_history.html", {
        **_cash_context(request, settings, "history"), **f, "rows": rows,
        "drawers": cash.all_drawer_options(settings), "query": query,
        "fmt": cc.format_cad, "signed": cash.signed,
    })


@router.get("/cash/history.csv", dependencies=[Depends(records_on)])
def history_csv(request: Request, _: str = Depends(require_staff_cash)):
    settings = cash.load_settings()
    f = _history_filters(request, settings)
    rows = cash.history(f["start"], f["end"], f["drawer"], f["kind"])
    name = f"cash-history_{f['start'].isoformat()}_to_{f['end'].isoformat()}.csv"
    return Response(content=cash.history_csv(rows).encode("utf-8-sig"),
                    media_type="text/csv; charset=utf-8",
                    headers={"Content-Disposition": f'attachment; filename="{name}"'})


# --- Backups (manager or admin) ----------------------------------------------

@router.get("/cash/backups", dependencies=[Depends(records_on)])
def backups_page(request: Request, ok: str | None = None, err: str | None = None,
                 _: str = Depends(require_staff_cash)):
    settings = cash.load_settings()
    info = cash_backup.last_export()
    return templates.TemplateResponse(request, "cash_backups.html", {
        **_cash_context(request, settings, "backups"),
        "backups": cash_backup.list_backups(), "keep": cash_backup.KEEP,
        "last_export": info, "export_stale": cash_backup.export_is_stale(info),
        "drives": cash_backup.removable_drives(),
        "cash_dir": str(paths.cash_dir()), "backups_dir": str(cash_backup.backups_dir()),
        "data_dir": str(paths.data_dir()),
        "ok": ok, "err": err,
    })


def _back_to_backups(ok: str = "", err: str = ""):
    if err:
        return redirect("/cash/backups?err=" + quote_plus(err))
    return redirect("/cash/backups?ok=" + quote_plus(ok))


@router.post("/cash/backups/export", dependencies=[Depends(records_on)])
def backups_export(folder: str = Form(""), _: str = Depends(require_staff_cash)):
    try:
        target = cash_backup.export_to_folder(folder)
    except cash_backup.BackupError as e:
        return _back_to_backups(err=str(e))
    return _back_to_backups(ok=f"Backup saved to {target}")


@router.get("/cash/backups/download", dependencies=[Depends(records_on)])
def backups_download(_: str = Depends(require_staff_cash)):
    try:
        data = cash_backup.export_bytes()
    except cash_backup.BackupError as e:
        return _back_to_backups(err=str(e))
    name = cash_backup.export_name()
    cash_backup.record_export(f"Downloaded ({name})")
    audit.log("cash_backup_exported", "admin", to="download")
    return Response(content=data, media_type="application/zip",
                    headers={"Content-Disposition": f'attachment; filename="{name}"'})


@router.post("/cash/backups/now", dependencies=[Depends(records_on)])
def backups_now(_: str = Depends(require_staff_cash)):
    made = cash_backup.backup_quietly("manual")
    return _back_to_backups(ok="Backup made" if made else
                            "Nothing new to back up: the newest backup already has it all")


@router.post("/cash/backups/restore", dependencies=[Depends(records_on)])
async def backups_restore(name: str = Form(""), confirm: str = Form(""),
                          upload: UploadFile | None = File(None),
                          _: str = Depends(require_staff_cash)):
    if confirm.strip().upper() != "RESTORE":
        return _back_to_backups(err="Type RESTORE to confirm. Nothing was changed.")
    try:
        if upload is not None and upload.filename:
            data = await upload.read(cash_backup.MAX_RESTORE_BYTES + 1)
            cash_backup.restore_bytes(data, upload.filename)
            label = upload.filename
        elif name:
            cash_backup.restore_named(name)
            label = name
        else:
            return _back_to_backups(err="Pick a backup or a file to restore.")
    except cash_backup.BackupError as e:
        return _back_to_backups(err=str(e))
    return _back_to_backups(ok=f"Restored the cash data from {label}. What was there before "
                               "was backed up first.")


# --- Settings (admin) --------------------------------------------------------

@router.get("/admin/settings/cash")
def settings_page(request: Request, _: str = Depends(require_admin)):
    settings = cash.load_settings()
    return templates.TemplateResponse(request, "cash_settings.html", {
        **_cash_context(request, settings, "settings"),
        "cfg": {"form": cash.settings_form(settings),
                "kinds": [["bill", "Bill"], ["coin", "Coin"], ["roll", "Roll"]],
                "lineTypes": [[t, cc.LINE_TYPE_LABELS[t]] for t in cc.LINE_TYPES],
                "saveUrl": "/admin/settings/cash"},
    })


@router.post("/admin/settings/cash")
async def settings_save(request: Request, _: str = Depends(require_admin)):
    body = await _json_body(request)
    new, errors = cash.settings_from_form(body, cash.load_settings())
    if errors:
        return JSONResponse({"ok": False, "errors": errors,
                             "error": "Some settings need fixing (marked in red)."},
                            status_code=400)
    cash.save_settings(new)
    audit.log("cash_settings_saved", "admin")
    return {"ok": True, "form": cash.settings_form(new)}
