"""Local authoritatively completed transcript → immutable reading HTML."""

import hashlib
import json
import os
import re
import stat
import tempfile
import time
from pathlib import Path

from live.artifact_writer import digest
from live.store import LiveError, require
from live.transcript_reading import render_reading_html


# The same fences are used to accept live events and to publish an end snapshot.
LIVE_TRANSCRIPT_TAIL_SECONDS = 5
LIVE_RECORDING_TAIL_SECONDS = 15
FILENAME = "02-转写阅读版"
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
    meeting["transcript_reading"] = {"state": "pending", "generation": 1, "not_before": due}


def invalidate_reading(meeting):
    reading = meeting.get("transcript_reading")
    if reading:
        reading.update(state="pending", generation=reading["generation"] + 1)
        reading.pop("planned", None)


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


def _open_regular(path):
    descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    stream = os.fdopen(descriptor, "rb")
    if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
        stream.close()
        raise OSError("not a regular file")
    return stream


def _fingerprint(path):
    with _open_regular(path) as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def _filename(version):
    variant = "" if version == 1 else f"-v{version}"
    return f"{FILENAME}{variant}.html"


def _exact_path(writer, meeting, filename):
    require(type(filename) is str and _VERSIONED_FILENAME.fullmatch(filename), "阅读版文件名无效", 409)
    directory = writer.path(meeting["directory"])
    require(not directory.is_symlink() and directory.resolve() == directory, "会议目录已变化", 409)
    return writer.path(f"{meeting['directory']}/{filename}")


def _publish_no_clobber(writer, path, content, wanted):
    try:
        if _fingerprint(path) == wanted:
            return  # Only called for a previously committed path and byte hash.
        require(False, "已有不同内容，请重试另存新版本", 409)
    except FileNotFoundError:
        pass
    fd, name = tempfile.mkstemp(dir=path.parent, prefix=".zsjh-reading-", suffix=".tmp")
    registered = False
    try:
        with os.fdopen(fd, "wb") as stream:
            writer._register_temporary(name, stream.fileno())
            registered = True
            stream.write(content.encode("utf-8"))
            stream.flush()
            os.fsync(stream.fileno())
        try:
            os.link(name, path)
        except FileExistsError:
            require(_fingerprint(path) == wanted, "已有不同内容，请重试另存新版本", 409)
    finally:
        if registered:
            temporary = str(Path(name).relative_to(writer.root))
            writer.clean_temporaries(str(path.parent.relative_to(writer.root)), only=temporary)
        else:
            Path(name).unlink(missing_ok=True)


def _original_path(writer, meeting, archived):
    relative = Path(archived["path"])
    require(relative.parent == Path(meeting["directory"]) and
            re.fullmatch(r"02-全量转录(?:-v[0-9]+)?\.md", relative.name),
            "原始转写路径不属于本场会议", 409)
    return writer.path(str(relative))


def _sync_directory(path):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


