"""
Backups of the Cash tab's data (the data/cash folder), separate from the
app's daily whole-folder backups (app/backup.py), which carry on as before.

* Automatic: when the app starts, after every count sheet is finalized, and
  when the app is closed. Each is one zip in data/cash-backups; the newest
  KEEP are kept. A backup identical to the newest one is skipped, so
  restarting the app doesn't push real history out.
* Export: a zip saved to a folder you pick (a USB stick) or downloaded
  through the browser. The date of the last one is recorded, and the Cash
  home page highlights it once it is more than a week old.
* Restore: from an automatic backup or an uploaded zip. The current cash
  data is backed up first, then replaced. Only data/cash changes: shifts,
  employees, schedules and settings outside the Cash tab are never touched.
"""

from __future__ import annotations

import hashlib
import io
import json
import os
import re
import shutil
import string
import sys
import tempfile
import zipfile
from datetime import datetime
from pathlib import Path
from typing import Optional

from pydantic import ValidationError

from . import audit, cash, changes, paths, storage
from .cash_models import CashDay, CashSettings
from .timeutil import now_local, to_iso

KEEP = 90
EXPORT_STALE_DAYS = 7
MAX_RESTORE_BYTES = 200 * 1024 * 1024

_NAME_RE = re.compile(r"^cash-(\d{8}-\d{6})(?:-\d+)?-([a-z-]+)\.zip$")
_DAY_RE = re.compile(r"^\d{4}/\d{4}-\d{2}-\d{2}\.json$")
_ALLOWED = {"settings.json", "names.json", "README.md"}
_LAST_EXPORT = "last-export.json"

REASONS = {
    "start": "App started", "finalize": "Sheet finalized", "quit": "App closed",
    "before-restore": "Before a restore", "manual": "Made by hand",
}


class BackupError(Exception):
    """A backup, export or restore that couldn't be done; message for people."""


def backups_dir() -> Path:
    return paths.cash_backups_dir()


def _cash_files() -> list[tuple[str, bytes]]:
    """(relative path with /, bytes) of every file in data/cash, sorted."""
    root = paths.cash_dir()
    if not root.is_dir():
        return []
    out = []
    for f in sorted(root.rglob("*")):
        if not f.is_file() or f.name.endswith(".tmp"):
            continue
        rel = f.relative_to(root).as_posix()
        if rel in _ALLOWED or _DAY_RE.match(rel):
            out.append((rel, f.read_bytes()))
    return out


def _digest(files: list[tuple[str, bytes]]) -> str:
    h = hashlib.sha256()
    for name, data in files:
        h.update(name.encode() + b"\0" + data + b"\0")
    return h.hexdigest()


def _zip(files: list[tuple[str, bytes]], digest: str) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        for name, data in files:
            z.writestr(name, data)
        z.comment = f"sha256={digest}".encode()
    return buf.getvalue()


def _zip_digest(path: Path) -> str:
    try:
        with zipfile.ZipFile(path) as z:
            comment = z.comment.decode(errors="replace")
    except (OSError, zipfile.BadZipFile):
        return ""
    return comment[len("sha256="):] if comment.startswith("sha256=") else ""


