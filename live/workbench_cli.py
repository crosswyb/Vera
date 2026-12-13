"""One local entry point; synthetic demos work without cloud configuration."""

import argparse
import json
import os
import secrets
import shutil
import signal
import sqlite3
import time
from pathlib import Path

from dotenv import load_dotenv
from filelock import FileLock, Timeout
from werkzeug.serving import make_server

from live.local_files import private_write
from live.store import GHOST_REFERENCE_TABLES, LiveStore


ROOT = Path(__file__).resolve().parents[1]


def _resolve_env_path(names, default):
    for name in names:
        raw = (os.getenv(name) or "").strip()
        if raw:
            return Path(raw).expanduser()
    return default


def _ended_prunable_event_rowids(db):
    has_records = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='records'").fetchone()
    has_events = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='events'").fetchone()
    if not has_records or not has_events:
        return [], 0
    ended_mids = [
        r[0] for r in db.execute(
            "SELECT id FROM records WHERE kind='wb_meeting' AND json_extract(data,'$.state')='ended'"
        )
    ]
    rowids = []
    total_bytes = 0
    for mid in ended_mids:
        for rid, length in db.execute(
            "SELECT rowid, LENGTH(data) FROM events WHERE meeting=? AND json_extract(data,'$.type')='audio.level'",
            (mid,),
        ):
            rowids.append(rid)
            total_bytes += int(length or 0)
        cutoff = db.execute(
            """SELECT seq FROM events
               WHERE meeting=? AND json_extract(data,'$.type') NOT IN ('transcript.interim','audio.level')
               ORDER BY seq DESC LIMIT 1 OFFSET 39""",
            (mid,),
        ).fetchone()
        if cutoff is not None:
            for rid, length in db.execute(
                """SELECT rowid, LENGTH(data) FROM events
                   WHERE meeting=? AND seq<?
                   AND json_extract(data,'$.type') IN ('coordinator.processed','transcript.retracted')""",
                (mid, cutoff[0]),
            ):
                rowids.append(rid)
                total_bytes += int(length or 0)
    return rowids, total_bytes


def check_provider(config=None):
    """Explicit read-only transport check: no completion, search or transcript."""
    import requests
    from live.provider_settings import from_environment
    config = config or from_environment().model
    endpoint, key = config.base_url, config.api_key
    if not config.configured:
        return {"state": "not_configured"}
    try:
        with requests.Session() as session:
            session.trust_env = False
            with session.get(endpoint + "/models", headers={"Authorization": "Bearer " + key} if key else {},
                             timeout=(5, 10), stream=True, allow_redirects=False) as response:
                return {"state": "connected" if response.status_code == 200 else "http_error", "http_status": response.status_code}
    except requests.RequestException as exc:
        import traceback
        causes, current = [], exc
        for _ in range(5):
            if current is None:
                break
            causes.append({"kind": type(current).__name__, "frames": [{"file": Path(frame.filename).name, "function": frame.name, "line": frame.lineno} for frame in traceback.extract_tb(current.__traceback__)]})
            current = current.__cause__ or current.__context__
        # A models GET carries no private request body. Remove the credential
        # defensively and keep diagnostics local; never return response content.
        return {"state": "transport_error", "error_kind": type(exc).__name__, "detail": str(exc).replace(key, "[redacted]")[:500], "causes": causes}


