"""
Shift import from this app's own payroll CSV (Payroll -> Download CSV).

Only the "Itemized shifts" section is read — it is the one place the export
records every individual shift. Columns are found by header name, so a file
trimmed down to just that section (or re-saved from Excel) still works.

Each row becomes one candidate shift, then is classified:

* new       - will be added on confirm
* duplicate - the same employee already has a shift overlapping that time
              (including voided ones, so a shift the admin deliberately
              removed is not resurrected). Re-uploading a file therefore adds
              nothing.
* conflict  - the row overlaps an earlier row of the same file for the same
              person. One person can't work both, so the source data has a
              mistake; only the first is imported.
* skipped   - nothing to import (open shift with no clock-out)
* error     - unreadable row, or the employee name matches no one / more than
              one person in employees.json

Names and roles the file has but employees.json lacks are collected on the
plan (missing_employees / missing_roles) so the preview can offer to add them
(add_missing) and then re-plan.

Planning never writes. The admin previews the plan, and on confirm the plan is
rebuilt from the same file text (so anything added in between is caught as a
duplicate) and only the "new" rows are saved.

Fidelity: the role title/department and hourly rate are taken from the CSV
(they are the shift's pay snapshot), so imported shifts price exactly as they
did when exported. When the CSV's break deduction differs from what the current
break rule would deduct, a per-shift break override preserves it. The
"Auto clock-out" flag carries over too.
"""

from __future__ import annotations

import csv
import io
import math
import re
import threading
import unicodedata
import uuid
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta

from . import audit, payroll, repo
from .models import Employee, Role, Shift
from .timeutil import hours_between, now_local, parse_iso, to_iso, week_start_for

MAX_UPLOAD_BYTES = 5 * 1024 * 1024

NO_FILE = "Choose a CSV file to import"
TOO_LARGE = "That file is too large (5 MB max)"
EXPIRED = "Import expired — please upload the file again"
NO_SHIFTS = ("No itemized shifts found. Upload a payroll CSV from this app (Payroll → Download CSV); "
             "it needs Employee, Date, Clock in and Clock out columns.")

# Placeholders the payroll export writes for shifts with no role snapshot.
_NO_ROLE = "(no role)"
_NO_DEPARTMENT = "(no department)"
_OPEN_MARKERS = {"", "—", "-", "–"}
_DAY_OFFSET = re.compile(r"^(.*?)\s*\(\+(\d+)\s*days?\)\s*$", re.IGNORECASE)


@dataclass
class ImportRow:
    line: int                      # 1-based line in the CSV file, for the report
    employee: str                  # name as written in the CSV
    date: str
    clock_in: str
    clock_out: str
    role: str                      # "Title — Department" as written, for display
    status: str = "new"            # new | duplicate | conflict | skipped | error
    reason: str = ""
    shift: Shift | None = None
    break_override: int | None = None


@dataclass
class MissingEmployee:
    """A name in the file that matches no employee — offered for creation."""
    key: str                       # normalized name (stable form-field value)
    name: str                      # as first written in the file
    first_name: str                # suggested split: all but the last word
    last_name: str                 # suggested split: the last word
    # (title, department) -> rate on that role's most recent row in the file
    roles: dict[tuple[str, str], float] = field(default_factory=dict)
    rows: int = 0


@dataclass
class MissingRole:
    """A role an existing employee worked per the file but doesn't have now."""
    key: str                       # stable form-field value
    employee_id: str
    employee_name: str
    title: str
    department: str
    rate: float
    rows: int = 0


@dataclass
class ImportPlan:
    rows: list[ImportRow] = field(default_factory=list)
    missing_employees: dict[str, MissingEmployee] = field(default_factory=dict)
    missing_roles: dict[str, MissingRole] = field(default_factory=dict)

    def count(self, status: str) -> int:
        return sum(1 for r in self.rows if r.status == status)

    @property
    def new_rows(self) -> list[ImportRow]:
        return [r for r in self.rows if r.status == "new"]


# --- Reading the file ----------------------------------------------------------

def decode_upload(data: bytes) -> str:
    """CSV bytes -> text. The export is UTF-8 with a BOM; a copy re-saved by
    Excel may be in the Windows code page instead."""
    try:
        return data.decode("utf-8-sig")
    except UnicodeDecodeError:
        return data.decode("cp1252", errors="replace")


