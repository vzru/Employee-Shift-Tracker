"""
Shared fixtures. Every test gets an isolated temp /data folder (via monkeypatch
of paths.app_base_dir) so tests never touch real data and never see each
other's files. Route tests build a fresh FastAPI app against that same folder.
"""

from __future__ import annotations

import atexit
import json
import shutil
import tempfile
from pathlib import Path

import pytest

from app import paths, security, timeutil

# Importing app.main builds an app (``app = create_app()`` at its foot), and
# that writes the data folder's README.md. Until a test's data_dir fixture
# points the app at its own folder, point it at a scratch one, so collecting
# the tests never touches the repository's own data folder.
_COLLECTING = Path(tempfile.mkdtemp(prefix="shift-tracker-tests-"))
paths.app_base_dir = lambda: _COLLECTING
atexit.register(shutil.rmtree, _COLLECTING, ignore_errors=True)


@pytest.fixture
def data_dir(tmp_path: Path, monkeypatch) -> Path:
    """Point the whole app at a fresh temp /data for this one test."""
    monkeypatch.setattr(paths, "app_base_dir", lambda: tmp_path)
    d = tmp_path / "data"
    d.mkdir()
    return d


# --- Data builders -----------------------------------------------------------

@pytest.fixture
def make_employee(data_dir: Path):
    """Append an employee record to employees.json and return its dict."""
    def _make(emp_id="e1", first="Jane", last="Doe", rate=20.0, active=True,
              vacation_pay_percent=4.0, roles=None, preferred_name="", student=False):
        emp = {
            "id": emp_id, "first_name": first, "last_name": last,
            "preferred_name": preferred_name,
            "active": active, "vacation_pay_percent": vacation_pay_percent,
            "student": student,
            "roles": roles if roles is not None else [
                {"id": "r1", "title": "Cook", "department": "Restaurant",
                 "hourly_rate": rate},
            ],
        }
        f = data_dir / "employees.json"
        existing = json.loads(f.read_text()) if f.exists() else []
        existing.append(emp)
        f.write_text(json.dumps(existing))
        return emp
    return _make


@pytest.fixture
def make_shift(data_dir: Path):
    """Write a shift into the correct week file (Sunday-start by default)."""
    def _make(clock_in: str, clock_out: str | None, emp_id="e1", shift_id=None,
              rate=20.0, role_id="r1", role_title="Cook", department="Restaurant",
              auto_clocked_out=False, voided=False, week_start_weekday=6):
        _make.counter = getattr(_make, "counter", 0) + 1
        sid = shift_id or f"s{_make.counter}"
        ws = timeutil.week_start_for(timeutil.parse_iso(clock_in), week_start_weekday)
        week_dir = data_dir / f"{ws.year:04d}" / f"week-{ws.isoformat()}"
        week_dir.mkdir(parents=True, exist_ok=True)
        f = week_dir / "shifts.json"
        shifts = json.loads(f.read_text()) if f.exists() else []
        shifts.append({
            "id": sid, "employee_id": emp_id,
            "clock_in": clock_in, "clock_out": clock_out,
            "role_id": role_id, "role_title": role_title,
            "department": department, "hourly_rate": rate,
            "hours": (round(timeutil.hours_between(clock_in, clock_out), 2)
                      if clock_out else None),
            "auto_clocked_out": auto_clocked_out, "voided": voided,
        })
        f.write_text(json.dumps(shifts))
        return sid
    return _make


