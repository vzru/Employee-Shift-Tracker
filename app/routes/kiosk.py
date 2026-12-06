"""
Kiosk (employee-facing) routes. No login. The dashboard is sectioned by
department; each employee gets one tappable card per role they hold (a
multi-role employee, e.g. a cashier in Bowling who's also a bartender in
Restaurant, gets one card per role, in each department's section). Clicking a
card opens a confirm dialog (client-side, Alpine.js) pre-filled with the
current time, which the employee may edit before confirming the clock in/out.
The dialog also lists that employee's shifts so far in the current pay week
(Settings.pay_week) — each shift only, no totals or pay, since the kiosk has no
PIN and coworkers can see it. Each card also shows the role's published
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

from .. import audit, hours, payroll, repo, schedule, versions
from ..deps import templates
from ..timeutil import (
    closest_to, elapsed, elapsed_hours, format_ampm, now_local, parse_hhmm, parse_iso,
    pay_week_start_for, to_iso, week_start_for,
)

router = APIRouter()

# Server-side sanity bounds for the (editable) kiosk timestamp. The client
# warns about odd times, but only the server can enforce: a timestamp outside
# these bounds would file the shift in a week the open-shift scan
# (repo._OPEN_SCAN_WEEKS) never looks at, allowing a second "open" shift for
# the same employee and hiding the stray one from auto-clockout and payroll.
_MAX_FUTURE = timedelta(hours=24)
_MAX_PAST = timedelta(days=7)


def _week_shifts(settings, now: datetime,
                 open_map: dict | None = None) -> tuple[datetime, dict[str, list[dict]]]:
    """(pay-week start, employee_id -> that employee's non-voided shifts
    clocked in this pay week, oldest first, pre-formatted for the kiosk).
    A shift still open (``open_map``: employee_id -> open Shift) is listed
    even when it began before the pay week, so someone clocking out after an
    overnight shift sees it rather than "No shifts yet this week"."""
    pw_time = parse_hhmm(settings.pay_week.start_time)
    start = pay_week_start_for(now, settings.pay_week.weekday, pw_time)
    end = start + timedelta(days=7)
    wsw = settings.overtime.week_start_weekday
    by_emp: dict[str, list[tuple[datetime, dict]]] = {}
    # The pay week can straddle two storage weeks.
    for ws in sorted(payroll._week_keys_for_range(start, end, wsw)):
        for sh in repo.load_week_shifts(ws):
            ci = parse_iso(sh.clock_in)
            if sh.voided or not (start <= ci < end):
                continue
            co = parse_iso(sh.clock_out) if sh.clock_out else None
            out = ""
            if co is not None:
                out = format_ampm(co) + (f" ({co:%a})" if co.date() != ci.date() else "")
            by_emp.setdefault(sh.employee_id, []).append((ci, {
                "day": f"{ci:%a %b} {ci.day}",
                "in": format_ampm(ci),
                "out": out,                       # "" while still clocked in
                "hours": round(elapsed_hours(ci, co), 2) if co else None,
                "role": sh.role_title or "",
            }))
    for emp_id, sh in (open_map or {}).items():
        ci = parse_iso(sh.clock_in)
        if ci < start:
            by_emp.setdefault(emp_id, []).append((ci, {
                "day": f"{ci:%a %b} {ci.day}",
                "in": format_ampm(ci),
                "out": "",
                "hours": None,
                "role": sh.role_title or "",
                "earlier": True,                  # started in the previous pay week
            }))
    return start, {e: [d for _, d in sorted(items, key=lambda t: t[0])]
                   for e, items in by_emp.items()}


def _board(settings) -> dict:
    """Everything the kiosk board shows that comes from the data (the
    fingerprint /kiosk/state compares is taken of this)."""
    # One pass: auto-close stale shifts AND get the current open map (avoids
    # scanning the week files twice).
    _closed, open_map = repo.sweep_and_open_shifts(settings)
    employees = [e for e in repo.load_employees() if e.active]
    week_start, week_shifts = _week_shifts(settings, now_local(), open_map)
    # Only employees with a card on the kiosk (the page embeds this list).
    active_ids = {e.id for e in employees}
    week_shifts = {k: v for k, v in week_shifts.items() if k in active_ids}

    # Today's published shifts, by (employee, department, role title).
    scheduled: dict[tuple[str, str, str], list[str]] = {}
    for sh in schedule.published_on(now_local().date(), settings.overtime.week_start_weekday):
        if sh.employee_id:
            key = (sh.employee_id, sh.department.casefold(), sh.role_title.casefold())
            b = schedule.break_window(sh)
            scheduled.setdefault(key, []).append(
                f"{format_ampm(parse_iso(sh.start))} – {format_ampm(parse_iso(sh.end))}"
                + (f" (break {format_ampm(b[0])})" if b else ""))

    # Each employee's published shifts for the next 7 days (shown in the
    # clock dialog: times and roles only, as on the public schedule page).
    now = now_local()
    upcoming: dict[str, list[dict]] = {}
    wsw = settings.overtime.week_start_weekday
    for ws in sorted({week_start_for(now, wsw), week_start_for(now + timedelta(days=7), wsw)}):
        for sh in schedule.load_week(ws).published_shifts or []:
            st, en = parse_iso(sh.start), parse_iso(sh.end)
            if sh.employee_id in active_ids and en > now and st < now + timedelta(days=7):
                upcoming.setdefault(sh.employee_id, []).append((st, {
                    "day": f"{st:%a %b} {st.day}", "time": f"{format_ampm(st)} – {format_ampm(en)}",
                    "role": sh.role_title,
                    "break": f"break {format_ampm(b[0])}" if (b := schedule.break_window(sh)) else ""}))
    upcoming = {k: [d for _, d in sorted(v, key=lambda t: t[0])] for k, v in upcoming.items()}

    cards = []
    for e in employees:
        open_shift = open_map.get(e.id)
        matched_open_role = False
        for role in e.roles:
            is_open_role = open_shift is not None and open_shift.role_id == role.id
            matched_open_role = matched_open_role or is_open_role
            cards.append({
                "employee_id": e.id,
                "role_id": role.id,
                "name": e.short_name,  # kiosk shows first name + last initial
                "role_title": role.title,
                "department": role.department,
                "clocked_in": is_open_role,
                # A different role's shift is open, so this card can't clock in.
                "blocked": open_shift is not None and not is_open_role,
                "since": open_shift.clock_in if is_open_role else None,
                "scheduled": ", ".join(scheduled.get(
                    (e.id, role.department.casefold(), role.title.casefold()), [])),
            })
        if open_shift is not None and not matched_open_role:
            # The open shift's role was since edited/removed from the employee.
            # Still show a card (from the shift's own snapshot) so they can
            # clock out — never get stuck with no way to close an open shift.
            cards.append({
                "employee_id": e.id,
                "role_id": open_shift.role_id or "",
                "name": e.short_name,
                "role_title": open_shift.role_title or "(role removed)",
                "department": open_shift.department or "(no department)",
                "clocked_in": True,
                "blocked": False,
                "since": open_shift.clock_in,
                "scheduled": "",
            })

    # Section by department (alphabetical), then by name/role. Cards keep their
    # place when someone clocks in, so staff always find themselves in the
    # same spot; the card's colour shows who's in.
    by_department: dict[str, list[dict]] = {}
    for c in cards:
        by_department.setdefault(c["department"], []).append(c)
    for dept_cards in by_department.values():
        dept_cards.sort(key=lambda c: (c["name"].lower(), c["role_title"].lower()))
    sections = [
        {"department": dept, "cards": by_department[dept]}
        for dept in sorted(by_department.keys(), key=str.lower)
    ]

    return {
        "sections": sections,
        "week_shifts": week_shifts,
        "upcoming": upcoming,
        "week_label": f"{week_start:%a %b} {week_start.day}, {format_ampm(week_start)}",
        "clocked_in_count": sum(1 for e in employees if e.id in open_map),
    }


@router.get("/")
def dashboard(request: Request, ok: str | None = None, err: str | None = None):
    board = _board(repo.load_settings())
    return templates.TemplateResponse(
        request,
        "dashboard.html",
        {
            **board,
            "state": versions.of(board),
            # The same bounds clock() enforces, so the dialog can say so first.
            "max_future_hours": _MAX_FUTURE.total_seconds() / 3600,
            "max_past_hours": _MAX_PAST.total_seconds() / 3600,
            # The main PC's clock: the kiosk may be open on another PC.
            "server_now": to_iso(now_local()),
            "ok": ok,
            "err": err,
        },
    )


def _compact_time(dt: datetime) -> str:
    """"4 PM" / "4:30 PM", short enough for a seven-column week."""
    h = dt.hour % 12 or 12
    m = f":{dt.minute:02d}" if dt.minute else ""
    return f"{h}{m} {'AM' if dt.hour < 12 else 'PM'}"


@router.get("/kiosk/state")
def kiosk_state():
    """The board's fingerprint, for a kiosk page to tell whether it's out of
    date. Like opening the board, it closes shifts left open too long."""
    return {"state": versions.of(_board(repo.load_settings()))}


@router.get("/schedule")
def staff_schedule(request: Request, week: str | None = None):
    """The published schedule for a week, one column per day (no login, so
    first name + last initial and times only). Draft weeks aren't shown."""
    settings = repo.load_settings()
    wsw = settings.overtime.week_start_weekday
    today = now_local().date()
    try:
        ref = date.fromisoformat(week) if week else today
    except ValueError:
        ref = today
    ws = week_start_for(ref, wsw)
    week = schedule.load_week(ws)
    published = week.published_shifts
    # New or changed since the version published before this one.
    previous = schedule.previous_published(week)
    added = changed = set()
    removed: list = []
    if published is not None and previous is not None:
        added, changed, removed = schedule.compare_versions(previous, published)
    employees = repo.load_employees()
    names = {e.id: e.short_name for e in employees}
    week_days = [ws + timedelta(days=i) for i in range(7)]
    open_hours = hours.days_hours(week_days, settings)

    columns = []
    for d in week_days:
        items = []
        for sh in sorted(published or [], key=lambda s: (s.start, s.department.lower())):
            st, en = parse_iso(sh.start), parse_iso(sh.end)
            if st.date() != d:
                continue
            items.append({
                "department": sh.department, "role_title": sh.role_title,
                "time": f"{_compact_time(st)} – {_compact_time(en)}",
                "break": (f"Break {_compact_time(b[0])} – {_compact_time(b[1])}"
                          if (b := schedule.break_window(sh)) else ""),
                "name": names.get(sh.employee_id, "") if sh.employee_id else "",
                "employee_id": sh.employee_id or "",
                "open": sh.employee_id is None, "note": sh.note,
                "badge": "New" if sh.id in added else ("Changed" if sh.id in changed else ""),
            })
        dh = open_hours[d]
        columns.append({"day": d, "shifts": items,
                        "hours": (f"{_compact_time(dh.open)} – {_compact_time(dh.close)}" if dh.is_open
                                  else "" if dh.unset else "Closed"),
                        "special": dh.source if dh.kind != "regular" else ""})

    departments = sorted({sh.department for sh in published or []}, key=str.lower)
    people = sorted({(sh.employee_id, names.get(sh.employee_id, "")) for sh in published or []
                     if sh.employee_id}, key=lambda p: p[1].lower())
    return templates.TemplateResponse(request, "kiosk_schedule.html", {
        "week_start": ws, "week_end": ws + timedelta(days=6),
        "prev_week": ws - timedelta(weeks=1), "next_week": ws + timedelta(weeks=1),
        "this_week": week_start_for(today, wsw), "today": today,
        "published": published is not None, "columns": columns,
        "departments": departments,
        "people": [{"id": i, "name": n} for i, n in people],
        "removed_count": len(removed),
        "dept_color": schedule.department_colors(settings, employees, departments),
    })


