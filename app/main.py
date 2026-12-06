"""
Application entry point.

Creates the FastAPI app, wires up sessions/static/routes, and — when run
directly — picks a port, starts uvicorn, and opens the default web browser to
the app. Also ensures the /data folder exists next to the exe.

By default the server listens on this PC only (127.0.0.1) on the first free
port in PREFERRED_PORTS. With "other PCs" turned on (app/network.py) it
listens on the network at the fixed port saved there, so other PCs can
bookmark it.
"""

from __future__ import annotations

import socket
import sys
import threading
import webbrowser

import uvicorn
from fastapi import FastAPI, Request
from fastapi.staticfiles import StaticFiles
from starlette.middleware.sessions import SessionMiddleware

from . import backup, cash_backup, datainfo, network, paths, security, singleton, storage
from .deps import _RedirectException, redirect
from .routes import admin as admin_routes
from .routes import kiosk as kiosk_routes
from .routes import schedule as schedule_routes
from .routes import schedule_setup as schedule_setup_routes
from .routes import attendance as attendance_routes
from .routes import cash as cash_routes
from .routes import network as network_routes

# This PC only; the port is chosen at runtime (see run()).
HOST = "127.0.0.1"
# Every network card, when other PCs are allowed (see run()).
LAN_HOST = "0.0.0.0"
PREFERRED_PORTS = [8765, 8766, 8767, 8000, 8080]

# Admin session idle timeout. SessionMiddleware re-stamps the signed cookie on
# every response that carries session data, so max_age acts as a SLIDING idle
# window: the admin is logged out only after this many seconds with no request
# from their browser. The kiosk has no session, so it's unaffected.
SESSION_IDLE_SECONDS = 30 * 60

CASH_CSP = ("default-src 'self'; script-src 'self' 'unsafe-inline' 'unsafe-eval'; "
            "style-src 'self' 'unsafe-inline'; img-src 'self' data:; connect-src 'self'; "
            "form-action 'self'; frame-ancestors 'none'; base-uri 'self'; object-src 'none'")


def create_app() -> FastAPI:
    # Make sure /data exists (next to the exe) and document its schema.
    storage.ensure_dir(paths.data_dir())
    datainfo.ensure_data_readme()

    # No API docs or schema: nothing here is meant to be called but the pages.
    app = FastAPI(title="Employee Shift Tracker", docs_url=None, redoc_url=None, openapi_url=None)

    # Other PCs on the network must be approved first (routes/network.gate).
    # Added before SessionMiddleware so it runs inside it: the pages it shows
    # need the session.
    app.middleware("http")(network_routes.gate)

    # Signed session cookies for the admin login (secret persisted in /data).
    # max_age gives a 30-minute idle logout (see SESSION_IDLE_SECONDS).
    app.add_middleware(
        SessionMiddleware,
        secret_key=security.get_session_secret(),
        max_age=SESSION_IDLE_SECONDS,
        same_site="lax",
        https_only=False,  # plain http, on this PC and the local network
    )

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

    app.include_router(kiosk_routes.router)
    app.include_router(admin_routes.router)
    app.include_router(schedule_routes.router)
    app.include_router(schedule_setup_routes.router)
    app.include_router(attendance_routes.router)
    app.include_router(cash_routes.router)
    app.include_router(network_routes.router)

    # The Cash pages are open without a login, so they get a strict
    # content policy: nothing may be loaded from or sent anywhere but this
    # app. (Alpine.js needs 'unsafe-eval' for its x- expressions.)
    @app.middleware("http")
    async def _cash_csp(request: Request, call_next):
        response = await call_next(request)
        path = request.scope["path"]   # what routing used (see network.gate)
        if path == "/cash" or path.startswith(("/cash/", "/admin/settings/cash")):
            response.headers.setdefault("Content-Security-Policy", CASH_CSP)
        return response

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


def _find_free_port() -> int:
    """Return the first preferred port that is free, else an OS-assigned one."""
    for port in PREFERRED_PORTS:
        if _port_is_free(port):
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

    host, port = HOST, None
    cfg = network.load()
    if cfg.enabled:
        if _port_is_free(cfg.port, LAN_HOST):
            host, port = LAN_HOST, cfg.port
        else:
            print(f"Port {cfg.port} is in use by another program, so other PCs can't connect.")
            print("Close that program and start the Shift Tracker again, or pick another")
            print("port in Admin > Settings > Other PCs. Running on this PC only for now.")
            print()
    if port is None:
        port = _find_free_port()
    network.running = network.Running(lan=host == LAN_HOST, port=port)
    url = f"http://{HOST}:{port}/"
    _open_browser_when_ready.port = port  # type: ignore[attr-defined]
    print(f"Employee Shift Tracker running at {url}")
    if network.running.lan:
        print("Other PCs on this network can use it at:")
        for address in network.addresses(port):
            print(f"  {address}")
    print(f"Data folder: {paths.data_dir()}")
    print("Close this window to stop the server.")
    backup.start_daily_backup_thread()
    cash_backup.backup_quietly("start")
    cash_backup.install_quit_backup()
    _open_browser_when_ready(url)
    # proxy_headers off: there's no proxy, so a client address is never
    # taken from a request header (the network gate relies on it).
    uvicorn.run(app, host=host, port=port, log_level="warning", proxy_headers=False)


def main() -> None:
    """CLI dispatch: support `--reset-admin` for the packaged exe, else run."""
    if "--reset-admin" in sys.argv[1:]:
        from .admin_reset import reset_admin_cli
        raise SystemExit(reset_admin_cli())
    run()


if __name__ == "__main__":
    main()