def maintain_local_material_index(database, *, dry_run=False):
    """Rebuild only the current local-reference index, without changing the FTS format."""
    database = Path(database)
    if not database.is_file():
        raise SystemExit("找不到工作区数据库。")
    lock = FileLock(str(database) + ".workbench-runtime.lock", timeout=0)
    try:
        with lock:
            # Match the runtime lock before opening the DB. Never run this
            # automatically from the capture process or its HTTP handlers.
            read_uri = database.resolve().as_uri() + ("?mode=ro" if dry_run else "?mode=rw")
            db = sqlite3.connect(read_uri, uri=True, timeout=0.25, isolation_level=None)
            try:
                tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
                if "wb_local_passage" not in tables:
                    return {"state": "not_needed", "attachment_index_maintenance_pending": False}
                existing = "wb_local_material_maintenance" in tables
                if dry_run:
                    pending = not existing or LiveStore.local_material_maintenance_pending(db)
                    return {"state": "pending" if pending else "not_needed",
                            "attachment_index_maintenance_pending": pending}
                if "records" in tables and db.execute(
                    """SELECT 1 FROM records WHERE kind='wb_meeting'
                       AND json_extract(data,'$.state')='active' LIMIT 1"""
                ).fetchone():
                    return {"state": "active_meeting", "attachment_index_maintenance_pending": True}
                db.execute("PRAGMA secure_delete=ON")
                db.execute("BEGIN IMMEDIATE")
                LiveStore.init_local_material_maintenance(db)
                generation, maintained = db.execute("""SELECT generation,maintained_generation
                    FROM wb_local_material_maintenance WHERE id=1""").fetchone()
                if generation <= maintained:
                    db.commit()
                    return {"state": "not_needed", "attachment_index_maintenance_pending": False}
                # A rebuild from the remaining rows resets old postings. It
                # preserves the table's readable FTS5 format; no full VACUUM.
                deadline = time.monotonic() + 20
                db.set_progress_handler(lambda: int(time.monotonic() > deadline), 1000)
                try:
                    db.execute("INSERT INTO wb_local_passage(wb_local_passage) VALUES('rebuild')")
                except sqlite3.OperationalError as exc:
                    if getattr(exc, "sqlite_errorcode", None) != sqlite3.SQLITE_INTERRUPT:
                        raise
                    db.rollback()
                    return {"state": "rebuild_pending", "attachment_index_maintenance_pending": True}
                finally:
                    db.set_progress_handler(None, 0)
                db.commit()
                busy, frames, written = db.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
                if busy or frames != written:
                    return {"state": "checkpoint_pending", "attachment_index_maintenance_pending": True}
                # Clear only the generation rebuilt above. If another writer
                # deleted anything after our commit, that work remains pending.
                db.execute("""UPDATE wb_local_material_maintenance SET maintained_generation=?
                              WHERE id=1 AND generation=?""", (generation, generation))
                pending = LiveStore.local_material_maintenance_pending(db)
                return {"state": "pending" if pending else "maintained",
                        "attachment_index_maintenance_pending": pending}
            finally:
                db.close()
    except Timeout:
        raise SystemExit("Vera 正在运行，请退出应用后再清理资料索引。") from None