def _norm(text: str) -> str:
    """Case-, accent- and spacing-insensitive form for matching names/headers."""
    decomposed = unicodedata.normalize("NFKD", text)
    stripped = "".join(c for c in decomposed if not unicodedata.combining(c))
    return " ".join(stripped.casefold().split())


def _itemized_rows(text: str) -> list[tuple[int, dict[str, str]]]:
    """(line number, {normalized header: cell}) for each row of the Itemized
    shifts table. Raises ValueError if the file has no such table."""
    try:
        lines = list(csv.reader(io.StringIO(text)))
    except csv.Error:                               # not a CSV file at all
        raise ValueError(NO_SHIFTS) from None
    required = {"employee", "date", "clock in", "clock out"}
    for i, row in enumerate(lines):
        header = [_norm(c) for c in row]
        if required <= set(header):
            break
    else:
        raise ValueError(NO_SHIFTS)

    out = []
    for j in range(i + 1, len(lines)):
        row = lines[j]
        if not any(c.strip() for c in row):
            break                                   # blank line ends the section
        out.append((j + 1, {h: (row[k].strip() if k < len(row) else "")
                            for k, h in enumerate(header)}))
    return out


def _parse_date(value: str) -> date:
    for fmt in ("%Y-%m-%d", "%Y/%m/%d"):
        try:
            day = datetime.strptime(value, fmt).date()
        except ValueError:
            continue
        if day.year >= 1900:
            return day
    raise ValueError(f"Unreadable date “{value}” (expected YYYY-MM-DD)")


def _parse_time(value: str) -> tuple[int, int, int]:
    for fmt in ("%H:%M", "%H:%M:%S", "%I:%M %p", "%I:%M:%S %p"):
        try:
            t = datetime.strptime(value.upper(), fmt)
            return t.hour, t.minute, t.second
        except ValueError:
            continue
    raise ValueError(f"Unreadable time “{value}” (expected HH:MM)")


def _parse_money(value: str) -> float | None:
    cleaned = value.replace("$", "").replace(",", "").strip()
    if not cleaned:
        return None
    amount = float(cleaned)
    if not math.isfinite(amount):
        raise ValueError(f"Unreadable amount “{value}”")
    return amount


# --- Employee matching ---------------------------------------------------------

def _name_index(employees: list[Employee]) -> dict[str, set[str]]:
    """Normalized name -> employee ids. Each employee is reachable by their
    full legal name and, if set, by preferred name + last name. Inactive
    employees are included: imported history may predate their leaving.
    Namesakes are also reachable by the role-qualified name the payroll CSV
    gives them (repo.display_names)."""
    labels = repo.display_names(employees)
    index: dict[str, set[str]] = {}
    for e in employees:
        keys = {_norm(e.name), _norm(labels[e.id])}
        if e.preferred_name.strip():
            keys.add(_norm(f"{e.preferred_name} {e.last_name}"))
        for k in keys:
            index.setdefault(k, set()).add(e.id)
    return index


# --- Overlap (duplicate) detection ---------------------------------------------

def _overlaps(a_in: datetime, a_out: datetime, b_in: datetime, b_out: datetime) -> bool:
    """Interval overlap; shifts that merely touch (one ends as the other
    starts) do not overlap. An open shift is passed as a zero-length interval
    at its clock-in, so it only blocks rows that span or share that moment."""
    return a_in == b_in or (a_in < b_out and b_in < a_out)


class _ExistingShifts:
    """Lazily loads the stored shifts of a week and answers 'does this employee
    already have a shift overlapping [ci, co)?'."""

    def __init__(self, wsw: int):
        self.wsw = wsw
        self._weeks: dict[date, list[Shift]] = {}

    def _week(self, ws: date) -> list[Shift]:
        if ws not in self._weeks:
            # With those corrected into this week from another.
            self._weeks[ws] = [s for shifts in repo.shifts_of_weeks([ws], self.wsw).values()
                               for s in shifts]
        return self._weeks[ws]

    def find_overlap(self, employee_id: str, ci: datetime, co: datetime) -> Shift | None:
        # A shift filed in the previous week can run past midnight into this
        # one, and a long shift can reach into the next week's file.
        first = week_start_for(ci, self.wsw) - timedelta(days=7)
        last = week_start_for(co, self.wsw)
        ws = first
        while ws <= last:
            for s in self._week(ws):
                if s.employee_id != employee_id:
                    continue
                s_in = parse_iso(s.clock_in)
                s_out = parse_iso(s.clock_out) if s.clock_out else s_in
                if _overlaps(ci, co, s_in, s_out):
                    return s
            ws += timedelta(days=7)
        return None


