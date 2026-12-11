"""
The Passes tab: membership passes (the "Family Bowl Pass"). The data and
every rule are in app/passes.py; these routes only read the form, call it
and show the result.

Who can use what:
* No login (anyone at the main PC): find a pass by number, name or phone,
  see it, record a visit (allowing a warning anyway with a typed reason),
  record a late Intercard receipt, and print the pass slip. None of these
  pages ever shows a phone number, email or postal code.
* The manager or admin password: sell a pass, renew, edit a family's
  details, cancel (with refunds) and reinstate, void a visit, and the
  Expiring soon list, the pilot report and the CSV exports (which have the
  contact details). A locked page sends whoever isn't signed in to the
  login page and back.
* The admin only: the pass settings (Admin > Settings > Pass settings).

Like the Cash tab it opens on the main PC only (routes/network.MAIN_PC_ONLY)
and gets the strict content policy (main.py). Payment is always taken in
the POS; these pages only record it, with the POS receipt number.

Forms post and then redirect back (POST-redirect-GET) with ?ok= / ?err=
for the message; a form with field errors is shown again as typed.
"""

from __future__ import annotations

import re
from datetime import date
from urllib.parse import quote, quote_plus

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import Response

from .. import audit, passes, security
from ..deps import _RedirectException, redirect, require_admin, templates

router = APIRouter()


# --- Helpers -----------------------------------------------------------------

def _role(request: Request) -> str:
    """"admin", "manager" or "" when nobody is signed in."""
    return security.session_role(request.session) or ""


def _by(request: Request) -> str:
    """Who is doing an open action, for passes.py's ``by`` (and the audit
    log): the signed-in role, or "" (logged as "kiosk")."""
    role = _role(request)
    if role:
        audit.signed_in_as.set(role)
    return role


def _login_url(request: Request, url: str = "") -> str:
    if not url:
        url = request.url.path + (f"?{request.url.query}" if request.url.query else "")
    return "/admin/login?next=" + quote(url, safe="")


# The locked actions that are only a form on the pass page: after signing
# in, go back to that page (the address a form posts to can't be opened).
_ACTION_RE = re.compile(r"^(/passes/p/[^/]+)/(?:cancel|reinstate|visits/[^/]+/void)$")


async def require_staff_passes(request: Request) -> str:
    """The manager or the admin; anyone else goes to the login page and
    comes back afterwards (async so the audit actor it sets stays set)."""
    role = security.session_role(request.session)
    if role is None:
        url = ""
        if request.method not in ("GET", "HEAD"):
            m = _ACTION_RE.match(request.url.path)
            url = m.group(1) if m else request.url.path
        raise _RedirectException(_login_url(request, url))
    audit.signed_in_as.set(role)
    return role


def _ctx(request: Request, section: str, settings=None) -> dict:
    """What every Passes page (and _passes_nav.html) needs."""
    role = _role(request)
    settings = settings or passes.load_settings()
    return {"role": role, "signed_in": bool(role), "is_admin": role == security.ADMIN,
            "section": section, "login_url": _login_url(request),
            "product_name": settings.product_name}


def _form_dict(form) -> dict:
    """A posted form as a plain dict of text (the last value of each field),
    to show the form again as it was typed."""
    return {k: (v if isinstance(v, str) else "") for k, v in form.items()}


def _text(form, key: str) -> str:
    value = form.get(key)
    return value if isinstance(value, str) else ""


def _missing(request: Request, number: str):
    return templates.TemplateResponse(request, "passes_missing.html", {
        **_ctx(request, "home"), "number": (number or "").strip()[:20]}, status_code=404)


def _back(p, ok: str = "", err: str = "", extra: str = ""):
    """Back to the pass page with a message."""
    q = f"ok={quote_plus(ok)}" if ok else f"err={quote_plus(err)}"
    return redirect(f"{passes.pass_url(p)}?{q}{extra}")


def _plural(n: int, word: str) -> str:
    return f"{n} {word}{'' if n == 1 else 's'}"


# --- Home and search (open) --------------------------------------------------

