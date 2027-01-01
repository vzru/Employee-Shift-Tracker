"""
The Cash tab for a device with ``cash``: counting drawers, building floats,
shift changes, the daily summary, history and the settings.

Who can do what is as at the main PC (routes/cash.py): counting needs no
sign-in; reopening, the summary and history need the manager or the admin;
changing the settings needs the admin. The cash backups have no endpoint:
they stay at the main PC.

The rules are in app/cash.py and what a whole sheet shows in
app/cash_sheets.py, shared with the web pages. This turns them into answers
and refusals. Every request that saves runs on its own (routes/network.py),
and app/cash.py checks a sheet's rev and status while it holds the data lock
it saves under, so nothing can come between the two.
"""

from __future__ import annotations

import re
from contextlib import contextmanager
from datetime import date
from typing import Annotated, Any, Iterator

from fastapi import Depends, Path, Query, Request
from fastapi.responses import Response

from .. import audit, cash, cash_sheets, storage, versions
from ..cash_models import CashSettings
from ..timeutil import parse_iso, to_offset_iso
from . import edits
from .auth import Admin, Staff, look
from .cash_schemas import (
    CashCountAnswer, CashCountCalculate, CashCountSave, CashCountSaved, CashDayAnswer,
    CashDrawerOption, CashFloatAnswer, CashFloatSave, CashFloatSaved, CashHistory, CashMove,
    CashMoved, CashOk, CashReopen, CashSettingsAnswer, CashSettingsForm, CashSettingsPatch,
    CashShiftAnswer, CashShiftSave, CashShiftSaved, CashSummary,
)
from .errors import ApiError, ErrorEnvelope, invalid
from .route import api_router

router = api_router("cash", prefix="/cash")

COUNT, FLOAT, SHIFT = "count sheet", "float sheet", "shift change count"


# --- What a request names ----------------------------------------------------------

_DATE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")
# As schemas.AnyDay: dates whose neighbours can be worked out too.
_FIRST, _LAST = date(2000, 1, 1), date(2199, 12, 31)


def _date(text: str, field: str) -> date:
    """A real date, as exactly YYYY-MM-DD, or the refusal naming ``field``."""
    try:
        d = date.fromisoformat(text) if _DATE.fullmatch(text) else None
    except ValueError:
        d = None
    if d is None or not _FIRST <= d <= _LAST:
        raise ApiError(400, "invalid_request", "Send a date like 2026-12-31.", field=field)
    return d


def _day(text: Annotated[str, Path(alias="date", description="The business date, YYYY-MM-DD.",
                                   json_schema_extra={"format": "date"})]) -> date:
    return _date(text, "date")


def _records_on() -> CashSettings:
    """The cash settings, for everything that saves sheets or reads saved
    ones: refused while the Cash tab is only a calculator."""
    settings = cash.load_settings()
    if not settings.keep_records:
        raise ApiError(409, "records_off", cash_sheets.CALC_ONLY_MESSAGE)
    return settings


async def _who(request: Request) -> str:
    """Who to put in a sheet's edit log: whoever is signed in, if anyone. It
    doesn't count as using the sign-in."""
    role = look(request)
    if role:
        audit.signed_in_as.set(role)
    return role or ""


# What an endpoint refuses, for the schema: the code's status, and when.
_WHEN = {
    "bad_date": (400, "`invalid_request`: a date that isn't one, named in `field`."),
    "rules": (400, "`invalid_request`: the sheet's own rules, as `message` says."),
    "validation_failed": (400, "`validation_failed` or `unknown_field`: see `fields`."),
    "signed_out": (401, "`signed_out`: needs a manager or the admin signed in."),
    "device": (403, "`device_not_allowed`: the device needs `cash`."),
    "admin_only": (403, "`admin_only`: a manager is signed in, and this is for the admin."),
    "not_found": (404, "`not_found`: no such drawer, or shift change count, that day."),
    "records_off": (409, "`records_off`: the Cash tab is only a calculator."),
    "stale": (409, "`version_conflict`: saved by someone else since."),
    "final": (409, "`sheet_final`: reopen it first."),
    "version": (428, "`version_required`: send `version`."),
}


def _refused(*when: str) -> dict[int | str, dict]:
    said: dict[int | str, list[str]] = {}
    for name in ("device", *when):
        status, text = _WHEN[name]
        said.setdefault(status, []).append(text)
    return {status: {"model": ErrorEnvelope, "description": " ".join(texts)}
            for status, texts in said.items()}