# --- Planning ------------------------------------------------------------------

def plan_import(text: str) -> ImportPlan:
    """Classify every itemized row of a payroll CSV. Reads only; never writes."""
    settings = repo.load_settings()
    wsw = settings.overtime.week_start_weekday
    employees = {e.id: e for e in repo.load_employees()}
    names = _name_index(list(employees.values()))
    existing = _ExistingShifts(wsw)
    accepted: dict[str, list[tuple[datetime, datetime, int]]] = {}  # emp -> (ci, co, line)

    plan = ImportPlan()
    for line, cells in _itemized_rows(text):
        title = cells.get("role", "")
        dept = cells.get("department", "")
        row = ImportRow(
            line=line,
            employee=cells.get("employee", ""),
            date=cells.get("date", ""),
            clock_in=cells.get("clock in", ""),
            clock_out=cells.get("clock out", ""),
            role=" — ".join(p for p in (title, dept) if p),
        )
        plan.rows.append(row)
        has_role = bool(title) and title != _NO_ROLE
        try:
            row_rate = _parse_money(cells.get("rate", "")) or 0.0
        except ValueError:
            row_rate = 0.0

        # Employee
        key = _norm(row.employee)
        ids = names.get(key, set())
        if not ids:
            row.status, row.reason = "error", "No employee with this name"
            if key:
                missing = plan.missing_employees.get(key)
                if missing is None:
                    words = row.employee.split()
                    missing = plan.missing_employees[key] = MissingEmployee(
                        key=key, name=row.employee,
                        first_name=" ".join(words[:-1]) or row.employee,
                        last_name=words[-1] if len(words) > 1 else "",
                    )
                missing.rows += 1
                if has_role:
                    # The export lists each person's shifts oldest first, so
                    # the last rate seen is the most recent.
                    missing.roles[(title, dept)] = row_rate
            continue
        if len(ids) > 1:
            row.status, row.reason = "error", "More than one employee has this name"
            continue
        emp = employees[next(iter(ids))]

        # Role: linked to the employee's current role of the same name when
        # there is one; otherwise offered for adding to their profile.
        role = next((r for r in emp.roles
                     if _norm(r.title) == _norm(title)
                     and _norm(r.department) == _norm(dept)), None)
        if has_role and role is None:
            mkey = "|".join((emp.id, _norm(title), _norm(dept)))
            mr = plan.missing_roles.get(mkey)
            if mr is None:
                mr = plan.missing_roles[mkey] = MissingRole(
                    key=mkey, employee_id=emp.id, employee_name=emp.name,
                    title=title, department=dept, rate=row_rate,
                )
            mr.rate = row_rate
            mr.rows += 1

        # Times
        if row.clock_out in _OPEN_MARKERS:
            row.status, row.reason = "skipped", "Open shift (no clock-out) — not imported"
            continue
        try:
            day = _parse_date(row.date)
            ci = datetime(day.year, day.month, day.day, *_parse_time(row.clock_in))
            out_text, offset = row.clock_out, 0
            m = _DAY_OFFSET.match(out_text)
            if m:
                out_text, offset = m.group(1), int(m.group(2))
            co = datetime(day.year, day.month, day.day, *_parse_time(out_text))
            co += timedelta(days=offset)
            if not m and co < ci:
                # Exports made before the "(+1 day)" marker existed showed an
                # overnight clock-out as a bare, earlier-looking time.
                co += timedelta(days=1)
            rate = _parse_money(cells.get("rate", ""))
            brk_text = cells.get("break (min)", "")
            brk = int(float(brk_text)) if brk_text else None
        except ValueError as exc:
            row.status, row.reason = "error", str(exc)
            continue
        except OverflowError:
            row.status, row.reason = "error", "Unreadable clock-out or break"
            continue
        if ci > now_local():
            row.status, row.reason = "error", "Clock-in is in the future"
            continue

        # Duplicates: against stored shifts, then against this file's rows.
        clash = existing.find_overlap(emp.id, ci, co)
        if clash is not None:
            row.status = "duplicate"
            row.reason = ("Matches a voided shift" if clash.voided
                          else "Already recorded (overlaps an existing shift)")
            continue
        earlier = next(((ln, a_in, a_out) for a_in, a_out, ln in accepted.get(emp.id, [])
                        if _overlaps(ci, co, a_in, a_out)), None)
        if earlier is not None:
            ln, a_in, a_out = earlier
            row.status = "conflict"
            row.reason = (f"Overlaps line {ln} ({a_in:%b %d %H:%M}–{a_out:%H:%M}); "
                          f"one person can't work both, so only line {ln} is "
                          "imported. Check the source.")
            continue
        accepted.setdefault(emp.id, []).append((ci, co, line))

        # Role snapshot: as recorded in the CSV (title, department, rate).
        if rate is None:
            rate = role.hourly_rate if role else None
        notes = []
        if has_role and role is None:
            notes.append("role not on employee's profile — pay kept as recorded")

        ci_iso, co_iso = to_iso(ci), to_iso(co)
        duration = hours_between(ci_iso, co_iso)
        row.shift = Shift(
            id=repo.new_id(),
            employee_id=emp.id,
            clock_in=ci_iso,
            clock_out=co_iso,
            role_id=role.id if role else None,
            role_title=title if has_role else None,
            department=dept if dept and dept != _NO_DEPARTMENT else None,
            hourly_rate=rate if (has_role or rate) else None,
            hours=round(duration, 2),
            auto_clocked_out="auto clock-out" in _norm(cells.get("flags", "")),
        )
        if brk is not None:
            auto_brk = payroll._break_minutes_for_shift(duration, row.shift.id, {}, settings)
            if brk != auto_brk:
                row.break_override = brk
                notes.append(f"break kept at {brk} min")
        row.reason = "; ".join(notes)
    return plan


