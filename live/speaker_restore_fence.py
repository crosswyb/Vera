"""Independent publisher fence for the isolated speaker-memory QA database.

The marker outside SQLite contains only an opaque commit ID. Restore SQLite on
its own and the previous marker cannot regain authority. For every sensitive
commit, persist the external marker first and publish SQLite second. A crash
between them fails closed, without pretending that we know which state survived.

This is not a trusted hardware counter, a Keychain substitute, or protection
against restoring both SQLite and the independent control directory together.
Never provision an authority marker by blessing a legacy/snapshot database.
"""
import errno
import fcntl
from hashlib import sha256
import os
from pathlib import Path
import re
import secrets
import sqlite3
import stat
import sys
import threading
from contextlib import contextmanager

from live.store import LiveError

_F_GETPATH = getattr(fcntl, "F_GETPATH", None) if sys.platform == "darwin" else None
_F_GETPATH_BUF = b"\x00" * 1024 if _F_GETPATH is not None else None
_LINUX_PROC_FD = sys.platform.startswith("linux")
_DIR_OPEN_FLAGS = os.O_RDONLY | os.O_NOFOLLOW | os.O_DIRECTORY | os.O_CLOEXEC


def _fd_matches_canonical_path(fd: int, expected_bytes_nul: bytes, expected_str: str) -> bool:
    """Confirm via kernel vnode/dentry lookup that an open directory FD maps to expected_str."""
    if _F_GETPATH is not None:
        if len(expected_bytes_nul) > 1024:
            return False
        try:
            buf = fcntl.fcntl(fd, _F_GETPATH, _F_GETPATH_BUF)
            return buf[: len(expected_bytes_nul)] == expected_bytes_nul
        except OSError:
            return False
    if _LINUX_PROC_FD:
        try:
            return os.readlink(f"/proc/self/fd/{fd}") == expected_str
        except OSError:
            return False
    return False


class _FenceThreadLocal(threading.local):
    def __init__(self):
        self.active = {}

_TABLE = "local_speaker_authority_v1"
_TRIGGER_PREFIX = "local_speaker_authority"
_TOKEN_RE = re.compile(r"[0-9a-f]{64}\Z")
_DENIED = "本机发言人授权记录不可核对；发言人记忆暂不可用"


class SpeakerSnapshotMismatch(LiveError):
    """Two well-formed records disagree, possibly across a concurrent commit."""


def _token(value):
    return isinstance(value, str) and _TOKEN_RE.fullmatch(value) is not None


def _marker(db):
    row = db.execute(f"SELECT nonce, protected_counter FROM {_TABLE}").fetchone()
    if row and _token(row[0]) and type(row[1]) is int and row[1] >= 0:
        return tuple(row)
    return None


