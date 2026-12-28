"""
Writes a human-readable README into the /data folder, documenting the on-disk
schema so the JSON files are usable WITHOUT the app. It's written on first run
and rewritten when the app is updated and the text changes, so it always
describes the files this version writes.
"""

from __future__ import annotations

from . import paths, storage

DATA_README = """\
# Data folder - Employee Shift Tracker

This folder holds all of your live payroll data as plain, human-readable JSON.
It lives NEXT TO the application (the .exe) and persists between runs. Everything
here is usable without the app - you can open the files in any text editor.

Back up your data by copying this entire `data` folder somewhere safe.

The app writes this README and rewrites it when it's updated, so it always
describes the files that version writes. Keep your own notes in another file.

## Files

### employees.json
An array of employees. Employee NAMES are stored ONLY in this file. Each
employee has a list of ROLES; one employee can hold several, each with its own
department and hourly rate (e.g. a cashier in Bowling who's also a bartender
in Restaurant). "active": false means the employee is HIDDEN from the kiosk
but kept here for the record (employees are deactivated, never deleted, so
historical shifts always resolve to a name). "vacation_pay_percent" is that
employee's vacation pay accrual rate (Ontario ESA minimum 4%; 6% once they
reach 5 years of service), used by the payroll export. "preferred_name" is
optional; when set it replaces the first name on the kiosk display (the legal
first/last are still kept for records and payroll). "student": true means the
employee is paid at Ontario's student minimum wage (under 18, 28 h/week or less
in the school year); payroll checks their shifts against that rate.
"fixed_hours" is for salaried employees, who don't clock in: each entry pays
"hours" a week in one position from the pay week starting on "start" until that
position's next entry (0 stops them), at the pay rate it was made with.
    [
      {
        "id": "a1b2c3d4e5f6", "first_name": "Jane", "last_name": "Doe",
        "preferred_name": "", "active": true,
        "vacation_pay_percent": 4.0, "student": false,
        "roles": [
          { "id": "r1", "title": "Cashier", "department": "Bowling", "hourly_rate": 17.6 },
          { "id": "r2", "title": "Bartender", "department": "Restaurant", "hourly_rate": 18.5 }
        ],
        "fixed_hours": [
          { "id": "f1", "start": "2026-06-28", "hours": 40.0, "role_id": "r1",
            "role_title": "Cashier", "department": "Bowling", "hourly_rate": 17.6 }
        ]
      }
    ]

### admin.json
The admin password hash and the shared manager password hash (bcrypt - never
plaintext; manager_password_hash is null while manager access is off) and the settings
(the business name shown in headers and printouts, break deduction, overtime, dated minimum wage rates, automatic clock-out, the business's
regular weekly open hours, and the clock in/out safety window that forgives kiosk mis-taps). Do not edit the hash by
hand; reset the password with:  EmployeeShiftTracker.exe --reset-admin

### secret.json
A random key used to sign the admin login session cookie for THIS installation,
and to make the versions that stop two PCs undoing each other's edits. Keep it
private. Deleting it just logs admins out (and a page left open has to be
reloaded before it can save).

### network.json  (optional)
Other PCs on the network (Admin > Settings > Other PCs on the network):
whether they may connect, the port, the approved PCs (name, when approved,
when last used, last address, and a SHA-256 hash of the random key in that
PC's browser cookie, or that the iPad and Mac app keeps - never the key
itself) and the codes waiting for approval. A PC's "permissions" say what it
may do besides clocking in and out: "admin" (manager and admin sign-in) and
"cash" (cash counts in the app); null means it was approved before there were
permissions, and reads as admin only. A waiting code has its "source" ("web"
for a browser, "api" for the app) and, from the app, the "name" and "platform"
("ipad" or "mac") it gave. Removing a PC's entry signs it out; deleting the
file turns the feature off and signs every other PC out.

### api/  (optional)
What the JSON API for the iPad and Mac app keeps. api/idempotency.json holds
the answers given in the last 24 hours to requests that aren't safe to repeat,
so one sent twice (its answer was lost) isn't done twice: by device, sign-in,
address and key, a SHA-256 of what was sent, and the answer, which can include
pay when the admin asked. Safe to delete.
api/punches.json holds every clock-in and clock-out the app sent in the last 30
days, by the id the device gave it: when it was received ("received_at") and
from which device ("device_id"), who, "in" or "out", the time, whether it was
saved while the device was offline ("recorded_offline"), and what it was
answered ("status", "code", "result", "message"). "shift_id" and "week_key" say
which shift it's about, "wrote" is the clock-in or clock-out it stored there
(null if it changed nothing), "late_correction" is true when it replaced an
automatic clock-out, and "undo" is the answer to undoing it. If it's deleted,
clock-ins and clock-outs can't be undone in the app, and one that was refused
is looked at afresh if it's sent again. The shifts themselves aren't affected.
api/review.json is the list "Clock-ins and clock-outs to check" on the admin
home: ones that couldn't be recorded, or that look wrong ("kind", "code"), with
the employee, the time, the device and the shift if there is one. Items go when
someone dismisses them, or after 60 days.

### https/  (optional)
The certificates other PCs connect with over HTTPS: ca.pem / ca-key.pem (this
PC's own certificate authority, made once; other PCs install ca.pem) and
server.pem / server-key.pem (what the server shows, remade at start-up when
this PC's name or address changes). The -key files are private keys: never
copy or share them. The daily backup leaves this folder out. If it's deleted,
a new authority is made, and every other PC has to install the new
certificate.

### <YYYY>/week-<YYYY-MM-DD>/shifts.json
Shifts are organised by WORK WEEK, keyed by the week's start date (folder name
is the start date itself, so there's no ambiguous week-numbering scheme). The
work week's start day (default Sunday) is configurable in Admin > Settings and
also drives overtime calculation. The <YYYY> folder uses the week START date's
year, even for a week that runs into the next calendar year.

Each shift stores IDs only (never the name), plus a SNAPSHOT of the role that
was picked at clock-in (title/department/hourly_rate) so a later change to
that role's rate never rewrites the pay of shifts already worked, and the
raw "hours" (clock_out - clock_in, not break-adjusted) once clocked out:
    [
      {
        "id": "f6e5d4c3b2a1",
        "employee_id": "a1b2c3d4e5f6",
        "clock_in":  "2026-07-06T09:00:00",
        "clock_out": "2026-07-06T17:30:00",
        "role_id": "r1",
        "role_title": "Cashier",
        "department": "Bowling",
        "hourly_rate": 17.6,
        "hours": 8.5,
        "auto_clocked_out": false,
        "opened_at": "2026-07-06T09:00:05",
        "in_punch_id": null,
        "out_punch_id": null,
        "edited": false,
        "voided": false,
        "breaks": [
          { "id": "0a1b2c3d4e5f", "start": "2026-07-06T13:00:00", "minutes": 30 }
        ]
      }
    ]
A shift with "clock_out": null is still OPEN (the person has not clocked out);
"hours" stays null until it's closed. Timestamps are local system time in ISO
8601 (no timezone) - daylight saving time is IGNORED, so an overnight shift on
the March/November changeover night is off by one real hour; correct it in
Admin > Shifts if it matters. Shifts recorded before roles existed have null role_id/
role_title/department/hourly_rate. "auto_clocked_out": true means the shift
was closed by the automatic-clock-out safety net (Admin > Settings), not a
real clock-out — the recorded clock_out is the scheduled closing time, or, for
a shift left open past the configured threshold (default 24h), when the app
noticed (it checks every minute while it runs), not necessarily the true end
time. "opened_at" is when the clock-in was made, which can be later than the
time picked for it: only closing times after both count (null in older shifts
and ones entered by hand). "in_punch_id" and
"out_punch_id" are the ids of the iPad and Mac app's clock-in and clock-out
(see api/), null for any other. "edited": true means someone changed the
shift's times or break by hand after it was recorded (the audit log keeps
what they were); it is never cleared. "voided": true is a SOFT DELETE — the shift is
kept here for the record but excluded from payroll, the Shifts summary, and
clock-state logic; an admin can restore it. Shifts are voided, never removed
from disk. "breaks" are the unpaid breaks taken from the clock-in screen, in
steps of 15 minutes; payroll takes off the part of each that's inside the
shift, in place of the automatic break deduction.

### <YYYY>/week-<YYYY-MM-DD>/adjustments.json  (optional)
Per-shift unpaid-break overrides, kept out of shifts.json so shift records stay
minimal. Keyed by shift id:
    { "f6e5d4c3b2a1": { "minutes": 0 } }
`minutes` is the unpaid break to deduct for that one shift regardless of the
breaks recorded on it and the automatic rule (0 = no break was taken).

### <YYYY>/week-<YYYY-MM-DD>/schedule.json  (optional)
The week's PLANNED shifts from Admin > Schedule. A plan only: payroll never
reads it, and it never clocks anyone in or out. "shifts" is the draft being
edited; "published_shifts" is the copy shown on the kiosk's Schedule page,
frozen when the week was last published (null = not published). A shift
with "employee_id": null is an OPEN shift (no one assigned yet). The role is
named by department + title. "end" may be the next morning. Shifts made by
"repeat weekly" share a "series_id". "last_autofill" remembers the last
auto-fill's assignments so it can be undone; "history" keeps the last 10
published versions; "absences" records why a scheduled shift wasn't worked
({shift id: {reason: "sick" or "excused", note}}). Older files may still have
"previous_draft" and "previous_label" (the old "Restore previous draft"):
they are ignored, and dropped the next time the week is saved.
    {
      "published_at": "2026-11-05T14:12:00",
      "shifts": [
        {
          "id": "5c1e0b9a7d42", "employee_id": "a1b2c3d4e5f6",
          "department": "Restaurant", "role_title": "Bartender",
          "start": "2026-11-13T16:00:00", "end": "2026-11-14T01:00:00",
          "break_minutes": 30, "note": "League night", "series_id": null
        }
      ],
      "published_shifts": [ ...the same shape... ]
    }

### schedule_templates.json  (optional)
Saved week templates: shifts by day of the week (0 = the week's first day)
and "HH:MM" times (an end at or before the start is the next morning), with
or without employees.

### schedule_undo.json  (optional)
The schedule's Undo and Redo lists, newest last. Each list keeps the last
30 changes to each week, and the last 80 changes in all; the file is
written on one line to keep it small. Each change has a "label" (what the
button's tooltip names), "at" (when), "by" ("admin" or "manager", named on
the button when it isn't who is signed in), "pc" (only when made on another
PC), "weeks" (for each week start it changed: "shifts", the week's draft
shifts to put back, and "expect", a fingerprint of the draft as the change
left it) and optionally "pages" (weeks it was done from without changing
them, where Undo also offers it). Undo only goes ahead while every week's
draft still matches its fingerprint, so it never throws away a later change
made on another PC or page. Only draft shifts are put back; what's
published is left alone. Safe to delete (Undo and Redo then start over).
    { "undo": [ { "id": "...", "label": "Moved Ana's Fri shift", "at": "2026-11-05T14:12:00",
                  "by": "admin",
                  "weeks": { "2026-11-08": { "shifts": [ ...as in schedule.json... ],
                                             "expect": "3f9a0c2b7d1e4a56" } } } ],
      "redo": [] }

### business_hours.json  (optional)
Open hours beyond the regular week (which is in admin.json): "seasons" replace
the regular week between two dates (the latest-starting wins where they
overlap), and "dates" give one date its own setting, keyed "YYYY-MM-DD":
"mode" is "normal" (usual hours), "closed" (nobody needed) or "custom" (open/
close). "staff_like" (0=Monday .. 6=Sunday, null = its own weekday) picks which
weekday's staffing needs apply. Public holidays with no entry keep normal hours.
    {
      "seasons": [ { "id": "...", "name": "Summer", "start": "2027-06-15", "end": "2027-09-06",
                     "days": [ { "open": "10:00", "close": "01:00" }, ...7, Monday first ] } ],
      "dates": { "2026-12-24": { "name": "Christmas Eve", "mode": "custom",
                                 "open": "10:00", "close": "17:00", "staff_like": null } }
    }

### staffing.json  (optional)
Staffing needs. "slots" are the standard shifts and how many people work each
on each weekday ("counts", Monday first); "minimums" are the fewest people in a
role who must be on shift for the whole time (a check only). Times are "HH:MM",
or "open"/"close" with an optional minute offset ("close+30", "open-15") so
they follow each date's open hours.
    { "slots": [ { "id": "...", "department": "Restaurant", "role_title": "Server",
                   "start": "18:00", "end": "close", "counts": [0,0,0,0,2,2,0], "note": "" } ],
      "minimums": [ { "id": "...", "department": "Restaurant", "role_title": "Server",
                      "start": "18:00", "end": "22:00", "counts": [0,0,0,0,2,2,0] } ],
      "budgets": { "Restaurant": 2600.0 } }
"budgets" are weekly labour budgets per department, compared with the
estimated full cost: wages, vacation pay and "employer_cost_percent" on top.

### availability.json  (optional)
Each employee's usual availability, keyed by employee id: "days" (Monday
first) are "any", "off" (not available) or "between" a start and end ("HH:MM";
an end at or before the start is after midnight), plus "max_hours" a week
(null = no limit), "min_hours" (target hours they'd like) and a "note".
    { "a1b2c3d4e5f6": { "days": [ { "mode": "between", "start": "16:00", "end": "22:00" }, ...7 ],
                        "max_hours": 28, "note": "School year" } }

### time_off.json  (optional)
Time off, from "start" to "end" (dates, inclusive). Optional "start_time" /
"end_time" narrow the first and last day. "status" is approved (blocks
scheduling), pending (a warning) or denied (ignored).
    [ { "id": "...", "employee_id": "a1b2c3d4e5f6", "start": "2026-12-01", "end": "2026-12-03",
        "start_time": "", "end_time": "", "reason": "Trip", "status": "approved",
        "created_at": "2026-11-02T21:00:00" } ]

### audit.log
An append-only audit trail, NOT shown anywhere in the app — one compact JSON
object per line (JSON Lines), oldest first. Records employee adds/edits/
deletes, shift edits/deletes (with old -> new values), and every clock in/out.
    {"ts": "2026-07-06T09:00:00", "action": "clock_in", "actor": "kiosk", "employee_id": "a1b2c3d4e5f6", "name": "Jane Doe", "shift_id": "f6e5d4c3b2a1", "timestamp": "2026-07-06T09:00:00"}
`actor` is "admin" for changes made from the admin panel, or "kiosk" for
self-service clock in/out. Anything done on another PC on the network also
has "pc", the name that PC was approved under, and anything done through the
iPad and Mac app has "via": "api". This file is never rewritten, only appended
to.

### cash/  and  cash-backups/
The Cash tab: closing count sheets, shift change counts and float sheets for
the cash drawers, all money in CENTS. cash/settings.json holds the drawers,
payment types, line-item categories and denominations;
cash/<YYYY>/<YYYY-MM-DD>.json holds one business date's float sheets, count
sheets and shift change counts. cash/README.md describes them in full.
cash-backups/ holds zipped backups of the cash folder (made when the app
starts, after each count sheet is finalized or shift change count is signed
off, and when it closes; newest 90 kept). While Cash settings' "Keep
records" is off the Cash tab is only a calculator: it writes no sheets and
makes no backups. The daily backups of this whole folder leave cash-backups/ out.

### passes/
The Passes tab: membership passes (the "Family Bowl Pass"), all money in
CENTS (5999 = $59.99) and the HST rate in basis points (1300 = 13%).
passes/settings.json holds the pass settings: product name, pass number
prefix, price before HST, visits a month, bowlers included and extra bowlers
(and their price), the bonus arcade credits and which visit gets them, the
days of the week (0 = Monday) and last start time a pass is for, the cap on
active households (null = no cap), the sales window, the exclusion dates
(holidays, school breaks) and how far ahead the Expiring soon list looks.
passes/passes.json holds every pass ever sold and "next_number" (pass
numbers are never reused, even after a cancel). Each pass has up to two
registered adults (name, phone, email, postal code - contact details, keep
this file private), its "periods" (one per paid month: start and end dates,
inclusive; price, hst and total; the POS receipt number; "provider" -
"counter" means it was paid in the POS; "status" paid or refunded) and its
"visits" (date, time, which visit of the month, the adult who came, bowlers
and extra bowlers, the Intercard receipt for bonus credits, any warnings
allowed anyway with the reason, and "voided" for a visit undone). Card
numbers are never stored. The daily backups of this whole folder include
passes/.

### DEMO.txt  (demo data only)
Only in a made-up data folder from tools/make_demo_data.py; real data never
has it. While it's here, every page says "Demo", and the daily backups go to
demo-backups/ beside this folder instead of this PC's backup folders.

## Reminder
Payroll figures produced by the app are configurable ESTIMATES, not legal or
payroll advice. Verify against the current Ontario Employment Standards Act.
"""


# The first line every version of DATA_README has had (with a dash or an
# em dash): a README.md that starts so was written by the app.
_TITLE_START, _TITLE_END = "# Data folder ", "Employee Shift Tracker"


def _written_by_app(text: str) -> bool:
    first = text.lstrip("\ufeff").split("\n", 1)[0].strip()
    return first.startswith(_TITLE_START) and first.endswith(_TITLE_END)


def ensure_data_readme() -> None:
    """Create /data and write the README: if it isn't there yet, or if an
    earlier version of the app wrote it and the text has changed since (it
    would otherwise go on describing files and buttons that changed). A
    README.md that isn't the app's is left alone."""
    storage.ensure_dir(paths.data_dir())
    readme = paths.data_dir() / "README.md"
    if readme.exists():
        try:
            old = readme.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            return
        if old == DATA_README or not _written_by_app(old):
            return
        # An out-of-date copy that can't be replaced (read-only, or held
        # open by another program) stays as it is: it's only documentation,
        # and mustn't stop the app from starting.
        try:
            readme.write_text(DATA_README, encoding="utf-8")
        except OSError:
            pass
        return
    # Not JSON, so write directly.
    readme.write_text(DATA_README, encoding="utf-8")
