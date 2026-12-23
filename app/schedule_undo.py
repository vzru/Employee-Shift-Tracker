"""
Undo and redo for the schedule's draft (the Undo and Redo buttons on the
week, day and month views).

RECORDING: every action that changes draft shifts runs inside
``recording(label)``. While it runs, schedule._update_week (the one place a
week's schedule.json is written) notes, for each week it writes, the week's
draft shifts before the first change and after the latest one. When the
action ends, one entry goes on the undo list: for each week whose draft
really changed, the shifts to put back and a fingerprint of the shifts as
the action left them. An action that changed nothing leaves no entry.
Recordings inside a recording join it, so one click is one entry.

WHICH PAGE: a page (the week or day view, or the month view's weeks) offers
the newest entry that touches the weeks it shows: one the change was made
in, or one it was made from ("pages": copying a week forward, or
duplicating shifts into next week, changes only other weeks, but Undo on
the page it was done from should take it back). A change made on the month
view has as its page only the week it was done on (routes/schedule.py
_recording), not every week the month shows.

SAFE ACROSS PCs: an entry is undone only if each of its weeks still has
exactly the draft the change left (the fingerprint). If anything changed one
of those weeks since (another PC, another page, a change that isn't
recorded), Undo names that week and refuses rather than throw the later
change away. So an older change to one week can still be undone after newer
changes to other weeks. Only the newest entry for a page is offered, never
an older one behind it.

Undo only puts back draft shifts: whether the week is published, the
published copy, its history, absences and the auto-fill record are left
alone. Redo is the same in reverse, and moves the entry back to the undo
list. Each list keeps its newest UNDO_LIMIT entries; a new change drops the
redo entries for the weeks it touches.

data/schedule_undo.json::

    {"undo": [entry, ...], "redo": [entry, ...]}            # newest last
    entry = {"id", "label", "at", "by" ("admin"/"manager"), "pc" (another PC only),
             "weeks": {"YYYY-MM-DD": {"shifts": [ScheduledShift, ...],
                                       "expect": "<fingerprint of that week's draft now>"}},
             "pages": ["YYYY-MM-DD", ...]}   # optional: weeks shown, not changed
"""

from __future__ import annotations

from collections import Counter
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import date
from typing import Any, Iterable, Iterator, Optional

from . import audit, paths, repo, storage, versions
from .models import Employee, ScheduledShift
from .timeutil import now_local, parse_iso, to_iso

# Changes kept on each of the undo and redo lists.
UNDO_LIMIT = 30


def fingerprint(shifts: Iterable[Any]) -> str:
    """The version of a week's draft shifts: models, or dicts as saved (a
    dict is read through the model, so defaults it lacks don't count)."""
    return versions.of([s if isinstance(s, ScheduledShift) else ScheduledShift(**s)
                        for s in shifts])


# --- Recording ---------------------------------------------------------------

@dataclass
class Recording:
    """One action's changes while it runs. ``label`` may be changed before
    the action ends (e.g. once it knows how many shifts it changed);
    ``shown`` are the weeks of the page it was done from."""
    label: str
    shown: set[date] = field(default_factory=set)
    before: dict[date, list[dict]] = field(default_factory=dict)
    after: dict[date, list[dict]] = field(default_factory=dict)

    def wants_before(self, week_start: date) -> bool:
        return week_start not in self.before

    def note_before(self, week_start: date, shifts: list[ScheduledShift]) -> None:
        self.before.setdefault(week_start, [s.model_dump(mode="json") for s in shifts])

    def note_after(self, week_start: date, shifts: list[ScheduledShift]) -> None:
        self.after[week_start] = [s.model_dump(mode="json") for s in shifts]


# The recording of the action the current request is running, if any. Each
# request runs in its own copy of the context, and recording() resets it.
_current: ContextVar[Optional[Recording]] = ContextVar("schedule_undo_recording", default=None)


def active() -> Optional[Recording]:
    """The recording that writes should be noted in, or None."""
    return _current.get()


@contextmanager
def recording(label: str, shown: Iterable[date] = ()) -> Iterator[Recording]:
    """Record every change to draft shifts made inside as one undo entry
    (pushed when the block ends, even if it raises after some writes).
    ``shown``: the weeks the page it's done from shows, where Undo offers it
    even if it changed other weeks only."""
    outer = _current.get()
    if outer is not None:
        outer.shown.update(shown)
        yield outer
        return
    rec = Recording(label, set(shown))
    token = _current.set(rec)
    try:
        yield rec
    finally:
        _current.reset(token)
        _push(rec)


