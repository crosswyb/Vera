"""Local authoritatively completed transcript → immutable reading HTML."""

import hashlib
import json
import os
import re
import secrets
import stat
import time
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from live.artifact_writer import digest
from live.recording_archive import same_persisted_dir_inode
from live.store import LiveError, WB_MEETING_RECOVER_EXTRA_WHERE, require
from live.transcript_reading import ReadingTextError, render_reading_html


# The same fences are used to accept live events and to publish an end snapshot.
LIVE_TRANSCRIPT_TAIL_SECONDS = 5
LIVE_RECORDING_TAIL_SECONDS = 15
IMPORT_ARCHIVE_DEBOUNCE_SECONDS = 2.0
FILENAME = "02-转写阅读版"
_STAGED_FILENAME = re.compile(r"\.zsjh-reading-[a-f0-9]{32}\.tmp")
_VERSIONED_FILENAME = re.compile(re.escape(FILENAME) + r"(?:-v([2-9]|[1-9][0-9]+))?\.html")


def enroll_reading(meeting, trigger):
    """Only a real successful completion starts this feature for a meeting."""
    if meeting.get("transcript_reading"):
        return
    if trigger == "import":
        if meeting.get("input_kind") != "audio_file" or meeting.get("audio_import", {}).get("state") != "completed":
            return
        due = 0.0
    else:
        if meeting.get("input_kind", "live") != "live" or meeting["state"] != "ended":
            return
        epochs = meeting.get("capture_epochs", {})
        has_legacy_recordings = any(r.get("epoch") not in epochs for r in meeting.get("recordings", ()))
        due = meeting["ended_at"] + (LIVE_RECORDING_TAIL_SECONDS if has_legacy_recordings else LIVE_TRANSCRIPT_TAIL_SECONDS)
    meeting["transcript_reading"] = {"state": "pending", "generation": 1,
                                     "not_before": due, "needs_original_pass": True}


def invalidate_reading(meeting, *, source_changed=True):
    reading = meeting.get("transcript_reading")
    if reading:
        reading.update(state="pending", generation=reading["generation"] + 1)
        if source_changed:
            reading["needs_original_pass"] = True
        planned = reading.pop("planned", None)
        if planned and planned.get("stage") and planned.get("directory_id"):
            # Any older discarded stage was already cleaned before this plan
            # was allowed to reserve (and possibly write) an owned temporary.
            reading["discard_stage"] = {"stage": planned["stage"], "directory_id": planned["directory_id"]}


def _seconds_bounds(row):
    duration = row.get("duration_ms")
    return duration if type(duration) is int and duration > 0 else 0


def _clock_source(meeting):
    recordings = meeting.get("recordings", ())
    if len(recordings) != 1:
        return None
    row = recordings[0]
    duration = _seconds_bounds(row)
    if not duration or row.get("state") != "saved":
        return None
    if meeting.get("input_kind") == "audio_file":
        job = meeting.get("audio_import", {})
        if (job.get("state") == "completed" and row.get("source") == "file"
                and row.get("epoch") == job.get("import_id") and row.get("path") == job.get("original_path")
                and _seconds_bounds(job) == duration and job.get("original_state") == "saved"):
            return row
        return None
    epochs = meeting.get("capture_epochs", {})
    epoch = epochs.get(row.get("epoch"), {})
    if (len(epochs) == 1 and epoch.get("state") == "complete" and not epoch.get("gaps")
            and epoch.get("sources") == [row.get("source")] and row.get("closed_identity")):
        return row
    return None


def _sound_offsets(meeting, segments):
    recording = _clock_source(meeting)
    if not recording:
        return {}
    identity = (recording.get("epoch"), recording.get("source"))
    duration = _seconds_bounds(recording)
    timed = {}
    for index, segment in enumerate(segments):
        if segment.get("capture_epoch") == "manual":
            continue
        if (segment.get("capture_epoch"), segment.get("source")) != identity:
            return {}  # An unbound source cannot be folded into this clock.
        start, end = segment.get("audio_start_ms"), segment.get("audio_end_ms")
        if type(start) is int and type(end) is int and 0 <= start < end <= duration:
            timed[index] = start
    return timed


