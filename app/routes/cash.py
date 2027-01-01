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

from .. import audit, cash, cash_backup, cash_calc as cc, cash_sheets, paths, security
from ..cash_models import USED_DEPOSIT, TenderEntry, TerminalAmount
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


def records_on(request: Request) -> None:
    """For everything that saves sheets or reads saved ones. While records
    are off (the Cash tab is only a calculator), a page goes to the count
    calculator and a write is refused."""
    if cash.load_settings().keep_records:
        return
    if request.method == "GET":
        raise _RedirectException("/cash/count")
    raise HTTPException(409, cash_sheets.CALC_ONLY_MESSAGE)


def _parse_date(text: Optional[str], default: Optional[date]) -> Optional[date]:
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


def _tabs(tabs: list[dict], d: date, kind: str) -> list[dict]:
    """The drawer tabs across the top of a float or count page."""
    return [{**t, "url": f"/cash/{kind}?date={d.isoformat()}&drawer={quote_plus(t['id'])}"}
            for t in tabs]


def _steps(steps: dict, d: date, drawer_id: str) -> dict:
    """The drawer's counts for the day, in order, each with its page."""
    base = f"date={d.isoformat()}&drawer={quote_plus(drawer_id)}"
    items = [{**it, "url": (f"/cash/count?{base}" if it["id"] == "count"
                            else f"/cash/shift?{base}&id={quote_plus(it['id'])}")}
             for it in steps["items"]]
    return {**steps, "items": items, "date": d.isoformat(), "drawer": drawer_id}


def _missing(request: Request, ctx: dict, what: str, d: date):
    return templates.TemplateResponse(request, "cash_missing.html", {
        **ctx, "what": what, "message": cash_sheets.missing_message(what, d)}, status_code=404)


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

@router.get("/cash/float", dependencies=[Depends(records_on)])
def float_page(request: Request, drawer: str = ""):
    settings = cash.load_settings()
    d = _parse_date(request.query_params.get("date"), cash.business_today(settings) + timedelta(days=1))
    page = cash_sheets.float_page(settings, d, drawer)
    ctx = _cash_context(request, settings, "float")
    if page is None:
        return _missing(request, ctx, "float sheet", d)
    snap = page.sheet.snapshot
    return templates.TemplateResponse(request, "cash_float.html", {
        **ctx, "d": d, "label": cash.long_date(d), "drawer_id": page.drawer_id,
        "drawer_name": page.drawer_name, "tabs": _tabs(page.tabs, d, "float"), "saved": page.saved,
        "groups": cash.denomination_groups(snap.denominations),
        "cfg": {
            "date": d.isoformat(), "drawer": page.drawer_id, "rev": page.sheet.rev,
            "form": page.form, "view": page.view, "mix": page.mix,
            "saveUrl": "/cash/float/save", "moveUrl": "/cash/float/move",
            "pageUrl": "/cash/float", "loginUrl": ctx["login_url"],
        },
        "has_mix": bool(snap.default_mix), "names": cash.name_suggestions(),
        "updated_at": page.updated_at,
    })


@router.post("/cash/float/save", dependencies=[Depends(records_on)])
async def float_save(request: Request):
    body = await _json_body(request)
    d = _body_date(body)
    if d is None:
        return _error("Choose a business date.")
    try:
        saved = cash_sheets.save_float(
            d, str(body.get("drawer") or ""),
            body.get("form") if isinstance(body.get("form"), dict) else {}, _rev(body))
    except cash.Conflict as e:
        return _error(str(e), 409, conflict=True)
    except cash.CashError as e:
        return _error(str(e))
    return {"ok": True, **saved}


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

