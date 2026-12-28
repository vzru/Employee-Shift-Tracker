"""
Hidden, append-only audit trail for administrative and clock actions.

Not surfaced anywhere in the app's UI (no page, no nav link) — this is a plain
text file at /data/audit.log, one compact JSON object per line (JSON Lines),
so it stays human-readable/grep-able like the rest of /data without needing
the whole-file atomic rewrite used for payroll data. Open it directly in a
text editor if you need to review it.

Logged actions: employee_added, employee_modified, employee_deactivated,
employee_activated, fixed_hours_changed (a salaried employee's fixed weekly
hours, "old" and "new"), shift_added, shift_edited, shift_voided, shift_unvoided,
shift_auto_clocked_out, clock_in, clock_out, break_added, break_changed (with
the old start and minutes), break_removed, and for the schedule:
schedule_shift_added, schedule_shift_edited, schedule_shift_deleted,
schedule_published, schedule_unpublished, schedule_copied,
schedule_template_saved, schedule_template_applied, schedule_template_deleted,
schedule_needs_filled; staffing needs: staffing_slot_saved/_deleted,
staffing_minimum_saved/_deleted; open hours: open_hours_saved,
hours_season_saved/_deleted, hours_date_saved/_deleted; availability_saved,
time_off_saved, time_off_status, time_off_deleted, attendance_settings_saved,
schedule_autofilled, schedule_autofill_undone, staffing_budgets_saved,
schedule_shift_copied, schedule_shifts_swapped, schedule_bulk_change,
schedule_pasted, schedule_day_copied, schedule_week_copied (the month view:
a week copied into chosen weeks, with its "targets"), schedule_undone,
schedule_redone (each with the change's "label" and "weeks"),
schedule_shifts_released, schedule_template_edited, schedule_rotation_applied,
attendance_absence_set;
manager access: manager_access_turned_on, manager_password_changed,
manager_access_turned_off;
the Cash tab: cash_count_finalized, cash_count_reopened (with the reason),
cash_shift_count_signed_off, cash_shift_count_reopened (with the reason),
cash_shift_count_deleted, cash_sheet_moved, cash_settings_saved,
cash_backup_exported, cash_backup_restored. (Each count sheet and shift change
count also keeps its own, visible edit log.)
The Passes tab (each names the pass by "pass_number"; phone, email and postal
code are never logged): pass_sold, pass_renewed, pass_visit (with
"overrides" and "override_reason" when a warning was allowed anyway),
pass_credits_recorded, pass_edited (the names of the fields that changed,
not their values), pass_cancelled, pass_reinstated, pass_visit_voided,
pass_settings_saved, pass_export_downloaded (a CSV export, by its "file"
name: passes.csv has the contact details), and from automatic billing
(actor "auto"): pass_renewed, pass_auto_renewal_failed.
The iPad and Mac app: its clock_in and clock_out also have the "punch_id", the
"device", the time it sent ("punch_time"), when that arrived ("received_at"),
"recorded_offline" and the "result". One that was refused is punch_refused,
with its "code"; one taken back is clock_in_cancelled or clock_out_undone, as
on the web. punch_review_dismissed: taken off the list of ones to check.
Other PCs on the network: network_settings_saved, network_pc_approved,
network_pc_permissions_changed (the "old" and "new" permissions),
network_pc_removed, and wrong_password (a wrong admin or manager password,
or a wrong admin password approving a PC, typed on another PC; with its
address. Not logged at the main PC).
"actor" is "admin" or "manager" (whoever was signed in) or "kiosk" (nobody
signed in: the kiosk, or the Cash tab's open pages). An action taken on
another PC on the network also has "pc": the name it was approved under. One
that came through the JSON API (the Apple app, app/api) has "via": "api".
Shifts added or corrected from the Attendance page are logged as shift_added /
shift_edited with a "source" field.
"""

from __future__ import annotations

import json
from contextvars import ContextVar
from typing import Any

from . import paths, storage
from .timeutil import now_local, to_iso

# Who is signed in for the current request: "admin" or "manager". Set by the
# auth dependencies in deps.py; routes keep passing actor="admin" for "the
# signed-in user", and log() records which of the two it actually was.
signed_in_as: ContextVar[str] = ContextVar("signed_in_as", default="admin")

# The approved PC a request came from ("" at the main PC). Set by the network
# gate (routes/network.gate) before the route runs.
from_pc: ContextVar[str] = ContextVar("from_pc", default="")

# How the request came: "api" for the JSON API, "" for the web pages. Set for
# every /api/v1 request (api/auth.begin), so what domain code logs has it too.
via: ContextVar[str] = ContextVar("via", default="")


def log(action: str, actor: str, **fields: Any) -> None:
    """Append one audit entry. ``actor`` is "admin" (the signed-in admin or
    manager, recorded as which) or "kiosk" (self-service)."""
    entry = {
        "ts": to_iso(now_local()),
        "action": action,
        "actor": signed_in_as.get() if actor == "admin" else actor,
        **fields,
    }
    if from_pc.get():
        entry.setdefault("pc", from_pc.get())
    if via.get():
        entry.setdefault("via", via.get())
    storage.append_json_line(paths.data_dir() / "audit.log", entry)


def edited_shift_ids() -> set[str]:
    """The ids of every shift the log says was edited (shift_edited), for
    marking shifts edited before shifts recorded it themselves (see
    repo.mark_edited_from_audit). A line that doesn't parse is skipped."""
    path = paths.data_dir() / "audit.log"
    ids: set[str] = set()
    if not path.exists():
        return ids
    with path.open(encoding="utf-8", errors="replace") as fh:
        for line in fh:
            if '"shift_edited"' not in line:   # cheap test before parsing
                continue
            try:
                entry = json.loads(line)
            except ValueError:
                continue
            if (isinstance(entry, dict) and entry.get("action") == "shift_edited"
                    and isinstance(entry.get("shift_id"), str)):
                ids.add(entry["shift_id"])
    return ids
