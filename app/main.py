"""
Application entry point.

Creates the FastAPI app, wires up sessions/static/routes, and — when run
directly — picks a port, starts uvicorn, and opens the default web browser to
the app. Also ensures the /data folder exists next to the exe.

The server always listens on this PC only (127.0.0.1, plain http) on the
first free port in PREFERRED_PORTS. With "other PCs" turned on
(app/network.py) a second listener serves the same app over HTTPS
(app/tls.py) on the network, at the fixed port saved there, so other PCs can
bookmark it.
"""

from __future__ import annotations

import asyncio
import socket
import sys
import threading
import webbrowser

import uvicorn
from fastapi import FastAPI, Request
from fastapi.staticfiles import StaticFiles
from starlette.middleware.sessions import SessionMiddleware

from . import (
    autoclose, backup, bonjour, cash_backup, datainfo, network, paths, repo, security, singleton,
    storage, tls,
)
from .api import changes as api_changes
from .api import errors as api_errors
from .api.auth import QuietSessionCookie
from .api.router import router as api_router
from .deps import _RedirectException, redirect
from .routes import admin as admin_routes
from .routes import kiosk as kiosk_routes
from .routes import schedule as schedule_routes
from .routes import schedule_setup as schedule_setup_routes
from .routes import attendance as attendance_routes
from .routes import cash as cash_routes
from .routes import network as network_routes
from .routes import passes as passes_routes

# This PC only; the port is chosen at runtime (see run()).
HOST = "127.0.0.1"
# Every network card, when other PCs are allowed (see run()).
LAN_HOST = "0.0.0.0"
PREFERRED_PORTS = [8765, 8766, 8767, 8000, 8080]

# Sign-in idle timeout: a manager or admin is signed out after this long
# without opening a page that needs the sign-in (security.use_session). The
# cookie's max_age below is only a backstop: SessionMiddleware sends the
# cookie again on every response while a session exists, and the kiosk board
# checks in every 15 seconds in the same browser, so on the main PC the
# cookie alone would never expire.
SESSION_IDLE_SECONDS = security.SESSION_IDLE_SECONDS

# The strict content policy for the tabs whose pages are open without a
# login (Cash, Passes) and their settings pages: nothing may be loaded from
# or sent anywhere but this app. (Alpine.js needs 'unsafe-eval' for its x-
# expressions.)
STRICT_CSP = ("default-src 'self'; script-src 'self' 'unsafe-inline' 'unsafe-eval'; "
              "style-src 'self' 'unsafe-inline'; img-src 'self' data:; connect-src 'self'; "
              "form-action 'self'; frame-ancestors 'none'; base-uri 'self'; object-src 'none'")
CASH_CSP = STRICT_CSP   # the name it had when only the Cash tab used it
STRICT_CSP_PATHS = ("/cash", "/admin/settings/cash", "/passes", "/admin/settings/passes")

# Pages the browser must not keep (Cache-Control: no-store): the Passes
# pages show families' phone numbers and emails to a signed-in manager at
# the shared counter PC, and a kept copy could come back with the Back
# button after the manager signs out. The schedule pages, so the Back button
# shows the schedule as it is now: a kept copy shows it from before the last
# change (a day copied since shown empty, an Undo for a change already
# undone), ready to repeat it. (A copy the browser still keeps whole, in its
# back/forward cache, is reloaded by static/js/schedule.js.)
NO_STORE_PATHS = ("/passes", "/admin/settings/passes", "/admin/schedule")


def _under(path: str, prefixes: tuple[str, ...]) -> bool:
    return any(path == p or path.startswith(p + "/") for p in prefixes)


def strict_csp_path(path: str) -> bool:
    """Whether a page gets STRICT_CSP: one of STRICT_CSP_PATHS or anything
    under it."""
    return _under(path, STRICT_CSP_PATHS)


def no_store_path(path: str) -> bool:
    """Whether a page is sent with Cache-Control: no-store (NO_STORE_PATHS
    or anything under them)."""
    return _under(path, NO_STORE_PATHS)