_SHEET = ("bad_date", "not_found", "records_off")
_SAVE = (*_SHEET, "stale", "final")

Day = Annotated[date, Depends(_day)]
Records = Annotated[CashSettings, Depends(_records_on)]
Who = Annotated[str, Depends(_who)]

_DRAWER = "/days/{date}/drawers/{drawer}"


# --- Refusals ------------------------------------------------------------------------

def _missing(what: str, d: date) -> ApiError:
    return ApiError(404, "not_found", cash_sheets.missing_message(what, d))


def _no_shift() -> ApiError:
    return ApiError(404, "not_found", "There's no such shift change count for that drawer and "
                                      "date. It may have been deleted.")


@contextmanager
def _refusals() -> Iterator[None]:
    """What app/cash.py refuses, in the API's words."""
    try:
        yield
    except cash.ShiftGone:
        raise _no_shift() from None
    except cash.Conflict as exc:
        raise ApiError(409, "version_conflict", str(exc)) from None
    except cash.Locked as exc:
        raise ApiError(409, "sheet_final", str(exc)) from None
    except cash.CashError as exc:
        raise ApiError(400, "invalid_request", str(exc)) from None


def _check_drawer(settings: CashSettings, d: date, drawer: str, what: str) -> None:
    """404 for a drawer that isn't set up or active, unless it has a sheet
    of this kind that day (for shift changes, one of either kind)."""
    day = cash.load_day(d)
    if what == SHIFT and drawer in day.shifts:
        return
    kind = "float" if what == FLOAT else "count"
    if cash_sheets.pick(settings, day, drawer, kind) is None:
        raise _missing(what, d)


# --- The settings ------------------------------------------------------------------------

def _settings_answer(settings: CashSettings) -> CashSettingsAnswer:
    return CashSettingsAnswer(**cash.settings_form(settings), version=versions.of(settings))


@router.get("/settings", operation_id="cash_settings",
            responses=_refused())
def read_settings() -> CashSettingsAnswer:
    """The drawers, payment types, line-item categories and denominations.
    On the web only the admin sees these; here any device with ``cash``."""
    return _settings_answer(cash.load_settings())


@router.patch("/settings", operation_id="cash_settings_update",
              responses=_refused("validation_failed", "signed_out", "admin_only", "stale",
                                   "version"))
def change_settings(body: CashSettingsPatch, role: Admin) -> CashSettingsAnswer:
    """Change the fields sent. A list is replaced whole; a saved row left out
    of one is kept, inactive."""
    if not isinstance(body.root, dict):
        raise ApiError(422, "invalid_request", "Something in that request couldn't be read.")
    sent: dict[str, Any] = dict(body.root)
    version = sent.pop("version", None)
    with storage.locked():
        current = cash.load_settings()
        edits.check_version(version if isinstance(version, str) else None, versions.of(current),
                            "The cash settings",
                            lambda: _settings_answer(current).model_dump(mode="json"))
        before = CashSettingsForm(**cash.settings_form(current))
        form = edits.patched(CashSettingsForm, before, sent)
        new, errors = cash_sheets.save_settings(form.model_dump(), current)
    if new is None:
        raise invalid(errors)
    return _settings_answer(new)


# --- The day ---------------------------------------------------------------------------------

@router.get("/days/{date}", operation_id="cash_day", response_model_exclude_unset=True,
            responses=_refused("bad_date", "records_off"))
def day(d: Day, settings: Records) -> CashDayAnswer:
    """The Cash home: a card for each drawer."""
    return CashDayAnswer(date=d, business_today=cash.business_today(settings),
                         label=cash.long_date(d), cards=cash.home_cards(d, settings))


# --- The closing count ---------------------------------------------------------------------------

@router.get(_DRAWER + "/count", operation_id="cash_count", response_model_exclude_unset=True,
            responses=_refused("bad_date", "not_found"))
