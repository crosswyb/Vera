"""Format-preserving, private maintenance of local attachment FTS only."""
import sqlite3
import time
from contextlib import closing
from pathlib import Path

from live.store import LiveStore

_STARTUP_SECONDS = 0.30
_STARTUP_BUSY_SECONDS = 0.02
_STARTUP_MAX_CHUNKS = 128
_STARTUP_MAX_CHARS = 128_000
_STARTUP_MAX_INDEX_BYTES = 512 * 1024
_STARTUP_MAX_WAL_BYTES = 1024 * 1024


def _result(state, pending=True):
    return {"state": state, "attachment_index_maintenance_pending": pending}


def _startup_scope_safe(db, database):
    # Avoid doing any index work before unfinished capture/import recovery.
    db_pending = db.execute("""
        SELECT 1 FROM records WHERE
        (kind='wb_meeting' AND (
            json_extract(data,'$.state') IN ('active','analyzing','deleting','delete_failed')
            OR json_extract(data,'$.transcript_archive_pending')
            OR json_extract(data,'$.audio_import.state')='processing'
            OR json_extract(data,'$.audio_retranscription.state')='processing'
            OR json_extract(data,'$.merged_audio.state')='merging'
            OR EXISTS (SELECT 1 FROM json_each(data,'$.recordings')
                       WHERE json_extract(value,'$.state') IN ('recording','copying','unavailable'))
        ))
        OR (kind='wb_document' AND json_extract(data,'$.state') IN ('pending','save_failed'))
        OR (kind IN ('wb_question','wb_detection_task') AND json_extract(data,'$.state')='running')
        LIMIT 1
    """).fetchone()
    if db_pending:
        return False
    chunks, chars = db.execute("""SELECT count(*),coalesce(sum(length(text)),0)
        FROM (SELECT text FROM wb_local_passage LIMIT ?)""", (_STARTUP_MAX_CHUNKS + 1,)).fetchone()
    if chunks > _STARTUP_MAX_CHUNKS or chars > _STARTUP_MAX_CHARS:
        return False
    # Look only at shadow-table sizes, not token content. Bound old deleted
    # segments too, including databases with no remaining logical rows.
    pages, index_bytes = db.execute("""SELECT count(*),coalesce(sum(length(block)),0)
        FROM (SELECT block FROM wb_local_passage_data LIMIT ?)""", (_STARTUP_MAX_CHUNKS + 1,)).fetchone()
    return (pages <= _STARTUP_MAX_CHUNKS and index_bytes <= _STARTUP_MAX_INDEX_BYTES
            and _startup_wal_within_limit(database))


def _startup_wal_within_limit(database):
    try:
        return Path(str(database) + "-wal").stat().st_size <= _STARTUP_MAX_WAL_BYTES
    except FileNotFoundError:
        return True


def maintain_locked(database, *, dry_run=False, startup=False):
    """The caller must already own the same DB's runtime lock."""
    database = Path(database).resolve()
    uri = database.as_uri() + ("?mode=ro" if dry_run else "?mode=rw")
    timeout = _STARTUP_BUSY_SECONDS if startup else 0.25
    deadline = time.monotonic() + (_STARTUP_SECONDS if startup else 20)
    with closing(sqlite3.connect(uri, uri=True, timeout=timeout, isolation_level=None)) as db:
        # SQLite opcode budget covers preflight and write, including the FTS
        # maintenance statements. The small scale and busy limits bound work
        # between progress callbacks; no worker survives this start window.
        db.set_progress_handler(lambda: int(time.monotonic() >= deadline), 200 if startup else 1000)
        try:
            tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            if "wb_local_passage" not in tables:
                return _result("not_needed", False)
            initialized = "wb_local_material_maintenance" in tables
            pending = not initialized or LiveStore.local_material_maintenance_pending(db)
            if not pending:
                return _result("not_needed", False)
            if dry_run:
                return _result("pending")
            if startup and (not initialized or "records" not in tables):
                return _result("startup_deferred")
            db.execute("PRAGMA secure_delete=ON")
            db.execute("BEGIN IMMEDIATE")
            # Decide safety within the acquired writer snapshot so no competing
            # SQLite writer can make a meeting active between check and rebuild.
            if startup:
                if not _startup_scope_safe(db, database) or time.monotonic() >= deadline:
                    return _result("startup_deferred")
            elif "records" in tables and db.execute(
                """SELECT 1 FROM records WHERE kind='wb_meeting'
                   AND json_extract(data,'$.state')='active' LIMIT 1"""
            ).fetchone():
                return _result("active_meeting")
            if not initialized:
                LiveStore.init_local_material_maintenance(db)
            generation, maintained = db.execute("""SELECT generation,maintained_generation
                FROM wb_local_material_maintenance WHERE id=1""").fetchone()
            if generation <= maintained:
                return _result("not_needed", False)
            # Rebuild from remaining content, preserving the table's FTS format.
            db.execute("INSERT INTO wb_local_passage(wb_local_passage) VALUES('rebuild')")
            if time.monotonic() >= deadline:
                return _result("rebuild_pending")
            db.commit()
            if startup and (not _startup_wal_within_limit(database) or time.monotonic() >= deadline):
                return _result("checkpoint_pending")
            busy, frames, written = db.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
            if busy or frames != written or time.monotonic() >= deadline:
                return _result("checkpoint_pending")
            # Do not clear a newer deletion that committed after our rebuild.
            db.execute("""UPDATE wb_local_material_maintenance SET maintained_generation=?
                          WHERE id=1 AND generation=?""", (generation, generation))
            pending = LiveStore.local_material_maintenance_pending(db)
            return _result("pending" if pending else "maintained", pending)
        except sqlite3.OperationalError as exc:
            if getattr(exc, "sqlite_errorcode", None) == sqlite3.SQLITE_INTERRUPT:
                return _result("rebuild_pending")
            if startup:
                return _result("startup_deferred")
            raise
        finally:
            db.set_progress_handler(None, 0)
            if db.in_transaction:
                db.rollback()


def maintain_reference_index_at_startup(database, runtime_lock):
    """Use the existing start window or do nothing. Never acquire the lock again."""
    if not runtime_lock.is_locked or runtime_lock.lock_file != str(database) + ".workbench-runtime.lock":
        return _result("startup_deferred")
    try:
        return maintain_locked(database, startup=True)
    except (OSError, sqlite3.Error):
        # Disk, permissions, or reader contention cannot prevent app startup.
        return _result("startup_deferred")
