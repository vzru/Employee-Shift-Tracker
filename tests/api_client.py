"""Calling the JSON API in tests the way the Apple app does: from another
address on the network, over https, with the device's key in a header."""

from __future__ import annotations

import base64
import functools
import itertools
import json
import secrets

import pytest
from fastapi import APIRouter, Depends

from app import network, security
from app.api.access import V1
from app.api.auth import begin
from tests.conftest import ADMIN_PASSWORD, _settings_dict, new_client

IPAD = "192.168.1.60"
MANAGER_PASSWORD = "manager-pass-1"
_hosts = itertools.count(100)


# Hashing a password is slow on purpose: once for each is enough here.
_hash = functools.lru_cache(security.hash_password)


@pytest.fixture
def lan(data_dir, monkeypatch):
    """Other PCs turned on, both passwords set, and no counts kept from
    another test."""
    monkeypatch.setattr(security, "_failures", {})
    monkeypatch.setattr(network, "_asks", {})
    monkeypatch.setattr(network, "running", None)
    network.set_access(True, network.DEFAULT_PORT)
    (data_dir / "admin.json").write_text(json.dumps({
        "password_hash": _hash(ADMIN_PASSWORD),
        "manager_password_hash": _hash(MANAGER_PASSWORD),
        "settings": _settings_dict(),
    }))
    return data_dir


def new_key() -> str:
    return base64.urlsafe_b64encode(secrets.token_bytes(32)).decode().rstrip("=")


def device(host: str = IPAD, key: str | None = None):
    """A device with its key that hasn't asked for approval yet."""
    client = new_client(host)
    client.headers["Authorization"] = f"Device {key or new_key()}"
    return client


def key_of(client) -> str:
    return client.headers["Authorization"].removeprefix("Device ")


def ask(client, name: str = "Front desk iPad", platform: str = "ipad"):
    return client.post(f"{V1}/device/requests", json={"name": name, "platform": platform})


def approved(admin: bool = False, cash: bool = False, host: str | None = None,
             name: str = "Front desk iPad"):
    """A device approved with these permissions, at an address of its own."""
    client = device(host or f"192.168.1.{next(_hosts)}")
    code = ask(client, name).json()["code"]
    network.approve(code, name, permissions=network.DevicePermissions(admin=admin, cash=cash))
    return client


def sign_in(client, role: str = "admin"):
    password = ADMIN_PASSWORD if role == "admin" else MANAGER_PASSWORD
    r = client.post(f"{V1}/auth/login", json={"role": role, "password": password})
    assert r.status_code == 200, r.text
    return client


def add_routes(client, *routers: APIRouter):
    """Endpoints that exist only in a test, put in as main.py puts the real
    ones in."""
    outer = APIRouter(prefix=V1, dependencies=[Depends(begin)])
    for router in routers:
        outer.include_router(router)
    client.app.app.include_router(outer)
    return client


def error(response, status: int, code: str) -> dict:
    """Check a refusal is the API's envelope; returns what's inside."""
    assert response.status_code == status, (response.status_code, response.text[:300])
    assert response.headers["content-type"] == "application/json"
    assert response.headers["cache-control"] == "no-store"
    assert set(response.json()) == {"error"}
    body = response.json()["error"]
    assert body["code"] == code and body["message"]
    return body


def audit_log(data_dir) -> list[dict]:
    f = data_dir / "audit.log"
    return [json.loads(line) for line in f.read_text("utf-8").splitlines()] if f.exists() else []