def _atomic_write(path: Path, data: bytes) -> None:
    """Write ``data`` to ``path`` whole or not at all (a temp file, then a
    swap, as storage.write_json, waiting a moment if another program has the
    file open). A failure is raised: the caller says the backup wasn't made."""
    storage.ensure_dir(path.parent)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=path.name + ".", suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        storage.replace_file(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def list_backups() -> list[dict]:
    """The automatic backups, newest first."""
    root = backups_dir()
    if not root.is_dir():
        return []
    out = []
    for f in root.glob("cash-*.zip"):
        m = _NAME_RE.match(f.name)
        if not m:
            continue
        try:
            made = datetime.strptime(m.group(1), "%Y%m%d-%H%M%S")
        except ValueError:
            continue
        out.append({"name": f.name, "path": f, "made": made,
                    "reason": REASONS.get(m.group(2), m.group(2)), "size": f.stat().st_size})
    out.sort(key=lambda b: (b["made"], b["name"]), reverse=True)
    return out


def _prune() -> None:
    for b in list_backups()[KEEP:]:
        try:
            b["path"].unlink()
        except OSError:
            pass


def create_backup(reason: str) -> Optional[Path]:
    """Zip data/cash into data/cash-backups. None when there's nothing to
    back up or it's the same as the newest backup."""
    with storage.locked():
        files = _cash_files()
    if not files:
        return None
    digest = _digest(files)
    existing = list_backups()
    if existing and _zip_digest(existing[0]["path"]) == digest:
        return None
    stamp = now_local().strftime("%Y%m%d-%H%M%S")
    target = backups_dir() / f"cash-{stamp}-{reason}.zip"
    n = 1
    while target.exists():
        n += 1
        target = backups_dir() / f"cash-{stamp}-{n}-{reason}.zip"
    _atomic_write(target, _zip(files, digest))
    _prune()
    return target


def backup_quietly(reason: str) -> Optional[Path]:
    """create_backup for the automatic triggers: a failure is reported on
    the console but never stops the app or the request. Nothing is backed
    up while the Cash tab is only a calculator (records off)."""
    try:
        if not cash.load_settings().keep_records:
            return None
        return create_backup(reason)
    except Exception as exc:     # noqa: BLE001 - a backup must never break the till
        print(f"Cash backup ({reason}) failed: {exc}", file=sys.stderr)
        return None


# --- Export ------------------------------------------------------------------

def export_name() -> str:
    return f"cash-backup-{now_local():%Y-%m-%d_%H%M%S}.zip"


def export_bytes() -> bytes:
    """A zip of the current cash data (for a download)."""
    with storage.locked():
        files = _cash_files()
    if not files:
        raise BackupError("There's no cash data to back up yet.")
    return _zip(files, _digest(files))


def export_to_folder(folder: str) -> Path:
    folder = (folder or "").strip().strip('"')
    if not folder:
        raise BackupError("Choose or type a folder to save the backup in.")
    dest = Path(folder)
    if not dest.is_absolute():
        raise BackupError("Type the whole folder path, like E:\\ or E:\\Backups.")
    if not dest.is_dir():
        raise BackupError(f"Can't find the folder {folder}. Is the USB stick plugged in?")
    target = dest / export_name()
    try:
        _atomic_write(target, export_bytes())
    except OSError as exc:
        raise BackupError(f"Couldn't save to {folder}: {exc.strerror or exc}") from exc
    record_export(str(target))
    audit.log("cash_backup_exported", "admin", to=str(target))
    return target


def record_export(where: str) -> None:
    storage.write_json(backups_dir() / _LAST_EXPORT, {"at": to_iso(now_local()), "where": where})


def last_export() -> Optional[dict]:
    """{"at": datetime, "where": str, "days": int} for the last export, or None."""
    raw = storage.read_json(backups_dir() / _LAST_EXPORT, default=None)
    if not raw or not raw.get("at"):
        return None
    try:
        at = datetime.fromisoformat(raw["at"][:19])
    except ValueError:
        return None
    return {"at": at, "where": raw.get("where", ""), "days": (now_local().date() - at.date()).days}


def export_is_stale(info: Optional[dict]) -> bool:
    return info is None or info["days"] > EXPORT_STALE_DAYS


def removable_drives() -> list[str]:
    """Removable drives (USB sticks) Windows can see, like "E:\\"."""
    if sys.platform != "win32":
        return []
    try:
        import ctypes
        kernel32 = ctypes.windll.kernel32
        mask = kernel32.GetLogicalDrives()
        drives = []
        for i, letter in enumerate(string.ascii_uppercase):
            if mask & (1 << i):
                root = f"{letter}:\\"
                if kernel32.GetDriveTypeW(ctypes.c_wchar_p(root)) == 2:   # DRIVE_REMOVABLE
                    drives.append(root)
        return drives
    except Exception:            # noqa: BLE001 - only a convenience list
        return []


# --- Restore -----------------------------------------------------------------

def _read_backup(data: bytes) -> list[tuple[str, bytes]]:
    """Check a backup zip and return its files; BackupError if it isn't a
    cash backup this app can restore."""
    if len(data) > MAX_RESTORE_BYTES:
        raise BackupError("That file is too large to be a cash backup.")
    try:
        z = zipfile.ZipFile(io.BytesIO(data))
    except zipfile.BadZipFile as exc:
        raise BackupError("That file isn't a backup zip.") from exc
    files = []
    total = 0
    with z:
        for info in z.infolist():
            if info.is_dir():
                continue
            name = info.filename
            if not (name in _ALLOWED or _DAY_RE.match(name)):
                raise BackupError(f"That zip has a file a cash backup doesn't: {name}")
            total += info.file_size
            if total > MAX_RESTORE_BYTES:
                raise BackupError("That backup is too large.")
            files.append((name, z.read(info)))
    if not any(n == "settings.json" or _DAY_RE.match(n) for n, _ in files):
        raise BackupError("That zip doesn't hold any cash sheets or cash settings.")
    for name, raw in files:
        if not name.endswith(".json"):
            continue
        try:
            obj = json.loads(raw.decode("utf-8"))
            if name == "settings.json":
                CashSettings(**obj)
            elif name == "names.json":
                if not isinstance(obj, list):
                    raise ValueError("not a list")
            else:
                CashDay(**obj)
        except (ValueError, TypeError, ValidationError) as exc:
            raise BackupError(f"{name} in that backup can't be read, so nothing was restored.") from exc
    return files


def _replace_cash_folder(files: list[tuple[str, bytes]]) -> None:
    cash = paths.cash_dir()
    stamp = now_local().strftime("%Y%m%d-%H%M%S")
    incoming = cash.with_name("cash.restoring")
    old = cash.with_name(f"cash.replaced-{stamp}")
    if incoming.exists():
        shutil.rmtree(incoming)
    for name, data in files:
        target = incoming / name
        storage.ensure_dir(target.parent)
        target.write_bytes(data)
    moved = False
    try:
        if cash.exists():
            os.replace(cash, old)
            moved = True
        os.replace(incoming, cash)
    except OSError as exc:
        if moved and not cash.exists():
            os.replace(old, cash)
        shutil.rmtree(incoming, ignore_errors=True)
        raise BackupError(f"Couldn't replace the cash data ({exc.strerror or exc}). "
                          "Nothing was changed.") from exc
    shutil.rmtree(old, ignore_errors=True)


def restore_bytes(data: bytes, label: str) -> None:
    """Restore cash data from a backup zip's bytes (backing up first)."""
    files = _read_backup(data)
    with storage.locked():
        create_backup("before-restore")
        _replace_cash_folder(files)
        changes.start_over()     # the iPad and Mac app reloads everything
    audit.log("cash_backup_restored", "admin", source=label)


def restore_named(name: str) -> None:
    """Restore one of the automatic backups, by file name."""
    match = next((b for b in list_backups() if b["name"] == name), None)
    if match is None:
        raise BackupError("That backup isn't in the backups folder any more.")
    restore_bytes(match["path"].read_bytes(), name)


# --- On quit -----------------------------------------------------------------

_quit_done = False
_console_handler = None       # kept referenced: Windows calls it from its own thread


def _on_quit() -> None:
    global _quit_done
    if _quit_done:
        return
    _quit_done = True
    backup_quietly("quit")


def install_quit_backup() -> None:
    """Back up when the app closes: a normal exit, Ctrl+C, or the console
    window being closed (Windows gives a few seconds for that, plenty for a
    small zip)."""
    import atexit
    atexit.register(_on_quit)
    if sys.platform != "win32":
        return
    try:
        import ctypes
        from ctypes import wintypes

        handler_type = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.DWORD)

        def handler(ctrl_type):
            if ctrl_type in (2, 5, 6):        # close window, log off, shut down
                _on_quit()
            return False                      # let the normal handling go on

        global _console_handler
        _console_handler = handler_type(handler)
        ctypes.windll.kernel32.SetConsoleCtrlHandler(_console_handler, True)
    except Exception:            # noqa: BLE001 - atexit still covers a normal exit
        pass