def _schema(db, marker):
    db.execute(f"CREATE TABLE {_TABLE}(singleton INTEGER PRIMARY KEY CHECK(singleton=1),"
               "nonce TEXT NOT NULL, protected_counter INTEGER NOT NULL)")
    db.execute(f"INSERT INTO {_TABLE} VALUES(1,?,0)", (marker,))
    # All speaker-specific state, including metadata, per-person/name grants,
    # receipts, temporary progress and known owned reading versions, is covered.
    for event, side in (("insert", "NEW"), ("update", "NEW"), ("delete", "OLD")):
        protected = f"{side}.kind GLOB 'wb_speaker_*'"
        if event == "update":
            protected += " OR OLD.kind GLOB 'wb_speaker_*'"
        db.execute(f"""CREATE TRIGGER {_TRIGGER_PREFIX}_s_{event} AFTER {event} ON records
            WHEN {protected} BEGIN UPDATE {_TABLE} SET nonce=lower(hex(randomblob(32))),
                 protected_counter=protected_counter+1; END""")
    # Revoking/altering a referenced source or owner need not write a speaker
    # table (e.g. ASR correction). Make that ordinary change invalidate a
    # previous DB image as well. Unrelated operations need not touch the fence.
    for event in ("update", "delete"):
        changed = "" if event == "delete" else """
          AND (OLD.kind<>NEW.kind OR OLD.id<>NEW.id
          OR CASE OLD.kind
            WHEN 'wb_segment' THEN
              json_extract(OLD.data,'$.revision') IS NOT json_extract(NEW.data,'$.revision')
              OR json_extract(OLD.data,'$.text') IS NOT json_extract(NEW.data,'$.text')
              OR json_extract(OLD.data,'$.type') IS NOT json_extract(NEW.data,'$.type')
              OR json_extract(OLD.data,'$.transcript_disputed') IS NOT json_extract(NEW.data,'$.transcript_disputed')
              OR json_extract(OLD.data,'$.audio_start_ms') IS NOT json_extract(NEW.data,'$.audio_start_ms')
              OR json_extract(OLD.data,'$.audio_end_ms') IS NOT json_extract(NEW.data,'$.audio_end_ms')
              OR json_extract(OLD.data,'$.capture_epoch') IS NOT json_extract(NEW.data,'$.capture_epoch')
              OR json_extract(OLD.data,'$.source') IS NOT json_extract(NEW.data,'$.source')
            WHEN 'wb_meeting' THEN
              json_extract(OLD.data,'$.state') IS NOT json_extract(NEW.data,'$.state')
              OR json_extract(OLD.data,'$.project_id') IS NOT json_extract(NEW.data,'$.project_id')
              OR json_extract(OLD.data,'$.data_scope') IS NOT json_extract(NEW.data,'$.data_scope')
              OR json_extract(OLD.data,'$.capture_epochs') IS NOT json_extract(NEW.data,'$.capture_epochs')
              OR json_extract(OLD.data,'$.recordings') IS NOT json_extract(NEW.data,'$.recordings')
            WHEN 'member' THEN
              json_extract(OLD.data,'$.enabled') IS NOT json_extract(NEW.data,'$.enabled')
              OR json_extract(OLD.data,'$.role') IS NOT json_extract(NEW.data,'$.role')
              OR json_extract(OLD.data,'$.project_id') IS NOT json_extract(NEW.data,'$.project_id')
            WHEN 'project' THEN json_extract(OLD.data,'$.data_scope') IS NOT json_extract(NEW.data,'$.data_scope')
            END)"""
        db.execute(f"""CREATE TRIGGER {_TRIGGER_PREFIX}_o_{event} AFTER {event} ON records
          WHEN ((OLD.kind='wb_segment' AND EXISTS (SELECT 1 FROM records
                   WHERE kind IN ('wb_speaker_local_label','wb_speaker_subject_binding','wb_speaker_evidence_link')
                   AND id=OLD.id))
             OR (OLD.kind='wb_meeting' AND EXISTS (SELECT 1 FROM records
                   WHERE kind='wb_speaker_local_grant' AND id=OLD.id))
             OR (OLD.kind IN ('member','project') AND EXISTS
                 (SELECT 1 FROM records WHERE kind GLOB 'wb_speaker_*' LIMIT 1)))
             {changed}
          BEGIN UPDATE {_TABLE} SET nonce=lower(hex(randomblob(32))); END""")


def _schema_ready(db):
    expected = {f"{_TRIGGER_PREFIX}_s_{event}" for event in ("insert", "update", "delete")}
    expected |= {f"{_TRIGGER_PREFIX}_o_{event}" for event in ("update", "delete")}
    rows = db.execute("SELECT name FROM sqlite_master WHERE type='trigger' AND name GLOB ?",
                      (_TRIGGER_PREFIX + "_*",))
    return {row[0] for row in rows} == expected