def _coverage_incomplete(meeting):
    epochs = meeting.get("capture_epochs", {})
    if any(e.get("state") == "with_gaps" for e in epochs.values()):
        return True
    if any(r.get("state") in {"partial", "failed", "unavailable", "copying", "recording"}
           or (r.get("state") == "missing" and epochs.get(r.get("epoch"), {}).get("state") != "no_audio")
           for r in meeting.get("recordings", ())):
        return True
    if any(metadata.get("gaps") for metadata in meeting.get("transcription", {}).values()):
        return True
    return False


@dataclass(frozen=True)
class _ReadingFolder:
    path: Path
    root_fd: int
    fd: int

    def identity(self):
        info = os.fstat(self.fd)
        return [info.st_dev, info.st_ino]

    def still_named(self):
        root = self.path.parent
        current_root = root.lstat()
        current = os.stat(self.path.name, dir_fd=self.root_fd, follow_symlinks=False)
        return (stat.S_ISDIR(current_root.st_mode) and stat.S_ISDIR(current.st_mode)
                and current_root.st_uid == os.getuid() and current.st_uid == os.getuid()
                and current_root.st_dev == current.st_dev
                and os.path.samestat(current_root, os.fstat(self.root_fd))
                and os.path.samestat(current, os.fstat(self.fd))
                and root.resolve() == root)

    def contains_entry(self, name):
        try:
            os.stat(name, dir_fd=self.fd, follow_symlinks=False)
            return True
        except FileNotFoundError:
            return False


def _fingerprint(directory, name):
    descriptor = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory.fd)
    with os.fdopen(descriptor, "rb") as stream:
        if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
            raise OSError("not a regular file")
        return hashlib.file_digest(stream, "sha256").hexdigest()


def _filename(version):
    variant = "" if version == 1 else f"-v{version}"
    return f"{FILENAME}{variant}.html"


def _exact_name(filename):
    require(type(filename) is str and _VERSIONED_FILENAME.fullmatch(filename), "阅读版文件名无效", 409)
    return filename


def _discard_stage(writer, directory, filename):
    require(type(filename) is str and _STAGED_FILENAME.fullmatch(filename), "阅读版暂存无效", 409)
    relative_directory = str(directory.path.relative_to(writer.root))
    # Unlink only this recorded inode inside the same opened meeting directory.
    writer.clean_temporaries(relative_directory, only=relative_directory + "/" + filename,
                             durable_unlink=True, directory_fd=directory.fd)


def _publish_no_clobber(writer, directory, name, stage_name, content, wanted):
    _discard_stage(writer, directory, stage_name)
    try:
        if _fingerprint(directory, name) == wanted:
            return  # Only for a previously committed directory, file name and hash.
        require(False, "已有不同内容，请重试另存新版本", 409)
    except FileNotFoundError:
        pass
    fd = os.open(stage_name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                 0o600, dir_fd=directory.fd)
    registered = False
    temporary_id = None
    try:
        with os.fdopen(fd, "wb") as stream:
            created = os.fstat(stream.fileno())
            temporary_id = (created.st_dev, created.st_ino)
            writer._register_temporary(directory.path / stage_name, stream.fileno())
            registered = True
            stream.write(content.encode("utf-8"))
            stream.flush()
            os.fsync(stream.fileno())
        try:
            os.link(stage_name, name, src_dir_fd=directory.fd, dst_dir_fd=directory.fd, follow_symlinks=False)
        except FileExistsError:
            require(_fingerprint(directory, name) == wanted, "已有不同内容，请重试另存新版本", 409)
    finally:
        if registered:
            _discard_stage(writer, directory, stage_name)
        elif temporary_id is not None:
            try:
                current = os.stat(stage_name, dir_fd=directory.fd, follow_symlinks=False)
                if (current.st_dev, current.st_ino) == temporary_id and stat.S_ISREG(current.st_mode):
                    os.unlink(stage_name, dir_fd=directory.fd)
            except FileNotFoundError:
                pass


def _original_name(writer, directory, archived):
    relative = Path(archived["path"])
    require(relative.parent == directory.path.relative_to(writer.root) and
            re.fullmatch(r"02-全量转录(?:-v[0-9]+)?\.md", relative.name),
            "原始转写路径不属于本场会议", 409)
    return relative.name


