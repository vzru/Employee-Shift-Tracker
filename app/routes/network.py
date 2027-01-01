"""
Other PCs on the network (see app/network.py): the gate every request goes
through, for the web pages and the JSON API (app/api) alike, the setup page a
new PC sees (/device), and the admin's page for them (Admin > Settings >
Other PCs, at the main PC only).
"""

from __future__ import annotations

import asyncio
import weakref
from datetime import datetime
from urllib.parse import quote_plus, urlsplit

from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import JSONResponse, PlainTextResponse, Response

from .. import audit, network, security, tls
from ..api import access, bodies
from ..api.errors import (
    NO_STORE, ApiError, device_not_allowed, device_not_approved, not_found,
)
from ..deps import redirect, require_admin, templates
from ..timeutil import format_ampm, parse_iso

router = APIRouter()

# Opened only at the main PC: the Cash and Passes tabs (their counting,
# lookup and visit pages need no login), their settings, and the settings on
# this page.
MAIN_PC_ONLY = ("/cash", "/admin/settings/cash", "/passes", "/admin/settings/passes",
                "/admin/settings/network")
# All a PC that isn't approved yet may open (and only open: it can't send
# anything): the setup page, what it loads, and the certificate to install.
SETUP_PATHS = ("/device", "/device/status", "/device/certificate")
# A device without the admin permission gets a refusal here.
ADMIN_PAGES = "/admin"
SETUP_STATIC = ("/static/css/tailwind.css", "/static/js/alpine.min.js", "/static/favicon.ico")
READ_METHODS = ("GET", "HEAD")
UNSAFE_METHODS = ("POST", "PUT", "PATCH", "DELETE")
# On every page: never shown inside another site's frame, file types taken
# as sent, and no addresses of this app leaked to other sites.
HARDENING_HEADERS = {
    "X-Frame-Options": "DENY",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "same-origin",
}


# One lock per event loop (in use there's one: both listeners share it).
_save_locks: "weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Lock]" =     weakref.WeakKeyDictionary()


def _one_save_at_a_time() -> asyncio.Lock:
    """Held while a request that changes data runs: saves from different PCs
    (or tabs) run one after another, so none reads a file another is midway
    through changing and then writes back over that change."""
    loop = asyncio.get_running_loop()
    lock = _save_locks.get(loop)
    if lock is None:
        lock = _save_locks[loop] = asyncio.Lock()
    return lock


def client_ip(request: Request) -> str:
    return request.client.host if request.client else ""


def on_main_pc(request: Request) -> bool:
    return network.is_local(client_ip(request))


def main_pc_only(path: str) -> bool:
    return access.under(path, *MAIN_PC_ONLY)


def _refuse(path: str, code: str, message: str, status: int):
    """A refusal with no page to show for it: the API's error envelope under
    /api/, plain text elsewhere."""
    if access.is_api(path):
        return ApiError(status, code, message).response()
    return PlainTextResponse(message, status_code=status)


def _blocked(request: Request, title: str, message: str, approved: bool, status: int = 403,
             headers: dict | None = None):
    return templates.TemplateResponse(
        request, "network_blocked.html",
        {"title": title, "message": message, "approved": approved}, status_code=status,
        headers=headers)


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
        return _refuse(path, "bad_host",
                       "Open the Shift Tracker by this PC's name or its number address.", 400)
    # A backslash in the path can make Starlette's StaticFiles on Windows open
    # a UNC path (\\server\share), leaking this PC's Windows sign-in hash to
    # that server (GHSA-wqp7-x3pw-xc5r). No page here has one.
    if "\\" in path or "\x00" in path:
        return _refuse(path, "bad_path", "Bad address.", 400)
    if request.method in UNSAFE_METHODS and _from_another_site(request):
        return _refuse(path, "cross_site", "Blocked: that request came from another website.", 403)
    return None