@router.get("/passes")
def home(request: Request, ok: str | None = None, err: str | None = None):
    settings = passes.load_settings()
    return templates.TemplateResponse(request, "passes_home.html", {
        **_ctx(request, "home", settings), "v": passes.home_view(),
        "example": passes.format_number(settings.number_prefix, 12),
        "ok": ok, "err": err,
    })


@router.get("/passes/search")
def search_page(request: Request, q: str = ""):
    """Results without contact details; one pass found by its number goes
    straight to that pass (see passes.search for when). Part of a phone
    number finds a pass only for the signed-in manager or admin; anyone
    else needs the whole number or its last 7 digits."""
    signed_in = bool(_role(request))
    found = passes.search(q, signed_in=signed_in)
    if not found["query"]:
        return redirect("/passes")
    if found["exact"]:
        return redirect(passes.pass_url(found["exact"]))
    settings = passes.load_settings()
    return templates.TemplateResponse(request, "passes_search.html", {
        **_ctx(request, "home", settings), "found": found,
        "example": passes.format_number(settings.number_prefix, 12),
    })


# --- One pass (open) ---------------------------------------------------------

@router.get("/passes/p/{number}")
def pass_page(request: Request, number: str, ok: str | None = None, err: str | None = None,
              sold: str = ""):
    try:
        p = passes.get_pass(number)
    except passes.NotFound:
        return _missing(request, number)
    signed_in = bool(_role(request))
    return templates.TemplateResponse(request, "passes_pass.html", {
        **_ctx(request, "home"), "v": passes.pass_view(p, signed_in=signed_in),
        "sold": bool(sold), "ok": ok, "err": err,
    })


def _redeem_response(request: Request, p, form: dict, result=None, status: int = 200):
    """The Record a visit form: fresh, or shown again after a post that
    didn't record (field errors, or warnings to allow anyway)."""
    r = passes.redeem_view(p, now=passes.now_local())
    return templates.TemplateResponse(request, "passes_redeem.html", {
        **_ctx(request, "home"), "r": r, "url": passes.pass_url(p),
        "today_text": passes.long_date(passes.today()),
        "form": form, "errors": result.errors if result else {},
        "warnings": result.warnings if result else r["warnings"],
        "bonus": result.bonus if result else r["bonus"],
        "note": (result.note if result else "") or r["bonus_note"],
    }, status_code=status)


@router.get("/passes/p/{number}/redeem")
def redeem_page(request: Request, number: str):
    try:
        p = passes.get_pass(number)
    except passes.NotFound:
        return _missing(request, number)
    return _redeem_response(request, p, {})


@router.post("/passes/p/{number}/redeem")
async def redeem_post(request: Request, number: str):
    form = await request.form()
    try:
        p = passes.get_pass(number)
    except passes.NotFound:
        return _missing(request, number)
    try:
        result = passes.redeem(p.number, form, by=_by(request), now=passes.now_local())
    except passes.VisitBlocked as e:
        return _back(p, err=str(e))
    except passes.NotFound:
        return _missing(request, number)
    if not result.ok:
        return _redeem_response(request, p, _form_dict(form), result,
                                status=400 if result.errors else 200)
    v = result.visit
    settings = passes.load_settings()
    msg = [f"Visit {v.number} of {settings.visits_per_period} recorded for {v.adult_name}."]
    if v.extra_bowlers:
        msg.append(f"{_plural(v.extra_bowlers, 'extra bowler')}: {passes.money(v.extra_charge)} "
                   "before HST, taken in the POS.")
    if v.credits and v.credits_pending:
        msg.append(f"{v.credits} credits still to load: record the Intercard receipt on this page.")
    elif v.credits:
        msg.append(f"{v.credits} arcade credits loaded (Intercard receipt {v.intercard_receipt}).")
    if result.note:
        msg.append(result.note)
    return _back(p, ok=" ".join(msg))


@router.post("/passes/p/{number}/credits")
async def credits_post(request: Request, number: str):
    """The Intercard receipt for bonus credits loaded after the visit."""
    form = await request.form()
    try:
        p = passes.get_pass(number)
    except passes.NotFound:
        return _missing(request, number)
    try:
        v = passes.record_credits(p.number, _text(form, "visit_id"),
                                  _text(form, "intercard_receipt"), by=_by(request))
    except passes.PassError as e:
        return _back(p, err=str(e))
    return _back(p, ok=f"Intercard receipt {v.intercard_receipt} recorded for the "
                       f"{v.credits} credits.")