def add_missing(
    plan: ImportPlan,
    new_employees: list[tuple[str, str, str]],
    new_roles: list[str],
) -> tuple[list[Employee], list[tuple[Employee, Role]]]:
    """
    Create employees and add roles the plan found missing.

    new_employees: (missing_employees key, first name, last name) to create,
    each with the roles (and latest rates) the file shows for them.
    new_roles: missing_roles keys to add to their existing employee.
    Returns (created employees, [(employee, added role)]) for the audit log.
    """
    employees = repo.load_employees()
    by_id = {e.id: e for e in employees}
    created: list[Employee] = []
    added: list[tuple[Employee, Role]] = []

    for key, first, last in new_employees:
        missing = plan.missing_employees.get(key)
        if missing is None or not first.strip() or not last.strip():
            continue
        emp = Employee(
            id=repo.new_id(), first_name=first.strip(), last_name=last.strip(),
            roles=[Role(id=repo.new_id(), title=t, department=d, hourly_rate=rate)
                   for (t, d), rate in missing.roles.items()],
        )
        employees.append(emp)
        created.append(emp)

    for mkey in new_roles:
        mr = plan.missing_roles.get(mkey)
        emp = by_id.get(mr.employee_id) if mr else None
        if emp is None:
            continue
        role = Role(id=repo.new_id(), title=mr.title, department=mr.department,
                    hourly_rate=mr.rate)
        emp.roles.append(role)
        added.append((emp, role))

    if created or added:
        repo.save_employees(employees)
    return created, added


def apply_import(plan: ImportPlan) -> list[Shift]:
    """Save the plan's new shifts (and any break overrides). Returns them."""
    wsw = repo.load_settings().overtime.week_start_weekday
    rows = plan.new_rows
    repo.add_imported_shifts(
        [r.shift for r in rows],
        {r.shift.id: r.break_override for r in rows if r.break_override is not None},
        wsw,
    )
    return [r.shift for r in rows]


# --- Pending uploads between preview and confirm --------------------------------
# The app is a single local process, so the uploaded text is simply held in
# memory under a random token until the admin confirms (or it expires). The
# confirm step re-plans from this text rather than trusting the preview.

_PENDING_TTL = timedelta(hours=1)
_PENDING_MAX = 5
_pending: dict[str, tuple[datetime, str, str]] = {}   # token -> (created, filename, text)
_pending_lock = threading.Lock()


