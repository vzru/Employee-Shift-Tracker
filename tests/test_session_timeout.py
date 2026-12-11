"""Admin session idle-timeout behaviour: signed out after 30 minutes without
a page that needs the sign-in. The kiosk's checks, clocking in and out and
the open Cash and Passes pages don't keep a sign-in alive."""

from __future__ import annotations

import itsdangerous
import pytest
from starlette.middleware.sessions import SessionMiddleware

from app import main, security


def test_session_max_age_is_30_minutes():
    assert main.SESSION_IDLE_SECONDS == 30 * 60


def test_session_middleware_wired_with_idle_max_age(data_dir):
    # The app must actually pass max_age into SessionMiddleware — that's what
    # makes the login expire after 30 min of inactivity (Starlette re-stamps
    # the signed cookie on every response, so max_age is a sliding window).
    app = main.create_app()
    session_mw = next(m for m in app.user_middleware if m.cls is SessionMiddleware)
    assert session_mw.kwargs["max_age"] == main.SESSION_IDLE_SECONDS


def test_active_session_stays_logged_in(admin_client):
    # A normal follow-up request keeps the session valid.
    assert admin_client.get("/admin").status_code == 200


def test_cookie_older_than_max_age_is_rejected(data_dir):
    # A token stamped beyond the window fails signature verification, so the
    # middleware would treat it as logged out. (Uses a generous 2s gap vs a
    # 1s max_age so integer-second timestamp granularity can't make it flaky.)
    import time
    signer = itsdangerous.TimestampSigner(security.get_session_secret())
    token = signer.sign(b"payload")
    assert signer.unsign(token, max_age=main.SESSION_IDLE_SECONDS) == b"payload"
    time.sleep(2)
    try:
        signer.unsign(token, max_age=1)
        expired = False
    except itsdangerous.SignatureExpired:
        expired = True
    assert expired


# --- Idle sign-out, checked on the server (security.use_session) -------------

class _Clock:
    """Stands in for security._now, so a test can move time on."""

    def __init__(self) -> None:
        self.t = 1_800_000_000.0

    def __call__(self) -> float:
        return self.t

    def minutes(self, n: float) -> None:
        self.t += n * 60


@pytest.fixture
def clock(monkeypatch):
    c = _Clock()
    monkeypatch.setattr(security, "_now", c)
    return c


@pytest.fixture
def signed_in(clock, admin_client):
    """The admin, signed in at the fake clock's time."""
    return admin_client


def _signed_out(client) -> bool:
    r = client.get("/admin")
    return r.status_code == 303 and r.headers["location"].startswith("/admin/login")


class TestIdleSignOut:
    def test_signed_out_after_30_minutes_unused(self, clock, signed_in):
        clock.minutes(31)
        assert _signed_out(signed_in)

    def test_exactly_30_minutes_is_still_signed_in(self, clock, signed_in):
        clock.minutes(30)
        assert signed_in.get("/admin").status_code == 200

    def test_using_signed_in_pages_keeps_it(self, clock, signed_in):
        for _ in range(4):
            clock.minutes(25)
            assert signed_in.get("/admin").status_code == 200

    def test_kiosk_checks_and_pages_dont_keep_it(self, clock, signed_in):
        """The kiosk board checks /kiosk/state every 15 seconds in the same
        browser; before this, that kept a sign-in on the main PC forever."""
        clock.minutes(20)
        for path in ("/kiosk/state", "/", "/schedule"):
            assert signed_in.get(path).status_code == 200
        clock.minutes(11)
        assert _signed_out(signed_in)

    def test_open_cash_and_passes_pages_dont_keep_it(self, clock, signed_in):
        clock.minutes(20)
        for path in ("/cash/count", "/passes", "/passes/search?q=smith"):
            assert signed_in.get(path).status_code == 200
        clock.minutes(11)
        r = signed_in.get("/passes/report")
        assert r.status_code == 303 and r.headers["location"].startswith("/admin/login")

    def test_cash_and_passes_signed_in_pages_keep_it(self, clock, signed_in):
        from app import cash
        settings = cash.load_settings()
        settings.keep_records = True      # the history is behind the sign-in
        cash.save_settings(settings)
        clock.minutes(20)
        assert signed_in.get("/cash/history").status_code == 200
        clock.minutes(20)
        assert signed_in.get("/passes/expiring").status_code == 200
        clock.minutes(20)
        assert signed_in.get("/passes/report").status_code == 200

    def test_an_open_page_shows_the_sign_out(self, clock, signed_in):
        assert "Log out" in signed_in.get("/").text
        clock.minutes(31)
        html = signed_in.get("/").text
        assert "Log out" not in html and "Manager / Admin" in html
        # The idle sign-in was cleared, not just hidden: coming back within
        # 30 minutes of that page still needs the password.
        clock.minutes(1)
        assert _signed_out(signed_in)

    def test_signing_in_again_works(self, clock, signed_in):
        from tests.conftest import ADMIN_PASSWORD
        clock.minutes(45)
        assert _signed_out(signed_in)
        assert signed_in.post("/admin/login", data={"password": ADMIN_PASSWORD}).status_code == 303
        assert signed_in.get("/admin").status_code == 200


class TestSessionTime:
    def test_a_session_without_a_time_is_signed_out(self, clock, data_dir):
        """A cookie from before this check (or one made by hand) has no
        time on it, so it has to sign in again."""
        security.set_admin_password("admin-pw-1")
        session: dict = {}
        security.login_session(session, security.ADMIN)
        assert security.session_role(session) == security.ADMIN
        del session["used"]
        assert security.session_role(session) is None
        assert "role" not in session

    def test_looking_doesnt_move_the_time_on_but_using_does(self, clock, data_dir):
        security.set_admin_password("admin-pw-1")
        session: dict = {}
        security.login_session(session, security.ADMIN)
        clock.minutes(20)
        assert security.session_role(session) == security.ADMIN
        clock.minutes(11)
        assert security.session_role(session) is None

        security.login_session(session, security.ADMIN)
        clock.minutes(20)
        assert security.use_session(session) == security.ADMIN
        clock.minutes(20)
        assert security.session_role(session) == security.ADMIN

    def test_logout_clears_the_time(self, clock, data_dir):
        security.set_admin_password("admin-pw-1")
        session: dict = {}
        security.login_session(session, security.ADMIN)
        security.logout_session(session)
        assert session == {}