@router.post("/clock")
def clock(
    request: Request,
    employee_id: str = Form(...),
    timestamp: str = Form(...),
    role_id: str | None = Form(None),
):
    """
    Toggle the employee's clock state. The SERVER decides the action from the
    current state (authoritative — avoids races if two kiosks act at once).
    ``role_id`` is required to clock IN (which role is being worked); it's
    ignored when clocking out, since that just closes whatever shift is open.
    """
    # NB: the auto-clockout sweep is intentionally NOT run up front. It runs on
    # the kiosk main page and admin pages; a successful clock in/out redirects
    # to the main page, which sweeps there. Running it before the clock action
    # could close a stale shift mid-request and flip the in-vs-out decision.
    # The one exception is handled explicitly below: an open shift whose
    # scheduled closing time has passed is closed at that time instead.

    # Cross-site POST guard: /clock is unauthenticated (kiosk), so a malicious
    # website open in a browser on this PC could otherwise POST here silently
    # (form POSTs don't need CORS). Browsers send Sec-Fetch-Site on every
    # request; anything cross-site is rejected. Requests without the header
    # (curl, old browsers) are allowed — this guards drive-by browser abuse,
    # not local tools.
    sec_fetch_site = request.headers.get("sec-fetch-site", "")
    if sec_fetch_site and sec_fetch_site not in ("same-origin", "none"):
        return RedirectResponse("/?err=Blocked+cross-site+request", status_code=303)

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
                note = (f"{employee.short_name} was automatically clocked out at closing "
                        f"time, {due:%a} {format_ampm(due)}. Ask a manager if that's wrong.")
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
