"""docs/apple-api keeps up with the code: the schema file, the error codes in
the guide, and the list of admin endpoints. So does the main README's section
for setting the app up."""

from __future__ import annotations

import json
import re
from pathlib import Path

from fastapi.routing import APIRoute

from app import network
from tests.conftest import new_client
from tools import export_api_schema

ROOT = Path(__file__).resolve().parents[1]
GUIDE = ROOT / "docs" / "apple-api" / "README.md"


def _app():
    return new_client().app.app


def test_the_schema_file_is_up_to_date(data_dir):
    saved = json.loads(export_api_schema.FILE.read_text(encoding="utf-8"))
    assert saved == json.loads(json.dumps(export_api_schema.schema(_app()))), \
        "Run tools/export_api_schema.py"


def test_the_schema_covers_every_endpoint(data_dir):
    routes = [r for r in _app().routes if isinstance(r, APIRoute) and r.path.startswith("/api/")]
    paths = export_api_schema.schema(_app())["paths"]
    ids = []
    for route in routes:
        for method in route.methods:
            documented = paths[route.path][method.lower()]
            ids.append(documented["operationId"])
            assert route.operation_id == documented["operationId"], route.path
            answer = documented["responses"][str(route.status_code or 200)]
            if route.status_code != 204:
                assert answer["content"]["application/json"]["schema"], route.path
            assert documented["responses"]["default"]["content"]["application/json"]["schema"] == {
                "$ref": "#/components/schemas/ErrorEnvelope"}
    assert len(ids) == len(set(ids)) == sum(len(p) for p in paths.values())
    assert not any(p for p in paths if not p.startswith("/api/v1/"))


def test_every_error_code_is_in_the_guide():
    guide = GUIDE.read_text(encoding="utf-8")
    listed = set(re.findall(r"^\| \d{3} \| `([a-z_]+)`", guide, re.MULTILINE))
    code = "\n".join(p.read_text(encoding="utf-8")
                     for p in [*(ROOT / "app" / "api").glob("*.py"), ROOT / "app/routes/network.py"])
    used = set(re.findall(r"ApiError\(\s*\d{3},\s*\"([a-z_]+)\"", code))
    used |= set(re.findall(r"_refuse\(path, \"([a-z_]+)\"", code))
    assert len(used) > 20 and used - listed == set()


def test_every_admin_endpoint_is_on_the_list():
    def same(path: str) -> str:
        return re.sub(r"{[^}]*}", "{}", path)

    admin = "/api/v1/admin"
    listed = [(method, same(path)) for method, path in re.findall(
        r"^\| ([A-Z]+) \| `([^`?]+)", (GUIDE.parent / "ENDPOINTS.md").read_text(encoding="utf-8"), re.MULTILINE)]
    built = [(method.upper(), same(path.removeprefix(admin)))
             for path, methods in json.loads(export_api_schema.FILE.read_text(encoding="utf-8"))["paths"].items()
             if path.startswith(admin) for method in methods]
    assert len(built) > 80 and sorted(listed) == sorted(built)


def _headings(text: str) -> set[str]:
    """The anchors GitHub gives a page's headings."""
    return {re.sub(r"[^\w\- ]", "", h.lower()).replace(" ", "-")
            for h in re.findall(r"^#+ (.+)$", text, re.MULTILINE)}


def test_links_in_the_guides_lead_somewhere():
    for page in (ROOT / "README.md", GUIDE, GUIDE.parent / "ENDPOINTS.md", GUIDE.parent / "PROGRESS.md"):
        text = page.read_text(encoding="utf-8")
        for link in re.findall(r"\]\(([^)\s]+)\)", text):
            if link.startswith("http"):
                continue
            file, _, anchor = link.partition("#")
            there = (page.parent / file) if file else page
            assert there.exists(), f"{page.name}: {link}"
            if anchor:
                assert anchor in _headings(there.read_text(encoding="utf-8")), f"{page.name}: {link}"


def test_the_firewall_commands_are_the_settings_pages():
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    for command in (network.firewall_command(network.DEFAULT_PORT), network.mdns_firewall_command()):
        assert f"  {command}\n" in readme


def test_the_app_serves_no_schema(data_dir):
    client = new_client()
    for path in ("/openapi.json", "/docs", "/redoc", "/api/v1/openapi.json"):
        assert client.get(path).status_code == 404