def compact_database(database, *, dry_run=False):
    """Safely prune historical transcript.interim events and reclaim SQLite space offline."""
    database = Path(database)
    if not database.exists():
        raise SystemExit("找不到工作区数据库。")
    lock = FileLock(str(database) + ".workbench-runtime.lock", timeout=0)
    try:
        lock.acquire()
    except Timeout as exc:
        raise SystemExit("Vera 正在运行，请先退出应用后再执行数据库清理。") from exc
    try:
        def total_size():
            return sum(
                p.stat().st_size
                for suffix in ("", "-wal", "-shm")
                if (p := Path(str(database) + suffix)).exists()
            )

        LiveStore.close_for_path(database)
        before_bytes = total_size()
        db = sqlite3.connect(database, timeout=10)
        try:
            db.execute("PRAGMA busy_timeout=10000")
            interim_rows, interim_bytes = db.execute(
                "SELECT COUNT(*), COALESCE(SUM(LENGTH(data)), 0) FROM events WHERE json_extract(data,'$.type')='transcript.interim'"
            ).fetchone()
            ended_rowids, ended_event_bytes = _ended_prunable_event_rowids(db)
            existing_tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            ghost_tables = [t for t in GHOST_REFERENCE_TABLES if t in existing_tables]
            cold_source_rows = db.execute(
                "SELECT COUNT(*) FROM records WHERE kind='wb_question_source_text'"
            ).fetchone()[0] if "records" in existing_tables else 0
            inline_source_questions = db.execute(
                "SELECT COUNT(*) FROM records WHERE kind='wb_question' AND instr(data, '\"sources\"') > 0 AND instr(data, '\"text\"') > 0"
            ).fetchone()[0] if "records" in existing_tables else 0
            inline_summary_meetings = db.execute(
                "SELECT COUNT(*) FROM records WHERE kind='wb_meeting' AND json_type(data, '$.summary.result') IS NOT NULL"
            ).fetchone()[0] if "records" in existing_tables else 0
            if dry_run:
                return {
                    "dry_run": True,
                    "database": str(database),
                    "interim_rows": int(interim_rows),
                    "interim_bytes": int(interim_bytes),
                    "ended_operational_event_rows": len(ended_rowids),
                    "ended_operational_event_bytes": int(ended_event_bytes),
                    "ghost_tables": ghost_tables,
                    "cold_source_rows": int(cold_source_rows),
                    "inline_source_question_candidates": int(inline_source_questions),
                    "inline_summary_meetings": int(inline_summary_meetings),
                    "before_bytes": before_bytes,
                }
            free_bytes = shutil.disk_usage(database.parent).free
            if free_bytes < before_bytes * 1.5:
                raise SystemExit("磁盘可用空间不足（需要至少 1.5 倍数据库大小），已取消清理。")
            db.execute("BEGIN IMMEDIATE")
            migration = LiveStore.run_storage_migration_v2(db)
            if "wb_segment_fts" in {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}:
                LiveStore.sync_dirty_segment_fts(db)
                LiveStore.optimize_segment_fts(db)
            db.commit()
            deleted_interim_rows = 0
            while True:
                db.execute("BEGIN IMMEDIATE")
                cur = db.execute(
                    """DELETE FROM events WHERE rowid IN (
                           SELECT rowid FROM events WHERE json_extract(data,'$.type')='transcript.interim' LIMIT 10000
                       )"""
                )
                db.commit()
                if cur.rowcount <= 0:
                    break
                deleted_interim_rows += cur.rowcount
            deleted_ended_op_rows = 0
            for offset in range(0, len(ended_rowids), 5000):
                chunk = ended_rowids[offset:offset + 5000]
                placeholders = ",".join("?" for _ in chunk)
                db.execute("BEGIN IMMEDIATE")
                cur = db.execute(f"DELETE FROM events WHERE rowid IN ({placeholders})", chunk)
                db.commit()
                deleted_ended_op_rows += max(0, cur.rowcount)
            deleted_rows = deleted_interim_rows + deleted_ended_op_rows
            db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            db.execute("VACUUM")
        finally:
            db.close()
        for suffix in ("", "-wal", "-shm"):
            p = Path(str(database) + suffix)
            if p.exists():
                p.chmod(0o600)
        after_bytes = total_size()
        return {
            "dry_run": False,
            "database": str(database),
            "deleted_rows": deleted_rows,
            "deleted_interim_rows": deleted_interim_rows,
            "deleted_ended_operational_rows": deleted_ended_op_rows,
            "migration": migration,
            "before_bytes": before_bytes,
            "after_bytes": after_bytes,
            "reclaimed_bytes": max(0, before_bytes - after_bytes),
        }
    finally:
        if lock.is_locked:
            lock.release()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=["init", "serve", "doctor", "compact", "maintain-local-materials"])
    parser.add_argument(
        "--state-dir",
        type=Path,
        default=_resolve_env_path(("VERA_WORKBENCH_STATE_DIR", "ZSJH_WORKBENCH_STATE_DIR"), ROOT / ".zsjh/workbench-pilot"),
    )
    parser.add_argument(
        "--output-root",
        type=Path,
        default=_resolve_env_path(("VERA_WORKBENCH_OUTPUT_ROOT", "ZSJH_WORKBENCH_OUTPUT_ROOT"), Path.home() / "Documents/ZSJH/Meetings"),
    )
    parser.add_argument("--env-file", type=Path, default=ROOT / ".env.live")
    parser.add_argument("--port", type=int, default=8767, help="0 selects a free loopback port")
    parser.add_argument("--synthetic-network", action="store_true", help="Explicit finite synthetic model/search probe, using the persisted 6/10 request ceilings")
    parser.add_argument("--audio", action="store_true", help="Allow authenticated local AudioCore events; does not itself start capture")
    parser.add_argument("--desktop", action="store_true", help="Private parent-process handshake on stdout; never use as an ordinary log")
    parser.add_argument("--check-provider", action="store_true", help="With doctor only: read-only configured /models connectivity check; no model/search calls")
    parser.add_argument("--dry-run", action="store_true", help="With compact or maintain-local-materials: report pending maintenance without modifying the database")
    args = parser.parse_args()
    if args.check_provider and args.command != "doctor":
        parser.error("--check-provider requires doctor")
    if args.dry_run and args.command not in {"compact", "maintain-local-materials"}:
        parser.error("--dry-run requires a maintenance command")
    if args.command == "maintain-local-materials":
        database = args.state_dir.expanduser().resolve() / "workbench.sqlite3"
        print(json.dumps(maintain_local_material_index(database, dry_run=args.dry_run), ensure_ascii=False))
        return
    load_dotenv(args.env_file, override=False)
    args.state_dir = args.state_dir.expanduser().resolve()
    args.state_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.environ["ZSJH_LIVE_MODEL_USAGE_DB"] = str(args.state_dir / "model-usage.sqlite3")
    os.environ["ZSJH_WB_SEARCH_USAGE_DB"] = str(args.state_dir / "search-usage.sqlite3")
    os.environ.setdefault("ZSJH_LIVE_MODEL_REQUEST_LIMIT", "6")
    os.environ.setdefault("ZSJH_WB_SEARCH_REQUEST_LIMIT", "unlimited" if args.desktop else "10")
    if args.synthetic_network:
        os.environ["ZSJH_WB_MODEL_APPROVED"] = "true"
        os.environ["ZSJH_WB_SEARCH_APPROVED"] = "true"
    if args.audio:
        os.environ["ZSJH_WB_AUDIO_APPROVED"] = "true"
    if args.desktop:
        # Desktop daily use has no request ceiling; explicit env limits still win.
        os.environ.setdefault("ZSJH_WB_MODEL_REQUEST_LIMIT", "unlimited")
    credentials_path = args.state_dir / "credentials.json"
    database = args.state_dir / "workbench.sqlite3"
    if args.command == "init":
        if credentials_path.exists():
            raise SystemExit("已有工作区保留。使用现有凭据，或指定新的 --state-dir。")
        private_write(credentials_path, json.dumps(LiveStore(database).seed(title="ZSJH 独立合成试验", synthetic=True), ensure_ascii=False, indent=2))
        print("Created private workspace:", credentials_path)
        return
    if not credentials_path.exists():
        raise SystemExit("先运行 init 创建独立工作区。")
    if args.command == "compact":
        print(json.dumps(compact_database(database, dry_run=args.dry_run), ensure_ascii=False))
        return
    from live_api import create_app
    speech_token = secrets.token_urlsafe(32) if args.desktop else None
    app = create_app(database, {"WORKBENCH_ROOT": args.output_root,
                              "WORKBENCH_SETTINGS_PATH": args.state_dir / "providers.json",
                              "WORKBENCH_SPEECH_TOKEN": speech_token})
    wb = app.extensions["workbench"]
    if args.command == "doctor":
        import certifi
        import ssl
        ssl.create_default_context(cafile=certifi.where())
        with wb.store.transaction() as db:
            storage = wb.store._get(db, "wb_storage", "default")
        result = {"capabilities": wb.capabilities, **storage, "credentials_path": str(credentials_path)}
        result["tls_context"] = "ready"
        if args.check_provider:
            result["provider_connection"] = check_provider(wb.provider_settings.current.model)
        print(json.dumps(result, ensure_ascii=False))
        return
    from live.workbench_runtime import WorkbenchRuntime
    runtime = WorkbenchRuntime.configured(wb).start()
    server = make_server("127.0.0.1", args.port, app, threaded=True)
    feishu_worker = app.extensions["feishu_worker"]
    feishu_worker.start()
    if args.desktop:
        credentials = json.loads(credentials_path.read_text())
        owner = next(m for m in credentials["members"] if m["role"] == "owner")
        agent = next(m for m in credentials["members"] if m["role"] == "agent")
        print(json.dumps({"type": "ready", "port": server.server_port, "owner_token": owner["token"], "agent_token": agent["token"],
                          "speech_token": speech_token}), flush=True)
    else:
        print(f"Workbench: http://127.0.0.1:{server.server_port}/workbench", flush=True)
        print("成员访问码保存在私有 credentials.json；不会输出到日志。", flush=True)
    def stop(_signum, _frame):
        raise KeyboardInterrupt
    signal.signal(signal.SIGTERM, stop)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        feishu_worker.close()
        runtime.close()
        server.server_close()


if __name__ == "__main__":
    main()
