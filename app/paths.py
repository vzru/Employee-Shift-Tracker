"""
Path resolution that works both in development and when frozen by PyInstaller.

Two very different kinds of paths are needed:

1. BUNDLED ASSETS (templates, static CSS/JS) — these are packed *into* the
   one-file exe. At runtime PyInstaller unpacks them to a temporary folder whose
   path is exposed as ``sys._MEIPASS``. We must load them from there.

2. THE /data FOLDER (employees.json, shift files, admin.json) — this is real
   payroll data that must PERSIST and sit *next to the exe* so the user can find
   and back it up. It must therefore be resolved relative to the directory of the
   actual executable (``sys.executable``), NOT the temporary _MEIPASS dir which is
   deleted when the app exits.

In development (not frozen) both resolve relative to the project root.
"""

from __future__ import annotations

import sys
from datetime import date
from pathlib import Path


def _is_frozen() -> bool:
    """True when running inside a PyInstaller-built exe."""
    return getattr(sys, "frozen", False)


def resource_dir() -> Path:
    """
    Base directory for READ-ONLY bundled assets (templates / static).

    - Frozen: the temporary _MEIPASS extraction dir where PyInstaller unpacked
      the bundle.
    - Dev: the ``app`` package directory (this file's parent).
    """
    if _is_frozen():
        # _MEIPASS is set by the PyInstaller bootloader.
        return Path(sys._MEIPASS)  # type: ignore[attr-defined]
    return Path(__file__).resolve().parent


def app_base_dir() -> Path:
    """
    Directory that the PERSISTENT /data folder lives beside.

    - Frozen: the folder containing the .exe (directory of sys.executable).
      This deliberately ignores _MEIPASS so data persists across runs.
    - Dev: the repository root (one level above the ``app`` package).
    """
    if _is_frozen():
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent.parent


# --- Concrete resolved paths -------------------------------------------------

def templates_dir() -> Path:
    return resource_dir() / "templates"


def static_dir() -> Path:
    return resource_dir() / "static"


def data_dir() -> Path:
    """The /data folder. Created on first use elsewhere; not created here."""
    return app_base_dir() / "data"


def https_dir() -> Path:
    """The certificates other PCs connect with (see app/tls.py). Holds
    private keys, so the daily backup leaves it out."""
    return data_dir() / "https"


def employees_file() -> Path:
    return data_dir() / "employees.json"


def holidays_file() -> Path:
    """Per-holiday decisions, e.g. who is NOT eligible for holiday pay."""
    return data_dir() / "holidays.json"


def admin_file() -> Path:
    return data_dir() / "admin.json"


def week_dir(week_start: date) -> Path:
    """
    /data/<YYYY>/week-<YYYY-MM-DD>, keyed by the work week's start date (see
    ``timeutil.week_start_for``). The year folder uses ``week_start``'s year,
    even for a week that runs into the next calendar year.
    """
    return data_dir() / f"{week_start.year:04d}" / f"week-{week_start.isoformat()}"


def shifts_file(week_start: date) -> Path:
    return week_dir(week_start) / "shifts.json"


def schedule_file(week_start: date) -> Path:
    """The week's planned shifts (see app/schedule.py), beside shifts.json."""
    return week_dir(week_start) / "schedule.json"


def schedule_templates_file() -> Path:
    return data_dir() / "schedule_templates.json"


def schedule_undo_file() -> Path:
    """The schedule's undo and redo lists (see app/schedule_undo.py)."""
    return data_dir() / "schedule_undo.json"


def api_dir() -> Path:
    """What the JSON API for the Apple app keeps (see app/api)."""
    return data_dir() / "api"


def idempotency_file() -> Path:
    """Answers already given to requests with an Idempotency-Key."""
    return api_dir() / "idempotency.json"


def punches_file() -> Path:
    """Clock-ins and clock-outs sent by the app, and what each was answered."""
    return api_dir() / "punches.json"


def review_file() -> Path:
    """Clock-ins and clock-outs a manager should look at (app/review.py)."""
    return api_dir() / "review.json"


def demo_file() -> Path:
    """Only in a made-up data folder from tools/make_demo_data.py."""
    return data_dir() / "DEMO.txt"


def is_demo() -> bool:
    """True for made-up demo data: pages say "Demo", and the daily backups
    stay beside it instead of in this PC's backup folders (app/backup.py)."""
    return demo_file().is_file()


def demo_backups_dir() -> Path:
    """Where a demo's daily backups go: beside its data folder."""
    return data_dir().parent / "demo-backups"


def business_hours_file() -> Path:
    """Seasons and holiday/special-date hours (the regular week is in admin.json)."""
    return data_dir() / "business_hours.json"


def staffing_file() -> Path:
    """Staffing needs: standard shift slots and hourly minimums."""
    return data_dir() / "staffing.json"


def availability_file() -> Path:
    """Each employee's usual availability and max hours."""
    return data_dir() / "availability.json"


def time_off_file() -> Path:
    return data_dir() / "time_off.json"


# --- Cash tab (closing count sheets and float sheets) -----------------------

def cash_dir() -> Path:
    """Everything the Cash tab saves; a cash backup is a zip of this folder."""
    return data_dir() / "cash"


def cash_settings_file() -> Path:
    return cash_dir() / "settings.json"


def cash_names_file() -> Path:
    """Names typed on earlier sheets, for the "counted by" suggestions."""
    return cash_dir() / "names.json"


def cash_day_file(business_date: date) -> Path:
    """One business date's float sheets and count sheets."""
    return cash_dir() / f"{business_date.year:04d}" / f"{business_date.isoformat()}.json"


def cash_backups_dir() -> Path:
    """Cash backups (zips). Beside data/cash, not in it, so restoring never
    touches them; the daily whole-folder backup skips this folder."""
    return data_dir() / "cash-backups"


# --- Passes tab (membership passes) -----------------------------------------

def passes_dir() -> Path:
    """Everything the Passes tab saves. The daily whole-folder backup
    covers it; there are no separate pass backups."""
    return data_dir() / "passes"


def passes_settings_file() -> Path:
    return passes_dir() / "settings.json"


def passes_file() -> Path:
    """Every pass sold (with its paid months and visits) and the next number."""
    return passes_dir() / "passes.json"
