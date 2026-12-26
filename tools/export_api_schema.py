"""
Write the JSON API's schema to docs/apple-api/openapi.json, for the Apple
app's developer. Run it after changing anything in app/api:

    .venv\\Scripts\\python.exe tools\\export_api_schema.py

tests/test_api_docs.py fails while the file is out of date. The app itself
serves no schema.
"""

from __future__ import annotations

import json
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
FILE = ROOT / "docs" / "apple-api" / "openapi.json"


def _named_in(node) -> set[str]:
    """The component schemas a piece of the schema refers to."""
    if isinstance(node, dict):
        own = {node["$ref"].rsplit("/", 1)[1]} if isinstance(node.get("$ref"), str) else set()
        return own.union(*(_named_in(v) for v in node.values()))
    if isinstance(node, list):
        return set().union(*(_named_in(v) for v in node))
    return set()


def schema(app) -> dict:
    """The app's OpenAPI schema with only the /api/v1 paths, and only the
    component schemas those use."""
    full = app.openapi()
    api = {p: v for p, v in full["paths"].items() if p.startswith("/api/v1/")}
    every, used, look = full["components"]["schemas"], set(), _named_in(api)
    while look:
        used |= look
        look = set().union(*(_named_in(every[name]) for name in look)) - used
    return {"openapi": full["openapi"],
            "info": {"title": "Employee Shift Tracker API", "version": "1"},
            "paths": api, "components": {"schemas": {n: every[n] for n in sorted(used)}}}


def main() -> None:
    sys.path.insert(0, str(ROOT))
    from app import paths
    with tempfile.TemporaryDirectory() as folder:
        # Before app.main: importing it makes an app, which writes data/.
        paths.app_base_dir = lambda: Path(folder)
        from app.main import app
        text = json.dumps(schema(app), indent=2, sort_keys=True, ensure_ascii=False) + "\n"
    FILE.write_text(text, encoding="utf-8", newline="\n")
    print(f"Wrote {FILE.relative_to(ROOT)}")


if __name__ == "__main__":
    main()
