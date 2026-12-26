"""Independent opaque witness for local minutes/vault authority.

This fences restoration of a SQLite snapshot alone. It does not authenticate
a simultaneous restore of both trust domains, and contains no meeting text.
Never provision an unfamiliar restored store by trusting its older contents.
"""

from __future__ import annotations

from contextlib import contextmanager
import errno
import fcntl
import os
import re
import secrets
import sqlite3
import stat
import sys
import threading
from pathlib import Path

from live.speaker_restore_fence import SpeakerRestoreFence
from live.store import LiveError

_MARK = "wb_minutes_witness"
_SEQ_MARK = "wb_minutes_witness_seq"
_TOKEN_RE = re.compile(r"[0-9a-f]{64}\Z")
_DENY = "纪要状态与独立恢复记录不一致；已停用读取、外发及同步，请从一致备份核验。"
_BUSY = "本机文件句柄或磁盘繁忙，请稍后重试。"
_TRANSIENT_ERRNOS = frozenset(
    {
        errno.EMFILE,
        errno.ENFILE,
        errno.EBUSY,
        errno.EAGAIN,
        errno.EWOULDBLOCK,
        errno.EINTR,
        errno.ENOSPC,
    }
)


def _is_token(value):
    return isinstance(value, str) and _TOKEN_RE.fullmatch(value) is not None


def _is_transient_os_error(exc):
    return isinstance(exc, OSError) and exc.errno in _TRANSIENT_ERRNOS


def default_authority_roots(db_path):
    """Derive an independent, non-overlapping authority root for a SQLite store."""
    db = Path(db_path).resolve()
    state_dir = db.parent
    if sys.platform == "darwin":
        is_prod_shape = (
            state_dir.name == "Workbench"
            and state_dir.parent.name == "ZSJH"
            and state_dir.parent.parent.name == "Application Support"
        )
        try:
            import pwd

            account_home = Path(pwd.getpwuid(os.getuid()).pw_dir).resolve()
            app_support = account_home / "Library/Application Support"
            prod_state = app_support / "ZSJH/Workbench"
            if state_dir == prod_state:
                if app_support.is_dir() and not app_support.is_symlink():
                    return app_support / "ZSJH-Minutes-Authority", prod_state.parent
                return None, None
            if is_prod_shape:
                # Fail closed rather than silently falling back inside the ZSJH backup tree.
                return None, None
        except (KeyError, OSError, RuntimeError):
            if is_prod_shape:
                return None, None
    forbidden = {Path("/").resolve(), Path("/tmp").resolve()}
    if Path("/var/tmp").exists():
        forbidden.add(Path("/var/tmp").resolve())
    if state_dir == state_dir.parent or state_dir in forbidden:
        return None, None
    return state_dir.with_name(state_dir.name + "-minutes-restore-authority"), state_dir


def default_backup_root(db_path):
    """Derive the protected backup root even when explicit authority env is configured."""
    db = Path(db_path).resolve()
    state_dir = db.parent
    if sys.platform == "darwin":
        is_prod_shape = (
            state_dir.name == "Workbench"
            and state_dir.parent.name == "ZSJH"
            and state_dir.parent.parent.name == "Application Support"
        )
        if is_prod_shape:
            return state_dir.parent
    return default_authority_roots(db)[1] or state_dir