def stash_upload(filename: str, text: str) -> str:
    token = uuid.uuid4().hex
    with _pending_lock:
        cutoff = now_local() - _PENDING_TTL
        for t in [t for t, (created, _, _) in _pending.items() if created < cutoff]:
            del _pending[t]
        while len(_pending) >= _PENDING_MAX:
            del _pending[min(_pending, key=lambda t: _pending[t][0])]
        _pending[token] = (now_local(), filename, text)
    return token


def take_upload(token: str) -> tuple[str, str] | None:
    """(filename, text) for a pending upload, removing it; None if unknown or
    expired."""
    with _pending_lock:
        item = _pending.pop(token, None)
    if item is None or item[0] < now_local() - _PENDING_TTL:
        return None
    return item[1], item[2]


# --- The steps: upload, add what's missing, confirm -----------------------------
# The same for the web page and the iPad and Mac app. A file that can't be read
# and a token that's used or expired raise ValueError with what to say.

class Expired(ValueError):
    """The upload was used, or dropped after an hour."""

    def __init__(self):
        super().__init__(EXPIRED)


@dataclass
class Pending:
    """An uploaded file and what importing it now would do."""
    filename: str
    text: str
    plan: ImportPlan

    def replan(self) -> None:
        self.plan = plan_import(self.text)

    def stash(self) -> str:
        """Keep the file for the next step. Returns the token for it."""
        return stash_upload(self.filename, self.text)


def read_upload(filename: str | None, data: bytes) -> Pending:
    if not data:
        raise ValueError(NO_FILE)
    if len(data) > MAX_UPLOAD_BYTES:
        raise ValueError(TOO_LARGE)
    text = decode_upload(data)
    return Pending(filename or "upload.csv", text, plan_import(text))


def take(token: str) -> Pending:
    """The upload ``token`` is for, planned against the data as it is now."""
    found = take_upload(token)
    if found is None:
        raise Expired()
    filename, text = found
    return Pending(filename, text, plan_import(text))


@dataclass
class Added:
    created: list[Employee]
    roles: list[tuple[Employee, Role]]
    # Names asked for but not added: both names are needed.
    skipped: list[str]
    message: str


def add_chosen(pending: Pending, names: list[tuple[str, str, str]], role_keys: list[str]) -> Added:
    """Add the chosen missing employees and roles (see add_missing), then
    plan the file again, so that their rows can be imported."""
    created, added = add_missing(pending.plan, names, role_keys)
    for e in created:
        audit.log(
            "employee_added", "admin", employee_id=e.id, first_name=e.first_name,
            last_name=e.last_name, active=e.active,
            roles=[r.model_dump() for r in e.roles],
            vacation_pay_percent=e.vacation_pay_percent, source="csv_import",
        )
    for e, role in added:
        audit.log(
            "employee_role_added", "admin", employee_id=e.id,
            role=role.model_dump(), source="csv_import",
        )
    parts = []
    if created:
        parts.append(f"Added {len(created)} employee(s)")
    if added:
        parts.append(f"added {len(added)} role(s)")
    missing = pending.plan.missing_employees
    skipped = [missing[key].name if key in missing else key for key, first, last in names
               if key not in missing or not first.strip() or not last.strip()]
    msg = (", ".join(parts) or "Nothing added") + " — preview updated."
    if skipped:
        msg += f" {len(skipped)} name(s) skipped: first and last name are both required."
    pending.replan()
    return Added(created, added, skipped, msg[0].upper() + msg[1:])


@dataclass
class Imported:
    shifts: list[Shift]
    skipped: int
    # The week the first of them is in (None: nothing was new).
    week: date | None
    message: str


def confirm(pending: Pending) -> Imported:
    """Save the new shifts of the plan, just made (see take): anything
    recorded since the preview is a duplicate in it."""
    added = apply_import(pending.plan)
    skipped = len(pending.plan.rows) - len(added)
    week = None
    if added:
        audit.log(
            "shifts_imported", "admin", filename=pending.filename, count=len(added),
            skipped=skipped, shift_ids=[s.id for s in added],
            first_clock_in=min(s.clock_in for s in added),
            last_clock_in=max(s.clock_in for s in added),
        )
        wsw = repo.load_settings().overtime.week_start_weekday
        week = week_start_for(min(parse_iso(s.clock_in) for s in added), wsw)
    return Imported(added, skipped, week, f"Imported {len(added)} shift(s)"
                    + (f", skipped {skipped}" if skipped else ""))