@router.get("/passes/p/{number}/slip")
def slip_page(request: Request, number: str):
    """The printable pass slip for the family (no contact details)."""
    try:
        p = passes.get_pass(number)
    except passes.NotFound:
        return _missing(request, number)
    return templates.TemplateResponse(request, "passes_slip.html", {
        "s": passes.slip_view(p), "back": passes.pass_url(p)})


# --- Selling, renewing, editing (manager or admin) ---------------------------

def _sell_response(request: Request, form: dict, errors: dict | None = None, err: str = "",
                   status: int = 200):
    v = passes.sale_view()
    return templates.TemplateResponse(request, "passes_sell.html", {
        **_ctx(request, "new"), "v": v, "form": form, "errors": errors or {}, "err": err,
    }, status_code=status)


@router.get("/passes/new")
def sell_page(request: Request, _: str = Depends(require_staff_passes)):
    return _sell_response(request, {**passes.adults_form(None), "renewal_mode": "counter"})


@router.post("/passes/new")
async def sell_post(request: Request, role: str = Depends(require_staff_passes)):
    form = await request.form()
    try:
        p = passes.sell(passes.adults_from_form(form), _text(form, "pos_receipt"),
                        notes=_text(form, "notes"),
                        renewal_mode=_text(form, "renewal_mode") or "counter", by=role)
    except passes.FormError as e:
        return _sell_response(request, _form_dict(form), e.errors, status=400)
    except passes.PassError as e:      # sales closed, or the cap is reached
        return _sell_response(request, _form_dict(form), err=str(e), status=409)
    per = p.periods[0]
    return _back(p, ok=f"Pass {p.number} sold to {passes.names_text(p)}: "
                       f"{passes.period_text(per)}, {passes.money(per.total)} with HST.",
                 extra="&sold=1")


def _staff_pass(request: Request, number: str):
    """The pass for a locked page, or the 404 page."""
    try:
        return passes.get_pass(number), None
    except passes.NotFound:
        return None, _missing(request, number)


def _renew_response(request: Request, p, form: dict, errors: dict | None = None,
                    err: str = "", status: int = 200):
    return templates.TemplateResponse(request, "passes_renew.html", {
        **_ctx(request, "home"), "v": passes.renewal_view(p), "url": passes.pass_url(p),
        "form": form, "errors": errors or {}, "err": err,
    }, status_code=status)


@router.get("/passes/p/{number}/renew")
def renew_page(request: Request, number: str, _: str = Depends(require_staff_passes)):
    p, missing = _staff_pass(request, number)
    if missing:
        return missing
    return _renew_response(request, p, {})


@router.post("/passes/p/{number}/renew")
async def renew_post(request: Request, number: str, role: str = Depends(require_staff_passes)):
    form = await request.form()
    p, missing = _staff_pass(request, number)
    if missing:
        return missing
    try:
        per = passes.renew(p.number, _text(form, "pos_receipt"), by=role)
    except passes.FormError as e:
        return _renew_response(request, p, _form_dict(form), e.errors, status=400)
    except passes.PassError as e:      # sales closed, cap, cancelled, already renewed
        return _renew_response(request, p, _form_dict(form), err=str(e), status=409)
    return _back(p, ok=f"Renewed: the next month is {passes.period_text(per)}, "
                       f"{passes.money(per.total)} with HST.")


def _edit_response(request: Request, p, form: dict, errors: dict | None = None,
                   status: int = 200):
    v = passes.edit_view(p)
    return templates.TemplateResponse(request, "passes_edit.html", {
        **_ctx(request, "home"), "p": p, "url": passes.pass_url(p),
        "names": passes.names_text(p), "modes": v["renewal_modes"],
        "form": form or v["form"], "errors": errors or {},
    }, status_code=status)