async def gate(request: Request, call_next):
    """
    Every request passes here first. Requests no page sends (another site's
    name as the Host, a backslash in the path, a post from another website)
    are refused outright, wherever they come from. Requests that change
    data run one at a time (see _one_save_at_a_time). Then one from this PC
    goes straight through. Another PC must come over HTTPS, be approved (its
    key, from a header or its cookie, is on the list), can't open the
    main-PC-only pages and needs the permission for the rest; one that isn't
    approved can only look at the setup page, or ask for approval through the
    API. Turning "other PCs" off blocks them at once, even before the restart
    that stops the app listening on the network.

    Every refusal under /api/ is JSON (api/errors.py). What a request sends is
    read whole before it waits its turn to save (api/bodies.py).
    """
    # The path routing will use. Not request.url.path: Starlette before 1.0.1
    # rebuilds that from the Host header (GHSA-86qp-5c8j-p5mr).
    path = request.scope["path"]
    response = _refusal(request, path)
    if response is None:
        # No page needs part of a file, and Starlette's Range handling before
        # 0.49.1 can be made to spin (GHSA-7f5h-v6xp-fcq8).
        request.scope["headers"] = [(k, v) for k, v in request.scope["headers"] if k != b"range"]
        if access.is_api(path):
            response = await _api(request, call_next, path)
        elif request.method in UNSAFE_METHODS:
            response = await _page_save(request, call_next, path)
        else:
            response = _admit(request, path) or await _answer(request, call_next)
    for name, value in HARDENING_HEADERS.items():
        response.headers.setdefault(name, value)
    return response


async def _page_save(request: Request, call_next, path: str):
    """What a web page sends: admitted, read, then its turn to save. Checked
    again then, in case the device was removed while it waited."""
    response = _admit(request, path)
    if response is not None:
        return response
    try:
        await bodies.read_page(request, path)
    except ApiError as exc:
        return _blocked(request, "Nothing was saved", exc.message, approved=True,
                        status=exc.status, headers=exc.headers)
    async with _one_save_at_a_time():
        return _admit(request, path) or await _answer(request, call_next)


async def _api(request: Request, call_next, path: str):
    """An /api/ request: admitted, its body read, then its turn to save.
    Asking for approval doesn't wait its turn, so a device nobody has
    approved can't hold up a save (network.ask takes the data lock)."""
    response = _admit(request, path)
    if response is None and path.endswith("/"):
        response = not_found().response()   # Starlette would redirect it
    if response is None and request.method in UNSAFE_METHODS:
        try:
            await bodies.read(request, path)
        except ApiError as exc:
            response = exc.response()
        else:
            if path != access.DEVICE_REQUESTS:
                async with _one_save_at_a_time():
                    response = await _answer(request, call_next)
    if response is None:
        response = await _answer(request, call_next)
    response.headers.update(NO_STORE)
    return response


def _identify(request: Request, cfg: network.NetworkConfig) -> bool:
    """Work out which approved PC this is (request.state.device), once, for
    everything after. Its key comes from the Authorization header (the Apple
    app) or else the cookie; a header is the only identity when there is one,
    even beside a good cookie. False when the header isn't a device key."""
    state = request.state
    sent = request.headers.getlist("authorization")
    state.key_in_header = bool(sent)
    key = network.header_key(sent) if sent else request.cookies.get(network.COOKIE, "")
    if key is None:
        return False
    state.device_key = key      # the key itself: never logged, saved or sent back
    pc = network.pc_for(cfg, key)
    if pc is not None:
        state.device = network.Device(pc.id, pc.name, pc.allowed)
    return True


def _admit(request: Request, path: str):
    """The refusal for a request this device may not make, or None to go on."""
    state = request.state
    state.device, state.device_key, state.key_in_header = None, "", False
    if on_main_pc(request):
        state.device = network.MAIN_PC
        cfg = None
    # Only the network listener (always HTTPS, see main.run()) reaches
    # another PC; this holds even if that ever changed.
    elif request.scope.get("scheme") != "https":
        return _refuse(path, "https_required",
                       "Open the Shift Tracker with https:// on this PC.", 400)
    else:
        cfg = network.load()
        if cfg.enabled and not _identify(request, cfg):
            return _refuse(path, "bad_device_key", network.BAD_KEY, 400)
    if access.is_api(path):
        return _admit_api(request, path, cfg) if cfg else None
    _forget_foreign_sign_in(request)
    return _admit_page(request, path, cfg) if cfg else None