class MinutesFence(SpeakerRestoreFence):
    # Only reuse the proven private, locked, non-following marker directory I/O.
    def __init__(self, db_path, authority, backup):
        super().__init__(db_path, authority, backup)
        self.file_name = "minutes-" + self.file_name
        self.bootstrap_error = False
        self._unsettled_lock = threading.Lock()
        self._unsettled_after = None
        self._state_lock = threading.Lock()
        self._active_writes = {}
        self._read_snapshots = {}

    def _try_settle_unsettled(self):
        if self._unsettled_after is None:
            return None
        with self._unsettled_lock:
            target = self._unsettled_after
            if target is None:
                return None
            try:
                with self._directory(lock=True) as folder:
                    _committed, pending = self._read_state(folder)
                    if pending == target:
                        self._write_state(folder, target)
                        self._unsettled_after = None
                        return None
                    if pending is None:
                        # Another process already settled/advanced the witness (or disk
                        # holds a single token); never overwrite it. Let caller check db==disk.
                        self._unsettled_after = None
                        return None
                    return OSError("minutes authority record has conflicting unsettled state")
            except OSError as exc:
                return exc

    def _directory(self, *, create=False, lock=False):
        return self._open_verified_directory(
            create=create, lock=lock, label="minutes authority"
        )

    def _read_state(self, directory):
        fd = os.open(
            self.file_name,
            os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC,
            dir_fd=directory,
        )
        try:
            info = os.fstat(fd)
            if (
                not stat.S_ISREG(info.st_mode)
                or info.st_uid != os.geteuid()
                or info.st_mode & 0o077
                or info.st_nlink != 1
                or info.st_size not in (65, 130)
            ):
                raise OSError("minutes authority record is unavailable")
            raw = os.read(fd, 131)
        finally:
            os.close(fd)
        if len(raw) not in (65, 130) or not raw.endswith(b"\n"):
            raise OSError("minutes authority record is invalid")
        try:
            lines = raw[:-1].decode("ascii").split("\n")
        except UnicodeError as exc:
            raise OSError("minutes authority record is invalid") from exc
        if len(lines) == 1 and _is_token(lines[0]):
            return lines[0], None
        if (
            len(lines) == 2
            and _is_token(lines[0])
            and _is_token(lines[1])
            and lines[0] != lines[1]
        ):
            return lines[0], lines[1]
        raise OSError("minutes authority record is invalid")

    def _read(self, directory):
        committed, pending = self._read_state(directory)
        if pending is not None:
            raise OSError("minutes authority record is unsettled")
        return committed

    def _write_state(self, directory, committed, pending=None):
        payload = committed if pending is None else f"{committed}\n{pending}"
        self._write(directory, payload)

    def token(self, db):
        try:
            row = db.execute(
                "SELECT token FROM wb_minutes_witness WHERE singleton=1"
            ).fetchone()
            return row[0] if row and _is_token(row[0]) else None
        except sqlite3.DatabaseError:
            return None

    def _protected_seq(self, db):
        try:
            row = db.execute(
                f"SELECT seq FROM {_SEQ_MARK} WHERE singleton=1"
            ).fetchone()
            return row[0] if row and type(row[0]) is int else None
        except sqlite3.DatabaseError:
            return None

    def provision(self, store, install_tables):
        with store.read_transaction() as db:
            existing = bool(
                db.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (_MARK,)
                ).fetchone()
            )
        if existing:
            with store.transaction() as db:
                install_tables(
                    db
                )  # fail closed on unknown application schema; do not replace a witness.
                # An older experimental build may already own the witness before
                # this version adds cost-ledger or referenced-source triggers.
                self.budget_guards(db)
                self.security_guards(db)
                with self._directory(lock=True) as folder:
                    committed, pending = self._read_state(folder)
                    if pending is not None:
                        cur = self.token(db)
                        if cur in (committed, pending):
                            self._write_state(folder, cur)
            return
        with self._directory(create=True, lock=True) as folder:
            try:
                self._read_state(folder)
            except FileNotFoundError:
                pass
            else:
                raise LiveError(_DENY, 409)
            token = secrets.token_hex(32)
            created = False
            with store.transaction() as db:
                if db.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (_MARK,)
                ).fetchone():
                    install_tables(db)
                    self.budget_guards(db)
                    self.security_guards(db)
                    return
                other = db.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='wb_minutes_run'"
                ).fetchone()
                populated = other and (
                    db.execute("SELECT 1 FROM wb_minutes_run LIMIT 1").fetchone()
                    or db.execute("SELECT 1 FROM wb_minutes_note LIMIT 1").fetchone()
                )
                vault = db.execute(
                    "SELECT 1 FROM records WHERE kind GLOB 'wb_obsidian_*' LIMIT 1"
                ).fetchone()
                if populated or vault:
                    raise LiveError(_DENY, 409)
                install_tables(db)
                db.execute(
                    "CREATE TABLE wb_minutes_witness(singleton INTEGER PRIMARY KEY CHECK(singleton=1),token TEXT NOT NULL)"
                )
                db.execute("INSERT INTO wb_minutes_witness VALUES(1,?)", (token,))
                for event in ("insert", "update", "delete"):
                    for table in ("head", "page", "edit", "note", "fact", "run"):
                        db.execute(
                            f"CREATE TRIGGER wm_guard_{table}_{event} AFTER {event} ON wb_minutes_{table}"
                            " BEGIN UPDATE wb_minutes_witness SET token=lower(hex(randomblob(32))) WHERE singleton=1; END"
                        )
                    condition = (
                        "OLD.kind GLOB 'wb_obsidian_*'"
                        if event == "delete"
                        else "(NEW.kind GLOB 'wb_obsidian_*' OR OLD.kind GLOB 'wb_obsidian_*')"
                        if event == "update"
                        else "NEW.kind GLOB 'wb_obsidian_*'"
                    )
                    db.execute(
                        f"CREATE TRIGGER wm_guard_vault_{event} AFTER {event} ON records WHEN {condition}"
                        " BEGIN UPDATE wb_minutes_witness SET token=lower(hex(randomblob(32))) WHERE singleton=1; END"
                    )
                self.budget_guards(db)
                self.security_guards(db)
                created = True
            # Write the witness only AFTER SQLite COMMIT succeeds so a full-disk
            # COMMIT failure never leaves an orphan witness file that bricks the DB.
            if created:
                self._write_state(folder, token)

    @staticmethod
    def budget_guards(db):
        for table in ("budget", "charge", "price"):
            for ev in ("insert", "update", "delete"):
                db.execute(
                    f"CREATE TRIGGER IF NOT EXISTS wm_guard_{table}_{ev} AFTER {ev} ON wb_minutes_{table} BEGIN UPDATE wb_minutes_witness SET token=lower(hex(randomblob(32))) WHERE singleton=1; END"
                )

    @staticmethod
    def security_guards(db):
        db.execute(
            f"CREATE TABLE IF NOT EXISTS {_SEQ_MARK}(singleton INTEGER PRIMARY KEY CHECK(singleton=1),seq INTEGER NOT NULL)"
        )
        db.execute(f"INSERT OR IGNORE INTO {_SEQ_MARK} VALUES(1,0)")
        for table in ("head", "page", "edit", "note", "fact", "run", "budget", "charge", "price"):
            for ev in ("insert", "update", "delete"):
                db.execute(
                    f"CREATE TRIGGER IF NOT EXISTS wm_guard_pseq_{table}_{ev} AFTER {ev} ON wb_minutes_{table}"
                    f" BEGIN UPDATE {_SEQ_MARK} SET seq=seq+1 WHERE singleton=1; END"
                )
        for ev in ("insert", "update", "delete"):
            condition = (
                "OLD.kind GLOB 'wb_obsidian_*'"
                if ev == "delete"
                else "(NEW.kind GLOB 'wb_obsidian_*' OR OLD.kind GLOB 'wb_obsidian_*')"
                if ev == "update"
                else "NEW.kind GLOB 'wb_obsidian_*'"
            )
            db.execute(
                f"CREATE TRIGGER IF NOT EXISTS wm_guard_pseq_vault_{ev} AFTER {ev} ON records WHEN {condition}"
                f" BEGIN UPDATE {_SEQ_MARK} SET seq=seq+1 WHERE singleton=1; END"
            )
        # Upgrade legacy ref-update triggers in place so pure transcript.interim -> transcript.interim
        # live updates do not rotate the witness or stall concurrent readers on LOCK_EX, while
        # preserving full rollback protection for interim->final, final->retracted, final edits, and deletions.
        existing_ref_sql = {
            row[0]: row[1] or ""
            for row in db.execute(
                "SELECT name, sql FROM sqlite_master WHERE type='trigger' "
                "AND name IN ('wm_guard_ref_update','wm_guard_ref_update_v2','wm_guard_ref_update_v3')"
            )
        }
        for trg_name, trg_sql in existing_ref_sql.items():
            if " IS 'transcript.interim'" not in trg_sql:
                db.execute(f"DROP TRIGGER IF EXISTS {trg_name}")

        # IS gives a definite false for pre-type records. With '=', NOT(NULL)
        # would silently exempt legacy edits as if they were interim updates.
        non_interim_seg_update = (
            "NOT ("
            "OLD.kind='wb_segment' AND NEW.kind='wb_segment' AND OLD.id=NEW.id "
            "AND json_extract(OLD.data,'$.type') IS 'transcript.interim' "
            "AND json_extract(NEW.data,'$.type') IS 'transcript.interim' "
            "AND coalesce(json_extract(OLD.data,'$.retracted'),0)=0 "
            "AND coalesce(json_extract(NEW.data,'$.retracted'),0)=0 "
            "AND coalesce(json_extract(OLD.data,'$.transcript_disputed'),0)=0 "
            "AND coalesce(json_extract(NEW.data,'$.transcript_disputed'),0)=0"
            ")"
        )
        # Advance witness token on security-relevant meeting/segment/member/attachment revocations
        # so rolling back SQLite alone cannot resurrect revoked permissions, retracted segments or deleted materials.
        db.execute(
            """CREATE TRIGGER IF NOT EXISTS wm_guard_ref_insert AFTER INSERT ON records
            WHEN NEW.kind='wb_segment'
              AND (json_extract(NEW.data,'$.retracted')=1
                   OR json_extract(NEW.data,'$.transcript_disputed')=1)
            BEGIN UPDATE wb_minutes_witness SET token=lower(hex(randomblob(32))) WHERE singleton=1; END"""
        )
        db.execute(
            f"""CREATE TRIGGER IF NOT EXISTS wm_guard_ref_update AFTER UPDATE ON records
            WHEN (OLD.kind='wb_meeting' AND (
                    OLD.kind<>NEW.kind OR OLD.id<>NEW.id
                    OR json_extract(OLD.data,'$.state') IS NOT json_extract(NEW.data,'$.state')
                    OR json_extract(OLD.data,'$.permissions') IS NOT json_extract(NEW.data,'$.permissions')
                    OR json_extract(OLD.data,'$.project_id') IS NOT json_extract(NEW.data,'$.project_id')
                    OR json_extract(OLD.data,'$.data_scope') IS NOT json_extract(NEW.data,'$.data_scope')
                 ))
              OR (OLD.kind='wb_segment' AND {non_interim_seg_update} AND (
                    OLD.kind<>NEW.kind OR OLD.id<>NEW.id
                    OR json_extract(OLD.data,'$.retracted') IS NOT json_extract(NEW.data,'$.retracted')
                    OR json_extract(OLD.data,'$.transcript_disputed') IS NOT json_extract(NEW.data,'$.transcript_disputed')
                    OR json_extract(OLD.data,'$.revision') IS NOT json_extract(NEW.data,'$.revision')
                    OR json_extract(OLD.data,'$.text') IS NOT json_extract(NEW.data,'$.text')
                    OR json_extract(OLD.data,'$.type') IS NOT json_extract(NEW.data,'$.type')
                 ))
              OR (OLD.kind='member' AND (
                    OLD.kind<>NEW.kind OR OLD.id<>NEW.id
                    OR json_extract(OLD.data,'$.enabled') IS NOT json_extract(NEW.data,'$.enabled')
                    OR json_extract(OLD.data,'$.role') IS NOT json_extract(NEW.data,'$.role')
                    OR json_extract(OLD.data,'$.project_id') IS NOT json_extract(NEW.data,'$.project_id')
                 ))
            BEGIN UPDATE wb_minutes_witness SET token=lower(hex(randomblob(32))) WHERE singleton=1; END"""
        )
        db.execute(
            """CREATE TRIGGER IF NOT EXISTS wm_guard_ref_delete AFTER DELETE ON records
            WHEN OLD.kind IN ('wb_meeting','wb_segment','member')
            BEGIN UPDATE wb_minutes_witness SET token=lower(hex(randomblob(32))) WHERE singleton=1; END"""
        )
        # V2 additive triggers cover real transcript.retracted rows, speaker/question/project
        # state and audio/epoch metadata without dropping prior triggers on upgraded DBs.
        db.execute(
            """CREATE TRIGGER IF NOT EXISTS wm_guard_ref_insert_v2 AFTER INSERT ON records
            WHEN (NEW.kind='wb_segment' AND json_extract(NEW.data,'$.type')='transcript.retracted')
              OR NEW.kind IN (
                    'wb_speaker_local_grant','wb_speaker_local_label',
                    'wb_voice_local_meeting','wb_voice_local_settings','wb_question'
                 )
            BEGIN UPDATE wb_minutes_witness SET token=lower(hex(randomblob(32))) WHERE singleton=1; END"""
        )
        db.execute(
            f"""CREATE TRIGGER IF NOT EXISTS wm_guard_ref_update_v2 AFTER UPDATE ON records
            WHEN (OLD.kind='wb_meeting' AND (
                    json_extract(OLD.data,'$.recordings') IS NOT json_extract(NEW.data,'$.recordings')
                    OR json_extract(OLD.data,'$.capture_epochs') IS NOT json_extract(NEW.data,'$.capture_epochs')
                    OR (
                        COALESCE(json_extract(OLD.data,'$.output_root'), '') <> ''
                        AND json_extract(OLD.data,'$.output_root') IS NOT json_extract(NEW.data,'$.output_root')
                    )
                 ))
              OR (OLD.kind='wb_segment' AND {non_interim_seg_update} AND (
                    json_extract(OLD.data,'$.audio_start_ms') IS NOT json_extract(NEW.data,'$.audio_start_ms')
                    OR json_extract(OLD.data,'$.audio_end_ms') IS NOT json_extract(NEW.data,'$.audio_end_ms')
                    OR json_extract(OLD.data,'$.capture_epoch') IS NOT json_extract(NEW.data,'$.capture_epoch')
                    OR json_extract(OLD.data,'$.source') IS NOT json_extract(NEW.data,'$.source')
                 ))
              OR (OLD.kind='project' AND (
                    OLD.kind<>NEW.kind OR OLD.id<>NEW.id
                    OR json_extract(OLD.data,'$.data_scope') IS NOT json_extract(NEW.data,'$.data_scope')
                 ))
              OR OLD.kind IN (
                    'wb_speaker_local_grant','wb_speaker_local_label',
                    'wb_voice_local_meeting','wb_voice_local_settings','wb_question'
                 )
              OR NEW.kind IN (
                    'wb_speaker_local_grant','wb_speaker_local_label',
                    'wb_voice_local_meeting','wb_voice_local_settings','wb_question'
                 )
            BEGIN UPDATE wb_minutes_witness SET token=lower(hex(randomblob(32))) WHERE singleton=1; END"""
        )
        db.execute(
            """CREATE TRIGGER IF NOT EXISTS wm_guard_ref_delete_v2 AFTER DELETE ON records
            WHEN OLD.kind IN (
                    'project','wb_speaker_local_grant','wb_speaker_local_label',
                    'wb_voice_local_meeting','wb_voice_local_settings','wb_question'
                 )
            BEGIN UPDATE wb_minutes_witness SET token=lower(hex(randomblob(32))) WHERE singleton=1; END"""
        )
        # V3 additive triggers cover acoustic_revision/original_source on segments and
        # speaker profile/stable-window mutations referenced by D-09 speaker projection.
        db.execute(
            """CREATE TRIGGER IF NOT EXISTS wm_guard_ref_insert_v3 AFTER INSERT ON records
            WHEN NEW.kind IN ('wb_voice_local_profile','wb_speaker_stable_window')
            BEGIN UPDATE wb_minutes_witness SET token=lower(hex(randomblob(32))) WHERE singleton=1; END"""
        )
        db.execute(
            f"""CREATE TRIGGER IF NOT EXISTS wm_guard_ref_update_v3 AFTER UPDATE ON records
            WHEN (OLD.kind='wb_segment' AND {non_interim_seg_update} AND (
                    json_extract(OLD.data,'$.acoustic_revision') IS NOT json_extract(NEW.data,'$.acoustic_revision')
                    OR json_extract(OLD.data,'$.original_source') IS NOT json_extract(NEW.data,'$.original_source')
                 ))
              OR OLD.kind IN ('wb_voice_local_profile','wb_speaker_stable_window')
              OR NEW.kind IN ('wb_voice_local_profile','wb_speaker_stable_window')
            BEGIN UPDATE wb_minutes_witness SET token=lower(hex(randomblob(32))) WHERE singleton=1; END"""
        )
        db.execute(
            """CREATE TRIGGER IF NOT EXISTS wm_guard_ref_delete_v3 AFTER DELETE ON records
            WHEN OLD.kind IN ('wb_voice_local_profile','wb_speaker_stable_window')
            BEGIN UPDATE wb_minutes_witness SET token=lower(hex(randomblob(32))) WHERE singleton=1; END"""
        )
        # V4 additive triggers cover PR #137 local voice undo/live-seg records and
        # PR #131 wb_local_passage_meta mutations so DB-only rollback cannot resurrect them.
        db.execute(
            """CREATE TRIGGER IF NOT EXISTS wm_guard_ref_insert_v4 AFTER INSERT ON records
            WHEN NEW.kind IN ('wb_voice_local_undo','wb_voice_local_live_seg')
            BEGIN UPDATE wb_minutes_witness SET token=lower(hex(randomblob(32))) WHERE singleton=1; END"""
        )
        db.execute(
            """CREATE TRIGGER IF NOT EXISTS wm_guard_ref_update_v4 AFTER UPDATE ON records
            WHEN OLD.kind IN ('wb_voice_local_undo','wb_voice_local_live_seg')
              OR NEW.kind IN ('wb_voice_local_undo','wb_voice_local_live_seg')
            BEGIN UPDATE wb_minutes_witness SET token=lower(hex(randomblob(32))) WHERE singleton=1; END"""
        )
        db.execute(
            """CREATE TRIGGER IF NOT EXISTS wm_guard_ref_delete_v4 AFTER DELETE ON records
            WHEN OLD.kind IN ('wb_voice_local_undo','wb_voice_local_live_seg')
            BEGIN UPDATE wb_minutes_witness SET token=lower(hex(randomblob(32))) WHERE singleton=1; END"""
        )
        existing_tables = {
            row[0]
            for row in db.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name IN ('wb_local_material','wb_local_material_maintenance','wb_local_passage_meta')"
            )
        }
        if "wb_local_material" in existing_tables:
            for ev in ("update", "delete"):
                db.execute(
                    f"CREATE TRIGGER IF NOT EXISTS wm_guard_local_material_{ev} AFTER {ev} ON wb_local_material"
                    " BEGIN UPDATE wb_minutes_witness SET token=lower(hex(randomblob(32))) WHERE singleton=1; END"
                )
        if "wb_local_passage_meta" in existing_tables:
            for ev in ("update", "delete"):
                db.execute(
                    f"CREATE TRIGGER IF NOT EXISTS wm_guard_local_passage_meta_{ev} AFTER {ev} ON wb_local_passage_meta"
                    " BEGIN UPDATE wb_minutes_witness SET token=lower(hex(randomblob(32))) WHERE singleton=1; END"
                )
        if "wb_local_material_maintenance" in existing_tables:
            # Only rotate witness when generation changes (material deletion/invalidation);
            # offline FTS compaction updates maintained_generation outside LiveStore and
            # must not self-quarantine the witness. Upgrade existing triggers safely.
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

    def begin(self, db):
        tid = threading.get_ident()
        tok = self.token(db)
        seq = self._protected_seq(db)
        with self._state_lock:
            self._active_writes[db] = (tid, tok, seq)

    def mark_unfenced_read(self, db):
        tid = threading.get_ident()
        with self._state_lock:
            self._read_snapshots[db] = (tid, "unfenced")

    def begin_read(self, db):
        # WAL readers keep one SQLite snapshot even if another normal writer
        # commits immediately afterwards. Capture the independent witness and
        # that exact snapshot together, not a live marker halfway into a read.
        # Fail closed at fenced transaction entry so no branch inside a
        # fenced=True read can silently bypass rollback detection.
        tid = threading.get_ident()
        with self._state_lock:
            self._read_snapshots[db] = (tid, "mismatch")
        if self.bootstrap_error:
            raise LiveError(_DENY, 409)
        settle_err = self._try_settle_unsettled()
        if settle_err is not None:
            if _is_transient_os_error(settle_err):
                with self._state_lock:
                    self._read_snapshots[db] = (tid, "transient")
                raise LiveError(_BUSY, 503) from settle_err
            raise LiveError(_DENY, 409) from settle_err
        try:
            with self._directory() as folder:
                fcntl.flock(folder, fcntl.LOCK_SH)
                expected = self.token(db)  # first SELECT pins BEGIN DEFERRED
                committed, pending = self._read_state(folder)
                if expected and (
                    expected == committed or (pending is not None and expected == pending)
                ):
                    with self._state_lock:
                        self._read_snapshots[db] = (tid, "ok")
                    return
        except OSError as exc:
            # Distinguish transient OS resource exhaustion (EMFILE/ENOSPC/EBUSY)
            # from missing/tampered authority files so temporary spikes return 503.
            if _is_transient_os_error(exc):
                with self._state_lock:
                    self._read_snapshots[db] = (tid, "transient")
                raise LiveError(_BUSY, 503) from exc
            raise LiveError(_DENY, 409) from exc
        raise LiveError(_DENY, 409)

    def end_read(self, db):
        with self._state_lock:
            self._read_snapshots.pop(db, None)

    def require_current(self, db):
        tid = threading.get_ident()
        with self._state_lock:
            read_entry = self._read_snapshots.get(db)
            write_entry = self._active_writes.get(db)
        if read_entry is not None:
            owner_tid, state = read_entry
            if owner_tid != tid:
                raise RuntimeError(
                    "check_current() cannot be called from a different thread than the transaction owner"
                )
            if state == "unfenced":
                raise RuntimeError(
                    "check_current() requires store.read_transaction(fenced=True) or store.transaction()"
                )
            if self.bootstrap_error:
                raise LiveError(_DENY, 409)
            settle_err = self._try_settle_unsettled()
            if settle_err is not None:
                if _is_transient_os_error(settle_err):
                    raise LiveError(_BUSY, 503) from settle_err
                raise LiveError(_DENY, 409) from settle_err
            if state == "ok":
                return
            if state == "transient":
                raise LiveError(_BUSY, 503)
            raise LiveError(_DENY, 409)
        if write_entry is not None:
            owner_tid, expected, _seq = write_entry
            if owner_tid != tid:
                raise RuntimeError(
                    "check_current() cannot be called from a different thread than the transaction owner"
                )
            if self.bootstrap_error:
                raise LiveError(_DENY, 409)
            settle_err = self._try_settle_unsettled()
            if settle_err is not None:
                if _is_transient_os_error(settle_err):
                    raise LiveError(_BUSY, 503) from settle_err
                raise LiveError(_DENY, 409) from settle_err
            try:
                with self._directory() as folder:
                    fcntl.flock(folder, fcntl.LOCK_SH)
                    committed, pending = self._read_state(folder)
                    if expected and (
                        expected == committed
                        or (pending is not None and expected == pending)
                    ):
                        return
            except OSError as exc:
                if _is_transient_os_error(exc):
                    raise LiveError(_BUSY, 503) from exc
            raise LiveError(_DENY, 409)
        raise RuntimeError(
            "check_current() requires store.read_transaction(fenced=True) or store.transaction()"
        )

    @contextmanager
    def committing(self, db):
        with self._state_lock:
            entry = self._active_writes.get(db)
        if entry is not None and entry[0] != threading.get_ident():
            raise RuntimeError(
                "committing() cannot be called from a different thread than the transaction owner"
            )
        before, before_seq = (entry[1], entry[2]) if entry is not None else (None, None)
        after = self.token(db)
        after_seq = self._protected_seq(db)
        if before == after and before_seq == after_seq:
            yield
            return  # Unrelated V1 work must remain usable even in quarantine.
        protected_write = (after_seq != before_seq) or not after
        if self.bootstrap_error:
            if protected_write:
                raise LiveError(_DENY, 409)
            yield
            return
        settle_err = self._try_settle_unsettled()
        if settle_err is not None:
            if _is_transient_os_error(settle_err):
                raise LiveError(_BUSY, 503) from settle_err
            if protected_write:
                raise LiveError(_DENY, 409) from settle_err
            yield
            return
        try:
            dir_cm = self._directory(lock=True)
            folder = dir_cm.__enter__()
        except OSError as exc:
            if _is_transient_os_error(exc):
                raise LiveError(_BUSY, 503) from exc
            if protected_write:
                raise LiveError(_DENY, 409) from exc
            # Quarantine: missing/corrupt authority directory must not block unrelated V1 writes.
            yield
            return
        try:
            try:
                committed, pending = self._read_state(folder)
            except OSError as exc:
                if _is_transient_os_error(exc):
                    raise LiveError(_BUSY, 503) from exc
                if protected_write:
                    raise LiveError(_DENY, 409) from exc
                # Quarantine: missing/corrupt witness must not repair or block unrelated V1 writes.
                yield
                return
            valid_before = bool(
                before
                and after
                and (before == committed or (pending is not None and before == pending))
            )
            if not valid_before:
                if protected_write:
                    raise LiveError(_DENY, 409)
                yield
                return
            # Phase 1: write two-slot witness (before, after) so a failed
            # SQLite COMMIT never leaves the disk witness ahead of the DB.
            try:
                self._write_state(folder, before, after)
            except OSError as exc:
                if _is_transient_os_error(exc):
                    raise LiveError(_BUSY, 503) from exc
                raise LiveError(_DENY, 409) from exc
            commit_ok = False
            try:
                # The WAL commit must linearize before releasing this same
                # cross-process lock.
                yield
                commit_ok = True
            except BaseException:
                try:
                    if db.in_transaction:
                        db.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
                if self.token(db) == before:
                    try:
                        self._write_state(folder, before)
                    except OSError:
                        # Two-slot (before, after) still admits `before` cleanly.
                        pass
                raise
            if commit_ok:
                # Phase 2: settle witness to single `after` while still holding LOCK_EX.
                # Never silently return 200 if settling fails; track unsettled `after`
                # so `before` cannot be laundered back and the next access settles it.
                try:
                    self._write_state(folder, after)
                except OSError as exc:
                    with self._unsettled_lock:
                        self._unsettled_after = after
                    if _is_transient_os_error(exc):
                        raise LiveError(_BUSY, 503) from exc
                    raise LiveError(_DENY, 409) from exc
        finally:
            dir_cm.__exit__(None, None, None)

    def end(self, db):
        with self._state_lock:
            self._active_writes.pop(db, None)