@router.get("/passes/p/{number}/edit")
def edit_page(request: Request, number: str, _: str = Depends(require_staff_passes)):
    p, missing = _staff_pass(request, number)
    if missing:
        return missing
    return _edit_response(request, p, {})


@router.post("/passes/p/{number}/edit")
async def edit_post(request: Request, number: str, role: str = Depends(require_staff_passes)):
    form = await request.form()
    p, missing = _staff_pass(request, number)
    if missing:
        return missing
    try:
        passes.edit_pass(p.number, passes.adults_from_form(form), _text(form, "notes"),
                         _text(form, "renewal_mode") or p.renewal_mode, by=role)
    except passes.FormError as e:
        return _edit_response(request, p, _form_dict(form), e.errors, status=400)
    return _back(p, ok="The family's details are saved.")


# --- Cancel, reinstate, void (manager or admin) -------------------------------

@router.post("/passes/p/{number}/cancel")
async def cancel_post(request: Request, number: str, role: str = Depends(require_staff_passes)):
    form = await request.form()
    p, missing = _staff_pass(request, number)
    if missing:
        return missing
    refund_ids = [x for x in form.getlist("refund") if isinstance(x, str)]
    try:
        p = passes.cancel_pass(p.number, _text(form, "reason"), refund_ids, by=role)
    except passes.PassError as e:
        return _back(p, err=str(e))
    refunded = [x for x in p.periods if x.id in refund_ids]
    msg = f"Pass {p.number} is cancelled."
    if refunded:
        msg += (f" Refund {passes.money(sum(x.total for x in refunded))} with HST in the POS "
                f"({_plural(len(refunded), 'month')}).")
    return _back(p, ok=msg)


@router.post("/passes/p/{number}/reinstate")
def reinstate_post(request: Request, number: str, role: str = Depends(require_staff_passes)):
    p, missing = _staff_pass(request, number)
    if missing:
        return missing
    try:
        passes.reinstate_pass(p.number, by=role)
    except passes.PassError as e:
        return _back(p, err=str(e))
    return _back(p, ok=f"Pass {p.number} is reinstated. Months that were refunded stay refunded.")


@router.post("/passes/p/{number}/visits/{visit_id}/void")
async def void_post(request: Request, number: str, visit_id: str,
                    role: str = Depends(require_staff_passes)):
    form = await request.form()
    p, missing = _staff_pass(request, number)
    if missing:
        return missing
    try:
        v = passes.void_visit(p.number, visit_id, _text(form, "reason"), by=role)
    except passes.PassError as e:
        return _back(p, err=str(e))
    when = passes.date_text(date.fromisoformat(v.date))
    return _back(p, ok=f"The visit on {when} is voided: it no longer counts.")


# --- Expiring soon, report, exports (manager or admin) ------------------------

@router.get("/passes/expiring")
def expiring_page(request: Request, _: str = Depends(require_staff_passes)):
    return templates.TemplateResponse(request, "passes_expiring.html", {
        **_ctx(request, "expiring"), "v": passes.expiring_view(),
        "lapsed_days": passes.LAPSED_DAYS,
    })


@router.get("/passes/report")
def report_page(request: Request, _: str = Depends(require_staff_passes)):
    return templates.TemplateResponse(request, "passes_report.html", {
        **_ctx(request, "report"), "r": passes.report(), "exports": list(passes.EXPORTS),
    })


_EXPORT_NAMES = {"passes.csv": "passes", "visits.csv": "pass-visits", "billing.csv": "pass-billing"}


@router.get("/passes/export/{name}")
def export_csv(request: Request, name: str, _: str = Depends(require_staff_passes)):
    """A CSV for a spreadsheet (cells that could run as a formula are
    guarded, see passes.csv_safe). passes.csv has the contact details, so
    each download is in the audit log."""
    make = passes.EXPORTS.get(name)
    if make is None:
        raise HTTPException(404)
    d = passes.today()
    text = make(d)
    audit.log("pass_export_downloaded", "admin", file=name)
    filename = f"{_EXPORT_NAMES.get(name, 'passes')}_{d.isoformat()}.csv"
    return Response(content=text.encode("utf-8-sig"), media_type="text/csv; charset=utf-8",
                    headers={"Content-Disposition": f'attachment; filename="{filename}"',
                             "Cache-Control": "no-store"})