def _settings_dict(break_enabled=False, break_minutes=30, break_trigger=5.0,
                   ot_enabled=False, ot_threshold=44.0, ot_multiplier=1.5,
                   week_start_weekday=6, min_wage=17.60,
                   auto_enabled=False, auto_threshold=24.0,
                   clock_safety_enabled=False, clock_buffer_minutes=15,
                   holiday_enabled=False):
    return {
        "break_rules": {"enabled": break_enabled, "duration_minutes": break_minutes,
                        "trigger_hours": break_trigger},
        "overtime": {"enabled": ot_enabled, "multiplier": ot_multiplier,
                     "weekly_threshold": ot_threshold,
                     "week_start_weekday": week_start_weekday},
        "min_wage": {"rate": min_wage},
        "auto_clockout": {"enabled": auto_enabled, "threshold_hours": auto_threshold},
        "clock_safety": {"enabled": clock_safety_enabled,
                         "buffer_minutes": clock_buffer_minutes},
        "role_catalog": {"Restaurant": ["Cook"]},
        "holiday_pay": {"enabled": holiday_enabled},
    }


_KEEP = object()


@pytest.fixture
def settings_writer(data_dir: Path):
    """Write admin.json with specific settings. The passwords already there
    are kept (none on a fresh folder) unless password_hash is given: a
    session is signed out when its password changes, so rewriting them
    would sign out a client that already logged in."""
    def _write(password_hash=_KEEP, **kw):
        f = data_dir / "admin.json"
        old = json.loads(f.read_text()) if f.exists() else {}
        (data_dir / "admin.json").write_text(json.dumps({
            "password_hash": old.get("password_hash") if password_hash is _KEEP else password_hash,
            "manager_password_hash": old.get("manager_password_hash"),
            "settings": _settings_dict(**kw),
        }))
    return _write


# --- App / client fixtures ---------------------------------------------------

MAIN_PC = "127.0.0.1"


class _FromAddress:
    """Serve an app as if every request came from ``host``. TestClient's own
    client address ("testclient") isn't an IP, so the app would take it for
    another PC on the network (see app/routes/network.gate)."""

    def __init__(self, app, host: str):
        self.app, self.host = app, host

    async def __call__(self, scope, receive, send):
        if scope["type"] in ("http", "websocket"):
            scope = {**scope, "client": (self.host, 50000)}
        await self.app(scope, receive, send)


def new_client(host: str = MAIN_PC, scheme: str | None = None):
    """A TestClient over a fresh app, its requests coming from ``host`` (the
    main PC unless another address is given). Its pages are asked for at
    127.0.0.1 (TestClient's own "testserver" isn't a name the app answers to),
    over http from the main PC and https from another PC, as in real use
    (see app/main.run()), unless ``scheme`` says otherwise.

    follow_redirects is off so tests can assert on 303 targets; server
    exceptions propagate so any accidental 500 fails the test loudly.
    """
    from fastapi.testclient import TestClient
    from app import network
    from app.main import create_app
    scheme = scheme or ("http" if network.is_local(host) else "https")
    return TestClient(_FromAddress(create_app(), host), base_url=f"{scheme}://127.0.0.1:8765",
                      follow_redirects=False)


@pytest.fixture
def client(data_dir):
    """A TestClient over a fresh app bound to the isolated data dir, at the
    main PC."""
    return new_client()


ADMIN_PASSWORD = "test-password-123"


@pytest.fixture
def admin_client(data_dir, client):
    """A TestClient already logged in as admin.

    Writes admin.json (hash + default settings) then logs in so the session
    cookie is set. Tests can still overwrite settings afterwards via
    repo.save_settings without disturbing the login (it preserves the hash).
    """
    (data_dir / "admin.json").write_text(json.dumps({
        "password_hash": security.hash_password(ADMIN_PASSWORD),
        "settings": _settings_dict(),
    }))
    resp = client.post("/admin/login", data={"password": ADMIN_PASSWORD})
    assert resp.status_code == 303
    return client


@pytest.fixture
def cash_examples(data_dir):
    """The cash settings the Cash tests' worked examples were written for:
    a $200.00 float at every drawer and three Interac terminals at Bowling.
    (The seeded defaults are a $300.00 float and two terminals at Bowling.)"""
    from app import cash
    s = cash.load_settings()
    for d in s.drawers:
        d.default_float = 20000
    s.drawers[0].terminals = ["Terminal 1", "Terminal 2", "Terminal 3"]
    cash.save_settings(s)