class SpeakerRestoreFence:
    def __init__(self, db_path, authority_root, backup_root):
        path = Path(db_path).resolve()
        self.authority = Path(authority_root) if authority_root is not None else None
        self.backup_root = Path(backup_root).resolve() if backup_root is not None else None
        self.db_path = path
        # Canonical dataset location is part of the trusted configuration.
        # Copying this DB to another workspace does not borrow its authority.
        self.file_name = sha256(os.fsencode(path)).hexdigest() + ".commit"
        self.initialized = False
        self._local = _FenceThreadLocal()
        self._verified_location = None

    def _location_is_independent(self):
        return bool(self.authority is not None and self.backup_root is not None
                    and self.authority.is_absolute() and self.authority == self.authority.resolve()
                    and self.db_path.is_relative_to(self.backup_root)
                    and not self.authority.is_relative_to(self.backup_root)
                    and not self.backup_root.is_relative_to(self.authority))

    @contextmanager
    def _open_verified_directory(self, *, create=False, lock=False, label="speaker authority"):
        authority = self.authority
        backup_root = self.backup_root
        db_path = self.db_path
        proof = None if create else self._verified_location
        use_fast_path = (
            proof is not None
            and authority is not None
            and backup_root is not None
            and proof[0] == authority
            and proof[1] == backup_root
            and proof[2] == db_path
        )
        if not use_fast_path:
            if not self._location_is_independent():
                self._verified_location = None
                raise OSError(f"{label} has no independently controlled location")
            parent_str = os.fspath(authority.parent)
            name = authority.name
        else:
            parent_str = proof[3]
            name = proof[4]

        try:
            parent = os.open(parent_str, _DIR_OPEN_FLAGS)
        except OSError:
            self._verified_location = None
            raise
        folder = None
        try:
            parent_info = os.fstat(parent)
            if create:
                try:
                    os.mkdir(name, 0o700, dir_fd=parent)
                except FileExistsError:
                    pass
            try:
                folder = os.open(name, _DIR_OPEN_FLAGS, dir_fd=parent)
            except OSError:
                self._verified_location = None
                raise
        finally:
            os.close(parent)

        try:
            info = os.fstat(folder)
            if info.st_uid != os.geteuid() or info.st_mode & 0o077:
                self._verified_location = None
                raise PermissionError(f"{label} directory must be private")

            if use_fast_path:
                # Re-verify parent/folder (dev, ino) AND kernel canonical path so replacing
                # or renaming+symlinking ANY ancestor or leaf directory fails closed.
                if (
                    parent_info.st_dev != proof[5]
                    or parent_info.st_ino != proof[6]
                    or info.st_dev != proof[7]
                    or info.st_ino != proof[8]
                    or not _fd_matches_canonical_path(folder, proof[9], proof[10])
                ):
                    self._verified_location = None
                    if not self._location_is_independent():
                        raise OSError(f"{label} has no independently controlled location")
                    auth_str = os.fspath(authority)
                    auth_bytes_nul = os.fsencode(auth_str) + b"\x00"
                    if _fd_matches_canonical_path(folder, auth_bytes_nul, auth_str):
                        self._verified_location = (
                            authority,
                            backup_root,
                            db_path,
                            os.fspath(authority.parent),
                            authority.name,
                            parent_info.st_dev,
                            parent_info.st_ino,
                            info.st_dev,
                            info.st_ino,
                            auth_bytes_nul,
                            auth_str,
                        )
                    elif _F_GETPATH is not None or _LINUX_PROC_FD:
                        raise OSError(f"{label} directory changed during verification")
            else:
                auth_str = os.fspath(authority)
                auth_bytes_nul = os.fsencode(auth_str) + b"\x00"
                if _fd_matches_canonical_path(folder, auth_bytes_nul, auth_str):
                    self._verified_location = (
                        authority,
                        backup_root,
                        db_path,
                        parent_str,
                        name,
                        parent_info.st_dev,
                        parent_info.st_ino,
                        info.st_dev,
                        info.st_ino,
                        auth_bytes_nul,
                        auth_str,
                    )
                elif _F_GETPATH is not None or _LINUX_PROC_FD:
                    self._verified_location = None
                    raise OSError(f"{label} directory changed during verification")

            if lock:
                fcntl.flock(folder, fcntl.LOCK_EX)
            yield folder
        finally:
            os.close(folder)

    def _directory(self, *, create=False, lock=False):
        return self._open_verified_directory(
            create=create, lock=lock, label="speaker authority"
        )

    def _read(self, directory):
        fd = os.open(self.file_name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC,
                     dir_fd=directory)
        try:
            info = os.fstat(fd)
            if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077
                    or info.st_nlink != 1 or info.st_size != 65):
                raise OSError("speaker authority record is unavailable")
            raw = os.read(fd, 66)
        finally:
            os.close(fd)
        try:
            marker = raw[:-1].decode("ascii") if raw.endswith(b"\n") else None
        except UnicodeError as exc:
            raise OSError("speaker authority record is invalid") from exc
        if not _token(marker):
            raise OSError("speaker authority record is invalid")
        return marker

    def _write(self, directory, marker):
        name = ".stage-" + secrets.token_hex(16)
        fd = os.open(name, os.O_WRONLY | os.O_NOFOLLOW | os.O_EXCL | os.O_CREAT | os.O_CLOEXEC,
                     0o600, dir_fd=directory)
        installed = False
        try:
            payload = (marker + "\n").encode("ascii")
            if os.write(fd, payload) != len(payload):
                raise OSError("short speaker authority write")
            os.fsync(fd)
            os.replace(name, self.file_name, src_dir_fd=directory, dst_dir_fd=directory)
            installed = True
            os.fsync(directory)
        finally:
            os.close(fd)
            if not installed:
                try:
                    os.unlink(name, dir_fd=directory)
                except FileNotFoundError:
                    pass

    def bootstrap(self, store):
        try:
            if not self._location_is_independent():
                return False
            with store.transaction() as db:
                table = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (_TABLE,)).fetchone()
                if table:
                    # A schema with unknown/missing trigger/marker is never
                    # repaired and then silently treated as authorized.
                    return bool(_schema_ready(db) and _marker(db))
                if db.execute("SELECT 1 FROM records WHERE kind GLOB 'wb_speaker_*' LIMIT 1").fetchone():
                    return False
                with self._directory(create=True, lock=True) as directory:
                    try:
                        self._read(directory)
                    except FileNotFoundError as exc:
                        if exc.errno != errno.ENOENT:
                            return False
                    else:
                        # Existing companion marker + no schema = old DB,
                        # even if that image had no speaker rows yet.
                        return False
                    marker = secrets.token_hex(32)
                    self._write(directory, marker)
                    _schema(db, marker)
            return True
        except (OSError, sqlite3.Error):
            return False

    def schema_present(self, db):
        """Check an existing ledger without creating or repairing it."""
        try:
            return bool(_schema_ready(db) and _marker(db))
        except sqlite3.Error:
            return False

    def begin(self, db):
        if not self.initialized:
            return
        try:
            marker = _marker(db) if _schema_ready(db) else None
        except sqlite3.Error:
            marker = None
        # Nested workbench transactions have separate SQLite connections.
        active = getattr(self._local, "active", None)
        if active is None:
            active = self._local.active = {}
        active[db] = marker

    def _write_base(self, db):
        active = getattr(self._local, "active", {})
        if db in active:
            return active[db]
        return _marker(db) if _schema_ready(db) else None

    def check_snapshot(self, db):
        try:
            initial = self._write_base(db) if self.initialized else None
            if initial is not None:
                with self._directory() as directory:
                    # Pair with seal's exclusive lock. A normal replacement
                    # between open and fstat would unlink the file being read.
                    fcntl.flock(directory, fcntl.LOCK_SH)
                    marker = self._read(directory)
                if marker != initial[0]:
                    raise SpeakerSnapshotMismatch(_DENIED, 404)
                return
        except (OSError, sqlite3.Error) as exc:
            raise LiveError(_DENIED, 404) from exc
        raise LiveError(_DENIED, 404)

    def current(self, db):
        try:
            self.check_snapshot(db)
        except LiveError:
            return False
        return True

    def seal(self, db):
        if not self.initialized:
            return
        initial = self._write_base(db)
        if initial is None:
            return
        after = _marker(db)
        if after == initial:
            return
        protected_write = after is None or after[1] != initial[1]
        started_writing = False
        try:
            with self._directory(lock=True) as directory:
                older = self._read(directory)
                if after is None or older != initial[0]:
                    # The DB is already quarantined. A normal referenced-source
                    # change must not repair it or touch the independent marker.
                    if protected_write:
                        raise LiveError(_DENIED, 409)
                    return
                # Once the trusted predecessor is known, *every* covered
                # change must advance it or fail. Silently committing on an
                # fsync failure would let an older DB match the leftover anchor.
                started_writing = True
                self._write(directory, after[0])
        except FileNotFoundError as exc:
            # Missing control record never authorizes old DBs; don't create it.
            if protected_write or started_writing:
                raise LiveError(_DENIED, 409) from exc
        except OSError as exc:
            raise LiveError(_DENIED, 409) from exc

    def end(self, db):
        getattr(self._local, "active", {}).pop(db, None)


def install_speaker_restore_fence(store, *, authority_root=None, backup_root=None):
    fence = SpeakerRestoreFence(store.path, authority_root, backup_root)
    fence.initialized = fence.bootstrap(store)
    store._speaker_restore_fence = fence
    return fence


def speaker_state_current(store, db):
    fence = getattr(store, "_speaker_restore_fence", None)
    return bool(fence and fence.current(db))


def require_current_speaker_state(store, db):
    fence = getattr(store, "_speaker_restore_fence", None)
    if fence is None:
        raise LiveError(_DENIED, 404)
    fence.check_snapshot(db)