# --- Settings (admin) --------------------------------------------------------

# The settings page's text fields (see passes.settings_form).
_SETTING_FIELDS = ("product_name", "number_prefix", "price", "hst_rate", "visits_per_period",
                   "bowlers_included", "max_extra_bowlers", "extra_bowler_price",
                   "bonus_credits", "bonus_on_visit", "last_start", "household_cap",
                   "sales_start", "sales_end", "expiring_days")


def _settings_response(request: Request, *, typed=None, errors: dict | None = None,
                       excl_typed=None, excl_errors: dict | None = None,
                       ok: str | None = None, err: str | None = None, status: int = 200):
    """The settings page; ``typed`` (a posted settings form) is shown again
    as typed, and ``excl_typed`` the same for the add-exclusion form."""
    settings = passes.load_settings()
    form = passes.settings_form(settings)
    if typed is not None:
        form.update({k: _text(typed, k) for k in _SETTING_FIELDS})
        form["weekdays"] = [{**w, "checked": bool(_text(typed, f"weekday_{w['value']}"))}
                            for w in form["weekdays"]]
    return templates.TemplateResponse(request, "passes_settings.html", {
        **_ctx(request, "settings", settings), "f": form, "errors": errors or {},
        "xf": _form_dict(excl_typed) if excl_typed is not None else {},
        "x_errors": excl_errors or {}, "ok": ok, "err": err,
    }, status_code=status)


def _back_to_settings(ok: str = "", err: str = ""):
    q = f"ok={quote_plus(ok)}" if ok else f"err={quote_plus(err)}"
    return redirect("/admin/settings/passes?" + q)


@router.get("/admin/settings/passes")
def settings_page(request: Request, ok: str | None = None, err: str | None = None,
                  _: str = Depends(require_admin)):
    return _settings_response(request, ok=ok, err=err)


@router.post("/admin/settings/passes")
async def settings_save(request: Request, role: str = Depends(require_admin)):
    form = await request.form()
    try:
        passes.update_settings(form, by=role)
    except passes.FormError as e:
        return _settings_response(
            request, typed=form, errors=e.errors, status=400,
            err="Some settings need fixing (marked in red). Nothing was saved.")
    return _back_to_settings(ok="Pass settings saved.")


@router.post("/admin/settings/passes/exclusions")
async def exclusion_add(request: Request, role: str = Depends(require_admin)):
    form = await request.form()
    try:
        x = passes.add_exclusion(_text(form, "start"), _text(form, "end"), _text(form, "label"),
                                 by=role)
    except passes.FormError as e:
        return _settings_response(request, excl_typed=form, excl_errors=e.errors,
                                  err="The dates weren't added: check the highlighted fields.",
                                  status=400)
    dates = passes.range_text(date.fromisoformat(x.start), date.fromisoformat(x.end))
    return _back_to_settings(ok=f"Added {x.label}: {dates}.")


@router.post("/admin/settings/passes/exclusions/{exclusion_id}/remove")
def exclusion_remove(request: Request, exclusion_id: str, role: str = Depends(require_admin)):
    try:
        x = passes.remove_exclusion(exclusion_id, by=role)
    except passes.PassError as e:
        return _back_to_settings(err=str(e))
    return _back_to_settings(ok=f"Removed {x.label}.")


@router.post("/admin/settings/passes/holidays")
async def holidays_add(request: Request, role: str = Depends(require_admin)):
    form = await request.form()
    year_text = _text(form, "year").strip()
    if not re.fullmatch(r"[0-9]{4}", year_text):     # plain digits: "²".isdigit() is True
        return _back_to_settings(err="Pick a year.")
    year = int(year_text)
    try:
        added = passes.add_public_holidays(year, by=role)
    except passes.PassError as e:
        return _back_to_settings(err=str(e))
    if not added:
        return _back_to_settings(
            ok=f"All of {year}'s Ontario public holidays were already in the list.")
    return _back_to_settings(
        ok=f"Added {_plural(len(added), 'Ontario public holiday')} for {year}.")