@contextmanager
def _not_recording() -> Iterator[None]:
    token = _current.set(None)
    try:
        yield
    finally:
        _current.reset(token)


def _empty() -> dict:
    return {"undo": [], "redo": []}


def _clean(data: Any) -> dict:
    """The file's lists, tolerating a missing or hand-damaged file."""
    if not isinstance(data, dict):
        return _empty()
    return {k: [e for e in data.get(k) or [] if isinstance(e, dict) and isinstance(e.get("weeks"), dict)]
            for k in ("undo", "redo")}


def _touches(entry: dict) -> set[str]:
    """The weeks an entry is offered on: those it changed and those shown
    on the page it was done from."""
    return set(entry["weeks"]) | {w for w in entry.get("pages") or [] if isinstance(w, str)}


def _load() -> dict:
    return _clean(storage.read_json(paths.schedule_undo_file(), default=None))


def _push(rec: Recording) -> None:
    weeks = {}
    for ws in sorted(set(rec.before) & set(rec.after)):
        if fingerprint(rec.before[ws]) != fingerprint(rec.after[ws]):
            weeks[ws.isoformat()] = {"shifts": rec.before[ws], "expect": fingerprint(rec.after[ws])}
    if not weeks:
        return
    entry = {"id": repo.new_id(), "label": rec.label, "at": to_iso(now_local()),
             "by": audit.signed_in_as.get(), "weeks": weeks}
    pages = sorted(ws.isoformat() for ws in rec.shown if ws.isoformat() not in weeks)
    if pages:
        entry["pages"] = pages
    if audit.from_pc.get():
        entry["pc"] = audit.from_pc.get()
    touched = _touches(entry)

    def mutate(data: Any) -> dict:
        data = _clean(data)
        data["undo"] = (data["undo"] + [entry])[-UNDO_LIMIT:]
        data["redo"] = [e for e in data["redo"] if not touched & _touches(e)]
        return data
    storage.update_json(paths.schedule_undo_file(), default=None, mutator=mutate)


# --- Undo and redo -----------------------------------------------------------

@dataclass
class Target:
    """What a page's Undo (or Redo) button would do: the newest entry that
    touches the page's weeks, and whether it can be done (``why`` not)."""
    id: str
    label: str
    ok: bool
    why: str = ""

    def to_json(self) -> dict:
        return {"id": self.id, "label": self.label, "ok": self.ok, "why": self.why}


class UndoError(Exception):
    """An undo or redo that was refused; the message is for people."""


def _keys(weeks: Iterable[date]) -> set[str]:
    return {w.isoformat() for w in weeks}


def _newest(entries: list[dict], keys: set[str]) -> Optional[dict]:
    return next((e for e in reversed(entries) if keys & _touches(e)), None)


def _changed_week(entry: dict) -> Optional[date]:
    """The first of the entry's weeks whose draft isn't as the entry expects
    (changed since), or None when it can be applied."""
    from .schedule import load_week
    for key in sorted(entry["weeks"]):
        try:
            ws = date.fromisoformat(key)
        except ValueError:
            continue
        w = entry["weeks"][key]
        if fingerprint(load_week(ws).shifts) != (w.get("expect") if isinstance(w, dict) else None):
            return ws
    return None


def _why(kind: str, entry: dict, ws: date) -> str:
    after = "after it" if kind == "undo" else "after it was undone"
    return (f"Can't {kind} \"{entry.get('label', '')}\": the week of {ws:%b} {ws.day} was changed "
            f"{after} (on another PC or page).")


def _target(kind: str, weeks: Iterable[date], data: Optional[dict] = None) -> Optional[Target]:
    entry = _newest((data or _load())[kind], _keys(weeks))
    if entry is None:
        return None
    changed = _changed_week(entry)
    return Target(id=str(entry.get("id")), label=str(entry.get("label", "")), ok=changed is None,
                  why=_why(kind, entry, changed) if changed else "")


def undo_target(weeks: Iterable[date]) -> Optional[Target]:
    """What Undo would undo on a page showing ``weeks``, or None."""
    return _target("undo", weeks)


