#!/usr/bin/env python3
"""Prepare a V2.1 workbench SQLite state directory for safe rollback to pre-V2.1 builds.

Background (V2.1 §4 A2):
- Meetings with `transcript_reading` store `end_grant` inside `transcript_reading.end_grant`,
  which pre-V2.1 builds already strip from responses and respect on passive archive.
- Incomplete audio imports ended without `transcript_reading` store internal `end_grant` at
  the meeting top level (without fabricating a reading job). Before reopening such a state
  directory with a pre-V2.1 build (e.g. `75bb1fc`):
  1. Drain pending archives under V2.1 semantics so authorized `claim_audit` / `summary`
     jobs are not dropped;
  2. Disable `permissions.auto_summary` on ended non-reading meetings whose `end_grant` is
     `None` and whose `summary.state` is `None` or `"local_only"`, preventing pre-V2.1's
     `"end_grant" not in reading` fallback from firing unintended auto-summary jobs;
  3. Remove top-level `"end_grant"` only after verifying zero pending archives and zero
     unconsumed grants remain, recording an audit event `meeting.rollback_prepared`.

By default this script runs in read-only preview mode. Pass `--apply` to execute.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))


def _resolve_db_path(state_dir: Path, explicit_db: str | None = None) -> Path:
    if explicit_db:
        path = Path(explicit_db).expanduser().resolve()
        if not path.is_file():
            raise SystemExit(json.dumps({"ok": False, "error": f"Database not found: {path}"}, ensure_ascii=False))
        return path
    candidates = [state_dir / name for name in ("workbench.sqlite3", "state.sqlite3") if (state_dir / name).is_file()]
    if len(candidates) == 1:
        return candidates[0]
    if len(candidates) > 1:
        raise SystemExit(json.dumps({
            "ok": False,
            "error": "Multiple database files found; pass --db explicitly",
            "candidates": [p.name for p in candidates],
        }, ensure_ascii=False))
    raise SystemExit(json.dumps({"ok": False, "error": f"No workbench SQLite DB found in {state_dir}"}, ensure_ascii=False))


def _scan_rows(db_path: Path) -> dict[str, list[str]]:
    import sqlite3

    uri = f"file:{db_path.as_posix()}?mode=ro"
    conn = sqlite3.connect(uri, uri=True)
    try:
        rows = conn.execute("SELECT id, data FROM records WHERE kind='wb_meeting' ORDER BY id").fetchall()
    finally:
        conn.close()

    from live.workbench import Workbench

    top_ids: list[str] = []
    pending_archive_ids: list[str] = []
    pending_non_reading: list[str] = []
    undrained_summary_status_ids: list[str] = []
    unconsumed_top: list[str] = []
    unconsumed_reading: list[str] = []
    risky_auto_summary: list[str] = []
    for mid, raw in rows:
        m = json.loads(raw)
        reading = m.get("transcript_reading")
        has_reading = isinstance(reading, dict)
        has_top = "end_grant" in m
        if has_top:
            top_ids.append(mid)
        if m.get("transcript_archive_pending"):
            pending_archive_ids.append(mid)
            if not has_reading:
                pending_non_reading.append(mid)
        summary_state = (m.get("summary") or {}).get("state")
        summary_file_state = ((m.get("base_files") or {}).get("summary") or {}).get("state")
        if summary_file_state in {"stale", "save_failed"}:
            undrained_summary_status_ids.append(mid)
        if has_top and m.get("end_grant") is not None:
            unconsumed_top.append(mid)
        if has_reading and "end_grant" in reading and reading.get("end_grant") is not None:
            unconsumed_reading.append(mid)
        reading_lacks_end_grant = not (has_reading and "end_grant" in reading)
        if (
            has_top
            and reading_lacks_end_grant
            and m.get("state") == "ended"
            and summary_state in {None, "local_only"}
            and (not isinstance(m.get("permissions"), dict) or Workbench._auto_summary_enabled(m))
        ):
            risky_auto_summary.append(mid)
    return {
        "top_level_end_grant_ids": top_ids,
        "pending_archive_ids": pending_archive_ids,
        "pending_non_reading_archive_ids": pending_non_reading,
        "undrained_summary_status_ids": undrained_summary_status_ids,
        "unconsumed_top_level_end_grant_ids": unconsumed_top,
        "unconsumed_reading_end_grant_ids": unconsumed_reading,
        "risky_auto_summary_ids": risky_auto_summary,
    }


def _is_compatible(scan: dict[str, list[str]]) -> bool:
    return not (
        scan["top_level_end_grant_ids"]
        or scan["pending_archive_ids"]
        or scan["undrained_summary_status_ids"]
        or scan["unconsumed_reading_end_grant_ids"]
    )


def run_prepare(
    state_dir: Path,
    *,
    meetings_root: Path | None = None,
    db_path: Path | None = None,
    apply: bool = False,
    capabilities: dict[str, Any] | None = None,
    testing: bool = False,
    wb_override: Any | None = None,
) -> dict[str, Any]:
    state_dir = state_dir.expanduser().resolve()
    resolved_db = db_path.expanduser().resolve() if db_path else _resolve_db_path(state_dir)
    if not apply:
        scan = _scan_rows(resolved_db)
        return {
            "ok": True,
            "mode": "preview",
            "compatible_for_direct_rollback": _is_compatible(scan),
            **scan,
        }

    if wb_override is not None:
        wb = wb_override
    else:
        from live_api import create_app

        resolved_meetings = (meetings_root.expanduser().resolve() if meetings_root else state_dir / "Meetings")
        settings_path = state_dir / "providers.json"
        app = create_app(
            resolved_db,
            {
                "TESTING": testing,
                "WORKBENCH_ROOT": resolved_meetings,
                "WORKBENCH_SETTINGS_PATH": settings_path,
                **({"WORKBENCH_CAPABILITIES": capabilities} if capabilities is not None else {}),
            },
        )
        wb = app.extensions["workbench"]

    # Step 1: Drain pending archives under V2.1 semantics with background publishing off.
    wb.background_archives = False
    wb.recover()
    mid_drain = _scan_rows(resolved_db)
    for mid in sorted(
        set(mid_drain["undrained_summary_status_ids"])
        | set(mid_drain["unconsumed_reading_end_grant_ids"])
    ):
        wb.archive_meeting(mid)

    # Step 2: Fail-closed verification — never drop unconsumed grants, pending archives, or stale status files.
    after_drain = _scan_rows(resolved_db)
    blockers: list[str] = []
    if after_drain["pending_archive_ids"]:
        blockers.append("pending_archive_ids")
    if after_drain["undrained_summary_status_ids"]:
        blockers.append("undrained_summary_status_ids")
    if after_drain["unconsumed_top_level_end_grant_ids"]:
        blockers.append("unconsumed_top_level_end_grant_ids")
    if after_drain["unconsumed_reading_end_grant_ids"]:
        blockers.append("unconsumed_reading_end_grant_ids")
    if blockers:
        return {
            "ok": False,
            "mode": "apply",
            "compatible_for_direct_rollback": False,
            "error": "Rollback blocked: unconsumed grant, pending archive, or stale/failed summary file remains",
            "blockers": blockers,
            **after_drain,
        }

    # Step 3: Atomically neutralize pre-V2.1 auto_summary fallback and pop drained top-level key.
    from live.workbench import Workbench

    prepared_ids: list[str] = []
    disabled_auto_summary_ids: list[str] = []
    backfilled_reading_none_ids: list[str] = []
    try:
        with wb.store.transaction() as db:
            rows = db.execute("SELECT id, data FROM records WHERE kind='wb_meeting' ORDER BY id").fetchall()
            for mid, raw in rows:
                m = json.loads(raw)
                reading = m.get("transcript_reading")
                has_reading = isinstance(reading, dict)
                summary_file_state = ((m.get("base_files") or {}).get("summary") or {}).get("state")
                if (
                    m.get("transcript_archive_pending")
                    or summary_file_state in {"stale", "save_failed"}
                    or (has_reading and "end_grant" in reading and reading.get("end_grant") is not None)
                    or ("end_grant" in m and m.get("end_grant") is not None)
                ):
                    raise RuntimeError(f"Meeting {mid} changed during rollback preparation")
                if "end_grant" not in m:
                    continue
                reading_lacks_end_grant = not (has_reading and "end_grant" in reading)
                backfilled_none = False
                if has_reading and "end_grant" not in reading:
                    reading["end_grant"] = None
                    backfilled_none = True
                    backfilled_reading_none_ids.append(mid)
                summary_state = (m.get("summary") or {}).get("state")
                disabled = False
                if (
                    reading_lacks_end_grant
                    and m.get("state") == "ended"
                    and summary_state in {None, "local_only"}
                ):
                    if not isinstance(m.get("permissions"), dict):
                        m["permissions"] = {"auto_summary": False}
                        disabled = True
                        disabled_auto_summary_ids.append(mid)
                    elif Workbench._auto_summary_enabled(m):
                        m["permissions"]["auto_summary"] = False
                        disabled = True
                        disabled_auto_summary_ids.append(mid)
                m.pop("end_grant", None)
                wb._event(
                    db,
                    m,
                    "meeting.rollback_prepared",
                    {
                        "from": "v2.1_top_end_grant",
                        "disabled_auto_summary": disabled,
                        "backfilled_reading_end_grant_none": backfilled_none,
                        "had_reading": has_reading,
                    },
                )
                wb._save(db, m)
                prepared_ids.append(mid)
    except RuntimeError as exc:
        fresh_scan = _scan_rows(resolved_db)
        return {
            "ok": False,
            "mode": "apply",
            "compatible_for_direct_rollback": False,
            "error": str(exc),
            "blockers": ["concurrent_mutation"],
            **fresh_scan,
        }

    final_scan = _scan_rows(resolved_db)
    return {
        "ok": True,
        "mode": "apply",
        "compatible_for_direct_rollback": _is_compatible(final_scan),
        "prepared_meeting_ids": prepared_ids,
        "disabled_auto_summary_ids": disabled_auto_summary_ids,
        "backfilled_reading_none_ids": backfilled_reading_none_ids,
        **final_scan,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state-dir", required=True, help="Workbench state directory containing the SQLite DB")
    parser.add_argument("--db", help="Explicit SQLite database file path (optional)")
    parser.add_argument("--meetings-root", help="Meetings output root (defaults to <state-dir>/Meetings)")
    parser.add_argument("--apply", action="store_true", help="Drain pending archives and prepare DB for rollback")
    args = parser.parse_args(argv)

    result = run_prepare(
        Path(args.state_dir),
        meetings_root=Path(args.meetings_root) if args.meetings_root else None,
        db_path=Path(args.db) if args.db else None,
        apply=args.apply,
    )
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if result.get("ok") else 2


if __name__ == "__main__":
    raise SystemExit(main())