def count(d: Day, drawer: str) -> CashCountAnswer:
    """A drawer's count sheet, blank if it has none yet. With records off
    (``keep_records`` false), the calculator."""
    settings = cash.load_settings()
    keep = settings.keep_records
    page = (cash_sheets.count_page if keep else cash_sheets.calc_page)(settings, d, drawer)
    if page is None:
        raise _missing(COUNT, d)
    sheet = page.sheet
    return CashCountAnswer(
        date=d, drawer=page.drawer_id, drawer_name=page.drawer_name, rev=sheet.rev,
        status=sheet.status, final=page.final, saved=page.saved, status_label=page.status_label,
        finalized_at=parse_iso(sheet.finalized_at) if sheet.finalized_at else None,
        reopen_reason=sheet.reopen_reason, keep_records=keep,
        snapshot=sheet.snapshot.model_dump(), form=page.form, view=page.view, tabs=page.tabs,
        steps=page.steps, can_move=page.can_move, log=cash_sheets.log_rows(sheet),
        names=cash.name_suggestions() if keep else [], limits=page.limits)


@router.post(_DRAWER + "/count/calculate", operation_id="cash_count_calculate",
             response_model_exclude_unset=True,
             responses=_refused("bad_date", "rules", "not_found"))
def calculate_count(body: CashCountCalculate, d: Day, drawer: str) -> CashCountSaved:
    """Work out a count as typed, as the calculator does, and save nothing.
    Works whether or not records are kept."""
    settings = cash.load_settings()
    if settings.keep_records:
        _check_drawer(settings, d, drawer, COUNT)
    elif cash_sheets.calc_page(settings, d, drawer) is None:
        raise _missing(COUNT, d)        # without looking at the saved sheets
    with _refusals():
        return CashCountSaved(**cash_sheets.calculate(
            d, drawer, body.form.model_dump(exclude_unset=True)))


def _save_count(body: CashCountSave, d: date, drawer: str, settings: CashSettings, by: str,
                finalize: bool) -> CashCountSaved:
    _check_drawer(settings, d, drawer, COUNT)
    with _refusals():
        return CashCountSaved(**cash_sheets.save_count(
            d, drawer, body.form.model_dump(exclude_unset=True), body.rev, by, finalize))


@router.post(_DRAWER + "/count/save", operation_id="cash_count_save",
             response_model_exclude_unset=True,
             responses=_refused(*_SAVE))
def save_count(body: CashCountSave, d: Day, drawer: str, settings: Records,
               by: Who) -> CashCountSaved:
    """Save what's typed so far. 200 even with fields that couldn't be read:
    see ``errors``."""
    return _save_count(body, d, drawer, settings, by, finalize=False)


@router.post(_DRAWER + "/count/finalize", operation_id="cash_count_finalize",
             response_model_exclude_unset=True,
             responses=_refused(*_SAVE))
def finalize_count(body: CashCountSave, d: Day, drawer: str, settings: Records,
                   by: Who) -> CashCountSaved:
    """Save, and make the sheet final if it's complete. Otherwise it stays a
    draft, and ``errors`` says why."""
    return _save_count(body, d, drawer, settings, by, finalize=True)


@router.post(_DRAWER + "/count/reopen", operation_id="cash_count_reopen",
             responses=_refused(*_SHEET, "rules", "signed_out"))
def reopen_count(body: CashReopen, role: Staff, d: Day, drawer: str, settings: Records) -> CashOk:
    """Open a final sheet for changes, which its edit log then keeps."""
    _check_drawer(settings, d, drawer, COUNT)
    with _refusals():
        cash.reopen_count(d, drawer, body.reason, role)
    return CashOk(ok=True)


@router.post(_DRAWER + "/count/move", operation_id="cash_count_move",
             responses=_refused(*_SHEET, "rules", "final"))
def move_count(body: CashMove, d: Day, drawer: str, settings: Records, by: Who) -> CashMoved:
    """Give a count sheet another business date."""
    new_date = _date(body.new_date, "new_date")
    _check_drawer(settings, d, drawer, COUNT)
    with _refusals():
        cash.move_count(d, drawer, new_date, by)
    return CashMoved(date=new_date, drawer=drawer)


# --- Float sheets ---------------------------------------------------------------------------------

@router.get(_DRAWER + "/float", operation_id="cash_float", response_model_exclude_unset=True,
            responses=_refused(*_SHEET))
