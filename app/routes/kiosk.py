"""
Kiosk (employee-facing) routes. No login. The dashboard is sectioned by
department; each employee gets one tappable card per role they hold (a
multi-role employee, e.g. a cashier in Bowling who's also a bartender in
Restaurant, gets one card per role, in each department's section). Clicking a
card opens a confirm dialog (client-side, Alpine.js) pre-filled with the
current time, which the employee may edit before confirming the clock in/out.
The dialog also lists that employee's shifts so far in the current pay week
(Settings.pay_week) — each shift only, no totals or pay, since the kiosk has no
PIN and coworkers can see it. Someone clocked in can also take a break of a set
length from the dialog instead of clocking out (see app/breaks.py). Each card
also shows the role's published
schedule for today, and /schedule shows the published weeks (see
app/schedule.py): names, roles and times only, never pay.

The kiosk can be open on several PCs at once. Each board asks /kiosk/state
every few seconds and reloads itself when the board has changed (someone
clocked in at another PC, a schedule was published...), but only while nobody
is using it.
"""

from __future__ import annotations

from datetime import date, datetime, timedelta
from urllib.parse import quote_plus

from fastapi import APIRouter, Form, Request
from fastapi.responses import RedirectResponse

from .. import audit, board, breaks, punches, repo, versions
from ..deps import templates
from ..timeutil import (
    closest_to, elapsed, elapsed_hours, format_ampm, now_local, parse_iso, to_iso,
)

router = APIRouter()

# Server-side sanity bounds for the (editable) kiosk timestamp. The client
# warns about odd times, but only the server can enforce: a timestamp outside
# these bounds would file the shift in a week the open-shift scan
# (repo._OPEN_SCAN_WEEKS) never looks at, allowing a second "open" shift for
# the same employee and hiding the stray one from auto-clockout and payroll.
# The iPad and Mac app's clock may only run 2 minutes ahead (app/punches.py).
_MAX_FUTURE = timedelta(hours=24)
_MAX_PAST = punches.MAX_PAST


def _week_shifts(settings, now: datetime,
                 open_map: dict | None = None) -> tuple[datetime, dict[str, list[dict]]]:
    """board.week_shifts, pre-formatted for the kiosk."""
    start, by_emp = board.week_shifts(settings, now, open_map)
    return start, _week_rows(by_emp)


def _week_rows(by_emp: dict[str, list[board.Worked]]) -> dict[str, list[dict]]:
    def row(w: board.Worked) -> dict:
        ci = parse_iso(w.shift.clock_in)
        co = parse_iso(w.shift.clock_out) if w.shift.clock_out else None
        out = ""
        if co is not None:
            out = format_ampm(co) + (f" ({co:%a})" if co.date() != ci.date() else "")
        on_break = breaks.taken_minutes(w.shift)
        return {
            "day": f"{ci:%a %b} {ci.day}",
            "in": format_ampm(ci),
            "out": out,                       # "" while still clocked in
            # Without the breaks taken, as when they were clock-outs.
            "hours": round(elapsed_hours(ci, co) - on_break / 60, 2) if co else None,
            "break": on_break,                # minutes
            "role": w.shift.role_title or "",
            # Started in the previous pay week.
            **({"earlier": True} if w.started_earlier else {}),
        }
    return {emp_id: [row(w) for w in shifts] for emp_id, shifts in by_emp.items()}


def _open_breaks(shift) -> list[dict]:
    return [{"id": b.id, "minutes": b.minutes, "label": b.label,
             "start": to_iso(b.start), "end": to_iso(b.end), "back": format_ampm(b.end)}
            for b in breaks.spans(shift)]


def _today_text(p: board.Planned) -> str:
    """A card's shift today: "4:00 PM – 11:00 PM (break 7:00 PM)"."""
    return (f"{format_ampm(p.start)} – {format_ampm(p.end)}"
            + (f" (break {format_ampm(p.break_window[0])})" if p.break_window else ""))