def _admit_api(request: Request, path: str, cfg: network.NetworkConfig):
    device = request.state.device
    if not cfg.enabled:
        return ApiError(403, "network_off", "The Shift Tracker isn't set up for other devices. "
                        "Turn on Other PCs at the main PC.").response()
    if device is None:
        if (request.method, path) in access.SETUP:
            return None
        return device_not_approved(cfg, request.state.device_key).response()
    if main_pc_only(path):
        return ApiError(403, "main_pc_only", "That's done on the main PC only.").response()
    missing = access.missing_permission(device.permissions, request.method, path)
    return device_not_allowed(missing).response() if missing else None


def _admit_page(request: Request, path: str, cfg: network.NetworkConfig):
    device = request.state.device
    if device is None:
        if path in SETUP_STATIC:
            return None
        if not cfg.enabled:
            return _blocked(request, "Not open to other PCs",
                            "The Shift Tracker isn't set up for other PCs. Use it on the main PC.",
                            approved=False)
        if request.method in READ_METHODS:
            return None if path in SETUP_PATHS else redirect("/device")
        return _blocked(request, "This PC isn't set up yet",
                        "Nothing was saved. Open the Shift Tracker again to set this PC up.",
                        approved=False)
    if main_pc_only(path):
        return _blocked(request, "Main PC only",
                        "The Cash and Passes tabs and the network settings open on the "
                        "main PC only.",
                        approved=True)
    if access.under(path, ADMIN_PAGES) and not device.permissions.admin:
        return _blocked(request, "Clock in and out only", network.CLOCK_ONLY, approved=True)
    return None


def _forget_foreign_sign_in(request: Request) -> None:
    """For a web page: a sign-in made on another device, or on one that may
    no longer open the admin pages, counts as signed out. (The API checks its
    own, api/auth.py: a cash-only device's sign-in counts there.)"""
    session, device = request.session, request.state.device
    if session and not (device and device.permissions.admin
                        and security.session_on(session, device.id)):
        security.logout_session(session)


async def _answer(request: Request, call_next):
    """The page or endpoint's own answer, noting the PC was used."""
    device = request.state.device
    if device is None or device is network.MAIN_PC:
        return await call_next(request)
    audit.from_pc.set(device.name)
    response = await call_next(request)
    if network.touch(device.id, client_ip(request)) and not request.state.key_in_header:
        _set_cookie(response, request.state.device_key)   # keep it from expiring
    return response


class SecureCookiesOverHttps:
    """Marks every cookie Secure on the HTTPS listener (other PCs), so a
    browser never sends it over plain http. This PC's own http://127.0.0.1
    can't keep Secure cookies, so SessionMiddleware's https_only can't simply
    be turned on."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or scope.get("scheme") != "https":
            await self.app(scope, receive, send)
            return

        async def send_secure(message):
            if message["type"] == "http.response.start":
                message = {**message, "headers": [
                    (k, _secure(v)) if k.lower() == b"set-cookie" else (k, v)
                    for k, v in message.get("headers", [])]}
            await send(message)

        await self.app(scope, receive, send_secure)


def _secure(cookie: bytes) -> bytes:
    attrs = [a.strip().lower() for a in cookie.split(b";")[1:]]
    return cookie if b"secure" in attrs else cookie + b"; Secure"


# --- A new PC: /device -------------------------------------------------------

@router.get("/device")
def device_page(request: Request):
    """The setup page a PC sees until it's approved: how to install the
    certificate, and its code for the admin to approve at the main PC."""
    if request.state.device is not None:
        return redirect("/")
    key = request.state.device_key or network.new_key()
    req = network.ask(key, client_ip(request))
    response = templates.TemplateResponse(
        request, "device.html", {"code": network.show_code(req.code)})
    if not request.state.key_in_header:
        _set_cookie(response, key)
    return response


@router.get("/device/status")
def device_status(request: Request):
    """For the setup page to notice an approval made at the main PC."""
    return JSONResponse({"approved": request.state.device is not None}, headers=NO_STORE)


@router.get("/device/certificate")
def device_certificate():
    """The main PC's certificate authority, for another PC to install (or to
    copy onto a USB stick at the main PC). It's public: it holds no key."""
    if not tls.has_ca():
        return PlainTextResponse("Turn on Other PCs at the main PC first.", status_code=404)
    return Response(tls.ca_der(), media_type="application/pkix-cert", headers={
        "Content-Disposition": f'attachment; filename="{tls.DOWNLOAD_NAME}"',
        "Cache-Control": "no-store"})


# --- The admin's page (main PC only, see MAIN_PC_ONLY) ------------------------

