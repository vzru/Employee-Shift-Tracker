"""docs/apple-api keeps up with the code: the schema file, and the error
codes in the guide."""

from __future__ import annotations

import json
import re
from pathlib import Path

from fastapi.routing import APIRoute

from tests.conftest import new_client
from tools import export_api_schema

ROOT = Path(__file__).resolve().parents[1]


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
    guide = (ROOT / "docs" / "apple-api" / "README.md").read_text(encoding="utf-8")
    listed = set(re.findall(r"^\| \d{3} \| `([a-z_]+)`", guide, re.MULTILINE))
    code = "\n".join(p.read_text(encoding="utf-8")
                     for p in [*(ROOT / "app" / "api").glob("*.py"), ROOT / "app/routes/network.py"])
    used = set(re.findall(r"ApiError\(\s*\d{3},\s*\"([a-z_]+)\"", code))
    used |= set(re.findall(r"_refuse\(path, \"([a-z_]+)\"", code))
    assert len(used) > 20 and used - listed == set()


def test_the_app_serves_no_schema(data_dir):
    client = new_client()
    for path in ("/openapi.json", "/docs", "/redoc", "/api/v1/openapi.json"):
        assert client.get(path).status_code == 404