class TranscriptReadingArchive:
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

    def _current_original(self, db, meeting, segments, writer):
        # Local recovery can restore the canonical original without invoking
        # archive_meeting's summary, audit, or memory work.
        from live.meeting_archive import render_transcript

        archived = meeting.get("base_files", {}).get("transcript") or {}
        expected = render_transcript(meeting, segments)
        if archived.get("state") == "saved" and archived.get("path"):
            try:
                with _open_regular(_original_path(writer, meeting, archived)) as stream:
                    local = stream.read().decode("utf-8")
                # Renaming a meeting keeps its old archival title; the whole
                # original body and all anchors must still match this source.
                suffix = expected[len("# " + meeting["title"]):]
                if digest(local) == archived["hash"] and local.startswith("# ") and local.endswith(suffix):
                    return archived
            except (OSError, LiveError, UnicodeError, KeyError):
                pass
        archived = self._archive_file(db, meeting, "transcript", expected, "02-全量转录")
        if archived.get("state") == "saved":
            if meeting.pop("transcript_archive_pending", None) and (job := meeting.get("audio_import")):
                job.update(transcript_path=archived["path"], transcript_state=archived["state"])
        return archived

    def _prepare_reading(self, db, meeting):
        from live.meeting_archive import final_segments

        reading = meeting["transcript_reading"]
        if reading["state"] != "pending" or time.time() <= reading["not_before"]:
            return None
        original_order = final_segments(self, db, meeting, include_disputed=True)
        if not any(segment["text"].strip() for segment in original_order):
            reading.update(state="empty")
            reading.pop("planned", None)
            self._save(db, meeting)
            return None
        segments = sorted(original_order, key=lambda s: (s.get("transcript_order", s["event_seq"]), s["event_seq"]))
        try:
            writer = self.writer_for(meeting)
            archived = self._current_original(db, meeting, original_order, writer)
            if archived.get("state") != "saved":
                reading.update(state="save_failed", failure="original")
                self._save(db, meeting)
                return None
            options = {"sound_offsets": _sound_offsets(meeting, segments),
                       "incomplete": _coverage_incomplete(meeting)}
            prior = reading.get("last_saved") or {}
            if prior:
                previous_content = render_reading_html(meeting, segments, version=prior["version"], **options)
                if digest(previous_content) == prior["hash"]:
                    try:
                        path = _exact_path(writer, meeting, prior["filename"])
                        if _fingerprint(path) == prior["hash"]:
                            reading.update(state="ready")
                            reading.pop("planned", None)
                            reading.pop("failure", None)
                            self._event(db, meeting, "transcript_reading.ready", {"version": prior["version"]})
                            self._save(db, meeting)
                            return None
                    except (OSError, LiveError):
                        pass
            previous_plan = reading.get("planned")
            if previous_plan and previous_plan["generation"] == reading["generation"]:
                content = render_reading_html(meeting, segments, version=previous_plan["version"], **options)
                if digest(content) == previous_plan["hash"] and previous_plan["original_hash"] == archived["hash"]:
                    try:
                        candidate = _exact_path(writer, meeting, previous_plan["filename"])
                        if not candidate.exists() or _fingerprint(candidate) == previous_plan["hash"]:
                            return previous_plan, content
                    except (OSError, LiveError):
                        pass
            start = max((prior.get("version") or 0), ((previous_plan or {}).get("version") or 0)) + 1
            for version in range(start, start + 256):
                name = _filename(version)
                try:
                    candidate = _exact_path(writer, meeting, name)
                except LiveError:
                    # Same-name symlinks are occupied, never read or replaced.
                    continue
                if candidate.exists():
                    continue
                content = render_reading_html(meeting, segments, version=version, **options)
                planned = {"filename": name, "version": version, "hash": digest(content),
                           "generation": reading["generation"], "original_hash": archived["hash"],
                           "segment_count": len(segments)}
                reading["planned"] = planned
                self._save(db, meeting)
                return planned, content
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
                original = meeting.get("base_files", {}).get("transcript") or {}
                require(original.get("state") == "saved" and original.get("hash") == planned["original_hash"]
                        and _fingerprint(_original_path(writer, meeting, original)) == planned["original_hash"],
                        "原始转写待归档", 409)
                path = _exact_path(writer, meeting, planned["filename"])
                _publish_no_clobber(writer, path, content, planned["hash"])
                require(_fingerprint(path) == planned["hash"], "阅读版保存未核实", 409)
                _sync_directory(path.parent)
                reading.update(state="ready", last_saved=planned)
                reading.pop("planned", None)
                reading.pop("failure", None)
                self._event(db, meeting, "transcript_reading.ready", {"version": planned["version"]})
            except (OSError, LiveError, ValueError, KeyError):
                reading.update(state="save_failed", failure="html")
            self._save(db, meeting)

    def publish_due_transcript_readings(self):
        with self.store.read_transaction() as db:
            mids = [row[0] for row in db.execute(
                """SELECT id FROM records WHERE kind='wb_meeting'
                   AND json_extract(data,'$.transcript_reading.state')='pending'
                   AND json_extract(data,'$.transcript_reading.not_before')<?
                   AND json_extract(data,'$.state') IN ('active','ended')
                   ORDER BY json_extract(data,'$.transcript_reading.not_before'), id LIMIT 4""",
                (time.time(),),
            )]
        for mid in mids:
            self.publish_transcript_reading(mid)
            try:
                self.publish_index(mid)
            except LiveError as exc:
                if exc.status != 404:
                    raise  # Deleted concurrently; never recreate its folder.
        return bool(mids)

    def _reading_file_matches(self, meeting, reading):
        entry = reading.get("last_saved") or {}
        if not entry:
            return False
        try:
            path = _exact_path(self.writer_for(meeting), meeting, entry["filename"])
            return _fingerprint(path) == entry["hash"]
        except (OSError, LiveError, ValueError):
            return False

    def verify_transcript_reading(self, principal, mid):
        with self.store.read_transaction() as db:
            meeting = self._meeting(db, principal, mid)
            self.store._acl(db, principal, meeting["project_id"], {"owner"})
            require(self._reading_is_eligible(meeting), "本场没有已生成的阅读版", 409)
            reading = meeting["transcript_reading"]
            require(reading["state"] == "ready", "阅读版尚未保存为当前稿", 409)
            require(self._reading_file_matches(meeting, reading),
                    "阅读版文件已移动或在应用外修改，可以另存当前稿", 409, code="reading_file_changed")
            return public_reading(meeting)

    def retry_transcript_reading(self, principal, mid):
        with self.store.transaction() as db:
            meeting = self._meeting(db, principal, mid, True)
            self.store._acl(db, principal, meeting["project_id"], {"owner"})
            require(self._reading_is_eligible(meeting), "本场没有待保存的阅读版", 409)
            reading = meeting["transcript_reading"]
            require(reading["state"] == "save_failed" or
                    (reading["state"] == "ready" and not self._reading_file_matches(meeting, reading)),
                    "阅读版无需重试", 409)
            reading.update(state="pending")
            self._event(db, meeting, "transcript_reading.retry", {})
            self._save(db, meeting)
        self.publish_transcript_reading(mid)
        self.publish_index(mid)
        self._notify_work()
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
