"""Reading app/static/js/schedule.js in tests (there's no JS test runner).

The checks look for the code that carries a behaviour, not for its layout:
``has`` ignores spaces, line breaks and the kind of quotes, and ``method``
finds a method's body by its braces, so reformatting the script (a call
split over lines, another indent) doesn't break a test.
"""

from __future__ import annotations

import re
from pathlib import Path

JS = Path(__file__).resolve().parents[1] / "app" / "static" / "js" / "schedule.js"


def read() -> str:
    return JS.read_text(encoding="utf-8")


def squash(code: str) -> str:
    """``code`` without whitespace, with every quote as '."""
    return re.sub(r"\s+", "", code).replace('"', "'")


def has(code: str, snippet: str) -> bool:
    """Whether ``snippet`` is in ``code``, whatever the spacing and quotes."""
    return squash(snippet) in squash(code)


def count(code: str, snippet: str) -> int:
    return squash(code).count(squash(snippet))


def method(code: str, name: str) -> str:
    """The body of the method (or function) ``name(...) { ... }``, from its
    name to its closing brace. Braces inside quotes or comments don't count."""
    m = re.search(rf"(?<![\w.]){re.escape(name)}\s*\([^)]*\)\s*{{", code)
    assert m, f"no method {name}"
    depth, i, quote = 0, m.end() - 1, ""
    while i < len(code):
        c = code[i]
        if quote:
            if c == "\\":
                i += 1
            elif c == quote:
                quote = ""
        elif code.startswith("//", i):
            i = code.find("\n", i)
            if i < 0:
                break
        elif code.startswith("/*", i):
            i = code.find("*/", i) + 1
            if i <= 0:
                break
        elif c in "'\"`":
            quote = c
        elif c == "{":
            depth += 1
        elif c == "}":
            depth -= 1
            if depth == 0:
                return code[m.start():i + 1]
        i += 1
    raise AssertionError(f"method {name} has no end")