def create_app() -> FastAPI:
    # Make sure /data exists (next to the exe) and document its schema.
    storage.ensure_dir(paths.data_dir())
    datainfo.ensure_data_readme()

    # No API docs or schema in the app itself: the JSON API's is a file,
    # docs/apple-api/openapi.json (tools/export_api_schema.py).
    app = FastAPI(title="Employee Shift Tracker", docs_url=None, redoc_url=None, openapi_url=None)

    # Other PCs on the network must be approved first (routes/network.gate).
    # Added before SessionMiddleware so it runs inside it: the pages it shows
    # need the session.
    app.middleware("http")(network_routes.gate)

    # Signed session cookies for the admin login (secret persisted in /data).
    # The sign-in's idle logout is checked in security.session_role; max_age
    # also drops a cookie nothing has sent back for that long.
    app.add_middleware(
        SessionMiddleware,
        secret_key=security.get_session_secret(),
        max_age=SESSION_IDLE_SECONDS,
        same_site="lax",
        # This PC uses plain http (127.0.0.1); the cookie is made Secure for
        # other PCs, which use https, by SecureCookiesOverHttps below.
        https_only=False,
    )

    # Outside SessionMiddleware: keeps its cookie off most /api/ answers.
    app.add_middleware(QuietSessionCookie)

    # Serve bundled CSS/JS from /static.
    app.mount(
        "/static",
        StaticFiles(directory=str(paths.static_dir())),
        name="static",
    )

    # Convert the auth guard's redirect signal into an actual redirect response.
    @app.exception_handler(_RedirectException)
    async def _on_redirect(request: Request, exc: _RedirectException):
        return redirect(exc.url)

    # Errors under /api/ as JSON; everywhere else as before.
    api_errors.install(app)

    app.include_router(api_router)
    app.include_router(kiosk_routes.router)
    app.include_router(admin_routes.router)
    app.include_router(schedule_routes.router)
    app.include_router(schedule_setup_routes.router)
    app.include_router(attendance_routes.router)
    app.include_router(cash_routes.router)
    app.include_router(passes_routes.router)
    app.include_router(network_routes.router)

    # The Cash and Passes pages are open without a login, so they get a
    # strict content policy (STRICT_CSP); the Passes and schedule pages are
    # never kept by the browser (NO_STORE_PATHS). Scripts and styles are kept,
    # but the browser asks each time if they've changed: without that it can go
    # on using the old ones with the new pages for days after an update.
    @app.middleware("http")
    async def _strict_csp(request: Request, call_next):
        response = await call_next(request)
        path = request.scope["path"]   # what routing used (see network.gate)
        if strict_csp_path(path):
            response.headers.setdefault("Content-Security-Policy", STRICT_CSP)
        if no_store_path(path):
            response.headers.setdefault("Cache-Control", "no-store")
        elif path.startswith("/static/"):
            response.headers.setdefault("Cache-Control", "no-cache")
        return response

    # Outermost, so it sees every cookie set (the session's included).
    app.add_middleware(network_routes.SecureCookiesOverHttps)

    return app


app = create_app()


# --- Standalone launch -------------------------------------------------------

def _port_is_free(port: int, host: str = HOST) -> bool:
    """
    True if we could start a server on ``port`` right now.

    Deliberately does NOT set SO_REUSEADDR: on Windows that flag lets a bind
    "succeed" on a port another SO_REUSEADDR socket is already using, so the
    probe would wrongly report a busy port as free. Where available (Windows)
    SO_EXCLUSIVEADDRUSE is set so the bind fails if anyone holds the port at
    all. The probe socket is closed immediately (it never accepts a
    connection, so it leaves no TIME_WAIT behind).
    """
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        exclusive = getattr(socket, "SO_EXCLUSIVEADDRUSE", None)
        if exclusive is not None:
            try:
                s.setsockopt(socket.SOL_SOCKET, exclusive, 1)
            except OSError:
                pass
        try:
            s.bind((host, port))
            s.listen(1)
            return True
        except OSError:
            return False


def _find_free_port(exclude: int | None = None) -> int:
    """Return the first preferred port that is free (other than ``exclude``,
    kept for the network), else an OS-assigned one."""
    for port in PREFERRED_PORTS:
        if port != exclude and _port_is_free(port):
            return port
    # Fall back to any free ephemeral port (0 => OS assigns a free one).
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind((HOST, 0))
        return s.getsockname()[1]


def _open_browser_when_ready(url: str) -> None:
    """Open the default browser shortly after the server starts accepting."""
    def worker():
        # Give uvicorn a moment to bind before opening the tab.
        import time
        for _ in range(50):  # up to ~5s
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
                if s.connect_ex((HOST, _open_browser_when_ready.port)) == 0:
                    break
            time.sleep(0.1)
        webbrowser.open(url)

    threading.Thread(target=worker, daemon=True).start()