def _when(iso: str) -> str:
    if not iso:
        return ""
    dt: datetime = parse_iso(iso)
    return f"{dt:%b} {dt.day}, {dt.year}, {format_ampm(dt)}"


_PLATFORMS = {"ipad": "iPad", "mac": "Mac"}


def _chosen(access_: str, cash: str | None) -> network.DevicePermissions:
    """The permissions picked in a form. Without a choice it knows, the
    least: clocking in and out only."""
    if access_ not in ("kiosk", "full"):
        return network.DevicePermissions(admin=False, cash=False)
    return network.DevicePermissions(admin=access_ == "full", cash=cash is not None)


def _back(ok: str = "", err: str = ""):
    q = f"ok={quote_plus(ok)}" if ok else f"err={quote_plus(err)}"
    return redirect("/admin/settings/network?" + q)


@router.get("/admin/settings/network")
def network_page(request: Request, ok: str | None = None, err: str | None = None,
                 _: str = Depends(require_admin)):
    cfg = network.load()
    run = network.running
    listening = run is not None and run.lan
    ca, cert_err = None, ""
    if cfg.enabled:
        try:
            ca = tls.ensure_ca()
        except Exception as exc:
            cert_err = str(exc) or type(exc).__name__
    return templates.TemplateResponse(request, "admin_network.html", {
        "cfg": cfg,
        "listening": listening,
        # Saved settings the running app isn't using yet.
        "restart_needed": cfg.enabled and not (listening and run.lan_port == cfg.port),
        "addresses": tls.addresses(run.lan_port if listening else cfg.port),
        "thumbprint": tls.thumbprint(ca) if ca else "",
        "sha256": tls.sha256_fingerprint(ca) if ca else "",
        "cert_err": cert_err,
        "firewall": network.firewall_command(cfg.port),
        "mdns_firewall": network.mdns_firewall_command(),
        "requests": [{"code": r.code, "shown": network.show_code(r.code), "ip": r.ip,
                      "when": _when(r.created), "name": r.name,
                      "platform": _PLATFORMS.get(r.platform, "")}
                     for r in sorted(network.waiting(cfg), key=lambda r: r.created, reverse=True)],
        "pcs": [{"id": p.id, "name": p.name, "approved": _when(p.approved_at),
                 "seen": _when(p.last_seen), "ip": p.last_ip, "allowed": p.allowed}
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
    if run is not None and run.lan_port == port_n:
        return _back(ok="Saved.")
    return _back(ok="Saved. Close the Shift Tracker window and start it again; "
                    "then other PCs can connect.")


@router.post("/admin/settings/network/approve")
def network_approve(code: str = Form(""), name: str = Form(""),
                    access_: str = Form("", alias="access"), cash: str | None = Form(None),
                    _: str = Depends(require_admin)):
    name = network.clean_name(name)
    if not name:
        return _back(err="Give the PC a name, like Bar PC.")
    allowed = _chosen(access_, cash)
    try:
        pc = network.approve(code, name, permissions=allowed)
    except network.AlreadyApproved:
        return _back(err="That device is already approved")
    if pc is None:
        return _back(err="That code has lapsed or was already used. Open the Shift Tracker "
                         "on that PC again for a new one.")
    audit.log("network_pc_approved", "admin", name=pc.name, ip=pc.last_ip, where="at the main PC",
              permissions=allowed.model_dump())
    return _back(ok=f"{pc.name} is approved. Its page opens the Shift Tracker within a few seconds.")


@router.post("/admin/settings/network/permissions")
def network_permissions(request: Request, pc_id: str = Form(""),
                        access_: str = Form("", alias="access"), cash: str | None = Form(None),
                        _: str = Depends(require_admin)):
    """Change what an approved device may do, without approving it again."""
    if not on_main_pc(request):     # MAIN_PC_ONLY says so too
        return _blocked(request, "Main PC only", "The network settings open on the main PC only.",
                        approved=True)
    new = _chosen(access_, cash)
    changed = network.set_permissions(pc_id, new)
    if changed is None:
        return _back(err="That PC was removed.")
    pc, old = changed
    if old != new:
        audit.log("network_pc_permissions_changed", "admin", name=pc.name,
                  old=old.model_dump(), new=new.model_dump())
    return _back(ok=f"{pc.name}'s permissions are saved.")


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