def float_sheet(d: Day, drawer: str, settings: Records) -> CashFloatAnswer:
    """A drawer's float sheet, blank if it has none yet."""
    page = cash_sheets.float_page(settings, d, drawer)
    if page is None:
        raise _missing(FLOAT, d)
    sheet = page.sheet
    return CashFloatAnswer(
        date=d, drawer=page.drawer_id, drawer_name=page.drawer_name, rev=sheet.rev,
        saved=page.saved,
        updated_at=to_offset_iso(parse_iso(page.updated_at)) if page.updated_at else "",
        snapshot=sheet.snapshot.model_dump(), form=page.form, view=page.view, mix=page.mix,
        tabs=page.tabs, names=cash.name_suggestions())


@router.post(_DRAWER + "/float/save", operation_id="cash_float_save",
             responses=_refused(*_SHEET, "stale"))
def save_float(body: CashFloatSave, d: Day, drawer: str, settings: Records) -> CashFloatSaved:
    """Save what's typed so far, as for a count sheet."""
    _check_drawer(settings, d, drawer, FLOAT)
    with _refusals():
        return CashFloatSaved(**cash_sheets.save_float(
            d, drawer, body.form.model_dump(exclude_unset=True), body.rev))


@router.post(_DRAWER + "/float/move", operation_id="cash_float_move",
             responses=_refused(*_SHEET, "rules"))
def move_float(body: CashMove, d: Day, drawer: str, settings: Records, by: Who) -> CashMoved:
    """Give a float sheet another business date."""
    new_date = _date(body.new_date, "new_date")
    _check_drawer(settings, d, drawer, FLOAT)
    with _refusals():
        cash.move_float(d, drawer, new_date, by)
    return CashMoved(date=new_date, drawer=drawer)


# --- Shift change counts --------------------------------------------------------------------------

def _shift_answer(settings: CashSettings, d: date, drawer: str, sid: str) -> CashShiftAnswer:
    page = cash_sheets.shift_page(settings, d, drawer, sid)
    if page is None:
        raise _no_shift()
    sh = page.shift
    return CashShiftAnswer(
        date=d, drawer=drawer, drawer_name=sh.snapshot.drawer_name, id=sh.id, time=sh.time,
        rev=sh.rev, status=sh.status, final=page.final, status_label=cash.shift_status(sh),
        first=page.first, can_delete=page.can_delete, reopen_reason=sh.reopen_reason,
        snapshot=sh.snapshot.model_dump(), form=page.form, view=page.view, tabs=page.tabs,
        steps=page.steps, log=cash_sheets.log_rows(sh), names=cash.name_suggestions())


@router.post(_DRAWER + "/shifts", status_code=201, operation_id="cash_shifts_create",
             response_model_exclude_unset=True,
             responses=_refused(*_SHEET, "rules"))
def start_shift(d: Day, drawer: str, settings: Records) -> CashShiftAnswer:
    """Start the drawer's next shift change count, timed now. While one isn't
    signed off yet, that one is the answer, and nothing new is made."""
    _check_drawer(settings, d, drawer, SHIFT)
    with _refusals():
        sh = cash.start_shift(d, drawer)
    return _shift_answer(settings, d, drawer, sh.id)


@router.get(_DRAWER + "/shifts/{id}", operation_id="cash_shift",
            response_model_exclude_unset=True,
            responses=_refused(*_SHEET))
def shift(d: Day, drawer: str, id: str, settings: Records) -> CashShiftAnswer:
    """A shift change count."""
    return _shift_answer(settings, d, drawer, id)


def _save_shift(body: CashShiftSave, d: date, drawer: str, sid: str, by: str,
                finalize: bool) -> CashShiftSaved:
    with _refusals():
        return CashShiftSaved(**cash_sheets.save_shift(
            d, drawer, sid, body.form.model_dump(exclude_unset=True), body.rev, by, finalize))


@router.post(_DRAWER + "/shifts/{id}/save", operation_id="cash_shift_save",
             response_model_exclude_unset=True,
             responses=_refused(*_SAVE))
def save_shift(body: CashShiftSave, d: Day, drawer: str, id: str, settings: Records,
               by: Who) -> CashShiftSaved:
    """Save what's typed so far, as for a count sheet."""
    return _save_shift(body, d, drawer, id, by, finalize=False)


@router.post(_DRAWER + "/shifts/{id}/finalize", operation_id="cash_shift_finalize",
             response_model_exclude_unset=True,
             responses=_refused(*_SAVE))