@router.get("/cash/count")
def count_page(request: Request, drawer: str = "", err: str | None = None):
    settings = cash.load_settings()
    d = _parse_date(request.query_params.get("date"), cash.business_today(settings))
    if not settings.keep_records:
        return _calc_page(request, settings, d, drawer)
    page = cash_sheets.count_page(settings, d, drawer)
    ctx = _cash_context(request, settings, "count")
    if page is None:
        return _missing(request, ctx, "count sheet", d)
    sheet, did = page.sheet, page.drawer_id
    snap = sheet.snapshot
    return templates.TemplateResponse(request, "cash_count.html", {
        **ctx, "d": d, "label": cash.long_date(d), "drawer_id": did,
        "drawer_name": page.drawer_name, "tabs": _tabs(page.tabs, d, "count"),
        "steps": _steps(page.steps, d, did), "can_move": page.can_move, "err": err,
        "saved": page.saved, "sheet": sheet, "final": page.final, "status": page.status_label,
        "groups": cash.denomination_groups(snap.denominations),
        "categories": snap.categories, "tenders": snap.tenders,
        "card_tenders": {t.id: cash.card_tenders(t, snap) for t in snap.tenders},
        "row_choices": {t.id: cash.row_choices(t, snap) for t in snap.tenders},
        "line_types": [(t, cc.LINE_TYPE_LABELS[t]) for t in cc.LINE_TYPES],
        "names": cash.name_suggestions(), "log": cash_sheets.log_rows(sheet),
        "pos_net_note": snap.pos_cash_net_of_paid_outs,
        "cfg": {
            "date": d.isoformat(), "drawer": did, "rev": sheet.rev,
            "final": page.final, "form": page.form, "view": page.view,
            "categories": [{"id": c.id, "name": c.name, "type": c.type} for c in snap.categories],
            "lineTypes": {t: cc.LINE_TYPE_LABELS[t] for t in cc.LINE_TYPES},
            "saveUrl": "/cash/count/save", "finalizeUrl": "/cash/count/finalize",
            "reopenUrl": "/cash/count/reopen", "moveUrl": "/cash/count/move",
            "pageUrl": "/cash/count", "loginUrl": ctx["login_url"],
            "signedIn": bool(_role(request)),
            **_limits_cfg(page.limits),
        },
    })


def _limits_cfg(limits: dict) -> dict:
    """cash_sheets.limits under the names the page's script uses."""
    return {
        "maxCashiers": limits["max_cashiers"], "defaultFloat": limits["default_float"],
        "perTerminal": limits["per_terminal"], "maxTerminals": limits["max_terminals"],
        "maxPos": limits["max_pos"], "baseTerminals": limits["base_terminals"],
    }


