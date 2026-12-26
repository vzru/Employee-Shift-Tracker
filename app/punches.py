"""
Clock-ins and clock-outs from the iPad and Mac app: what each one does, and
why it can be refused. The rules are section 5 of docs/apple-api/CONTRACT.md.

Unlike a tap on the web board (routes/kiosk.clock), which switches whatever
state the employee is in, a punch says what it is ("in" or "out") and when,
and can arrive days later from a device that was offline. Each has an id made
by the device. It's kept on the shift it changed and in data/api/punches.json,
so a punch sent again (its answer was lost) gets the first answer back instead
of being done twice.

Punches run under the sweep lock (repo.sweeping), so nothing is closed
automatically while one is worked out; each finds, decides and writes inside
one hold of storage.locked().

data/api/punches.json, entries dropped after 30 days::

    {"<punch id>": {"received_at", "device_id", "employee_id", "action",
                    "time", "recorded_offline", "status", "code", "result",
                    "message", "shift_id", "week_key", "wrote",
                    "late_correction", "undo"}}

``status`` is the HTTP status it was answered with, or "undone". ``wrote`` is
the clock-in or clock-out it stored, which can differ from ``time``, or null
if it changed nothing. ``undo`` is the first answer to undoing it.
"""

from __future__ import annotations

import traceback
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta
from typing import Callable, Optional

from . import audit, paths, repo, review, storage
from .models import Employee, Shift
from .timeutil import (
    elapsed, elapsed_hours, format_ampm, instant, now_local, parse_iso, to_iso, week_start_for,
)

IN, OUT = "in", "out"

# The device's clock may run this far ahead; the time is then stored as now.
MAX_AHEAD = timedelta(minutes=2)
MAX_PAST = timedelta(days=7)
# A clock-out this soon after a shift was closed at closing time is the usual
# tap on the way out; later, it's more likely a missed clock-in.
LATE_OUT_HOURS = 6
# A clock-out this soon after a real one is the same person tapping again.
REPEAT_OUT_HOURS = 1
KEEP = timedelta(days=30)
MAX_BATCH = 100

UNDONE = "undone"


@dataclass(frozen=True)
class Punch:
    id: str
    employee_id: str
    action: str                     # IN or OUT
    time: datetime                  # the PC's wall time, as everywhere
    role_id: Optional[str] = None   # for IN
    recorded_offline: bool = False


@dataclass(frozen=True)
class Sender:
    """The approved device a punch came from."""
    id: str
    name: str


@dataclass(frozen=True)
class Answer:
    """What a punch did (``result``) or why it was refused (``code``)."""
    status: int
    message: str
    result: str = ""        # clocked_in, clocked_out, closed_at_closing_time or undone
    code: str = ""
    # The shift it's about, and the week whose file holds it.
    week_key: Optional[date] = None
    shift: Optional[Shift] = None
    duplicate: bool = False
    reason: str = ""        # why undoing was refused
    # Kept in punches.json:
    wrote: Optional[str] = None
    late_correction: bool = False


Located = tuple[date, Shift]


class Refused(Exception):
    def __init__(self, answer: Answer):
        super().__init__(answer.code)
        self.answer = answer


class _Apart(Exception):
    """A clock-in and the clock-out after it aren't one shift: answer them one
    after the other. ``late``: the clock-in as one saved offline."""

    def __init__(self, late: bool):
        super().__init__(late)
        self.late = late


_FAILED = Answer(500, "Something went wrong on the main PC. Try again.", code="server_error")


def _refuse(status: int, code: str, message: str, about: Optional[Located] = None,
            reason: str = "") -> Refused:
    week_key, shift = about or (None, None)
    return Refused(Answer(status, message, code=code, week_key=week_key, shift=shift,
                          reason=reason))


# --- Times --------------------------------------------------------------------

def _clock(dt: datetime) -> str:
    return format_ampm(dt).replace("AM", "am").replace("PM", "pm")


