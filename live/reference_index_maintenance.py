"""Format-preserving, private maintenance of local attachment FTS only."""
import os
import sqlite3
import stat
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


def ensure_maintenance_guard(db):
    """Guard material invalidations while allowing offline FTS bookkeeping."""
    maint_trigger_sql = (
        "CREATE TRIGGER wm_guard_local_material_maint_update"
        " AFTER UPDATE ON wb_local_material_maintenance"
        " WHEN OLD.generation IS NOT NEW.generation"
        " BEGIN UPDATE wb_minutes_witness SET token=lower(hex(randomblob(32))) WHERE singleton=1; END"
    )
    cur_maint = db.execute(
        "SELECT sql FROM sqlite_master WHERE type='trigger' AND name='wm_guard_local_material_maint_update'"
    ).fetchone()
    if not cur_maint or cur_maint[0] != maint_trigger_sql:
        db.execute("DROP TRIGGER IF EXISTS wm_guard_local_material_maint_update")
        db.execute(maint_trigger_sql)


def _startup_files(database):
    database = Path(database).absolute()
    if database.parent.resolve() != database.parent:
        return None
    identities = []
    for suffix in ("", "-wal", "-shm"):
        try:
            info = Path(str(database) + suffix).lstat()
        except FileNotFoundError:
            if not suffix:
                return None
            identities.append(None)  # SQLite can create absent sidecars when opening.
            continue
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_nlink != 1:
            return None
        identities.append((info.st_dev, info.st_ino))
    return identities


def _startup_files_match(database, earlier):
    current = _startup_files(database)
    return current is not None and all(old is None or old == new for old, new in zip(earlier, current))


def _startup_fts_within_limit(db, *, has_docsize=None):
    if has_docsize is None:
        has_docsize = (
            db.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='wb_local_passage_docsize'"
            ).fetchone()
            is not None
        )
    if has_docsize:
        doc_count = db.execute(
            "SELECT count(*) FROM (SELECT 1 FROM wb_local_passage_docsize LIMIT ?)",
            (_STARTUP_MAX_CHUNKS + 1,),
        ).fetchone()[0]
        if doc_count > _STARTUP_MAX_CHUNKS:
            return False
    # Look only at shadow-table sizes, not token content. Bound old deleted
    # segments too, including databases with no remaining logical rows.
    pages, index_bytes = db.execute(
        """SELECT count(*),coalesce(sum(length(block)),0)
           FROM (SELECT block FROM wb_local_passage_data LIMIT ?)""",
        (_STARTUP_MAX_CHUNKS + 1,),
    ).fetchone()
    if pages > _STARTUP_MAX_CHUNKS or index_bytes > _STARTUP_MAX_INDEX_BYTES:
        return False
    chunks, chars = db.execute(
        """SELECT count(*),coalesce(sum(length(text)),0)
           FROM (SELECT text FROM wb_local_passage LIMIT ?)""",
        (_STARTUP_MAX_CHUNKS + 1,),
    ).fetchone()
    return chunks <= _STARTUP_MAX_CHUNKS and chars <= _STARTUP_MAX_CHARS