def reading_source_signature(segments):
    # Chronology metadata may change during the late audio closure window. For
    # authoritative prose identity use original record IDs, revisions, and text.
    sources = sorted((row["id"], row["revision"], row["text"],
                      bool(row.get("transcript_disputed")), row.get("capture_epoch") == "manual")
                     for row in segments)
    return digest(json.dumps(sources, ensure_ascii=False))


def _sync_directory(directory):
    os.fsync(directory.fd)


class TranscriptReadingArchive:
    @staticmethod
    def _defer_transcript_archive(meeting):
        # Stop, End and a late final all dirty the same original. Only a
        # completed import in an active meeting is a reading-only refresh.
        refresh = meeting["state"] == "active" and meeting.get("input_kind") == "audio_file"
        meeting.update(transcript_archive_pending=True, transcript_archive_reading_refresh=refresh)
        if transcript := meeting.get("base_files", {}).get("transcript"):
            transcript["state"] = "stale"
        if meeting.get("audio_import", {}).get("transcript_path"):
            meeting["audio_import"]["transcript_state"] = "stale"
        reading = meeting.get("transcript_reading")
        if reading and reading["state"] != "pending":
            invalidate_reading(meeting)
        if refresh:
            reading["not_before"] = time.time() + IMPORT_ARCHIVE_DEBOUNCE_SECONDS

    def _background_live_archive(self, meeting):
        return (self.background_archives and meeting.get("input_kind", "live") == "live"
                and meeting.get("transcript_archive_pending")
                and meeting.get("transcript_archive_reading_refresh") is False
                and (meeting["state"] == "active" or
                     (meeting.get("transcript_reading") or {}).get("state") == "pending"))

    def _paused_archive_due(self, meeting):
        capture = meeting.get("capture") or {}
        return (meeting["state"] == "active" and self._background_live_archive(meeting)
                and capture.get("status") in {"stopped", "disconnected"}
                and capture.get("updated_at", 0) + LIVE_TRANSCRIPT_TAIL_SECONDS <= time.time())

    @staticmethod
    def _reading_is_eligible(meeting):
        if meeting["state"] not in {"active", "ended"} or not meeting.get("transcript_reading"):
            return False
        if meeting.get("input_kind", "live") == "live":
            return meeting["state"] == "ended"
        return meeting.get("audio_import", {}).get("state") == "completed"

    def _read_reading_meeting(self, db, mid):
        row = db.execute("SELECT data FROM records WHERE kind='wb_meeting' AND id=?", (mid,)).fetchone()
        if row is None:
            return None
        meeting = json.loads(row[0])
        return meeting if self._reading_is_eligible(meeting) else None

    def _deferred_transcript_archive(self, meeting):
        # Ordinary in-progress corrections also mark the original dirty. Only
        # the explicit True (import) or False (live tail) marker enrolls a job.
        return bool(meeting.get("transcript_archive_pending")
                    and "transcript_archive_reading_refresh" in meeting
                    and self._reading_is_eligible(meeting))

    def _pending_import_reading(self, meeting):
        reading = meeting.get("transcript_reading") or {}
        return (meeting.get("input_kind") == "audio_file" and self._reading_is_eligible(meeting)
                and reading.get("state") == "pending"
                and (self._deferred_transcript_archive(meeting)
                     or (not meeting.get("transcript_archive_pending") and not reading.get("needs_original_pass"))))

    @contextmanager
    def _bound_reading_directory(self, db, meeting, writer):
        # Check DB ownership and names at the existing archive boundary, then
        # pin one actual directory and do not reopen children by absolute path.
        directory = self._deletion_directory(db, meeting)
        require(directory is not None and directory.parent == writer.root, "无法核对本场会议文件夹", 409)
        flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
        root = os.open(writer.root, flags)
        try:
            fd = os.open(directory.name, flags, dir_fd=root)
            try:
                opened = _ReadingFolder(directory, root, fd)
                require(opened.still_named(), "无法核对本场会议文件夹", 409)
                yield opened
            finally:
                os.close(fd)
        finally:
            os.close(root)

    def _current_original(self, meeting, source, writer, directory):
        """Confirm the archive receipt; reading never repairs or rewrites it."""
        archived = meeting.get("base_files", {}).get("transcript") or {}
        basis = meeting["transcript_reading"].get("original_basis") or {}
        if (archived.get("state") != "saved" or not archived.get("path") or
                basis.get("source") != source or basis.get("hash") != archived.get("hash")):
            return False
        return _fingerprint(directory, _original_name(writer, directory, archived)) == basis["hash"]

    def _prepare_reading(self, db, meeting):
        reading = meeting["transcript_reading"]
        if (reading["state"] != "pending" or time.time() <= reading["not_before"]
                or self._deferred_transcript_archive(meeting)):
            return None
        try:
            writer = self.writer_for(meeting)
            with self._bound_reading_directory(db, meeting, writer) as directory:
                discarded = reading.get("discard_stage") or {}
                if same_persisted_dir_inode(discarded.get("directory_id"), directory.identity()):
                    _discard_stage(writer, directory, discarded["stage"])
                    reading.pop("discard_stage")
                planned = reading.get("planned") or {}
                if same_persisted_dir_inode(planned.get("directory_id"), directory.identity()):
                    _discard_stage(writer, directory, planned["stage"])
                return self._prepare_in_folder(db, meeting, reading, writer, directory)
        except (OSError, LiveError, ValueError):
            reading.update(state="save_failed", failure="html")
            self._save(db, meeting)
            return None

    def _prepare_in_folder(self, db, meeting, reading, writer, directory):
        from live.meeting_archive import final_segments

        original_order = final_segments(self, db, meeting, include_disputed=True)
        if not any(segment["text"].strip() for segment in original_order):
            reading.update(state="empty")
            reading.pop("planned", None)
            self._save(db, meeting)
            return None
        segments = sorted(original_order, key=lambda s: (s.get("transcript_order", s["event_seq"]), s["event_seq"]))
        source = reading_source_signature(original_order)
        try:
            confirmed_original = self._current_original(meeting, source, writer, directory)
        except (OSError, LiveError, ValueError, KeyError):
            confirmed_original = False
        if not confirmed_original:
            reading.update(state="save_failed", failure="original")
            self._save(db, meeting)
            return None
        try:
            options = {"sound_offsets": _sound_offsets(meeting, segments),
                       "incomplete": _coverage_incomplete(meeting)}
            prior = reading.get("last_saved") or {}
            if same_persisted_dir_inode(prior.get("directory_id"), directory.identity()):
                previous_content = render_reading_html(meeting, segments, version=prior["version"], **options)
                if digest(previous_content) == prior["hash"]:
                    try:
                        name = _exact_name(prior["filename"])
                        if _fingerprint(directory, name) == prior["hash"] and directory.still_named():
                            # Revision IDs can change without altering rendered prose.
                            # Bind this verified artifact to the current original too.
                            reading["last_saved"] = {
                                **prior, "directory_id": directory.identity(),
                                "original_source": source, "generation": reading["generation"],
                            }
                            reading.update(state="ready")
                            reading.pop("planned", None)
                            reading.pop("failure", None)
                            self._event(db, meeting, "transcript_reading.ready", {"version": prior["version"]})
                            self._save(db, meeting)
                            return None
                    except (OSError, LiveError):
                        pass
            previous_plan = reading.get("planned")
            if (previous_plan and previous_plan["generation"] == reading["generation"]
                    and same_persisted_dir_inode(previous_plan.get("directory_id"), directory.identity())):
                content = render_reading_html(meeting, segments, version=previous_plan["version"], **options)
                if digest(content) == previous_plan["hash"] and previous_plan["original_source"] == source:
                    try:
                        candidate = _exact_name(previous_plan["filename"])
                        stage = previous_plan.get("stage")
                        available = type(stage) is str and _STAGED_FILENAME.fullmatch(stage)
                        if (available and not directory.contains_entry(stage) and directory.still_named()
                                and (not directory.contains_entry(candidate) or
                                     _fingerprint(directory, candidate) == previous_plan["hash"])):
                            return previous_plan, content
                    except (OSError, LiveError):
                        pass
            start = max((prior.get("version") or 0), ((previous_plan or {}).get("version") or 0)) + 1
            for version in range(start, start + 256):
                name = _filename(version)
                # In the bound directory, same-name symlinks and other nodes
                # are occupied and cannot be adopted as our file.
                if directory.contains_entry(name):
                    continue
                content = render_reading_html(meeting, segments, version=version, **options)
                planned = {"filename": name, "version": version, "hash": digest(content),
                           "generation": reading["generation"], "original_source": source,
                           "stage": f".zsjh-reading-{secrets.token_hex(16)}.tmp",
                           "directory_id": directory.identity(), "segment_count": len(segments)}
                reading["planned"] = planned
                self._save(db, meeting)
                return planned, content
        except ReadingTextError:
            reading.update(state="save_failed", failure="content")
            self._save(db, meeting)
            return None
        except (OSError, LiveError, ValueError, KeyError, OverflowError):
            pass  # Surface the own failure; never echo paths or transcript text.
        reading.update(state="save_failed", failure="html")
        self._save(db, meeting)
        return None

    def publish_transcript_reading(self, mid):
        """Persist intent, then publish exactly this generation with no overwrite."""
        with self.store.transaction() as db:
            meeting = self._read_reading_meeting(db, mid)
            if not meeting:
                return
            prepared = self._prepare_reading(db, meeting)
        if not prepared:
            return
        planned, content = prepared
        with self.store.transaction() as db:
            meeting = self._read_reading_meeting(db, mid)
            if not meeting:
                return
            reading = meeting["transcript_reading"]
            if (reading["state"] != "pending" or reading["generation"] != planned["generation"]
                    or reading.get("planned") != planned):
                return
            try:
                writer = self.writer_for(meeting)
                with self._bound_reading_directory(db, meeting, writer) as directory:
                    require(same_persisted_dir_inode(planned.get("directory_id"), directory.identity()),
                            "会议文件夹已经变化，未写入阅读版", 409)
                    self._publish_reading_in_folder(db, meeting, reading, writer, directory, planned, content)
            except (OSError, LiveError, ValueError, KeyError):
                reading.update(state="save_failed", failure="html")
            self._save(db, meeting)

    def _publish_reading_in_folder(self, db, meeting, reading, writer, directory, planned, content):
        try:
            require(self._current_original(meeting, planned["original_source"], writer, directory),
                    "原始转写待归档", 409)
        except (OSError, LiveError, ValueError, KeyError):
            reading.update(state="save_failed", failure="original")
            return
        name = _exact_name(planned["filename"])
        _publish_no_clobber(writer, directory, name, planned["stage"], content, planned["hash"])
        require(_fingerprint(directory, name) == planned["hash"], "阅读版保存未核实", 409)
        _sync_directory(directory)
        require(directory.still_named(), "会议文件夹已变化，阅读版未标为当前稿", 409)
        reading.update(state="ready", last_saved={**planned, "directory_id": directory.identity()})
        reading.pop("planned", None)
        reading.pop("failure", None)
        self._event(db, meeting, "transcript_reading.ready", {"version": planned["version"]})

    def publish_due_transcript_readings(self):
        with self.store.read_transaction() as db:
            # A pause needs the local Markdown archive, not the post-meeting
            # HTML. Reuse the recovery index and recheck under the write lock.
            paused = []
            if self.background_archives:
                rows = db.execute(
                    f"""SELECT data FROM records INDEXED BY idx_wb_m_recover_extra
                    WHERE {WB_MEETING_RECOVER_EXTRA_WHERE}
                    AND json_extract(data,'$.state')='active'
                    AND json_extract(data,'$.transcript_archive_pending')=1"""
                )
                paused = [m["id"] for (raw,) in rows if self._paused_archive_due(m := json.loads(raw))]
            due_rows = db.execute(
                """SELECT id, json_extract(data,'$.transcript_archive_pending')
                               AND json_type(data,'$.transcript_archive_reading_refresh') IS NOT NULL
                   FROM records INDEXED BY idx_records_reading_due WHERE kind='wb_meeting'
                   AND json_extract(data,'$.transcript_reading.state')='pending'
                   AND json_extract(data,'$.transcript_reading.not_before')<?
                   AND json_extract(data,'$.state') IN ('active','ended')
                   ORDER BY json_extract(data,'$.transcript_reading.not_before'), id LIMIT 4""",
                (time.time(),),
            ).fetchall()
        for mid in paused[:4]:
            self.archive_meeting(mid, pending="pause")
        for mid, archive_pending in due_rows:
            if archive_pending:
                self._flush_pending_transcript_archive(mid)
            else:
                self.publish_transcript_reading(mid)
        return bool(due_rows or paused)

    def _recover_reading_stages(self, db, meeting):
        reading = meeting.get("transcript_reading") or {}
        stages = [entry for entry in (reading.get("discard_stage"), reading.get("planned"))
                  if entry and entry.get("stage")]
        if stages:
            try:
                writer = self.writer_for(meeting)
                with self._bound_reading_directory(db, meeting, writer) as directory:
                    for entry in stages:
                        if same_persisted_dir_inode(entry.get("directory_id"), directory.identity()):
                            _discard_stage(writer, directory, entry["stage"])
            except (OSError, LiveError, ValueError):
                # A missing folder or stale external mount is not grounds for
                # cleanup in a guessed replacement directory.
                pass

    def _reading_folder_ready(self, db, meeting):
        try:
            with self._bound_reading_directory(db, meeting, self.writer_for(meeting)):
                return True
        except (OSError, LiveError, ValueError):
            return False

    def _reading_file_matches(self, db, meeting, reading):
        entry = reading.get("last_saved") or {}
        if not entry:
            return False
        try:
            writer = self.writer_for(meeting)
            with self._bound_reading_directory(db, meeting, writer) as directory:
                return (same_persisted_dir_inode(entry.get("directory_id"), directory.identity()) and
                        _fingerprint(directory, _exact_name(entry["filename"])) == entry["hash"] and
                        directory.still_named())
        except (OSError, LiveError, ValueError):
            return False

    def verify_transcript_reading(self, principal, mid):
        for attempt in range(3):
            with self.store.read_transaction() as db:
                meeting = self._meeting(db, principal, mid)
                self.store._acl(db, principal, meeting["project_id"], {"owner"})
                require(self._reading_is_eligible(meeting), "本场没有已生成的阅读版", 409)
                reading = meeting["transcript_reading"]
                if attempt == 2 or not self._pending_import_reading(meeting):
                    require(reading["state"] == "ready", "阅读版尚未保存为当前稿", 409)
                    require(self._reading_file_matches(db, meeting, reading),
                            "阅读版文件已移动或在应用外修改，可以另存当前稿", 409, code="reading_file_changed")
                    return public_reading(meeting)
            self._flush_pending_transcript_archive(mid, force_reading=True)

    def retry_transcript_reading(self, principal, mid):
        with self.store.transaction() as db:
            meeting = self._meeting(db, principal, mid, True)
            self.store._acl(db, principal, meeting["project_id"], {"owner"})
            require(self._reading_is_eligible(meeting), "本场没有待保存的阅读版", 409)
            reading = meeting["transcript_reading"]
            require((reading["state"] == "save_failed" and reading.get("failure") != "content") or
                    (reading["state"] == "ready" and not self._reading_file_matches(db, meeting, reading)),
                    "阅读版无需重试", 409)
            reading.update(state="pending")
            self._event(db, meeting, "transcript_reading.retry", {})
            self._save(db, meeting)
        self.publish_transcript_reading(mid)
        self._notify_work("reading")
        with self.store.read_transaction() as db:
            meeting = self._meeting(db, principal, mid)
            self.store._acl(db, principal, meeting["project_id"], {"owner"})
            return public_reading(meeting)


def public_reading(meeting):
    reading = meeting.get("transcript_reading")
    if not reading:
        return None
    state = reading["state"]
    if state == "ready":
        entry = reading["last_saved"]
        return {"state": state, "filename": entry["filename"], "version": entry["version"],
                "segment_count": entry["segment_count"]}
    return {"state": state, **({"failure": reading.get("failure")} if state == "save_failed" else {})}