def _when(dt: datetime, now: datetime) -> str:
    """"3:02 pm", with the day when it isn't today."""
    day = "" if dt.date() == now.date() else f" on {dt:%a, %b} {dt.day}"
    return _clock(dt) + day


def closing_note(name: str, at: datetime, at_closing: bool = True) -> str:
    """For someone clocking out of a shift that was already closed
    automatically: at closing time, or after too many hours."""
    return (f"{name} was automatically clocked out{' at closing time' if at_closing else ''}, "
            f"{at:%a} {format_ampm(at)}. Ask a manager if that's wrong.")


def _begins(s: Shift) -> datetime:
    return instant(parse_iso(s.clock_in))


def _ends(s: Shift) -> datetime:
    """When it ended, as an instant; an open shift hasn't."""
    return instant(parse_iso(s.clock_out)) if s.clock_out else datetime.max


def _contains(s: Shift, at: datetime) -> bool:
    return _begins(s) <= at < _ends(s)


def _overlaps(s: Shift, begins: datetime, ends: datetime) -> bool:
    return _begins(s) < ends and begins < _ends(s)


# --- One request ----------------------------------------------------------------

class _Run:
    """The punches of one request: read once at the start, stored at the end.
    Made and used under the sweep lock."""

    def __init__(self, sender: Sender):
        self.sender = sender
        self.now = now_local()
        self.settings = repo.load_settings()
        self.wsw = self.settings.overtime.week_start_weekday
        self.employees = {e.id: e for e in repo.load_employees()}
        repo.sweep(self.settings, self.now)
        self.entries: dict[str, dict] = storage.read_json(paths.punches_file(), default={})
        # Punch ids on shifts whose entry was lost (the app stopped between
        # saving the shift and punches.json): id -> its week, shift and action.
        self.on_shifts = {
            s[key]: (week, s["id"], action)
            for week, s in repo.recent_shifts(self.wsw)
            for key, action in (("in_punch_id", IN), ("out_punch_id", OUT))
            if s.get(key) and s[key] not in self.entries}
        self.new_entries: dict[str, dict] = {}
        self.new_reviews: list[dict] = []

    def save(self) -> None:
        """Store the answers, and what a manager should look at."""
        def add(entries: dict) -> dict:
            kept = {k: e for k, e in entries.items()
                    if self.now - parse_iso(e["received_at"]) < KEEP}
            return {**kept, **self.new_entries}
        with storage.locked():
            if self.new_entries:
                storage.update_json(paths.punches_file(), {}, add, compact=True)
            if self.new_reviews:
                review.add(self.new_reviews)

    # -- Reading --

    def shifts_of(self, employee_id: str) -> list[Located]:
        """The employee's shifts in the recent weeks, without voided ones."""
        return [(week, Shift(**s)) for week, s in repo.recent_shifts(self.wsw)
                if s.get("employee_id") == employee_id and not s.get("voided")]

    def shift_now(self, week_key: Optional[date], shift_id: Optional[str]) -> Optional[Located]:
        """A shift as it is now; None if it was removed or voided since."""
        if week_key is None:
            return None
        return next(((week_key, s) for s in repo.load_week_shifts(week_key)
                     if s.id == shift_id and not s.voided), None)

    # -- A punch sent again --

    def repeat(self, p: Punch) -> Optional[Answer]:
        """The answer to a punch that was sent before, or None for a new one."""
        entry = self.entries.get(p.id)
        if entry is not None:
            same = ((entry["employee_id"], entry["action"]) == (p.employee_id, p.action)
                    and instant(parse_iso(entry["time"])) == instant(p.time))
        elif p.id in self.on_shifts:
            # What time was sent isn't known any more, only what was stored.
            week, shift_id, action = self.on_shifts[p.id]
            shift = next(s for s in repo.load_week_shifts(week) if s.id == shift_id)
            same = (shift.employee_id, action) == (p.employee_id, p.action)
            if same:
                entry = self._entry_again(p, week, shift)
        else:
            return None
        if not same:
            return Answer(409, "That punch was already sent with something else in it.",
                          code="punch_id_reused")
        week_key = date.fromisoformat(entry["week_key"]) if entry["week_key"] else None
        _, shift = self.shift_now(week_key, entry["shift_id"]) or (None, None)
        answer = Answer(200, "", duplicate=True, week_key=week_key, shift=shift)
        if entry["status"] == UNDONE:
            return replace(answer, result=UNDONE, message=entry["undo"]["message"])
        return replace(answer, status=entry["status"], message=entry["message"],
                       result=entry["result"], code=entry["code"])

    def _entry_again(self, p: Punch, week: date, shift: Shift) -> dict:
        """The entry of a punch that's on a shift but was never stored."""
        answer = self._done(p, (week, shift))
        if (repo.closed_at_closing_time(shift, self.settings)
                and (p.action == OUT or p.recorded_offline)):
            closed = self._at_closing(p, (week, shift))
            answer = replace(answer, result=closed.result, message=closed.message)
        self._keep(p, answer)
        if p.action == OUT and shift.in_punch_id:
            self._review_if_long(p, week, shift)
        return self.entries[p.id]

    # -- Answers --

    def _name(self, employee_id: str) -> str:
        employee = self.employees.get(employee_id)
        return employee.short_name if employee else ""

    def _done(self, p: Punch, located: Located) -> Answer:
        week, shift = located
        stamp = shift.clock_in if p.action == IN else shift.clock_out
        at = _when(parse_iso(stamp or to_iso(p.time)), self.now)
        return Answer(201 if p.action == IN else 200,
                      f"{self._name(p.employee_id)} clocked {p.action} at {at}",
                      result=f"clocked_{p.action}", week_key=week, shift=shift, wrote=stamp)

    def _at_closing(self, p: Punch, located: Located) -> Answer:
        """The shift ends at closing time. ``wrote`` is left out: usually the
        punch changed nothing."""
        week, shift = located
        return Answer(200, closing_note(self._name(p.employee_id), parse_iso(shift.clock_out)),
                      result="closed_at_closing_time", week_key=week, shift=shift)

    def _keep(self, p: Punch, a: Answer) -> None:
        """Note a punch's answer, for save()."""
        entry = {
            "received_at": to_iso(self.now), "device_id": self.sender.id,
            "employee_id": p.employee_id, "action": p.action, "time": to_iso(p.time),
            "recorded_offline": p.recorded_offline, "status": a.status, "code": a.code,
            "result": a.result, "message": a.message,
            "shift_id": a.shift.id if a.shift else None,
            "week_key": a.week_key.isoformat() if a.week_key else None,
            "wrote": a.wrote, "late_correction": a.late_correction, "undo": None,
        }
        self.entries[p.id] = self.new_entries[p.id] = entry

    def _finish(self, p: Punch, a: Answer) -> Answer:
        """Log a new punch, keep its answer, and list it for review if it was
        refused in a way nobody would notice."""
        shift, details = a.shift, {}
        if a.code:
            action, details["code"] = "punch_refused", a.code
        else:
            action = f"clock_{p.action}"
            details["result"] = a.result
        if shift is not None:
            details.update(shift_id=shift.id, clock_in=shift.clock_in, clock_out=shift.clock_out)
        if p.action == IN and not a.code:
            details.update(role_id=shift.role_id, role_title=shift.role_title,
                           department=shift.department)
        if a.late_correction:
            details["note"] = f"clock-out sent late from {self.sender.name}"
        employee = self.employees.get(p.employee_id)
        audit.log(action, "kiosk", employee_id=p.employee_id,
                  name=employee.name if employee else None, punch_id=p.id, punch=p.action,
                  timestamp=a.wrote, punch_time=to_iso(p.time), received_at=to_iso(self.now),
                  recorded_offline=p.recorded_offline, device=self.sender.name, **details)
        self._keep(p, a)
        if a.code == "needs_review":
            self._review(review.LATE_OUT, p, a.code, a.week_key, shift)
        elif a.code and p.recorded_offline:
            self._review(review.OFFLINE_REFUSED, p, a.code, a.week_key, shift)
        return a

    def _review(self, kind: str, p: Punch, code: str, week: Optional[date],
                shift: Optional[Shift]) -> None:
        self.new_reviews.append(review.item(
            kind, punch_id=p.id, employee_id=p.employee_id, action=p.action, time=to_iso(p.time),
            device=self.sender.name, code=code, shift_id=shift.id if shift else None,
            week_key=week.isoformat() if week else None))

    def _review_if_long(self, out: Punch, week: date, shift: Shift) -> None:
        """A shift whose clock-in and clock-out came together, longer than the
        automatic clock-out limit: online, it would have been closed."""
        limit = self.settings.auto_clockout
        if limit.enabled and (shift.hours or 0) > limit.threshold_hours:
            self._review(review.LONG_PAIR, out, review.LONG_PAIR, week, shift)

    # -- The rules --

    def one(self, p: Punch, late: bool = False) -> Answer:
        """A new punch on its own. ``late``: a clock-in that counts as saved
        offline, whatever it says."""
        with storage.locked():
            try:
                answer = self._in(p, late or p.recorded_offline) if p.action == IN else self._out(p)
            except Refused as refused:
                answer = refused.answer
            return self._finish(p, answer)

    def _known(self, p: Punch) -> Employee:
        employee = self.employees.get(p.employee_id)
        if employee is None:
            raise _refuse(404, "employee_not_found", "Unknown employee")
        return employee

    def _in_bounds(self, p: Punch) -> None:
        """Measured against now, when the punch arrived."""
        late_by = elapsed(p.time, self.now)
        if -late_by > MAX_AHEAD:
            raise _refuse(400, "time_in_future", "That time is more than 2 minutes from now. "
                                                 "Check the date and AM/PM.")
        if late_by > MAX_PAST:
            raise _refuse(400, "too_old", "That time is more than 7 days ago. Check the date, or "
                                          "ask a manager to add the shift.")

    def _stamp(self, p: Punch) -> datetime:
        """The time to store: a little ahead of now counts as now."""
        return min(p.time, self.now, key=instant)

    def _may_clock_in(self, p: Punch) -> Employee:
        """Whether the employee may clock in at all, whatever else is
        recorded."""
        employee = self._known(p)
        name = employee.short_name
        if not employee.active:
            raise _refuse(409, "employee_inactive", f"{name} isn't active any more. Ask a manager.")
        if not p.role_id:
            raise _refuse(400, "role_required", "Choose a role")
        if all(r.id != p.role_id for r in employee.roles):
            raise _refuse(409, "role_not_held",
                          f"{name} doesn't have that role any more. Choose another one.")
        self._in_bounds(p)
        return employee

    def _free(self, employee: Employee, begins: datetime, ends: datetime = datetime.max,
              but: Optional[str] = None) -> None:
        """Nothing else is recorded for the employee between two instants (no
        end: from then on), leaving out the shift ``but``."""
        others = [(w, s) for w, s in self.shifts_of(employee.id) if s.id != but]
        for week, s in sorted(others, key=lambda o: _begins(o[1])):
            if _overlaps(s, begins, ends):
                span = _when(parse_iso(s.clock_in), self.now)
                span += f" to {_when(parse_iso(s.clock_out), self.now)}" if s.clock_out else ", still open"
                raise _refuse(409, "overlaps_shift",
                              f"{employee.short_name} already has a shift then ({span}). "
                              "Ask a manager to fix it.", (week, s))

    def _not_clocked_in(self, employee: Employee, before: datetime = datetime.max) -> None:
        """The employee has no open shift (that began before an instant)."""
        for week, s in self.shifts_of(employee.id):
            if s.clock_out is None and _begins(s) < before:
                raise _refuse(409, "already_clocked_in",
                              f"{employee.short_name} is already clocked in, since "
                              f"{_when(parse_iso(s.clock_in), self.now)}.", (week, s))

    def _in(self, p: Punch, late: bool) -> Answer:
        employee = self._may_clock_in(p)
        at = self._stamp(p)
        self._not_clocked_in(employee)
        self._free(employee, instant(at))
        # Sent late, a closing time that passed since the tap closes it, as it
        # would have then. Otherwise only closing times from now on count, as
        # for a backdated tap on the web board.
        shift = repo.clock_in(
            employee.id, to_iso(at), p.role_id, wsw=self.wsw, employee=employee,
            opened_at=to_iso(at if late else self.now), punch_id=p.id,
            close_if_due=(self.settings, self.now) if late else None)
        located = (week_start_for(at, self.wsw), shift)
        if shift.clock_out:
            return replace(self._at_closing(p, located), status=201, wrote=shift.clock_in)
        return self._done(p, located)

    def _out(self, p: Punch) -> Answer:
        employee = self._known(p)
        self._in_bounds(p)
        at = self._stamp(p)
        moment = instant(at)
        shifts = self.shifts_of(employee.id)
        # Its shift, whoever recorded the clock-in. (Two could only both hold
        # this moment if someone entered them so: then the open one.)
        within = [(w, s) for w, s in shifts if _contains(s, moment)]
        if within:
            located = max(within, key=lambda o: (o[1].clock_out is None, _begins(o[1])))
            return self._out_of(p, employee, located, at)

        earlier = [(w, s) for w, s in shifts if _begins(s) <= moment]
        if earlier:
            week, last = max(earlier, key=lambda o: _begins(o[1]))
            since = moment - _ends(last)
            if (repo.closed_at_closing_time(last, self.settings)
                    and since <= timedelta(hours=LATE_OUT_HOURS)):
                return self._at_closing(p, (week, last))
            if ((last.edited or not last.auto_clocked_out)
                    and since <= timedelta(hours=REPEAT_OUT_HOURS)):
                raise self._already_out(employee, (week, last))
        if any(s.clock_out is None for _, s in shifts):
            raise _refuse(400, "out_before_in",
                          "Clock-out time cannot be before the clock-in time.",
                          next((w, s) for w, s in shifts if s.clock_out is None))
        raise _refuse(409, "not_clocked_in", f"{employee.short_name} isn't clocked in.")

    def _already_out(self, employee: Employee, located: Located) -> Refused:
        at = _when(parse_iso(located[1].clock_out), self.now)
        return _refuse(409, "already_clocked_out",
                       f"{employee.short_name} already clocked out at {at}.", located)

    def _out_of(self, p: Punch, employee: Employee, located: Located, at: datetime) -> Answer:
        """A clock-out during ``located``."""
        week, shift = located
        if shift.clock_out is None:
            self._free(employee, _begins(shift), instant(at), but=shift.id)
            shift = repo.clock_out(employee.id, to_iso(at), located=located, punch_id=p.id)
            return self._done(p, (week, shift))
        if not shift.auto_clocked_out:
            raise self._already_out(employee, located)
        # Closed automatically, later than they really left: this is the real
        # clock-out, if the shift is still as it was closed.
        limit = self.settings.auto_clockout
        close = repo.scheduled_close(shift, self.settings)
        if (shift.edited or (close is not None and instant(at) > instant(close))
                or (limit.enabled
                    and elapsed_hours(parse_iso(shift.clock_in), at) > limit.threshold_hours)):
            raise _refuse(409, "needs_review",
                          "That shift was already closed, so this clock-out wasn't recorded. "
                          "A manager will see it and check the shift.", located)
        shift = repo.correct_auto_clock_out(week, shift.id, to_iso(at), p.id)
        return replace(self._done(p, (week, shift)), late_correction=True)

    # -- A clock-in and the clock-out after it --

    def pair(self, first: Punch, then: Punch) -> tuple[Answer, Answer]:
        """A clock-in whose very next punch is a clock-out: one closed shift,
        checked as the span it is. Anything that's wrong with it as a pair is
        answered punch by punch."""
        with storage.locked():
            try:
                clocked_in, clocked_out = self._as_one(first, then)
            except Refused as refused:
                return self._finish(first, refused.answer), self.one(then)
            except _Apart as apart:
                return self.one(first, late=apart.late), self.one(then)
            return self._finish(first, clocked_in), self._finish(then, clocked_out)

    def _as_one(self, first: Punch, then: Punch) -> tuple[Answer, Answer]:
        """The pair filed as one shift."""
        employee = self._may_clock_in(first)
        try:
            self._in_bounds(then)
        except Refused:
            raise _Apart(late=False) from None
        begins, ends = self._stamp(first), self._stamp(then)
        stamp = to_iso(begins)
        close = repo.scheduled_close({"clock_in": stamp, "opened_at": stamp}, self.settings)
        at_closing = close is not None and instant(close) < instant(ends)
        if at_closing:
            if instant(ends) - instant(close) > timedelta(hours=LATE_OUT_HOURS):
                # Too long after closing to be this shift's clock-out: the
                # clock-in stands alone, and its shift ends at that closing
                # time.
                raise _Apart(late=True)
            ends = close
        self._not_clocked_in(employee, before=instant(ends))
        self._free(employee, instant(begins), instant(ends))
        shift = repo.add_shift(
            employee.id, stamp, to_iso(ends), first.role_id, wsw=self.wsw, employee=employee,
            opened_at=stamp, punch_ids=(first.id, then.id), auto_clocked_out=at_closing)
        located = (week_start_for(begins, self.wsw), shift)
        clocked_out = (replace(self._at_closing(then, located), wrote=shift.clock_out)
                       if at_closing else self._done(then, located))
        self._review_if_long(then, *located)
        return self._done(first, located), clocked_out

    # -- Undoing one --

    def undo(self, punch_id: str) -> Answer:
        """Take back a mistaken tap, soon after it and while nothing else has
        touched its shift. Asked again, the first answer."""
        entry = self.entries.get(punch_id)
        if entry is None:
            raise _refuse(404, "punch_not_found", "There's no such clock-in or clock-out to undo.")
        if entry["device_id"] != self.sender.id:
            raise _refuse(403, "not_your_punch",
                          "Only the device it was made on can undo that. Ask a manager.")
        week_key = date.fromisoformat(entry["week_key"]) if entry["week_key"] else None
        if entry["status"] == UNDONE:
            first = entry["undo"]
            return Answer(200, first["message"], result=UNDONE, week_key=week_key,
                          shift=Shift(**first["shift"]) if first["shift"] else None)
        shift = self._undoable(entry, week_key)

        name = self._name(entry["employee_id"])
        if entry["action"] == IN:
            repo.remove_shift(week_key, shift.id)
            action, message, left = "clock_in_cancelled", f"{name} clock-in undone", None
        else:
            repo.reopen_shift(week_key, shift.id)
            action, message = "clock_out_undone", f"{name} clock-out undone"
            left = self.shift_now(week_key, shift.id)[1]
        employee = self.employees.get(entry["employee_id"])
        audit.log(action, "kiosk", employee_id=entry["employee_id"],
                  name=employee.name if employee else None, shift_id=shift.id, punch_id=punch_id,
                  clock_in=shift.clock_in, clock_out=shift.clock_out, device=self.sender.name)
        self.entries[punch_id] = self.new_entries[punch_id] = {
            **entry, "status": UNDONE, "undo": {
                "at": to_iso(self.now), "message": message,
                "shift": left.model_dump(exclude={"hourly_rate"}) if left else None}}
        return Answer(200, message, result=UNDONE, week_key=week_key, shift=left)

    def _undoable(self, entry: dict, week_key: Optional[date]) -> Shift:
        """The shift a punch wrote, if the punch can still be undone."""
        def no(reason: str, message: str) -> Refused:
            return _refuse(409, "undo_unavailable", f"{message} Ask a manager to fix the shift.",
                           reason=reason)

        safety = self.settings.clock_safety
        if not safety.enabled:
            raise _refuse(409, "undo_off", "Undo is turned off. Ask a manager to fix the shift.")
        if entry["late_correction"]:
            raise no("late_correction", "That clock-out was sent late, so it can't be undone here.")
        if elapsed(parse_iso(entry["time"]), self.now) > timedelta(minutes=safety.buffer_minutes):
            raise no("too_late", "It's too late to undo that.")
        _, shift = self.shift_now(week_key, entry["shift_id"]) or (None, None)
        stored = shift and (shift.clock_in if entry["action"] == IN else shift.clock_out)
        # A clock-in is undone by removing its shift, so only while it's open.
        if (not stored or not entry["wrote"] or shift.edited
                or instant(parse_iso(stored)) != instant(parse_iso(entry["wrote"]))
                or (entry["action"] == IN and shift.clock_out)):
            raise no("shift_changed", "That shift has changed since, so it can't be undone here.")
        if entry["action"] == OUT and any(
                s.clock_out is None or _begins(s) >= _ends(shift)
                for _, s in self.shifts_of(entry["employee_id"]) if s.id != shift.id):
            raise no("other_shift", "There's another shift after that one, so it can't be undone "
                                    "here.")
        return shift


