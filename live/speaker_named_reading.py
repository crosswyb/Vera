"""Protected, opt-in local named derivative; not part of the meeting archive.

Only the same explicit synthetic attribution gate constructs this service. Do
not treat record or file existence as authority and do not index the contents.
"""
from contextlib import ExitStack, contextmanager
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import sqlite3
import stat
import threading

from pydantic import Field

from live.contracts import Contract
from live.meeting_archive import final_segments
from live.recording_archive import same_persisted_dir_inode
from live.speaker_attribution import AttributionReference, _get
from live.speaker_restore_fence import speaker_state_current
from live.store import LiveError, encode, require
from live.speaker_reading_view import verified_named_text
from live.transcript_reading import render_reading_html
from live.transcript_reading_archive import (
    _coverage_incomplete, _exact_name, _sound_offsets, reading_source_signature,
)

NAMED_READING = "wb_speaker_named_reading"
NAMED_VERSION = "wb_speaker_named_version"
RENDER_VERSION = 1
MAX_ROWS = 4000
MAX_BYTES = 12 * 1024 * 1024
MAX_REGISTRATIONS = 12
RESIDUAL_NOTE = "另存或已复制的副本无法由 Vera 撤回；既有备份或清理待办请在本机核对。"
SAFE_FILENAME = re.compile(r"^[a-f0-9]{32}\.html$")


class NamedReadingRequest(Contract):
    expected_authorization_version: int = Field(ge=1)


class NamedReadingView(NamedReadingRequest):
    filename: str = Field(pattern=r"^[a-f0-9]{32}\.html$")


def _sha(payload):
    return hashlib.sha256(payload).hexdigest()


def _identity(info):
    return [info.st_dev, info.st_ino]


def _file_version(info):
    # Copy/edit tools can preserve mtime and size. Include metadata change
    # time only in the optimization key, never in the archive identity.
    return [info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns]


def _records(db, mid=None):
    if mid is None:
        rows = db.execute("SELECT id,data FROM records WHERE kind=?", (NAMED_READING,))
    else:
        rows = db.execute("SELECT id,data FROM records WHERE kind=? AND id>=? AND id<?",
                          (NAMED_READING, mid + ":", mid + ";"))
    return [(row[0], json.loads(row[1])) for row in rows]