def redo_target(weeks: Iterable[date]) -> Optional[Target]:
    """What Redo would redo on a page showing ``weeks``, or None."""
    return _target("redo", weeks)


def targets(weeks: Iterable[date]) -> tuple[Optional[Target], Optional[Target]]:
    """(undo_target, redo_target) for a page, reading the file once."""
    weeks, data = list(weeks), _load()
    return _target("undo", weeks, data), _target("redo", weeks, data)


def _apply(kind: str, entry_id: str, weeks: Optional[Iterable[date]]) -> dict:
    from .schedule import _update_week
    other = "redo" if kind == "undo" else "undo"
    with storage.locked():
        data = _load()
        entry = (_newest(data[kind], _keys(weeks)) if weeks is not None
                 else next((e for e in reversed(data[kind]) if e.get("id") == entry_id), None))
        if entry is None or entry.get("id") != entry_id:
            done = "undone" if kind == "undo" else "redone"
            raise UndoError(f"Nothing was {done}: that change was already {done}, or the schedule "
                            f"changed since this page was opened (maybe on another PC). "
                            f"Check the {kind.capitalize()} button again.")
        changed = _changed_week(entry)
        if changed:
            raise UndoError(_why(kind, entry, changed))
        try:
            plan = [(date.fromisoformat(key), key, [ScheduledShift(**s) for s in w["shifts"]])
                    for key, w in sorted(entry["weeks"].items())]
        except (ValueError, TypeError, KeyError) as exc:       # a hand-damaged file
            raise UndoError(f"Can't {kind} \"{entry.get('label', '')}\": its record in "
                            f"schedule_undo.json is damaged.") from exc
        back = {}
        with _not_recording():
            for ws, key, restore in plan:
                was: list[dict] = []

                def change(w, restore=restore, was=was) -> None:
                    was.extend(s.model_dump(mode="json") for s in w.shifts)
                    w.shifts = restore
                _update_week(ws, change)
                back[key] = {"shifts": was, "expect": fingerprint(restore)}
        moved = {**entry, "weeks": back}
        data[kind] = [e for e in data[kind] if e is not entry]
        data[other] = (data[other] + [moved])[-UNDO_LIMIT:]
        storage.write_json(paths.schedule_undo_file(), data)
    return moved


def apply_undo(entry_id: str, weeks: Optional[Iterable[date]] = None) -> dict:
    """Put back the draft shifts from before the change ``entry_id`` and move
    it to the redo list. With ``weeks``, only if it is still what Undo offers
    for them. Returns the entry; raises UndoError when refused."""
    return _apply("undo", entry_id, weeks)


def apply_redo(entry_id: str, weeks: Optional[Iterable[date]] = None) -> dict:
    """Make an undone change again (see apply_undo)."""
    return _apply("redo", entry_id, weeks)


# --- Labels --------------------------------------------------------------------

def plural(n: int, word: str) -> str:
    return f"{n} {word}{'' if n == 1 else 's'}"


def day_label(d: date) -> str:
    """"Fri Nov 13"."""
    return f"{d:%a %b} {d.day}"


def week_label(ws: date) -> str:
    """"the week of Nov 8"."""
    return f"the week of {ws:%b} {ws.day}"


def _given(e: Employee) -> str:
    return e.preferred_name.strip() or (e.first_name.strip().split() or [""])[0]


class Names:
    """Short names for undo labels: the given name ("Ana"), or the first
    name and last initial when two people share it ("Ana R.")."""

    def __init__(self, employees: list[Employee]):
        self.by_id = {e.id: e for e in employees}
        counts = Counter(_given(e).casefold() for e in employees)
        self._shared = {k for k, n in counts.items() if n > 1}

    def person(self, employee_id: Optional[str]) -> str:
        e = self.by_id.get(employee_id) if employee_id else None
        if e is None:
            return "someone"
        given = _given(e)
        return given if given and given.casefold() not in self._shared else (e.short_name or e.name)

    def shift(self, s: ScheduledShift) -> str:
        """"Ana's Fri shift", or "the open Cook shift on Fri"."""
        day = f"{parse_iso(s.start):%a}"
        if not s.employee_id:
            return f"the open {s.role_title} shift on {day}"
        return f"{self.person(s.employee_id)}'s {day} shift"