def _startup_records_pending(db):
    # Mirror Workbench.recover's meetings/summary/coordinator/question/document
    # recovery, plus its detection, memory and audio subpaths. Split by kind into
    # indexed EXISTS branches so SQLite never full-scans unrelated wb_segment rows,
    # while preserving exact fail-closed checks on non-text JSON field types and
    # malformed recordings arrays.
    # For indexed json_extract(data, field), any non-text JSON value is either:
    #   IS NULL (missing / null), < '' (number / boolean), or a canonical JSON
    #   array ('['..'\') / object ('{'..'|') where json_type(...) IS NOT 'text'.
    return db.execute(
        """SELECT 1 WHERE
        EXISTS (SELECT 1 FROM records WHERE kind='wb_summary_revision_export' LIMIT 1)
        OR EXISTS (SELECT 1 FROM records WHERE kind='wb_meeting'
                   AND json_extract(data,'$.state') IN ('active','deleting') LIMIT 1)
        OR EXISTS (SELECT 1 FROM records WHERE kind='wb_document'
                   AND json_extract(data,'$.state') IN ('pending','save_failed') LIMIT 1)
        OR EXISTS (SELECT 1 FROM records WHERE kind='wb_document'
                   AND json_extract(data,'$.state') IS NULL LIMIT 1)
        OR EXISTS (SELECT 1 FROM records WHERE kind='wb_document'
                   AND json_extract(data,'$.state') < '' LIMIT 1)
        OR EXISTS (SELECT 1 FROM records WHERE kind='wb_document'
                   AND json_extract(data,'$.state') >= '[' AND json_extract(data,'$.state') < '\\'
                   AND json_type(data,'$.state') IS NOT 'text' LIMIT 1)
        OR EXISTS (SELECT 1 FROM records WHERE kind='wb_document'
                   AND json_extract(data,'$.state') >= '{' AND json_extract(data,'$.state') < '|'
                   AND json_type(data,'$.state') IS NOT 'text' LIMIT 1)
        OR EXISTS (SELECT 1 FROM records WHERE kind='wb_question'
                   AND json_extract(data,'$.state') IN ('running','queued','backlog') LIMIT 1)
        OR EXISTS (SELECT 1 FROM records AS task WHERE task.kind='wb_question'
                   AND json_extract(task.data,'$.state') IN ('paused','outcome_unknown')
                   AND NOT EXISTS (
                       SELECT 1 FROM records AS meeting
                       WHERE meeting.kind='wb_meeting' AND meeting.id=json_extract(task.data,'$.meeting_id')
                         AND json_extract(meeting.data,'$.research_paused')=1
                   ) LIMIT 1)
        OR EXISTS (SELECT 1 FROM records WHERE kind='wb_question'
                   AND json_extract(data,'$.state') IS NULL LIMIT 1)
        OR EXISTS (SELECT 1 FROM records WHERE kind='wb_question'
                   AND json_extract(data,'$.state') < '' LIMIT 1)
        OR EXISTS (SELECT 1 FROM records WHERE kind='wb_question'
                   AND json_extract(data,'$.state') >= '[' AND json_extract(data,'$.state') < '\\'
                   AND json_type(data,'$.state') IS NOT 'text' LIMIT 1)
        OR EXISTS (SELECT 1 FROM records WHERE kind='wb_question'
                   AND json_extract(data,'$.state') >= '{' AND json_extract(data,'$.state') < '|'
                   AND json_type(data,'$.state') IS NOT 'text' LIMIT 1)
        OR EXISTS (SELECT 1 FROM records WHERE kind='wb_detection_task'
                   AND json_extract(data,'$.state') IN ('running','pending') LIMIT 1)
        OR EXISTS (SELECT 1 FROM records WHERE kind='wb_detection_task'
                   AND json_extract(data,'$.state') IS NULL LIMIT 1)
        OR EXISTS (SELECT 1 FROM records WHERE kind='wb_detection_task'
                   AND json_extract(data,'$.state') < '' LIMIT 1)
        OR EXISTS (SELECT 1 FROM records WHERE kind='wb_detection_task'
                   AND json_extract(data,'$.state') >= '[' AND json_extract(data,'$.state') < '\\'
                   AND json_type(data,'$.state') IS NOT 'text' LIMIT 1)
        OR EXISTS (SELECT 1 FROM records WHERE kind='wb_detection_task'
                   AND json_extract(data,'$.state') >= '{' AND json_extract(data,'$.state') < '|'
                   AND json_type(data,'$.state') IS NOT 'text' LIMIT 1)
        OR EXISTS (SELECT 1 FROM records WHERE kind='wb_business_memory_job'
                   AND json_extract(data,'$.status')='running' LIMIT 1)
        OR EXISTS (SELECT 1 FROM records WHERE kind='wb_business_memory_job'
                   AND json_extract(data,'$.status') IS NULL LIMIT 1)
        OR EXISTS (SELECT 1 FROM records WHERE kind='wb_business_memory_job'
                   AND json_extract(data,'$.status') < '' LIMIT 1)
        OR EXISTS (SELECT 1 FROM records WHERE kind='wb_business_memory_job'
                   AND json_extract(data,'$.status') >= '[' AND json_extract(data,'$.status') < '\\'
                   AND json_type(data,'$.status') IS NOT 'text' LIMIT 1)
        OR EXISTS (SELECT 1 FROM records WHERE kind='wb_business_memory_job'
                   AND json_extract(data,'$.status') >= '{' AND json_extract(data,'$.status') < '|'
                   AND json_type(data,'$.status') IS NOT 'text' LIMIT 1)
        OR EXISTS (SELECT 1 FROM records WHERE kind='wb_meeting' AND (
            COALESCE(json_extract(data,'$.state'),'') NOT IN ('ended','expired')
            OR COALESCE(json_extract(data,'$.coordinator_state'),'') NOT IN ('idle','failed','outcome_unknown')
            OR json_extract(data,'$.transcript_archive_pending')
            OR (json_type(data,'$.summary') IS NOT NULL AND (
                json_type(data,'$.summary.state') IS NOT 'text'
                OR json_extract(data,'$.summary.state')='running'))
            OR (json_type(data,'$.claim_audit') IS NOT NULL AND (
                json_type(data,'$.claim_audit.state') IS NOT 'text'
                OR json_extract(data,'$.claim_audit.state')='running'))
            OR (json_type(data,'$.audio_import') IS NOT NULL AND (
                json_type(data,'$.audio_import.state') IS NOT 'text'
                OR json_extract(data,'$.audio_import.state')='processing'))
            OR (json_type(data,'$.audio_retranscription') IS NOT NULL AND (
                json_type(data,'$.audio_retranscription.state') IS NOT 'text'
                OR json_extract(data,'$.audio_retranscription.state')='processing'))
            OR (json_type(data,'$.merged_audio') IS NOT NULL AND (
                json_type(data,'$.merged_audio.state') IS NOT 'text'
                OR json_extract(data,'$.merged_audio.state')='merging'
                OR json_type(data,'$.merged_audio.stage') IS NOT NULL))
            OR COALESCE(json_type(data,'$.recordings'),'array')!='array'
            OR EXISTS (SELECT 1 FROM json_each(data,'$.recordings') AS recording
                       WHERE recording.type IS NOT 'object'
                          OR json_type(recording.value,'$.state') IS NOT 'text'
                          OR json_extract(recording.value,'$.state') IN ('recording','copying','unavailable')
                          OR json_extract(recording.value,'$.archive_state') IN ('pending','converting','cleanup')
                          OR json_type(recording.value,'$.deferred_caf') IS NOT NULL)
        ) LIMIT 1)
        """
    ).fetchone() is not None