def _blocked_cross_site(request: Request) -> RedirectResponse | None:
    """Cross-site POST guard: the kiosk's forms are unauthenticated, so a
    malicious website open in a browser on this PC could otherwise POST to
    them silently (form POSTs don't need CORS). Browsers send Sec-Fetch-Site on
    every request; anything cross-site is rejected. Requests without the
    header (curl, old browsers) are allowed — this guards drive-by browser
    abuse, not local tools."""
    sec_fetch_site = request.headers.get("sec-fetch-site", "")
    if sec_fetch_site and sec_fetch_site not in ("same-origin", "none"):
        return RedirectResponse("/?err=Blocked+cross-site+request", status_code=303)
    return None


def _board(settings) -> dict:
    """Everything the kiosk board shows that comes from the data (the
    fingerprint /kiosk/state compares is taken of this)."""
    data = board.load(settings, now_local())
    return {
        "sections": [{"department": name, "cards": [{
            "employee_id": c.employee.id,
            "role_id": c.role_id,
            "name": c.employee.short_name,  # kiosk shows first name + last initial
            "role_title": c.role_title,
            "department": c.department,
            "clocked_in": c.open is not None,
            # A different role's shift is open, so this card can't clock in.
            "blocked": c.blocked,
            "since": c.open.shift.clock_in if c.open else None,
            "scheduled": ", ".join(map(_today_text, c.scheduled)),
        } for c in cards]} for name, cards in data.departments],
        # employee id -> the breaks of the shift they're clocked in on.
        "breaks": {c.employee.id: _open_breaks(c.open.shift)
                   for _name, cards in data.departments for c in cards
                   if c.open and c.open.shift.breaks},
        "week_shifts": _week_rows(data.week_shifts),
        # Shown in the clock dialog: times and roles only, as on the public
        # schedule page.
        "upcoming": {emp_id: [{
            "day": f"{p.start:%a %b} {p.start.day}",
            "time": f"{format_ampm(p.start)} – {format_ampm(p.end)}",
            "role": p.role_title,
            "break": f"break {format_ampm(p.break_window[0])}" if p.break_window else "",
        } for p in shifts] for emp_id, shifts in data.upcoming.items()},
        "week_label": (f"{data.pay_week_start:%a %b} {data.pay_week_start.day}, "
                       f"{format_ampm(data.pay_week_start)}"),
        "clocked_in_count": data.clocked_in_count,
    }


@router.get("/")
def dashboard(request: Request, ok: str | None = None, err: str | None = None):
    settings = repo.load_settings()
    shown = _board(settings)
    return templates.TemplateResponse(
        request,
        "dashboard.html",
        {
            **shown,
            "state": versions.of(shown),
            "rules": board.dialog_rules(),
            "break_options": breaks.OPTIONS,
            "break_default": breaks.default_minutes(settings),
            # The same bounds clock() enforces, so the dialog can say so first.
            "max_future_hours": _MAX_FUTURE.total_seconds() / 3600,
            "max_past_hours": _MAX_PAST.total_seconds() / 3600,
            # The main PC's clock: the kiosk may be open on another PC.
            "server_now": to_iso(now_local()),
            "ok": ok,
            "err": err,
        },
    )


@router.get("/kiosk/state")
def kiosk_state():
    """The board's fingerprint, for a kiosk page to tell whether it's out of
    date. Like opening the board, it closes shifts left open too long."""
    return {"state": versions.of(_board(repo.load_settings()))}


@router.get("/schedule")
def staff_schedule(request: Request, week: str | None = None):
    """The published schedule for a week, one column per day (no login, so
    first name + last initial and times only). Draft weeks aren't shown."""
    today = now_local().date()
    try:
        ref = date.fromisoformat(week) if week else today
    except ValueError:
        ref = today
    shown = board.staff_week(ref, today)
    ws, time = shown.week_start, board.compact_time
    columns = [{
        "day": d.day, "hours": d.hours_label, "special": d.special_name,
        "shifts": [{
            "department": s.shift.department, "role_title": s.shift.role_title,
            "time": f"{time(s.planned.start)} – {time(s.planned.end)}",
            "break": (f"Break {time(b[0])} – {time(b[1])}" if (b := s.planned.break_window) else ""),
            "name": s.name, "employee_id": s.shift.employee_id or "",
            "open": s.shift.employee_id is None, "note": s.shift.note, "badge": s.badge,
        } for s in d.shifts],
    } for d in shown.days]
    return templates.TemplateResponse(request, "kiosk_schedule.html", {
        "week_start": ws, "week_end": ws + timedelta(days=6),
        "prev_week": ws - timedelta(weeks=1), "next_week": ws + timedelta(weeks=1),
        "this_week": shown.this_week, "today": today,
        "published": shown.published, "columns": columns,
        "departments": shown.departments,
        "people": [{"id": i, "name": n} for i, n in shown.people],
        "removed_count": shown.removed_count,
        "dept_color": shown.colors,
    })


