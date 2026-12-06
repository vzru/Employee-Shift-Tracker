"""
Other PCs on the network (see app/network.py): the gate every request goes
through, the setup page a new PC sees (/device), and the admin's page for
them (Admin > Settings > Other PCs, at the main PC only).
"""

from __future__ import annotations

from datetime import datetime
from urllib.parse import quote_plus, urlsplit

from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import JSONResponse, PlainTextResponse

from .. import audit, network, security
from ..deps import redirect, require_admin, templates
from ..timeutil import format_ampm, parse_iso

router = APIRouter()

# Opened only at the main PC: the Cash tab (its counting pages need no login)
# and the settings on this page.
MAIN_PC_ONLY = ("/cash", "/admin/settings/cash", "/admin/settings/network")
# All a PC that isn't approved yet may open: the setup page and what it loads.
SETUP_PATHS = ("/device", "/device/approve", "/device/status")
SETUP_STATIC = ("/static/css/tailwind.css", "/static/js/alpine.min.js", "/static/favicon.ico")
# The approval form is two short fields; anything bigger from a PC that isn't
# approved is refused before it's parsed (the form parsers' own limits have
# had denial-of-service bugs).
SETUP_FORM_MAX_BYTES = 2048
UNSAFE_METHODS = ("POST", "PUT", "PATCH", "DELETE")
# On every page: never shown inside another site's frame, file types taken
# as sent, and no addresses of this app leaked to other sites.
HARDENING_HEADERS = {
    "X-Frame-Options": "DENY",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "same-origin",
}


def client_ip(request: Request) -> str:
    return request.client.host if request.client else ""


def on_main_pc(request: Request) -> bool:
    return network.is_local(client_ip(request))


def main_pc_only(path: str) -> bool:
    return any(path == p or path.startswith(p + "/") for p in MAIN_PC_ONLY)


def _blocked(request: Request, title: str, message: str, approved: bool):
    return templates.TemplateResponse(
        request, "network_blocked.html",
        {"title": title, "message": message, "approved": approved}, status_code=403)


def _set_cookie(response, key: str) -> None:
    response.set_cookie(network.COOKIE, key, max_age=network.COOKIE_MAX_AGE,
                        httponly=True, samesite="lax", path="/")


def _from_another_site(request: Request) -> bool:
    """A form or JSON post sent by some other website open in the browser
    (cross-site request forgery). Browsers say where a request came from in
    Sec-Fetch-Site, or (older ones) Origin; a request with neither isn't from
    a web page and is let through."""
    site = request.headers.get("sec-fetch-site")
    if site is not None:
        return site not in ("same-origin", "none")
    origin = request.headers.get("origin")
    if origin is None:
        return False
    return urlsplit(origin).netloc.lower() != request.headers.get("host", "").lower()


def _refusal(request: Request, path: str):
    """A plain refusal for a request no page of this app ever sends, else None."""
    if not network.host_ok(request.headers.get("host")):
        return PlainTextResponse(
            "Open the Shift Tracker by this PC's name or its number address.", status_code=400)
    # A backslash in the path can make Starlette's StaticFiles on Windows open
    # a UNC path (\\server\share), leaking this PC's Windows sign-in hash to
    # that server (GHSA-wqp7-x3pw-xc5r). No page here has one.
    if "\\" in path or "\x00" in path:
        return PlainTextResponse("Bad address.", status_code=400)
    if request.method in UNSAFE_METHODS and _from_another_site(request):
        return PlainTextResponse("Blocked: that request came from another website.",
                                 status_code=403)
    return None


def _setup_form_refusal(request: Request):
    """The approval form from a PC that isn't approved: small and plain only."""
    try:
        length = int(request.headers.get("content-length", ""))
    except ValueError:
        length = -1
    kind = request.headers.get("content-type", "").split(";")[0].strip().lower()
    if not 0 <= length <= SETUP_FORM_MAX_BYTES or kind != "application/x-www-form-urlencoded":
        return PlainTextResponse("Bad request.", status_code=400)
    return None