def _startup_scope_safe(db, database, *, has_docsize=None):
    # Cheap O(1) bounds first so large accounts fail fast before touching records.
    if not _startup_wal_within_limit(database):
        return False
    if not _startup_fts_within_limit(db, has_docsize=has_docsize):
        return False
    return not _startup_records_pending(db)


def _startup_wal_within_limit(database):
    try:
        return Path(str(database) + "-wal").stat().st_size <= _STARTUP_MAX_WAL_BYTES
    except FileNotFoundError:
        return True


def maintain_locked(database, *, dry_run=False, startup_files=None):
    """The caller must already own the same DB's runtime lock."""
    startup = startup_files is not None
    database = Path(database).absolute() if startup else Path(database).resolve()
    if startup and not _startup_files_match(database, startup_files):
        return _result("startup_deferred")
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
            has_docsize = "wb_local_passage_docsize" in tables
            if startup:
                # Reject oversized WAL or FTS scale before acquiring BEGIN IMMEDIATE.
                if (not _startup_files_match(database, startup_files)
                        or not _startup_wal_within_limit(database)
                        or not _startup_fts_within_limit(db, has_docsize=has_docsize)
                        or time.monotonic() >= deadline):
                    return _result("startup_deferred")
            db.execute("PRAGMA secure_delete=ON")
            db.execute("BEGIN IMMEDIATE")
            # Decide safety within the acquired writer snapshot so no competing
            # SQLite writer can make a meeting active between check and rebuild.
            if startup:
                if (not _startup_files_match(database, startup_files)
                        or not _startup_scope_safe(db, database, has_docsize=has_docsize)
                        or time.monotonic() >= deadline):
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
            if time.monotonic() >= deadline or (startup and not _startup_files_match(database, startup_files)):
                return _result("rebuild_pending")
            db.commit()
            if startup and (not _startup_files_match(database, startup_files)
                            or not _startup_wal_within_limit(database) or time.monotonic() >= deadline):
                return _result("checkpoint_pending")
            busy, frames, written = db.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
            if busy or frames != written or time.monotonic() >= deadline:
                return _result("checkpoint_pending")
            # The offline CLI can precede the first app launch after an upgrade.
            # Migrate an existing guard atomically with the marker write. Only
            # minutes provisioning may install a guard on an unprotected store.
            db.execute("BEGIN IMMEDIATE")
            if db.execute(
                "SELECT 1 FROM sqlite_master WHERE type='trigger' AND name='wm_guard_local_material_maint_update'"
                " AND tbl_name='wb_local_material_maintenance'"
            ).fetchone():
                if not db.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='wb_minutes_witness'"
                ).fetchone():
                    return _result("pending")
                ensure_maintenance_guard(db)
            # Do not clear a newer deletion that committed after our rebuild.
            db.execute("""UPDATE wb_local_material_maintenance SET maintained_generation=?
                          WHERE id=1 AND generation=?""", (generation, generation))
            db.commit()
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
        files = _startup_files(database)
        if files is None:
            return _result("startup_deferred")
        return maintain_locked(database, startup_files=files)
    except (OSError, sqlite3.Error):
        # Disk, permissions, or reader contention cannot prevent app startup.
        return _result("startup_deferred")