# --- What the API calls ---------------------------------------------------------

def punch(p: Punch, sender: Sender) -> Answer:
    """One punch, as it happens."""
    with repo.sweeping():
        run = _Run(sender)
        with storage.locked():
            answer = run.repeat(p) or run.one(p)
            run.save()
    return answer


def undo(punch_id: str, sender: Sender) -> Answer:
    with repo.sweeping():
        run = _Run(sender)
        with storage.locked():
            try:
                answer = run.undo(punch_id)
            except Refused as refused:
                return refused.answer
            run.save()
    return answer


def batch(punches: list[Punch], sender: Sender) -> list[Answer]:
    """Punches saved while a device was offline: an answer for each, in the
    order given. No shift is closed automatically between them, so a clock-in
    and clock-out from days ago make the shift that was really worked."""
    answers: dict[int, Answer] = {}
    failed: set[str] = set()

    def attempt(mine: list[int], do: Callable[[], tuple[Answer, ...]]) -> None:
        """Answer punches of one employee. If that breaks, their later ones
        aren't tried, so no clock-out is applied without its clock-in; nobody
        else's are held up."""
        employee_id = punches[mine[0]].employee_id
        if employee_id not in failed:
            try:
                answers.update(zip(mine, do()))
                return
            except Exception:
                traceback.print_exc()
                failed.add(employee_id)
        answers.update((i, _FAILED) for i in mine)

    def again(p: Punch) -> tuple[Answer, ...]:
        answer = run.repeat(p)
        return (answer,) if answer else ()

    with repo.sweeping():
        run = _Run(sender)
        # Ones sent before are answered first, and take no part in the rest.
        first_copy: dict[str, int] = {}
        for i, p in enumerate(punches):
            if first_copy.setdefault(p.id, i) == i:
                attempt([i], lambda: again(p))
        # Then the new ones, by when they happened. At the same moment, an
        # employee's clock-out goes before their clock-in: a role change.
        order = sorted((i for i in first_copy.values() if i not in answers),
                       key=lambda i: instant(punches[i].time))
        lanes: dict[str, list[int]] = {}
        for i in order:
            lanes.setdefault(punches[i].employee_id, []).append(i)
        for lane in lanes.values():
            lane.sort(key=lambda i: (instant(punches[i].time), punches[i].action == IN))
        for i in order:
            lane = lanes[punches[i].employee_id]
            if not lane:
                continue
            paired = [punches[j].action for j in lane[:2]] == [IN, OUT]
            mine = [lane.pop(0) for _ in range(2 if paired else 1)]
            now = [punches[j] for j in mine]
            attempt(mine, lambda: run.pair(*now) if paired else (run.one(*now),))
        # Last, further copies of the same punch in this batch.
        for i, p in enumerate(punches):
            if i not in answers:
                if answers[first_copy[p.id]] is _FAILED:
                    answers[i] = _FAILED
                else:
                    attempt([i], lambda: again(p))
        run.save()
    return [answers[i] for i in range(len(punches))]