def finalize_shift(body: CashShiftSave, d: Day, drawer: str, id: str, settings: Records,
                   by: Who) -> CashShiftSaved:
    """Save, and sign it off if it's complete: a time, and two different
    names. Otherwise it stays a draft, and ``errors`` says why."""
    return _save_shift(body, d, drawer, id, by, finalize=True)


@router.post(_DRAWER + "/shifts/{id}/reopen", operation_id="cash_shift_reopen",
             responses=_refused(*_SHEET, "rules", "signed_out"))
def reopen_shift(body: CashReopen, role: Staff, d: Day, drawer: str, id: str,
                 settings: Records) -> CashOk:
    """Open a signed-off shift change count for changes."""
    with _refusals():
        cash.reopen_shift(d, drawer, id, body.reason, role)
    return CashOk(ok=True)


@router.delete(_DRAWER + "/shifts/{id}", status_code=204, response_model=None,
               operation_id="cash_shift_delete",
               responses=_refused(*_SHEET, "rules"))
def delete_shift(d: Day, drawer: str, id: str, settings: Records, by: Who) -> None:
    """Delete a shift change count started by mistake: only one that was
    never signed off."""
    with _refusals():
        cash.delete_shift(d, drawer, id, by)


# --- The daily summary and history ----------------------------------------------------------------

@router.get("/days/{date}/summary", operation_id="cash_summary",
            responses=_refused("bad_date", "signed_out", "records_off"))
def summary(role: Staff, d: Day, settings: Records) -> CashSummary:
    """Every drawer side by side, with totals."""
    found = cash.daily_summary(d)
    # What the page shows of each drawer. The sheets themselves, and what
    # they come to, have endpoints of their own.
    found["columns"] = [
        {"id": c["id"], "name": c["name"], "status": c["status"],
         "sheet": c["sheet"] and {"counted_by": c["sheet"].counted_by,
                                  "second_person": c["sheet"].second_person}}
        for c in found["columns"]]
    return CashSummary(**found)


def _history_filters(
    settings: Records,
    start: Annotated[str, Query(description="YYYY-MM-DD; 30 days before the end unless given.",
                                json_schema_extra={"format": "date"})] = "",
    end: Annotated[str, Query(description="YYYY-MM-DD; tomorrow unless given.",
                              json_schema_extra={"format": "date"})] = "",
    drawer: Annotated[str, Query(description="A drawer's id; every drawer unless given.")] = "",
    kind: Annotated[str, Query(description="count, shift or float; anything else is every "
                                           "kind.")] = "",
) -> dict:
    """The web page's defaults, but a date that isn't one is refused."""
    return cash_sheets.history_filters(
        settings, _date(start, "start") if start else None, _date(end, "end") if end else None,
        drawer, kind)


Filters = Annotated[dict, Depends(_history_filters)]


def _history_row(row: dict) -> dict:
    """A row with its result as the page shows it, and without the page's
    address."""
    out = {k: row[k] for k in ("date", "drawer_id", "drawer", "kind", "id", "sheet", "status",
                               "by", "second")}
    for name in ("result", "shift_result", "float_result"):
        out[name] = cash.result_text(row[name]) if row[name] is not None else None
    return out


@router.get("/history", operation_id="cash_history",
            responses=_refused("bad_date", "signed_out", "records_off"))
def history(role: Staff, settings: Records, asked: Filters) -> CashHistory:
    """The count, shift change and float sheets in a range, newest first."""
    return CashHistory(
        **asked, rows=[_history_row(r) for r in cash_sheets.history(asked)],
        drawers=[CashDrawerOption(id=i, name=n) for i, n in cash.all_drawer_options(settings)])


_CSV = "text/csv"


@router.get("/history.csv", operation_id="cash_history_csv", response_model=None, responses={
    200: {"description": "The CSV file the web page exports.",
          "content": {_CSV: {"schema": {"type": "string", "format": "binary"}},
                      "application/json": {"schema": {"not": {}, "description": "Never sent."}}}},
    **_refused("bad_date", "signed_out", "records_off")})
def history_csv(role: Staff, asked: Filters) -> Response:
    """The same sheets as a CSV file for a spreadsheet, amounts as plain
    dollars (1234.50)."""
    name, content = cash_sheets.history_file(asked)
    return Response(content, media_type=f"{_CSV}; charset=utf-8",
                    headers={"Content-Disposition": f'attachment; filename="{name}"'})