def _calc_page(request: Request, settings, d: date, drawer: str):
    """The count page as a calculator: always a blank sheet from the
    current settings, worked out as it's typed and never saved."""
    ctx = _cash_context(request, settings, "count")
    page = cash_sheets.calc_page(settings, d, drawer)
    if page is None:
        return _missing(request, ctx, "count sheet", d)
    sheet, did = page.sheet, page.drawer_id
    snap = sheet.snapshot
    return templates.TemplateResponse(request, "cash_count.html", {
        **ctx, "d": d, "label": cash.long_date(d), "drawer_id": did,
        "drawer_name": page.drawer_name, "tabs": _tabs(page.tabs, d, "count"), "steps": page.steps,
        "can_move": page.can_move, "err": None, "saved": page.saved, "sheet": sheet,
        "final": page.final, "status": "",
        "groups": cash.denomination_groups(snap.denominations),
        "categories": snap.categories, "tenders": snap.tenders,
        "card_tenders": {t.id: cash.card_tenders(t, snap) for t in snap.tenders},
        "row_choices": {t.id: cash.row_choices(t, snap) for t in snap.tenders},
        "line_types": [(t, cc.LINE_TYPE_LABELS[t]) for t in cc.LINE_TYPES],
        "names": [], "log": [],
        "cfg": {
            "date": d.isoformat(), "drawer": did, "rev": 0, "final": False, "calcOnly": True,
            "form": page.form, "view": page.view,
            "categories": [{"id": c.id, "name": c.name, "type": c.type} for c in snap.categories],
            "lineTypes": {t: cc.LINE_TYPE_LABELS[t] for t in cc.LINE_TYPES},
            "saveUrl": "/cash/count/calc", "pageUrl": "/cash/count",
            # Its deposits for another day are only the ones paid by card.
            "paidBy": {t.id: cards[0].id for t in snap.tenders
                       if (cards := cash.card_tenders(t, snap))},
            "loginUrl": ctx["login_url"], "signedIn": bool(_role(request)),
            **_limits_cfg(page.limits),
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
        return {"ok": True, **cash_sheets.calculate(d, str(body.get("drawer") or ""), form)}
    except cash.CashError as e:
        return _error(str(e))


async def _count_write(request: Request, finalize: bool):
    body = await _json_body(request)
    d = _body_date(body)
    if d is None:
        return _error("Choose a business date.")
    form = body.get("form") if isinstance(body.get("form"), dict) else {}
    try:
        return {"ok": True, **cash_sheets.save_count(
            d, str(body.get("drawer") or ""), form, _rev(body), _role(request), finalize)}
    except cash.Conflict as e:
        return _error(str(e), 409, conflict=True)
    except cash.Locked as e:
        return _error(str(e), 409, locked=True)
    except cash.CashError as e:
        return _error(str(e))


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
    page = cash_sheets.count_page(settings, d, drawer)
    if page is None or not page.saved:
        return redirect(f"/cash/count?date={d.isoformat()}&drawer={quote_plus(drawer)}")
    did, name, sheet, view = page.drawer_id, page.drawer_name, page.sheet, page.view
    snap = sheet.snapshot
    cats = {c.id: c for c in snap.categories}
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
        "log": cash_sheets.log_rows(sheet), "back": f"/cash/count?date={d.isoformat()}&drawer={quote_plus(did)}",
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
    page = cash_sheets.shift_page(settings, d, drawer, id)
    if page is None:
        return redirect(f"/cash/count?date={d.isoformat()}&drawer={quote_plus(drawer)}")
    sh = page.shift
    snap = sh.snapshot
    ctx = _cash_context(request, settings, "count")
    return templates.TemplateResponse(request, "cash_shift.html", {
        **ctx, "d": d, "label": cash.long_date(d), "drawer_id": drawer,
        "drawer_name": snap.drawer_name, "tabs": _tabs(page.tabs, d, "count"),
        "steps": _steps(page.steps, d, drawer), "can_move": False,
        "shift": sh, "first": page.first, "prev": None if page.first else page.shifts[page.i - 1],
        "final": page.final, "status": cash.shift_status(sh),
        "groups": cash.denomination_groups(snap.denominations),
        "categories": snap.categories,
        "line_types": [(t, cc.LINE_TYPE_LABELS[t]) for t in cc.LINE_TYPES],
        "names": cash.name_suggestions(), "log": cash_sheets.log_rows(sh),
        "can_delete": page.can_delete,
        "cfg": {
            "date": d.isoformat(), "drawer": drawer, "id": sh.id, "rev": sh.rev,
            "final": page.final, "form": page.form, "view": page.view,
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
    try:
        return {"ok": True, **cash_sheets.save_shift(
            d, str(body.get("drawer") or ""), str(body.get("id") or ""), form, _rev(body),
            _role(request), finalize)}
    except cash.Conflict as e:
        return _error(str(e), 409, conflict=True)
    except cash.Locked as e:
        return _error(str(e), 409, locked=True)
    except cash.CashError as e:
        return _error(str(e))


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
    asked = request.query_params
    return cash_sheets.history_filters(
        settings, _parse_date(asked.get("start"), None), _parse_date(asked.get("end"), None),
        asked.get("drawer", ""), asked.get("kind", ""))


@router.get("/cash/history", dependencies=[Depends(records_on)])
def history_page(request: Request, _: str = Depends(require_staff_cash)):
    settings = cash.load_settings()
    f = _history_filters(request, settings)
    rows = cash_sheets.history(f)
    query = (f"start={f['start'].isoformat()}&end={f['end'].isoformat()}"
             f"&drawer={quote_plus(f['drawer'])}&kind={f['kind']}")
    return templates.TemplateResponse(request, "cash_history.html", {
        **_cash_context(request, settings, "history"), **f, "rows": rows,
        "drawers": cash.all_drawer_options(settings), "query": query,
        "fmt": cc.format_cad, "signed": cash.signed,
    })


@router.get("/cash/history.csv", dependencies=[Depends(records_on)])
def history_csv(request: Request, _: str = Depends(require_staff_cash)):
    name, content = cash_sheets.history_file(_history_filters(request, cash.load_settings()))
    return Response(content=content,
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
    new, errors = cash_sheets.save_settings(body, cash.load_settings())
    if errors:
        return JSONResponse({"ok": False, "errors": errors,
                             "error": "Some settings need fixing (marked in red)."},
                            status_code=400)
    return {"ok": True, "form": cash.settings_form(new)}
