"""
Leaving pay out of what anyone but the admin gets.

Endpoints already build their answers without pay for managers, as the web
pages do. This is the second net under them: ApiRoute puts every answer,
errors included, through ``hide`` unless a signed-in admin asked. It takes
out pay fields by name, and any text that quotes a dollar amount or a rate.

A pay field on a response model is marked ``Field(default=None,
json_schema_extra=pay.MARK)``: optional in the schema, and its key is simply
missing when it's hidden. Cash amounts aren't pay: never used on /cash.
"""

from __future__ import annotations

from typing import Any, get_args

from pydantic import BaseModel

from ..schedule import _quotes_pay

MARK = {"x-pay": True}

# Taken out even from an answer whose model doesn't mark them.
_ALWAYS = frozenset({
    "hourly_rate", "wages", "total_pay", "holiday_total", "vacation_pay", "vacation_pay_percent",
    "cost", "full_cost", "month_cost", "budgets", "budget_lines", "employer_cost_percent",
    "min_wage", "min_wage_today", "below_min_wage", "no_rate",
    "student_over_hours_weeks", "excess_hours_weeks",
})


def names(model: Any) -> frozenset[str]:
    """The pay fields of a response model: those marked in it or in any
    model inside it, plus the ones that always are."""
    found, seen = set(_ALWAYS), set()

    def walk(kind: Any) -> None:
        if isinstance(kind, type) and issubclass(kind, BaseModel) and kind not in seen:
            seen.add(kind)
            for name, field in kind.model_fields.items():
                extra = field.json_schema_extra
                if isinstance(extra, dict) and extra.get("x-pay"):
                    found.add(name)
                walk(field.annotation)
        for inner in get_args(kind):
            walk(inner)

    walk(model)
    return frozenset(found)


def hide(data: Any, fields: frozenset[str] = _ALWAYS) -> Any:
    """``data`` (as parsed from JSON) without pay."""
    if isinstance(data, dict):
        return {k: hide(v, fields) for k, v in data.items() if k not in fields}
    if isinstance(data, list):
        return [hide(v, fields) for v in data if not (isinstance(v, str) and _quotes_pay(v))]
    if isinstance(data, str) and _quotes_pay(data):
        return ""
    return data