async def gate(request: Request, call_next):
    """
    Every request passes here first. Requests no page sends (another site's
    name as the Host, a backslash in the path, a post from another website)
    are refused outright, wherever they come from. Then one from this PC
    goes straight through. Another PC must be approved (its cookie's key is
    on the list) and can't open the main-PC-only pages; one that isn't
    approved only gets the setup page. Turning "other PCs" off blocks them at
    once, even before the restart that stops the app listening on the network.
    """
    # The path routing will use. Not request.url.path: Starlette before 1.0.1
    # rebuilds that from the Host header (GHSA-86qp-5c8j-p5mr).
    path = request.scope["path"]
    response = _refusal(request, path)
    if response is None:
        # No page needs part of a file, and Starlette's Range handling before
        # 0.49.1 can be made to spin (GHSA-7f5h-v6xp-fcq8).
        request.scope["headers"] = [(k, v) for k, v in request.scope["headers"] if k != b"range"]
        response = await _route(request, call_next, path)
    for name, value in HARDENING_HEADERS.items():
        response.headers.setdefault(name, value)
    return response


async def _route(request: Request, call_next, path: str):
    ip = client_ip(request)
    if network.is_local(ip):
        return await call_next(request)
    cfg = network.load()
    pc = network.pc_for(cfg, request.cookies.get(network.COOKIE, "")) if cfg.enabled else None
    if pc is None:
        if path in SETUP_STATIC:
            return await call_next(request)
        if not cfg.enabled:
            return _blocked(request, "Not open to other PCs",
                            "The Shift Tracker isn't set up for other PCs. Use it on the main PC.",
                            approved=False)
        if path in SETUP_PATHS:
            if request.method in UNSAFE_METHODS:
                refused = _setup_form_refusal(request)
                if refused is not None:
                    return refused
            return await call_next(request)
        if request.method in ("GET", "HEAD"):
            return redirect("/device")
        return _blocked(request, "This PC isn't set up yet",
                        "Nothing was saved. Open the Shift Tracker again to set this PC up.",
                        approved=False)
    if main_pc_only(path):
        return _blocked(request, "Main PC only",
                        "The Cash tab and the network settings open on the main PC only.",
                        approved=True)
    audit.from_pc.set(pc.name)
    response = await call_next(request)
    if network.touch(pc.id, ip):
        _set_cookie(response, request.cookies[network.COOKIE])   # keep it from expiring
    return response


# --- A new PC: /device -------------------------------------------------------

@router.get("/device")
def device_page(request: Request, err: str | None = None):
    """The setup page a PC sees until it's approved: its code, and a form
    for the admin to approve it right there."""
    if on_main_pc(request):
        return redirect("/")
    key = request.cookies.get(network.COOKIE, "")
    if network.pc_for(network.load(), key):
        return redirect("/")
    key = key or network.new_key()
    req = network.ask(key, client_ip(request))
    response = templates.TemplateResponse(
        request, "device.html",
        {"code": network.show_code(req.code), "err": err,
         "admin_set": security.is_admin_configured()})
    _set_cookie(response, key)
    return response


@router.post("/device/approve")
def device_approve(request: Request, name: str = Form(""), password: str = Form("")):
    """The admin approves this PC by typing the admin password on it."""
    if on_main_pc(request):
        return redirect("/")
    ip = client_ip(request)
    key = request.cookies.get(network.COOKIE, "")
    cfg = network.load()
    if network.pc_for(cfg, key):
        return redirect("/")
    req = network.request_for(cfg, key)
    if req is None:
        return redirect("/device")
    wait = security.wait_seconds(ip)
    if wait:
        return redirect("/device?err=" + quote_plus(security.wait_message(wait)))
    name = network.clean_name(name)
    if not name:
        return redirect("/device?err=" + quote_plus("Give this PC a name, like Bar PC."))
    if not security.check_admin_password(password):
        security.note_failure(ip)
        audit.log("wrong_password", "kiosk", ip=ip, signing_in_as="approve this PC")
        return redirect("/device?err=Incorrect+admin+password")
    security.clear_failures(ip)
    pc = network.approve(req.code, name, ip)
    if pc is None:
        return redirect("/device")
    audit.log("network_pc_approved", "admin", name=pc.name, ip=ip, where="on that PC")
    return redirect("/?ok=" + quote_plus(f"This PC is set up as “{pc.name}”."))