def install(app, wb, init):
    db = Path(wb.store.path).resolve()
    explicit = (
        "WORKBENCH_MINUTES_AUTHORITY_ROOT" in app.config
        or "WORKBENCH_MINUTES_BACKUP_ROOT" in app.config
    )
    authority = app.config.get("WORKBENCH_MINUTES_AUTHORITY_ROOT")
    backup = app.config.get("WORKBENCH_MINUTES_BACKUP_ROOT")
    if not explicit:
        if app.config.get("TESTING"):
            # Fixture-only fallback for a standalone SQLite file. Real package
            # validation exercises separate state/control/output directories.
            backup = db
            authority = db.parent / ".minutes-test-authority"
        else:
            env_authority = (os.getenv("VERA_MINUTES_AUTHORITY_ROOT") or "").strip()
            if env_authority:
                # Do not resolve symlinks here; _location_is_independent() enforces no symlinks.
                authority = Path(env_authority).expanduser()
                backup = default_backup_root(db)
            else:
                authority, backup = default_authority_roots(db)
    fence = MinutesFence(db, authority, backup)
    try:
        fence.provision(wb.store, init)
    except (OSError, sqlite3.DatabaseError, LiveError):
        fence.bootstrap_error = True
    wb.store._minutes_restore_fence = fence
    return fence


def check_current(store, db):
    fence = getattr(store, "_minutes_restore_fence", None)
    if not fence:
        raise LiveError(_DENY, 409)
    fence.require_current(db)