class SpeakerNamedReading:
    def __init__(self, speaker, *, managed_root=None, backup_root=None, authority_root=None):
        self.speaker, self.wb = speaker, speaker.wb
        self.path = None
        if managed_root is not None and backup_root is not None and authority_root is not None:
            candidate = Path(managed_root)
            backup, authority = Path(backup_root).resolve(), Path(authority_root).resolve()
            try:
                if (candidate.is_absolute() and candidate == candidate.resolve()
                        and candidate.parent == backup.parent and candidate != backup
                        and self.wb.store.path.resolve().is_relative_to(backup)
                        and not candidate.is_relative_to(authority) and not authority.is_relative_to(candidate)):
                    # Only the dedicated sibling configured by the local host;
                    # never place the managed derivative in ordinary backups.
                    self.path = candidate
            except (OSError, RuntimeError):
                pass
        self.lock = threading.RLock()

    def _snapshot(self, db, actor, meeting, grant):
        require(meeting["state"] == "ended", "全量转写结束并归档后才能生成实名稿", 409)
        records = final_segments(self.wb, db, meeting, include_disputed=True)
        require(0 < len(records) <= MAX_ROWS and sum(len(r["text"]) for r in records) <= MAX_BYTES // 4,
                "当前转写为空或超过本机实名稿上限", 409)
        reading = meeting.get("transcript_reading", {})
        original_signature = reading_source_signature(records)
        require(reading.get("state") == "ready"
                and reading.get("last_saved", {}).get("original_source") == original_signature
                and self.wb._reading_file_matches(db, meeting, reading), "当前原档尚未就绪", 409)
        records.sort(key=lambda row: (row.get("transcript_order", row["event_seq"]), row["event_seq"]))
        mid = meeting["id"]
        refs = [AttributionReference(segment_id=row["segment_id"], revision=row["revision"]) for row in records]
        prefetched = {mid + ":" + row["segment_id"]: row for row in records}
        items = self.speaker._review_in(db, actor, meeting, grant, refs, prefetched_segments=prefetched)["items"]
        tags, subjects = {}, []
        evidence = getattr(self.wb, "speaker_confirmed_evidence", None)
        confirmed_pairs = [
            (i, {**row, "authorization_version": grant["version"]}, raw)
            for i, (row, raw) in enumerate(zip(items, records))
            if row["state"] == "confirmed"
        ]
        batch = getattr(evidence, "named_subjects_batch", None)
        batch_subjects = batch(db, actor, meeting, [(row, raw) for _, row, raw in confirmed_pairs]) if batch else {}
        for i, validated, raw in confirmed_pairs:
            subject = batch_subjects.get(validated["segment_id"])
            if evidence and not batch:
                subject = evidence.named_subject(db, actor, meeting, validated, raw)
            subjects.append([validated["segment_id"], validated["attribution_version"], subject])
            # Only adjacent independently confirmed rows of the same PERSON
            # can share a block. No linkage is inferred from a name or voice group.
            identity = subject[:2] if subject else ("single", validated["segment_id"])
            tags[i] = (validated["epoch"], validated["source"],
                       validated.get("manual_group") or validated["group"],
                       identity, validated["attribution_version"], validated["display_name"])
        offsets = _sound_offsets(meeting, records)
        incomplete = _coverage_incomplete(meeting)
        manifest = {
            "original_signature": original_signature, "authorization_version": grant["version"],
            "ordered_refs": [[row["segment_id"], row["revision"], row["attribution_version"]] for row in items],
            "snapshot_signature": _sha(encode([meeting["title"], items, offsets, incomplete, subjects]).encode()),
            "render_version": RENDER_VERSION,
        }
        return manifest, records, tags, offsets, incomplete

    @contextmanager
    def _folder(self, *, create=False):
        if self.path is None:
            raise OSError("no independently configured private reading area")
        if create:
            self.path.mkdir(mode=0o700, exist_ok=True)
        fd = os.open(self.path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            info = os.fstat(fd)
            if info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) != 0o700 or not self._named_folder(info):
                raise OSError("invalid managed directory")
            yield fd
        finally:
            os.close(fd)

    def _named_folder(self, info):
        return (os.path.samestat(self.path.lstat(), info)
                and self.path.parent.resolve() == self.path.parent)

    def _verify(self, folder, entry, *, stage=False, links=1, read_bytes=False):
        filename = entry.get("stage") if stage else entry["filename"]
        expected_stage = "." + entry["filename"].removesuffix(".html") + ".part"
        if (_identity(os.fstat(folder)) != entry["directory_id"] or not SAFE_FILENAME.fullmatch(entry["filename"])
                or (stage and filename != expected_stage) or not self._named_folder(os.fstat(folder))):
            raise OSError("managed directory changed")
        fd = os.open(filename, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=folder)
        try:
            info = os.fstat(fd)
            if (not stat.S_ISREG(info.st_mode) or info.st_nlink != links or info.st_uid != os.geteuid()
                    or stat.S_IMODE(info.st_mode) != 0o600 or _identity(info) != entry["file_id"]
                    or info.st_size > MAX_BYTES):
                raise OSError("managed file changed")
            current = os.stat(filename, dir_fd=folder, follow_symlinks=False)
            if not os.path.samestat(info, current) or current.st_nlink != links:
                raise OSError("managed file changed while opening")
            if stage and entry.get("unfinished"):
                # This separately named, never-delivered file is our registered
                # scratch inode. A partial write is recoverable even if its
                # digest has never matched the planned final article.
                return current
            digest = hashlib.sha256()
            selected = bytearray() if read_bytes else None
            remaining = info.st_size
            while remaining:
                chunk = os.read(fd, min(65536, remaining))
                if not chunk:
                    raise OSError("managed file incomplete")
                digest.update(chunk)
                if selected is not None:
                    selected += chunk
                remaining -= len(chunk)
            current = os.stat(filename, dir_fd=folder, follow_symlinks=False)
            after = os.fstat(fd)
            if (os.read(fd, 1) or digest.hexdigest() != entry["sha256"] or not os.path.samestat(after, current)
                    or _file_version(after) != _file_version(info) or current.st_nlink != links):
                raise OSError("managed file modified")
            return (current,bytes(selected)) if selected is not None else current
        finally:
            os.close(fd)

    @staticmethod
    def _known_unlink(folder, filename, identity, *, links=1):
        current = os.stat(filename, dir_fd=folder, follow_symlinks=False)
        if not os.path.samestat(identity, current) or current.st_nlink != links or not stat.S_ISREG(current.st_mode):
            raise OSError("managed file changed before cleanup")
        os.unlink(filename, dir_fd=folder)

    def _cleanup_entry(self, folder, entry):
        now = os.fstat(folder)
        if (_identity(now) != entry["directory_id"] or not self._named_folder(now)
                or not SAFE_FILENAME.fullmatch(entry["filename"])):
            raise OSError("managed directory changed")
        filename, stage = entry["filename"], entry.get("stage")
        if stage and stage != "." + filename.removesuffix(".html") + ".part":
            raise OSError("unexpected staging registration")

        def exists(name):
            try:
                os.stat(name, dir_fd=folder, follow_symlinks=False)
                return True
            except FileNotFoundError:
                return False

        has_final, has_stage = exists(filename), bool(stage and exists(stage))
        if has_final and has_stage:
            # An interrupted no-clobber publish may have exactly two app-owned
            # links to one identity. Verify *both* registered names; never
            # mistake an independently saved link for this transient state.
            a = self._verify(folder, entry, stage=True, links=2)
            b = self._verify(folder, entry, links=2)
            if not os.path.samestat(a, b):
                raise OSError("registered staging and publication differ")
            self._known_unlink(folder, stage, a, links=2)
            has_stage = False
        if has_final:
            self._known_unlink(folder, filename, self._verify(folder, entry))
        if has_stage:
            self._known_unlink(folder, stage, self._verify(folder, entry, stage=True))
        # Also sync when an earlier attempt unlinked but died before syncing.
        os.fsync(folder)

    def _retire(self, db, key, entry):
        if entry["state"] != "retired":
            self.wb.store._put(db, NAMED_READING, key, {**entry, "state": "retired"})

    @staticmethod
    def _dep_keys(mid):
        return (f"seg:{mid}", f"win:{mid}", f"lbl:{mid}", f"lnk:{mid}", "person:all")

    @classmethod
    def _dep_seqs(cls, db, mid, dep_seqs_map=None):
        keys = cls._dep_keys(mid)
        if dep_seqs_map is not None:
            return [int(dep_seqs_map.get(k, 0)) for k in keys]
        try:
            found = dict(db.execute(
                "SELECT scope, seq FROM wb_speaker_dep_seq WHERE scope IN (?,?,?,?,?)",
                keys,
            ).fetchall())
        except sqlite3.Error:
            return None
        return [int(found.get(k, 0)) for k in keys]

    def _reading_file_stat(self, db, meeting, reading):
        last_saved = (reading or {}).get("last_saved") or {}
        if (reading or {}).get("state") != "ready" or not last_saved or not last_saved.get("filename"):
            return None
        try:
            writer = self.wb.writer_for(meeting)
            with self.wb._bound_reading_directory(db, meeting, writer) as directory:
                if (not same_persisted_dir_inode(last_saved.get("directory_id"), directory.identity())
                        or not directory.still_named()):
                    return None
                name = _exact_name(last_saved["filename"])
                info = os.stat(name, dir_fd=directory.fd, follow_symlinks=False)
                if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                    return None
                return _file_version(info)
        except (OSError, LiveError, ValueError):
            return None

    def _named_file_stat(self, folder, entry):
        try:
            dir_info = os.fstat(folder)
            if (_identity(dir_info) != entry["directory_id"]
                    or not SAFE_FILENAME.fullmatch(entry["filename"])
                    or not self._named_folder(dir_info)):
                return None
            info = os.stat(entry["filename"], dir_fd=folder, follow_symlinks=False)
            if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_uid != os.geteuid()
                    or stat.S_IMODE(info.st_mode) != 0o600 or _identity(info) != entry["file_id"]
                    or info.st_size > MAX_BYTES):
                return None
            return _file_version(info)
        except OSError:
            return None

    def _compute_dep_fingerprint(self, db, actor, meeting, grant, *, reading_stat, named_stat=None, dep_seqs_map=None):
        if reading_stat is None:
            return None
        dep_seqs = self._dep_seqs(db, meeting["id"], dep_seqs_map=dep_seqs_map)
        if dep_seqs is None:
            return None
        reading = meeting.get("transcript_reading") or {}
        last_saved = reading.get("last_saved") or {}
        fp = {
            "v": 1,
            "render_version": RENDER_VERSION,
            "meeting_id": meeting["id"],
            "project_id": meeting["project_id"],
            "owner_id": actor["id"],
            "meeting_state": meeting["state"],
            "title": meeting["title"],
            "transcript_revision_epoch": int(meeting.get("transcript_revision_epoch", 0)),
            "grant_version": grant["version"],
            "grant_enabled": bool(grant.get("enabled")),
            "reading_state": reading.get("state"),
            "reading_hash": last_saved.get("hash"),
            "reading_original_source": last_saved.get("original_source"),
            "reading_filename": last_saved.get("filename"),
            "reading_dir_id": last_saved.get("directory_id"),
            "meeting_meta_hash": _sha(encode([
                meeting.get("directory"),
                meeting.get("output_root"),
                meeting.get("recordings"),
                meeting.get("capture_epochs"),
                meeting.get("transcription"),
            ]).encode()),
            "dep_seqs": dep_seqs,
            "has_evidence": bool(getattr(self.wb, "speaker_confirmed_evidence", None)),
            "reading_file_stat": reading_stat,
        }
        if named_stat is not None:
            fp["named_file_stat"] = named_stat
        return fp

    def _owner_grant_verified(self, db, actor, mid, *, member_cache=None, project_cache=None):
        """Same authority check as speaker._owner_grant when restore fence is already verified in-tx."""
        if not self.speaker.experimental or actor.get("role") != "owner":
            return None, None
        uid = actor["id"]
        if member_cache is not None and uid in member_cache:
            member = member_cache[uid]
        else:
            member = _get(db, "member", uid)
            if member_cache is not None:
                member_cache[uid] = member
        if not member or not member.get("enabled") or member.get("role") != "owner":
            return None, None
        pid = member["project_id"]
        if project_cache is not None and pid in project_cache:
            project = project_cache[pid]
        else:
            project = _get(db, "project", pid)
            if project_cache is not None:
                project_cache[pid] = project
        if not project or project.get("data_scope") != "synthetic":
            return None, None
        meeting = _get(db, "wb_meeting", mid)
        if (not meeting or meeting["project_id"] != pid
                or meeting["state"] not in {"active", "ended"}
                or meeting.get("input_kind", "live") != "live"
                or meeting.get("data_scope") != "synthetic"
                or meeting.get("mode") == "demo"):
            return None, None
        grant = self.speaker._grant(db, meeting)
        if not grant["enabled"] or grant.get("owner_id") != uid:
            return None, None
        return meeting, grant

    def _currently_permitted(
        self,
        db,
        entry,
        *,
        allow_fast=False,
        folder=None,
        dep_seqs_map=None,
        state_verified=False,
        member_cache=None,
        project_cache=None,
        refreshed=None,
    ):
        owner_id = entry.get("owner_id")
        if member_cache is not None and owner_id in member_cache:
            actor = member_cache[owner_id]
        else:
            actor = _get(db, "member", owner_id)
            if member_cache is not None:
                member_cache[owner_id] = actor
        try:
            if not actor or not actor.get("enabled") or entry["state"] != "ready":
                return False
            if state_verified:
                meeting, grant = self._owner_grant_verified(
                    db, actor, entry["meeting_id"],
                    member_cache=member_cache, project_cache=project_cache,
                )
                if meeting is None:
                    return False
            else:
                meeting, grant = self.speaker._owner_grant(db, actor, entry["meeting_id"])
            if (meeting["project_id"] != entry["project_id"] or grant["version"] != entry["manifest"]["authorization_version"]):
                return False
            saved_fp = entry.get("dep_fingerprint")
            cur_fp = None
            if allow_fast:
                if isinstance(saved_fp, dict) and saved_fp.get("v") == 1 and "named_file_stat" in saved_fp:
                    reading_stat = self._reading_file_stat(db, meeting, meeting.get("transcript_reading"))
                    if reading_stat is not None:
                        named_stat = None
                        if folder is not None:
                            named_stat = self._named_file_stat(folder, entry)
                        elif self.path is not None:
                            try:
                                with self._folder() as opened:
                                    named_stat = self._named_file_stat(opened, entry)
                            except OSError:
                                named_stat = None
                        if named_stat is not None:
                            cur_fp = self._compute_dep_fingerprint(
                                db, actor, meeting, grant,
                                reading_stat=reading_stat,
                                named_stat=named_stat,
                                dep_seqs_map=dep_seqs_map,
                            )
                            if cur_fp is not None and cur_fp == saved_fp:
                                return True
            manifest, *_ = self._snapshot(db, actor, meeting, grant)
            if manifest != entry["manifest"]:
                return False
            if (refreshed is not None and cur_fp is not None
                    and {**saved_fp, "dep_seqs": cur_fp["dep_seqs"]} == cur_fp):
                # For example, a person changed in an unrelated meeting.
                # Reuse this validation only for the exact registration checked.
                refreshed.append((entry, cur_fp))
            return True
        except (LiveError, ValueError, OSError):
            return False

    def sweep(self, mid=None):
        """Retire before touching disk and only remove our unchanged registered output.

        The private directory is not a same-UID sandbox. Identity is checked
        again before unlink; no claim is made about copies outside this folder.
        """
        if self.path is None:
            return
        with self.lock:
            stale_keys = []
            refreshed = []
            with self.wb.store.read_transaction() as db:
                if not speaker_state_current(self.wb.store, db):
                    return  # An untrusted registration can't authorize removal.
                records = _records(db, mid)
                if not records:
                    return
                dep_seqs_map = None
                if mid is None and len(records) > 1:
                    try:
                        keys = sorted({scope for _, entry in records for scope in self._dep_keys(entry["meeting_id"])})
                        dep_seqs_map = {}
                        for start in range(0, len(keys), 500):
                            chunk = keys[start:start + 500]
                            placeholders = ",".join("?" for _ in chunk)
                            dep_seqs_map.update(db.execute(
                                f"SELECT scope, seq FROM wb_speaker_dep_seq WHERE scope IN ({placeholders})", chunk,
                            ))
                    except sqlite3.Error:
                        dep_seqs_map = None
                member_cache, project_cache = {}, {}
                with ExitStack() as stack:
                    try:
                        opened_folder = stack.enter_context(self._folder())
                    except OSError:
                        opened_folder = None
                    for key, entry in records:
                        if not self._currently_permitted(
                            db, entry,
                            allow_fast=True,
                            folder=opened_folder,
                            dep_seqs_map=dep_seqs_map,
                            state_verified=True,
                            member_cache=member_cache,
                            project_cache=project_cache,
                            refreshed=refreshed,
                        ):
                            stale_keys.append(key)
            if not stale_keys and not refreshed:
                return
            cleanup = []
            with self.wb.store.transaction() as db:
                if not speaker_state_current(self.wb.store, db):
                    return  # An untrusted registration can't authorize removal.
                for previous, fingerprint in refreshed:
                    mid_key = previous["meeting_id"]
                    key = mid_key + ":" + previous["filename"]
                    if (_get(db, NAMED_READING, key) == previous
                            and self._dep_seqs(db, mid_key) == fingerprint["dep_seqs"]):
                        self.wb.store._put(db, NAMED_READING, key, {**previous, "dep_fingerprint": fingerprint})
                for key in stale_keys:
                    entry = _get(db, NAMED_READING, key)
                    if entry is None:
                        continue
                    if not self._currently_permitted(db, entry, allow_fast=True, state_verified=True):
                        self._retire(db, key, entry)
                        cleanup.append((key, entry))
            for key, entry in cleanup:
                try:
                    with self.wb.store.read_transaction() as db:
                        if not speaker_state_current(self.wb.store, db):
                            return
                        retired = _get(db, NAMED_READING, key)
                        if retired != {**entry, "state": "retired"}:
                            continue
                        with self._folder() as folder:
                            self._cleanup_entry(folder, entry)
                except OSError:
                    continue  # Wait for the real directory; never scan for a replacement.
                with self.wb.store.transaction() as db:
                    if not speaker_state_current(self.wb.store, db):
                        return
                    db.execute("DELETE FROM records WHERE kind=? AND id=? AND json_extract(data,'$.state')='retired'",
                               (NAMED_READING, key))

    def deletion_cleanup(self, mid):
        self.sweep(mid)
        with self.wb.store.transaction() as db:
            if not speaker_state_current(self.wb.store, db):
                # Do not inspect or erase a stale registry. Explicitly report
                # that the managed output could not be checked or removed.
                return True
            db.execute("DELETE FROM records WHERE kind=? AND id=?", (NAMED_VERSION, mid))
            # The old file may remain if edited/moved or the disk unavailable.
            return bool(_records(db, mid))

    def status(self, actor, mid, *, require_current=False):
        with self.lock:
            # Authenticate before any housekeeping. Never set this boundary
            # using a client-provided path or a previous response.
            with self.wb.store.read_transaction() as db:
                meeting = self.speaker._meeting(db, actor, mid, "owner")
                owner = self.speaker._grant(db, meeting).get("owner_id")
                require(not owner or owner == actor["id"], "本场发言人标注不可用", 404)
            self.sweep(mid)
            with self.wb.store.read_transaction() as db:
                meeting = self.speaker._meeting(db, actor, mid, "owner")
                grant = self.speaker._grant(db, meeting)
                owner = grant.get("owner_id")
                require(not owner or owner == actor["id"], "本场发言人标注不可用", 404)
                entries = [entry for _, entry in _records(db, mid) if entry["project_id"] == meeting["project_id"]]
                if self.path is None:
                    require(not require_current, "未配置独立受管实名稿位置", 409)
                    return {"state": "storage_unavailable", "ready": False, "cleanup_pending": bool(entries),
                            "notice": "没有经核对的独立本机保存位置，未生成实名稿。 " + RESIDUAL_NOTE}
                cleanup = any(entry["state"] == "retired" for entry in entries)
                result = {"state": "cleanup_pending" if cleanup else "not_generated", "ready": False,
                          "cleanup_pending": cleanup, "notice": RESIDUAL_NOTE}
                entry = next((e for e in entries if e["state"] == "ready"
                              and self._currently_permitted(db, e, allow_fast=True)), None)
                if entry:
                    try:
                        with self._folder() as folder:
                            self._verify(folder, entry)
                        result.update(state="ready", ready=True, filename=entry["filename"])
                    except OSError:
                        result.update(state="file_waiting_update")
                require(not require_current or result["ready"], "当前实名稿不可用，请刷新后重试", 409)
                return result

    def _open_current(self, db, actor, mid, request):
        meeting, grant = self.speaker._owner_grant(db, actor, mid)
        require(grant["version"] == request.expected_authorization_version, "授权已变更",409)
        entry = _get(db,NAMED_READING,mid+":"+request.filename)
        require(entry and entry["owner_id"]==actor["id"] and entry["project_id"]==meeting["project_id"]
                and self._currently_permitted(db,entry),"当前实名稿已变更，请刷新",409)
        return entry

    def read_current(self,actor,mid,request):
        """Return verified plaintext blocks, never markup, a local URL, or a path."""
        with self.lock:
            with self.wb.store.read_transaction() as db:
                entry=self._open_current(db,actor,mid,request)
            try:
                with self._folder() as folder:
                    file_status,content=self._verify(folder,entry,read_bytes=True)
                    projected=verified_named_text(content,len(entry["manifest"]["ordered_refs"]))
                    with self.wb.store.read_transaction() as db:
                        current=self._open_current(db,actor,mid,request)
                        require(current==entry,"当前实名稿已变更，请刷新",409)
                    on_disk=os.stat(entry["filename"],dir_fd=folder,follow_symlinks=False)
                    if (not self._named_folder(os.fstat(folder)) or on_disk.st_nlink != 1
                            or _file_version(file_status) != _file_version(on_disk)):
                        raise OSError("managed file changed during read")
            except (OSError,ValueError) as exc:
                raise LiveError("当前实名稿无法核对，请刷新本机状态",409) from exc
            return {**projected,"filename":entry["filename"],"sha256":entry["sha256"],
                    "authorization_version":request.expected_authorization_version,"notice":RESIDUAL_NOTE}

    def generate(self, actor, mid, request):
        with self.lock:
            with self.wb.store.read_transaction() as db:
                self.speaker._owner_grant(db, actor, mid)
                require(self.path is not None, "未配置独立受管实名稿位置", 409)
            self.sweep(mid)
            with self.wb.store.read_transaction() as db:
                meeting, grant = self.speaker._owner_grant(db, actor, mid)
                require(grant["version"] == request.expected_authorization_version, "授权已变更", 409)
                # Take the metadata baseline before the content check. A write
                # between verification and registration must force revalidation.
                reading_stat = self._reading_file_stat(db, meeting, meeting.get("transcript_reading"))
                manifest, records, tags, offsets, incomplete = self._snapshot(db, actor, meeting, grant)
                require(tags, "还没有已确认的发言人称呼", 409)
                base_fp = self._compute_dep_fingerprint(
                    db, actor, meeting, grant,
                    reading_stat=reading_stat,
                )
                previous = _records(db, mid)
                require(len(previous) < MAX_REGISTRATIONS, "本机场次的实名稿存在清理待办", 409)
                current = next((row for _, row in previous if row["state"] == "ready"
                                and row["project_id"] == meeting["project_id"] and row["manifest"] == manifest), None)
                counter = _get(db, NAMED_VERSION, mid) or {}
                require(not counter or counter["project_id"] == meeting["project_id"], "场次身份不一致", 409)
                version = counter.get("version", 0) + 1
            if current:
                known = self.status(actor, mid)
                if known["ready"] and known["filename"] == current["filename"]:
                    return known
            content = render_reading_html(meeting, records, version=version, sound_offsets=offsets,
                                          incomplete=incomplete, confirmed_tags=tags).encode("utf-8")
            require(len(content) <= MAX_BYTES, "实名稿超过本机存储上限", 409)
            file_id = secrets.token_hex(16)
            name, stage = f"{file_id}.html", f".{file_id}.part"
            key = mid + ":" + name
            try:
                with self._folder(create=True) as folder:
                    # No user-visible output name exists while writing. Scratch
                    # is sensitive only after the inode registration commits.
                    fd = os.open(stage, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                                 0o600, dir_fd=folder)
                    registered = False
                    created = os.fstat(fd)
                    try:
                        entry = {"state": "pending", "meeting_id": mid, "owner_id": actor["id"],
                                 "project_id": meeting["project_id"], "manifest": manifest, "filename": name,
                                 "version": version, "sha256": _sha(content), "unfinished": True, "stage": stage,
                                 "directory_id": _identity(os.fstat(folder)), "file_id": _identity(created)}
                        with self.wb.store.transaction() as db:
                            current, grant = self.speaker._owner_grant(db, actor, mid)
                            cur_fp = self._compute_dep_fingerprint(
                                db, actor, current, grant,
                                reading_stat=self._reading_file_stat(db, current, current.get("transcript_reading")),
                            )
                            if base_fp is None or cur_fp != base_fp:
                                require(self._snapshot(db, actor, current, grant)[0] == manifest, "所选原话或标注已变更", 409)
                            old = _get(db, NAMED_VERSION, mid) or {}
                            require(old == counter, "本场版本已更新，请刷新", 409)
                            self.wb.store._put(db, NAMED_READING, key, entry)
                            self.wb.store._put(db, NAMED_VERSION, mid, {"project_id": meeting["project_id"], "version": version})
                        registered = True
                        self._write_staging(fd, content)
                        finished = {**entry, "unfinished": False}
                        completed_stage = self._verify(folder, finished, stage=True)
                        with self.wb.store.transaction() as db:
                            current, grant = self.speaker._owner_grant(db, actor, mid)
                            commit_fp = self._compute_dep_fingerprint(
                                db, actor, current, grant,
                                reading_stat=self._reading_file_stat(db, current, current.get("transcript_reading")),
                            )
                            if base_fp is None or commit_fp != base_fp:
                                require(self._snapshot(db, actor, current, grant)[0] == manifest,
                                        "所选原话或标注已变更", 409)
                            require((_get(db, NAMED_READING, key) or {}).get("state") == "pending",
                                    "实名稿发布已取消", 409)
                            os.link(stage, name, src_dir_fd=folder, dst_dir_fd=folder, follow_symlinks=False)
                            self._known_unlink(folder, stage, completed_stage, links=2)
                            final_stat = self._verify(folder, finished)
                            os.fsync(folder)
                            for old_key, old in _records(db, mid):
                                if old_key != key and old["project_id"] == meeting["project_id"]:
                                    self._retire(db, old_key, old)
                            ready_entry = {**finished, "state": "ready"}
                            if commit_fp is not None:
                                ready_entry["dep_fingerprint"] = {
                                    **commit_fp,
                                    "named_file_stat": _file_version(final_stat),
                                }
                            self.wb.store._put(db, NAMED_READING, key, ready_entry)
                    finally:
                        os.close(fd)
                        if not registered:
                            # Ordinary pre-registration failure: delete only
                            # the empty scratch inode this attempt created.
                            try:
                                if os.stat(stage, dir_fd=folder, follow_symlinks=False).st_size == 0:
                                    self._known_unlink(folder, stage, created)
                                    os.fsync(folder)
                            except OSError:
                                pass
            except (OSError, ValueError) as exc:
                self.sweep(mid)
                raise LiveError("实名稿未保存，请检查本机目录及清理状态", 409) from exc
            except LiveError:
                self.sweep(mid)
                raise
            return self.status(actor, mid, require_current=True)


    @staticmethod
    def _write_staging(fd, content):
        with os.fdopen(os.dup(fd), "wb") as target:
            target.write(content)
            target.flush()
            os.fsync(target.fileno())