@router.post("/clock")
def clock(
    request: Request,
    employee_id: str = Form(...),
    timestamp: str = Form(...),
    role_id: str | None = Form(None),
    clocked_in: str = Form(""),
):
    """
    Toggle the employee's clock state. The SERVER decides the action from the
    current state (authoritative — avoids races if two kiosks act at once).
    ``role_id`` is required to clock IN (which role is being worked); it's
    ignored when clocking out, since that just closes whatever shift is open.
    ``clocked_in`` says the card tapped showed them clocked in.
    """
    # NB: the auto-clockout sweep is intentionally NOT run up front. It runs
    # every minute and on the kiosk main page and admin pages. Running it
    # before the clock action could close a stale shift mid-request and flip
    # the in-vs-out decision. Two cases are handled explicitly below: an open
    # shift whose scheduled closing time has passed is closed at that time
    # instead, and one that was closed automatically while its card was still
    # on the screen isn't taken for a clock-in.

    if blocked := _blocked_cross_site(request):
        return blocked

    # Load settings and the employee once and reuse them below (avoids
    # re-reading admin.json / employees.json several times per clock action).
    settings = repo.load_settings()
    wsw = settings.overtime.week_start_weekday
    cs = settings.clock_safety
    employee = repo.get_employee(employee_id)
    if employee is None:
        return RedirectResponse("/?err=Unknown+employee", status_code=303)

    # Normalize the (possibly edited) timestamp to stored second precision.
    # In the hour that repeats when the clocks go back, a typed time means
    # the one nearest now.
    try:
        when = closest_to(parse_iso(timestamp), now_local())
        stamp = to_iso(when)
    except (ValueError, TypeError):
        return RedirectResponse("/?err=Invalid+time", status_code=303)

    # Enforce the sanity bounds (see _MAX_FUTURE/_MAX_PAST above).
    now = now_local()
    if when > now + _MAX_FUTURE:
        return RedirectResponse(
            "/?err=That+time+is+more+than+24+hours+in+the+future+—+check+the+date",
            status_code=303,
        )
    if when < now - _MAX_PAST:
        return RedirectResponse(
            "/?err=That+time+is+more+than+7+days+in+the+past+—+check+the+date",
            status_code=303,
        )

    buffer_seconds = cs.buffer_minutes * 60
    try:
        found = repo.find_open_shift(employee_id, wsw)
        if found is not None:
            week_start, open_shift = found
            # A closing time already passed (the kiosk page may have sat
            # un-refreshed since): close the shift AT that time, as the
            # schedule says, rather than at this tap's time.
            due = repo.scheduled_close(open_shift, settings)
            if due is not None and due <= now:
                repo.sweep_and_open_shifts(settings)
                note = punches.closing_note(employee.short_name, due)
                return RedirectResponse(f"/?err={quote_plus(note)}", status_code=303)
            # CRITICAL: measure how long the shift has ACTUALLY been open using
            # real wall-clock time (now - clock_in), NOT the employee-editable
            # submitted timestamp. A real long shift was clocked in hours ago, so
            # real elapsed time is always > buffer and it can never be deleted —
            # even if someone edits the clock-out field to near the clock-in
            # time. Only a shift genuinely opened moments ago (a true mis-tap)
            # can match the window.
            open_seconds = elapsed(parse_iso(open_shift.clock_in), now).total_seconds()
            if cs.enabled and 0 <= open_seconds <= buffer_seconds:
                # Undo an accidental clock-in: the shift was opened only moments
                # ago, so remove it entirely instead of recording a tiny shift.
                # remove_shift re-checks under the lock that it's still open, so a
                # clock-out that landed concurrently is never hard-deleted.
                repo.remove_shift(week_start, open_shift.id)
                audit.log(
                    "clock_in_cancelled", "kiosk",
                    employee_id=employee_id, name=employee.name,
                    shift_id=open_shift.id, clock_in=open_shift.clock_in, timestamp=stamp,
                )
                msg = f"{employee.short_name} clock-in undone"
            else:
                shift = repo.clock_out(employee_id, stamp, located=found)
                audit.log(
                    "clock_out", "kiosk", employee_id=employee_id, name=employee.name,
                    shift_id=shift.id, timestamp=stamp,
                )
                msg = f"{employee.short_name} clocked out"
        else:
            ended = repo.last_shift(employee_id, wsw) if clocked_in else None
            if ended is not None and ended.auto_clocked_out and not ended.edited:
                note = punches.closing_note(
                    employee.short_name, parse_iso(ended.clock_out),
                    at_closing=repo.closed_at_closing_time(ended, settings))
                return RedirectResponse(f"/?err={quote_plus(note)}", status_code=303)
            if not role_id:
                return RedirectResponse("/?err=Choose+a+role", status_code=303)
            # Undo an accidental clock-out: if this same-role shift was clocked
            # out within the buffer, re-open it so the original shift continues
            # rather than starting a fresh one. Uses real ``now`` as the
            # reference (like the delete path) so an edited clock-in timestamp
            # can't reach back and re-open an older shift.
            reopen = (
                repo.find_recent_closed_shift(
                    employee_id, to_iso(now), cs.buffer_minutes, role_id=role_id, wsw=wsw)
                if cs.enabled else None
            )
            if reopen is not None:
                reopen_week, reopen_shift = reopen
                repo.reopen_shift(reopen_week, reopen_shift.id)
                audit.log(
                    "clock_out_undone", "kiosk",
                    employee_id=employee_id, name=employee.name,
                    shift_id=reopen_shift.id, role_id=role_id, timestamp=stamp,
                )
                msg = f"{employee.short_name} clocked in"
            else:
                shift = repo.clock_in(employee_id, stamp, role_id, wsw=wsw, employee=employee)
                audit.log(
                    "clock_in", "kiosk", employee_id=employee_id, name=employee.name,
                    shift_id=shift.id, role_id=role_id, role_title=shift.role_title,
                    department=shift.department, timestamp=stamp,
                )
                msg = f"{employee.short_name} clocked in"
    except ValueError as exc:
        return RedirectResponse(f"/?err={str(exc).replace(' ', '+')}", status_code=303)

    return RedirectResponse(f"/?ok={quote_plus(msg)}", status_code=303)


