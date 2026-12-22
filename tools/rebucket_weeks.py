"""
Re-file week folders after Admin > Settings > "Week starts on" is changed.

Each week's files live in data/<YYYY>/week-<start date>/ keyed by the week's
start day. After that setting changes, folders made under the old start day
no longer match, and the app can't see what's in them (the admin home page
warns about this). This tool moves everything in such folders into the week
folders the current setting expects:

* shifts.json      - each shift goes to the week of its clock-in
* adjustments.json - each break override follows its shift
* schedule.json    - draft and published shifts go to the week of their start,
                     with any absence notes; the target week stays published if
                     the shifts were. Version history, any saved previous draft
                     and the last auto-fill record of a moved week are dropped.
* schedule_undo.json - the schedule's Undo/Redo lists name weeks by their old
                     start dates, so they are cleared.

Usage (with the app closed; back up the data folder first):

    .venv\\Scripts\\python.exe tools\\rebucket_weeks.py "D:\\path\\to\\data"          # dry run
    .venv\\Scripts\\python.exe tools\\rebucket_weeks.py "D:\\path\\to\\data" --apply  # do it

Safe to re-run: a second run finds no misaligned folders and does nothing.
"""

from __future__ import annotations

import json
import sys
from datetime import date
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.timeutil import parse_iso, week_start_for  # noqa: E402


def _read(path: Path, default):
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else default


def _write(path: Path, data) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")


def _week_start_weekday(data_dir: Path) -> int:
    admin = _read(data_dir / "admin.json", {})
    return admin.get("settings", {}).get("overtime", {}).get("week_start_weekday", 6)


def _week_dir(data_dir: Path, ws: date) -> Path:
    return data_dir / f"{ws.year:04d}" / f"week-{ws.isoformat()}"


def misaligned_folders(data_dir: Path, wsw: int) -> list[Path]:
    out = []
    for folder in sorted(data_dir.glob("[0-9][0-9][0-9][0-9]/week-*")):
        try:
            start = date.fromisoformat(folder.name[len("week-"):])
        except ValueError:
            continue   # old ISO-number folders: use tools/migrate_weeks.py first
        if folder.is_dir() and start.weekday() != wsw:
            out.append(folder)
    return out


def rebucket(data_dir: Path, apply: bool = False) -> dict:
    """Move misaligned week folders' contents. Returns counts of what moved
    (or would move, on a dry run)."""
    wsw = _week_start_weekday(data_dir)
    counts = {"folders": 0, "shifts": 0, "scheduled": 0, "history_dropped": 0}
    # Gather everything first, then write, so a folder can't receive data
    # that's still due to move out of it.
    shifts: dict[date, list[dict]] = {}
    overrides: dict[date, dict] = {}
    drafts: dict[date, list[dict]] = {}
    published: dict[date, list[dict]] = {}
    published_at: dict[date, str] = {}
    absences: dict[date, dict] = {}
    folders = misaligned_folders(data_dir, wsw)
    for folder in folders:
        counts["folders"] += 1
        adj = _read(folder / "adjustments.json", {})
        for s in _read(folder / "shifts.json", []):
            ws = week_start_for(parse_iso(s["clock_in"]), wsw)
            shifts.setdefault(ws, []).append(s)
            if s["id"] in adj:
                overrides.setdefault(ws, {})[s["id"]] = adj[s["id"]]
            counts["shifts"] += 1
        sched = _read(folder / "schedule.json", {})
        moved_to: dict[str, date] = {}
        for s in sched.get("shifts", []):
            ws = week_start_for(parse_iso(s["start"]), wsw)
            drafts.setdefault(ws, []).append(s)
            moved_to[s["id"]] = ws
            counts["scheduled"] += 1
        for s in sched.get("published_shifts") or []:
            ws = week_start_for(parse_iso(s["start"]), wsw)
            published.setdefault(ws, []).append(s)
            moved_to.setdefault(s["id"], ws)
            if sched.get("published_at"):
                published_at[ws] = max(published_at.get(ws, ""), sched["published_at"])
        for shift_id, a in (sched.get("absences") or {}).items():
            if shift_id in moved_to:
                absences.setdefault(moved_to[shift_id], {})[shift_id] = a
        counts["history_dropped"] += len(sched.get("history") or [])

    if not apply:
        return counts

    for ws, items in shifts.items():
        f = _week_dir(data_dir, ws) / "shifts.json"
        current = _read(f, [])
        have = {s["id"] for s in current}
        _write(f, current + [s for s in items if s["id"] not in have])
    for ws, items in overrides.items():
        f = _week_dir(data_dir, ws) / "adjustments.json"
        _write(f, {**_read(f, {}), **items})
    for ws in set(drafts) | set(published) | set(absences):
        f = _week_dir(data_dir, ws) / "schedule.json"
        cur = _read(f, {})
        have = {s["id"] for s in cur.get("shifts", [])}
        cur["shifts"] = cur.get("shifts", []) + [s for s in drafts.get(ws, []) if s["id"] not in have]
        if ws in published:
            pub = cur.get("published_shifts") or []
            have_pub = {s["id"] for s in pub}
            cur["published_shifts"] = pub + [s for s in published[ws] if s["id"] not in have_pub]
            cur["published_at"] = max(cur.get("published_at") or "", published_at.get(ws, ""))
        cur["absences"] = {**cur.get("absences", {}), **absences.get(ws, {})}
        _write(f, cur)
    for folder in folders:
        for name in ("shifts.json", "adjustments.json", "schedule.json"):
            (folder / name).unlink(missing_ok=True)
        if not any(folder.iterdir()):
            folder.rmdir()
    if folders:
        (data_dir / "schedule_undo.json").unlink(missing_ok=True)
    return counts


def main() -> None:
    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    if not args:
        print(__doc__)
        sys.exit(1)
    data_dir = Path(args[0])
    apply = "--apply" in sys.argv
    print(f"Using week_start_weekday={_week_start_weekday(data_dir)} (0=Mon .. 6=Sun)")
    counts = rebucket(data_dir, apply)
    if not counts["folders"]:
        print("No misaligned week folders. Nothing to do.")
        return
    verb = "Moved" if apply else "Would move"
    print(f"{verb} {counts['shifts']} worked shift(s) and {counts['scheduled']} scheduled shift(s) "
          f"out of {counts['folders']} folder(s).")
    if counts["history_dropped"]:
        print(f"{counts['history_dropped']} earlier published version(s) of those weeks are not kept.")
    print("The schedule's Undo and Redo history " + ("was" if apply else "would be") + " cleared.")
    if not apply:
        print("Dry run: nothing changed. Run again with --apply to do it.")


if __name__ == "__main__":
    main()