@router.get("/device/status")
def device_status(request: Request):
    """For the setup page to notice an approval made at the main PC."""
    approved = on_main_pc(request) or network.pc_for(
        network.load(), request.cookies.get(network.COOKIE, "")) is not None
    return JSONResponse({"approved": approved}, headers={"Cache-Control": "no-store"})


# --- The admin's page (main PC only, see MAIN_PC_ONLY) ------------------------

def _when(iso: str) -> str:
    if not iso:
        return ""
    dt: datetime = parse_iso(iso)
    return f"{dt:%b} {dt.day}, {dt.year}, {format_ampm(dt)}"


def _back(ok: str = "", err: str = ""):
    q = f"ok={quote_plus(ok)}" if ok else f"err={quote_plus(err)}"
    return redirect("/admin/settings/network?" + q)


@router.get("/admin/settings/network")
def network_page(request: Request, ok: str | None = None, err: str | None = None,
                 _: str = Depends(require_admin)):
    cfg = network.load()
    run = network.running
    listening = run is not None and run.lan
    return templates.TemplateResponse(request, "admin_network.html", {
        "cfg": cfg,
        "listening": listening,
        "listening_port": run.port if listening else None,
        # Saved settings the running app isn't using yet.
        "restart_needed": cfg.enabled and not (listening and run.port == cfg.port),
        "addresses": network.addresses(run.port if listening else cfg.port),
        "firewall": network.firewall_command(cfg.port),
        "requests": [{"code": r.code, "shown": network.show_code(r.code), "ip": r.ip,
                      "when": _when(r.created)}
                     for r in sorted(network.waiting(cfg), key=lambda r: r.created, reverse=True)],
        "pcs": [{"id": p.id, "name": p.name, "approved": _when(p.approved_at),
                 "seen": _when(p.last_seen), "ip": p.last_ip}
                for p in sorted(cfg.pcs, key=lambda p: p.name.casefold())],
        "default_port": network.DEFAULT_PORT,
        "ok": ok, "err": err,
    })


@router.post("/admin/settings/network")
def network_save(enabled: str | None = Form(None), port: str = Form(""),
                 _: str = Depends(require_admin)):
    try:
        port_n = int(port.strip())
    except ValueError:
        port_n = 0
    if not 1024 <= port_n <= 65535:
        return _back(err=f"Port: a number from 1024 to 65535 ({network.DEFAULT_PORT} unless "
                         "another program uses it).")
    was_on = network.load().enabled
    on = enabled is not None
    network.set_access(on, port_n)
    audit.log("network_settings_saved", "admin", enabled=on, port=port_n)
    run = network.running
    if not on:
        return _back(ok="Turned off: other PCs are blocked from now on." if was_on else "Saved.")
    if run is not None and run.lan and run.port == port_n:
        return _back(ok="Saved.")
    return _back(ok="Saved. Close the Shift Tracker window and start it again; "
                    "then other PCs can connect.")


@router.post("/admin/settings/network/approve")
def network_approve(code: str = Form(""), name: str = Form(""),
                    _: str = Depends(require_admin)):
    name = network.clean_name(name)
    if not name:
        return _back(err="Give the PC a name, like Bar PC.")
    pc = network.approve(code, name)
    if pc is None:
        return _back(err="That code has lapsed or was already used. Open the Shift Tracker "
                         "on that PC again for a new one.")
    audit.log("network_pc_approved", "admin", name=pc.name, ip=pc.last_ip, where="at the main PC")
    return _back(ok=f"{pc.name} is approved. Its page opens the Shift Tracker within a few seconds.")


@router.post("/admin/settings/network/dismiss")
def network_dismiss(code: str = Form(""), _: str = Depends(require_admin)):
    network.dismiss(code)
    return _back(ok="Request removed.")


@router.post("/admin/settings/network/remove")
def network_remove(pc_id: str = Form(""), _: str = Depends(require_admin)):
    gone = network.remove(pc_id)
    if gone is None:
        return _back(err="That PC was already removed.")
    audit.log("network_pc_removed", "admin", name=gone.name)
    return _back(ok=f"{gone.name} is removed. It has to be approved again to use the Shift Tracker.")