@router.post("/break")
def take_break(
    request: Request,
    employee_id: str = Form(...),
    timestamp: str = Form(""),
    minutes: int = Form(0),
    break_id: str = Form(""),
    action: str = Form("save"),
):
    """
    Record a break on the shift someone is clocked in on: it starts at
    ``timestamp`` and ends by itself after ``minutes``. With ``break_id``,
    change that one, or take it off (``action`` "remove").
    """
    if blocked := _blocked_cross_site(request):
        return blocked
    employee = repo.get_employee(employee_id)
    if employee is None:
        return RedirectResponse("/?err=Unknown+employee", status_code=303)
    settings = repo.load_settings()
    now = now_local()
    name = employee.short_name

    def note(action: str, saved: breaks.Saved, **extra) -> None:
        audit.log(action, "kiosk", employee_id=employee_id, name=employee.name,
                  shift_id=saved.shift.id, break_start=to_iso(saved.span.start),
                  minutes=saved.span.minutes, **extra)

    try:
        if action == "remove":
            note("break_removed", breaks.remove(employee_id, break_id, settings))
            msg = f"{name} break removed"
        else:
            try:
                start = closest_to(parse_iso(timestamp), now)
            except (ValueError, TypeError):
                return RedirectResponse("/?err=Invalid+time", status_code=303)
            saved = breaks.save(employee_id, start, minutes, settings, break_id, now)
            if saved.before:
                note("break_changed", saved, old_break_start=to_iso(saved.before.start),
                     old_minutes=saved.before.minutes)
            else:
                note("break_added", saved)
            msg = (f"{name} on break until {format_ampm(saved.span.end)}"
                   if elapsed(now, saved.span.end) > timedelta(0)
                   else f"{name} break saved: {saved.span.label}")
    except ValueError as exc:
        return RedirectResponse(f"/?err={quote_plus(str(exc))}", status_code=303)
    return RedirectResponse(f"/?ok={quote_plus(msg)}", status_code=303)