def run() -> None:
    if not singleton.acquire():
        print("Employee Shift Tracker is already running on this PC.")
        print("Use the browser tab / console window that's already open instead")
        print("of starting a second copy.")
        try:
            input("Press Enter to close this window...")
        except EOFError:
            pass  # stdin closed (launched without a console) — just exit
        return

    cfg = network.load()
    lan_files = _lan_certificate(cfg) if cfg.enabled else None
    lan_port = cfg.port if lan_files else None
    port = _find_free_port(exclude=lan_port)
    network.running = network.Running(port=port, lan_port=lan_port)
    url = f"http://{HOST}:{port}/"
    _open_browser_when_ready.port = port  # type: ignore[attr-defined]
    print(f"Employee Shift Tracker running at {url}")
    if lan_port:
        print("Other PCs on this network can use it at:")
        for address in tls.addresses(lan_port):
            print(f"  {address}")
        print("Each PC installs the certificate once first; see Admin > Settings > Other PCs.")
    print(f"Data folder: {paths.data_dir()}")
    print("Close this window to stop the server.")
    try:
        # Shifts edited before shifts kept their own "edited" mark.
        repo.mark_edited_from_audit()
    except Exception as exc:  # never keep the app from starting over this
        print(f"Couldn't mark earlier shift edits on the Shifts page: {exc}")
    backup.start_daily_backup_thread()
    cash_backup.backup_quietly("start")
    cash_backup.install_quit_backup()
    _open_browser_when_ready(url)
    # proxy_headers off: there's no proxy, so a client address is never
    # taken from a request header (the network gate relies on it).
    configs = [uvicorn.Config(app, host=HOST, port=port, log_level="warning", proxy_headers=False)]
    if lan_files:
        cert, key = lan_files
        configs.append(uvicorn.Config(
            app, host=LAN_HOST, port=lan_port, log_level="warning", proxy_headers=False,
            ssl_certfile=str(cert), ssl_keyfile=str(key), ssl_ciphers=tls.CIPHERS,
            lifespan="off"))   # the first server runs the app's start-up and shut-down
    _serve(configs)


def _lan_certificate(cfg: network.NetworkConfig):
    """The HTTPS certificate and key files for other PCs, or None (with a
    note in the console) when the app can't listen on the network."""
    if not _port_is_free(cfg.port, LAN_HOST):
        print(f"Port {cfg.port} is in use by another program, so other PCs can't connect.")
        print("Close that program and start the Shift Tracker again, or pick another")
        print("port in Admin > Settings > Other PCs. Running on this PC only for now.")
        print()
        return None
    try:
        return tls.ensure()
    except Exception as exc:   # never fall back to plain http on the network
        print(f"Couldn't set up the secure connection for other PCs ({exc}).")
        print("Running on this PC only for now.")
        print()
        return None


def _serve(configs: list[uvicorn.Config]) -> None:
    """Run a uvicorn server for each config in one event loop until the
    window is closed. Each server catches Ctrl+C in turn and passes it on,
    so one press stops them all. Two more things run in the same loop
    meanwhile: shifts due to be clocked out automatically are closed, and
    while other PCs can connect, the iPad and Mac app can find this one."""
    servers = [uvicorn.Server(c) for c in configs]
    configs[0].setup_event_loop()

    async def serve_all():
        # The app's held change-feed requests are answered once the servers
        # are stopping, instead of keeping them from stopping for that long.
        api_changes.closing = lambda: any(s.should_exit for s in servers)
        meanwhile = [asyncio.create_task(autoclose.run())]
        if network.running is not None and network.running.lan:
            meanwhile.append(asyncio.create_task(bonjour.run(network.running.lan_port)))
        try:
            await asyncio.gather(*(s.serve() for s in servers))
        finally:
            api_changes.closing = lambda: False
            for task in meanwhile:
                task.cancel()
            await asyncio.wait(meanwhile, timeout=5)    # Bonjour says goodbye

    asyncio.run(serve_all())


def main() -> None:
    """CLI dispatch: support `--reset-admin` for the packaged exe, else run."""
    if "--reset-admin" in sys.argv[1:]:
        from .admin_reset import reset_admin_cli
        raise SystemExit(reset_admin_cli())
    run()


if __name__ == "__main__":
    main()
