"""Archive closed live tracks locally. The capture path stays playable until commit."""

import errno
import hashlib
import json
import os
import shutil
import stat
import tempfile
import threading
import time
from collections import OrderedDict
from pathlib import Path

from live.store import (
    LiveError,
    WB_MEETING_AUDIO_ARCHIVE_PENDING_WHERE,
    WB_MEETING_MERGED_ACTIVE_WHERE,
    require,
)
from live.workbench_audio_codec import AudioCodecError, encode_caf, merge_audio_tracks, verify_caf_archive


VERIFIED_TRACK_AAC = 'verified_track_aac_v1'
_LEGACY_IMPORT_DIGEST_CACHE = OrderedDict()
_LEGACY_IMPORT_DIGEST_LOCK = threading.Lock()
_LEGACY_IMPORT_DIGEST_MAX = 256


def _identity_from_stat(st):
    return [st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns]


def identity(path):
    return _identity_from_stat(path.lstat())


def _legacy_import_digest_matches(path, initial_stat, expected_digest):
    # ctime invalidates only this process's cache. An xattr change must allow a
    # fresh digest check without changing the four-field persisted receipt.
    def stamp(st):
        return (*_identity_from_stat(st), st.st_ctime_ns)

    before = stamp(initial_stat)
    cache_key = (str(path.resolve()), *before)
    with _LEGACY_IMPORT_DIGEST_LOCK:
        cached_digest = _LEGACY_IMPORT_DIGEST_CACHE.get(cache_key)
        if cached_digest is not None:
            _LEGACY_IMPORT_DIGEST_CACHE.move_to_end(cache_key)
            return cached_digest == expected_digest

    with path.open("rb") as stream:
        if stamp(os.fstat(stream.fileno())) != before:
            return False
        actual_digest = hashlib.file_digest(stream, "sha256").hexdigest()
        if actual_digest != expected_digest or stamp(os.fstat(stream.fileno())) != before:
            return False
    if stamp(path.lstat()) != before:
        return False
    with _LEGACY_IMPORT_DIGEST_LOCK:
        _LEGACY_IMPORT_DIGEST_CACHE[cache_key] = actual_digest
        _LEGACY_IMPORT_DIGEST_CACHE.move_to_end(cache_key)
        while len(_LEGACY_IMPORT_DIGEST_CACHE) > _LEGACY_IMPORT_DIGEST_MAX:
            _LEGACY_IMPORT_DIGEST_CACHE.popitem(last=False)
    return True


def same_persisted_identity(expected, current) -> bool:
    """Compare persisted [st_dev, st_ino, st_size, st_mtime_ns] across macOS APFS reboots.

    Callers must independently verify the live path resides on the trusted root mount.
    """
    return (
        isinstance(expected, (list, tuple))
        and isinstance(current, (list, tuple))
        and len(expected) == 4
        and len(current) == 4
        and all(isinstance(v, int) and not isinstance(v, bool) for v in expected)
        and all(isinstance(v, int) and not isinstance(v, bool) for v in current)
        and list(expected[1:4]) == list(current[1:4])
    )


def same_persisted_dir_inode(expected, current) -> bool:
    """Compare persisted [st_dev, st_ino] directory tokens inside an already-confined root."""
    return (
        isinstance(expected, (list, tuple))
        and isinstance(current, (list, tuple))
        and len(expected) == 2
        and len(current) == 2
        and all(isinstance(v, int) and not isinstance(v, bool) for v in expected)
        and all(isinstance(v, int) and not isinstance(v, bool) for v in current)
        and expected[1] == current[1]
    )


def audio_file_identity(meeting, record, root, *, verify_legacy_import=False):
    """Return the current identity only for a usable file belonging to this meeting."""
    relative = record.get("path")
    directory = meeting.get("directory")
    if not isinstance(relative, str) or not relative or not directory or Path(relative).is_absolute():
        return None
    try:
        path = root / relative
        root_resolved = root.resolve()
        folder = (root / directory).resolve()
        if (folder == root_resolved or not folder.is_relative_to(root_resolved) or path.parent.resolve() != folder
                or path.is_symlink() or not path.is_file()):
            return None
        root_dev = root_resolved.lstat().st_dev
        folder_dev = folder.lstat().st_dev
        current_stat = path.lstat()
        current = _identity_from_stat(current_stat)
        if not stat.S_ISREG(current_stat.st_mode) or current[0] != folder_dev or folder_dev != root_dev:
            return None
        stage = record.get("archive_stage")
        if stage and (not record.get("closed_identity")
                      or not same_persisted_identity(stage.get("source"), record["closed_identity"])):
            return None
        representation = (record.get("verified_track_archive") or {}).get("representation") or {}
        expected = (
            record.get("identity")
            or record.get("archive_identity")
            or representation.get("identity")
            or record.get("legacy_verified_identity")
        )
        if not expected and (path.suffix.lower() == ".caf" or record.get("source") == "file"):
            expected = record.get("closed_identity")
        if current[2] <= 0 or record.get("unverified_source"):
            return None
        has_explicit_receipt_key = (
            "identity" in record
            or "archive_identity" in record
            or "verified_track_archive" in record
            or "legacy_verified_identity" in record
        )
        # Pre-2026-12-22 archived live single/dual-track .m4a recordings persisted
        # archive_state='saved' and exact byte size before archive_identity/identity existed.
        if (
            expected is None
            and not has_explicit_receipt_key
            and record.get("source") in {"microphone", "system"}
            and record.get("state") == "saved"
            and record.get("archive_state") == "saved"
            and not stage
            and not record.get("raw_path")
            and path.suffix.lower() == ".m4a"
            and isinstance(record.get("bytes"), int)
            and not isinstance(record.get("bytes"), bool)
            and record["bytes"] > 0
            and record["bytes"] == current[2]
        ):
            expected = current
        # Legacy imports have a content receipt (or pre-digest completed import bytes)
        # but no closing stat. Only explicit playback and speaker readers may hash a whole file.
        if expected is None and record.get("source") == "file":
            original = meeting.get("audio_import") or {}
            if original.get("original_path") == relative and original.get("import_id") == record.get("epoch"):
                if original.get("audio_digest"):
                    if verify_legacy_import and _legacy_import_digest_matches(
                        path, current_stat, original["audio_digest"]
                    ):
                        expected = current
                elif (
                    not has_explicit_receipt_key
                    and "closed_identity" not in record
                    and "audio_digest" not in original
                    and meeting.get("input_kind") == "audio_file"
                    and record.get("state") == "saved"
                    and original.get("state") == "completed"
                    and original.get("original_state") == "saved"
                    and isinstance(record.get("bytes"), int)
                    and not isinstance(record.get("bytes"), bool)
                    and record["bytes"] > 0
                    and original.get("bytes") == record["bytes"] == current[2]
                ):
                    expected = current
        if not same_persisted_identity(expected, current):
            return None
        return current
    except (OSError, ValueError, RuntimeError):
        return None


def merged_audio_fallback_track(meeting, epoch, source, root):
    """Only a single aligned capture can use the original segment's time coordinates."""
    merged = meeting.get("merged_audio") or {}
    if (not epoch or source not in {"microphone", "system"}
            or merged.get("state") != "saved" or merged.get("epoch_count") != 1
            or merged.get("alignment_warning") or f"{epoch}:{source}" not in (merged.get("source_ids") or [])
            or not audio_file_identity(meeting, merged, root)):
        return None
    return {"id": f"{epoch}:merged", "epoch": epoch, "source": "merged",
            "state": "saved", "path": merged["path"], "duration_ms": merged.get("duration_ms") or 0}


def route_intervals(meeting, epoch, source):
    """Coalesce overlapping downtime on one source, in logical epoch milliseconds."""
    rows = meeting.get('capture_epochs', {}).get(epoch, {}).get('gaps', ())
    result = []
    for start, end in sorted((r['start_ms'], r['end_ms']) for r in rows
                             if r.get('code') == 'route_interrupted' and r.get('source') == source
                             and isinstance(r.get('start_ms'), int) and isinstance(r.get('end_ms'), int)):
        if end <= start:
            continue
        if result and start <= result[-1][1]:
            result[-1] = (result[-1][0], max(end, result[-1][1]))
        else:
            result.append((start, end))
    return result


def logical_track_duration(meeting, recording):
    gaps = route_intervals(meeting, recording['epoch'], recording.get('source'))
    return int(recording.get('duration_ms') or 0) + sum(b - a for a, b in gaps)


def transcript_playback(meeting, segment, writer):
    epoch, source, end = segment.get("capture_epoch"), segment.get("source"), segment["audio_end_ms"]
    start = segment.get("audio_start_ms", 0)
    gaps = route_intervals(meeting, epoch, source)
    if any(a < end and b > start for a, b in gaps):
        return {"recording_id": None, "audio_unavailable_reason": "这段发言跨越设备切换，录音不完整。"}
    skipped = sum(b - a for a, b in gaps if b <= start)

    def available(record, required_end=end):
        if (record.get("duration_ms") or 0) + 50 < required_end:
            return None
        try:
            writer.path(record.get("path") or "")
        except (LiveError, OSError, RuntimeError, ValueError):
            return None
        current = audio_file_identity(meeting, record, writer.root, verify_legacy_import=True)
        if current:
            # Do not expose file paths or inode numbers in the transcript response.
            return hashlib.sha256(":".join(map(str, current)).encode()).hexdigest()
        return None

    for record in meeting.get("recordings", ()):
        if (record.get("epoch") == epoch and record.get("source") == source
                and record.get("state") in {"saved", "partial"} and record.get("id")
                and (token := available(record, end - skipped))):
            offsets = {"playback_start_ms": start - skipped, "playback_end_ms": end - skipped} if skipped else {}
            return {"recording_id": record["id"], "playback_identity": token, **offsets}
    merged = meeting.get("merged_audio") or {}
    if (merged_audio_fallback_track(meeting, epoch, source, writer.root)
            and (token := available(merged))):
        return {"recording_id": "merged", "playback_via": "merged_audio", "playback_identity": token}
    reason = "未找到可核对的本机录音，文件可能已移动或更改。"
    if merged.get("state") == "saved" and (merged.get("epoch_count") != 1 or merged.get("alignment_warning")):
        reason = "单轨录音不可用，完整录音的时间轴无法准确定位这段原话。"
    return {"recording_id": None, "audio_unavailable_reason": reason}


def clean_audio_stage(writer, recording, key='archive_stage'):
    stage = recording.get(key)
    if stage:
        directory = writer.path(stage['path'])
        if directory.is_dir() and same_persisted_dir_inode(stage['inode'], identity(directory)[:2]):
            shutil.rmtree(directory)


def _archive_error_message(err, *, duplicate_message, codec_message, io_message):
    if isinstance(err, FileExistsError):
        return duplicate_message
    if getattr(err, 'errno', None) == errno.ENOSPC:
        return '磁盘空间不足'
    if isinstance(err, PermissionError):
        return '文件权限不足'
    if isinstance(err, LiveError):
        return str(err)
    if isinstance(err, AudioCodecError):
        return codec_message
    return io_message


def _archive_error_code(err):
    if isinstance(err, FileExistsError):
        return 'duplicate_target'
    if getattr(err, 'errno', None) == errno.ENOSPC:
        return 'disk_full'
    if isinstance(err, PermissionError):
        return 'permission_denied'
    if isinstance(err, AudioCodecError):
        return getattr(err, 'code', 'codec_error') or 'codec_error'
    if isinstance(err, LiveError):
        return 'state_conflict'
    return 'io_error'


class RecordingArchive:
    MERGED_FILENAME = '01-完整会议音频.m4a'

    def next_audio_archive(self):
        with self.store.read_transaction() as db:
            rows = db.execute(
                f"""SELECT data FROM records INDEXED BY idx_wb_m_audio_arch_pend_v2
                    WHERE {WB_MEETING_AUDIO_ARCHIVE_PENDING_WHERE}"""
            )
            for (raw,) in rows:
                meeting = json.loads(raw)
                if meeting.get('state') != 'ended':
                    continue
                for r in meeting.get('recordings', []):
                    if self._eligible_track(r):
                        return meeting['id'], r['id']

    @staticmethod
    def _eligible_track(r):
        return (r.get('source') in {'system', 'microphone'} and r.get('state') == 'saved'
                and r.get('archive_state') in {'pending', 'converting', 'cleanup'})

    @staticmethod
    def _playable_live_recordings(meeting):
        return [r for r in meeting.get('recordings', [])
                if r.get('source') in {'system', 'microphone'} and r.get('state') in {'saved', 'partial'}]

    @classmethod
    def _merge_candidate(cls, meeting):
        return (meeting.get('state') == 'ended'
                and not any(r.get('recovery_pending') for r in meeting.get('recordings', ()))
                and meeting.get('input_kind', 'live') == 'live'
                and len(cls._playable_live_recordings(meeting)) >= 2)

    @classmethod
    def _tracks_settled_for_merge(cls, meeting):
        recordings = meeting.get('recordings', [])
        return (not any(r.get('state') in {'recording', 'copying'} for r in recordings)
                and not any(cls._eligible_track(r) for r in recordings))

    def _schedule_merged_audio_if_needed(self, m):
        if not self._merge_candidate(m):
            return
        playable_ids = {r['id'] for r in self._playable_live_recordings(m)}
        merged = m.get('merged_audio')
        if merged is None:
            m['merged_audio'] = {'state': 'pending'}
        elif merged.get('state') == 'saved' and set(merged.get('source_ids', [])) != playable_ids:
            merged['state'] = 'pending'

    def next_audio_merge(self):
        with self.store.read_transaction() as db:
            rows = db.execute(
                f"""SELECT data FROM records INDEXED BY idx_wb_m_merged_state_v2
                    WHERE {WB_MEETING_MERGED_ACTIVE_WHERE}
                      AND json_extract(data,'$.state')='ended'"""
            )
            for (raw,) in rows:
                meeting = json.loads(raw)
                if self._merge_candidate(meeting) and self._tracks_settled_for_merge(meeting):
                    return meeting['id']

    def _archive_track(self, db, mid, rid):
        m = self.store._get(db, 'wb_meeting', mid)
        require(m['state'] == 'ended', '会议尚未结束或已清理', 409)
        r = next((v for v in m.get('recordings', []) if v['id'] == rid), None)
        require(r and self._eligible_track(r), '录音未就绪或已归档', 409)
        return m, r

    def archive_recording(self, mid, rid):
        try:
            with self.store.transaction() as db:
                m, r = self._archive_track(db, mid, rid)
                cleanup = r['archive_state'] == 'cleanup'
                if not cleanup:
                    src = self.writer_for(m).path(r['path'])
                    dst = self.writer_for(m).path(str(Path(r['path']).with_suffix('.m4a')))
                    require(src.suffix == '.caf' and src.parent == self.writer_for(m).path(m['directory']), '录音路径无效', 409)
                    original = identity(src)
                    require(not src.is_symlink() and same_persisted_identity(r.get('closed_identity', original), original),
                            '录音在关闭后已变化，已保留原文件', 409)
                    if not r.get('archive_stage'):
                        directory = Path(tempfile.mkdtemp(prefix='.zsjh-aac-', dir=src.parent))
                        r['archive_stage'] = {'path': str(directory.relative_to(self.writer_for(m).root)),
                                              'inode': identity(directory)[:2], 'source': original}
                    stage = r['archive_stage']
                    directory = self.writer_for(m).path(stage['path'])
                    require(directory.is_dir() and same_persisted_dir_inode(stage['inode'], identity(directory)[:2])
                            and same_persisted_identity(stage['source'], identity(src)),
                            '录音或暂存目录已变化', 409)
                    staged = directory / 'verified.m4a'
                    r['archive_state'] = 'converting'
                    self._save(db, m)
            if not cleanup:
                if not staged.exists():
                    verified = encode_caf(src, staged)
                    staged_id = identity(staged)
                else:  # Staging recovered after an interrupted publication.
                    staged_id = identity(staged)
                    verified = verify_caf_archive(src, staged)
                with self.store.transaction() as db:
                    m, r = self._archive_track(db, mid, rid)
                    require(r.get('archive_stage') == stage and same_persisted_identity(stage['source'], identity(src))
                            and not staged.is_symlink() and same_persisted_identity(staged_id, identity(staged)),
                            '录音在归档期间已变化', 409)
                    # A crash between the link and commit can leave our own inode at dst.
                    if not (dst.exists() and dst.samefile(staged)):
                        os.link(staged, dst)
                    require(same_persisted_identity(staged_id, identity(dst)), '归档录音已变化', 409)
                    r.update(raw_path=r['path'], path=str(dst.relative_to(self.writer_for(m).root)), bytes=dst.stat().st_size,
                             archive_state='cleanup', archive_identity=staged_id)
                    if not r.get('closed_identity'):
                        r['unverified_source'] = True
                    # This receipt is internal and deliberately unavailable for
                    # historical/unsealed inputs, partial captures and mixed audio.
                    # The exact staged inode was decoded before publishing.
                    receipt = self._verified_track_receipt(db, m, r, stage, verified, dst, staged_id)
                    if receipt:
                        r['verified_track_archive'] = receipt
                    else:
                        r.pop('verified_track_archive', None)
                    self._event(db, m, 'recording.archived', {'recording_id': rid})
                    self._save(db, m)
            # Only after the playback path is durably committed may we remove the CAF.
            with self.store.transaction() as db:
                m, r = self._archive_track(db, mid, rid)
                primary = self.writer_for(m).path(r['path'])
                require(same_persisted_identity(r['archive_identity'], identity(primary)), 'M4A 文件在归档期间已变化', 409)
                raw = self.writer_for(m).path(r['raw_path'])
                # A pre-upgrade crash may have published an unsealed conversion.
                # Keep its original and never turn it into a trusted playback source.
                if not r.get('closed_identity') or not same_persisted_identity(r['closed_identity'], r['archive_stage'].get('source')):
                    r['unverified_source'] = True
                    r['keep_original_caf'] = True
                defer_for_merge = (
                    not r['keep_original_caf']
                    and (m.get('merged_audio') or {}).get('state') in {'pending', 'merging'}
                )
                if not r['keep_original_caf']:
                    if defer_for_merge and raw.exists() and same_persisted_identity(r['archive_stage']['source'], identity(raw)):
                        r['deferred_caf'] = {'path': r['raw_path'], 'source': r['archive_stage']['source']}
                    elif raw.exists():
                        require(same_persisted_identity(r['archive_stage']['source'], identity(raw)), 'CAF 文件在归档期间已变化', 409)
                        raw.unlink()
                    r.pop('raw_path')
                clean_audio_stage(self.writer_for(m), r)
                r.pop('archive_stage')
                r['identity'] = r.pop('archive_identity')
                r.pop('archive_error', None); r.pop('archive_error_code', None)
                r.update(archive_state='saved')
                self._save(db, m)
            self.publish_index(mid)
            return True
        except (AudioCodecError, OSError, LiveError) as err:
            with self.store.transaction() as db:
                try:
                    m, r = self._archive_track(db, mid, rid)
                except LiveError:  # The user deleted the meeting while the encoder was running.
                    return False
                after_commit = r['archive_state'] == 'cleanup'
                error_code = _archive_error_code(err)
                r.update(archive_state='cleanup_failed' if after_commit else 'failed',
                         archive_error=_archive_error_message(
                             err, duplicate_message='归档文件重名',
                             codec_message='本机音频转码或完整性校验失败', io_message='本机录音文件无法读写'),
                         archive_error_code=error_code)
                if not after_commit and r.get('archive_stage'):
                    try:
                        clean_audio_stage(self.writer_for(m), r)
                        r.pop('archive_stage')
                    except (LiveError, OSError):
                        pass  # Preserve ownership for subsequent cleanup.
                self._event(db, m, 'recording.archive_failed', {'recording_id': rid, 'code': error_code})
                self._save(db, m)
            self.publish_index(mid)
            return False

    def _verified_track_receipt(self, db, meeting, row, stage, checked, dst, staged_id):
        if (checked is None or not hasattr(checked, 'frames') or row.get('state') != 'saved'
                or meeting.get('input_kind', 'live') != 'live'):
            return None
        source, epoch, rid = row.get('source'), row.get('epoch'), row.get('id')
        sealed = (meeting.get('capture_epochs') or {}).get(epoch) or {}
        rate = int(checked.rate)
        if (source not in ('microphone', 'system') or not epoch or rid != f'{epoch}:{source}'
                or sealed.get('state') != 'complete' or sealed.get('gaps')
                or source not in sealed.get('sources', ())
                or checked.rate != rate or not 8000 <= rate <= 96000 or checked.channels != 1
                or type(checked.frames) is not int or checked.frames <= 0
                or row.get('frames_received') != checked.frames
                or row.get('duration_ms') != checked.frames * 1000 // rate
                or not same_persisted_identity(row.get('closed_identity'), stage['source'])
                or dst.name != f'01-原始音频-{source}-{epoch}.m4a'):
            return None
        try:
            directory = self._deletion_directory(db, meeting)
            if (directory != dst.parent or not stat.S_ISREG(dst.lstat().st_mode)
                    or not same_persisted_identity(staged_id, identity(dst))):
                return None
        except (OSError, LiveError):
            # A missing speaker receipt must not change ordinary playback/archival.
            return None
        return {'original_identity': row['closed_identity'], 'representation': {
            'kind': VERIFIED_TRACK_AAC, 'recording_id': rid, 'source': source, 'epoch': epoch,
            'identity': staged_id, 'sample_rate': rate, 'channels': checked.channels,
            'frames': checked.frames}}

    @staticmethod
    def _cleanup_deferred_cafs(writer, meeting):
        for rec in meeting.get('recordings', []):
            deferred = rec.pop('deferred_caf', None)
            if isinstance(deferred, dict) and not rec.get('keep_original_caf'):
                try:
                    caf_path = writer.path(deferred['path'])
                    if caf_path.is_file() and same_persisted_identity(deferred.get('source'), identity(caf_path)):
                        caf_path.unlink()
                except (LiveError, OSError):
                    pass

    def _merge_groups(self, writer, meeting, playable):
        root_dev = writer.root.resolve().lstat().st_dev
        meeting_dir = writer.path(meeting['directory'])
        require(meeting_dir.lstat().st_dev == root_dev, '会议目录所在卷异常，不能合成', 409)
        grouped = {}
        order = []
        for idx, rec in enumerate(playable):
            epoch = rec.get('epoch') or f'__idx_{idx}'
            if epoch not in grouped:
                grouped[epoch] = {'started': rec.get('started_at', 0), 'order': idx, 'records': []}
                order.append(epoch)
            grouped[epoch]['records'].append(rec)
            grouped[epoch]['started'] = min(grouped[epoch]['started'], rec.get('started_at', 0))
        order.sort(key=lambda ep: (grouped[ep]['started'], grouped[ep]['order']))
        epoch_groups = []
        alignment_warning = False
        for ep in order:
            tracks = {}
            interruptions = {}
            durations = []
            for rec in grouped[ep]['records']:
                path = writer.path(rec['path'])
                require(path.parent == meeting_dir and path.is_file(), '分轨录音文件缺失或路径无效', 409)
                expected = rec.get('identity') or rec.get('archive_identity')
                if path.suffix.lower() == '.caf':
                    expected = rec.get('closed_identity') or expected
                require(not path.is_symlink() and (not expected or same_persisted_identity(expected, identity(path))),
                        '分轨录音已变化，不能合成', 409)
                mix_path = path
                if rec.get('raw_path'):
                    raw_candidate = writer.path(rec['raw_path'])
                    if (raw_candidate.parent == meeting_dir and raw_candidate.is_file()
                            and same_persisted_identity(rec.get('closed_identity'), identity(raw_candidate))):
                        mix_path = raw_candidate
                elif isinstance(rec.get('deferred_caf'), dict):
                    deferred = rec['deferred_caf']
                    raw_candidate = writer.path(deferred['path'])
                    if (raw_candidate.parent == meeting_dir and raw_candidate.is_file()
                            and same_persisted_identity(deferred.get('source'), identity(raw_candidate))):
                        mix_path = raw_candidate
                require(not mix_path.is_symlink() and mix_path.lstat().st_dev == root_dev,
                        '分轨录音所在卷异常，不能合成', 409)
                tracks[rec['source']] = mix_path
                gaps = route_intervals(meeting, ep, rec['source'])
                if gaps:
                    interruptions[rec['source']] = gaps
                if rec.get('duration_ms'):
                    durations.append(rec['duration_ms'] + sum(b - a for a, b in gaps))
            if len(durations) >= 2 and abs(max(durations) - min(durations)) > 5000:
                alignment_warning = True
            epoch_groups.append({'tracks': tracks, **({'interruptions': interruptions} if interruptions else {})})
        return epoch_groups, alignment_warning

    @staticmethod
    def _merge_input_identities(epoch_groups):
        return [
            [[source, identity(path)] for source, path in sorted(group['tracks'].items())]
            for group in epoch_groups
        ]

    @staticmethod
    def _merge_inputs_v1(epoch_groups, source_ids):
        selected = [sorted((source, identity(path)) for source, path in group['tracks'].items())
                    for group in epoch_groups]
        return hashlib.sha256(json.dumps([source_ids, selected]).encode()).hexdigest()

    @classmethod
    def _merge_inputs(cls, epoch_groups, source_ids):
        # Stable volume-independent fingerprint (same-volume verified by _merge_groups).
        selected = [
            [[source, ident[1:4]] for source, ident in group]
            for group in cls._merge_input_identities(epoch_groups)
        ]
        return 'v2:' + hashlib.sha256(json.dumps([source_ids, selected]).encode()).hexdigest()

    @classmethod
    def _same_merge_inputs(cls, prepared, epoch_groups, source_ids):
        if not isinstance(prepared, dict) or prepared.get('source_ids') != source_ids:
            return False
        saved_records = prepared.get('input_identities')
        if isinstance(saved_records, list):
            current_records = cls._merge_input_identities(epoch_groups)
            if len(saved_records) != len(current_records):
                return False
            for saved_group, cur_group in zip(saved_records, current_records):
                if not isinstance(saved_group, list) or len(saved_group) != len(cur_group):
                    return False
                for saved_pair, cur_pair in zip(saved_group, cur_group):
                    if (not isinstance(saved_pair, list) or len(saved_pair) != 2
                            or saved_pair[0] != cur_pair[0]
                            or not same_persisted_identity(saved_pair[1], cur_pair[1])):
                        return False
            return True
        saved_digest = prepared.get('inputs')
        if isinstance(saved_digest, str) and saved_digest.startswith('v2:'):
            return saved_digest == cls._merge_inputs(epoch_groups, source_ids)
        return saved_digest == cls._merge_inputs_v1(epoch_groups, source_ids)

    def _finish_merged_audio_cleanup(self, m):
        merged = m['merged_audio']
        writer = self.writer_for(m)
        # Cleaning after committing playback makes this step safe to repeat.
        require(same_persisted_identity(merged['identity'], identity(writer.path(merged['path']))),
                '登记的完整音频已变化，保留分轨与暂存文件', 409)
        clean_audio_stage(writer, merged, key='stage')
        self._cleanup_deferred_cafs(writer, m)

    def recover_merged_audio(self, m):
        merged = m.get('merged_audio') or {}
        if merged.get('state') == 'merging' and not merged.get('prepared'):
            # Incomplete/lower-version scratch proves only that a mix once started.
            # Keep any final file untouched; only a prepared receipt can adopt it.
            try:
                clean_audio_stage(self.writer_for(m), merged, key='stage')
            except (OSError, LiveError):
                pass
            merged.pop('stage', None)
            merged['state'] = 'pending'
        return merged.get('state') == 'saved' and bool(merged.get('stage'))

    def finalize_merged_audio(self, mid):
        try:
            index_saved = self.publish_index(mid) == 'saved'
            # Keep the receipt until the index has also been published. Clean
            # the raw tracks per their retention choice independently of index I/O.
            with self.store.transaction() as db:
                m = self.store._get(db, 'wb_meeting', mid)
                merged = m.get('merged_audio') or {}
                if m['state'] == 'ended' and merged.get('state') == 'saved' and merged.get('stage'):
                    self._finish_merged_audio_cleanup(m)
                    if index_saved:
                        merged.pop('stage', None)
                    self._save(db, m)
        except (OSError, LiveError):
            pass  # Already registered, or concurrently deleted. Never set failed after commit.

    def merge_meeting_audio(self, mid):
        stage = None
        succeeded = False
        try:
            with self.store.transaction() as db:
                m = self.store._get(db, 'wb_meeting', mid)
                merged = dict(m.get('merged_audio') or {})
                require(merged.get('state') in {'pending', 'merging'}, '完整音频无需合成', 409)
                require(self._merge_candidate(m) and self._tracks_settled_for_merge(m), '分轨录音尚未准备就绪', 409)
                writer = self.writer_for(m)
                meeting_dir = writer.path(m['directory'])
                playable = self._playable_live_recordings(m)
                source_ids = [r['id'] for r in playable]
                epoch_groups, alignment_warning = self._merge_groups(writer, m, playable)
                inputs = self._merge_inputs(epoch_groups, source_ids)
                input_identities = self._merge_input_identities(epoch_groups)
                prepared = merged.get('prepared')
                if prepared and merged['state'] == 'pending':
                    # A failed job is only requeued by the owner's explicit
                    # retry. A stale receipt can be discarded if there are no
                    # foreign unregistered files at the intended name; if target
                    # is provably our own prior staged hard-link, record its
                    # identity so commit can atomically replace it without
                    # ever touching an external same-name file.
                    prior_stage = writer.path(merged['stage']['path'])
                    prior_file = writer.path(str(prior_stage.relative_to(writer.root) / 'verified.m4a'))
                    prior_file_valid = (
                        prior_stage.is_dir()
                        and same_persisted_dir_inode(merged['stage']['inode'], identity(prior_stage)[:2])
                        and prior_file.is_file()
                        and not prior_file.is_symlink()
                        and same_persisted_identity(prepared['identity'], identity(prior_file))
                    )
                    stale = (not self._same_merge_inputs(prepared, epoch_groups, source_ids) or not prior_file_valid)
                    target = writer.path(str((meeting_dir / self.MERGED_FILENAME).relative_to(writer.root)))
                    target_exists = target.exists() or target.is_symlink()
                    registered_target = (
                        target_exists and not target.is_symlink()
                        and same_persisted_identity(merged.get('identity'), identity(target))
                    )
                    own_unregistered_link = (
                        target_exists and not target.is_symlink() and prior_file_valid
                        and identity(prior_file) == identity(target)
                    )
                    if stale and (not target_exists or registered_target or own_unregistered_link):
                        if own_unregistered_link and not registered_target:
                            merged['replaceable_unregistered_identity'] = identity(target)
                        prepared = None
                        merged.pop('prepared')
                if prepared:
                    stage = merged['stage']
                    stage_dir = writer.path(stage['path'])
                else:
                    clean_audio_stage(writer, merged, key='stage')
                    stage_dir = Path(tempfile.mkdtemp(prefix='.zsjh-merge-', dir=meeting_dir))
                    stage = {'path': str(stage_dir.relative_to(writer.root)), 'inode': identity(stage_dir)[:2]}
                require(stage_dir.parent == meeting_dir and stage_dir.is_dir()
                        and same_persisted_dir_inode(stage['inode'], identity(stage_dir)[:2]), '完整音频暂存目录已变化', 409)
                merged.update(state='merging', stage=stage)
                merged.pop('error', None)
                m['merged_audio'] = merged
                self._save(db, m)
                staged_m4a = writer.path(str(stage_dir.relative_to(writer.root) / 'verified.m4a'))

            if not prepared:
                stats = merge_audio_tracks(epoch_groups, staged_m4a)
                prepared = {
                    'inputs': inputs,
                    'input_identities': input_identities,
                    'identity': identity(staged_m4a),
                    'bytes': stats['bytes'],
                    'duration_ms': stats['duration_ms'],
                    'sample_rate': stats['sample_rate'],
                    'source_ids': source_ids,
                    'epoch_count': len(epoch_groups),
                    'alignment_warning': alignment_warning,
                }
                # Durably record the verified inode before it can appear at the
                # final name. A resumed job can prove it is our own publication.
                with self.store.transaction() as db:
                    m = self.store._get(db, 'wb_meeting', mid)
                    merged = dict(m.get('merged_audio') or {})
                    require(m['state'] == 'ended' and merged.get('state') == 'merging'
                            and merged.get('stage') == stage and not merged.get('prepared'),
                            '完整音频合成状态已变化', 409)
                    merged['prepared'] = prepared
                    m['merged_audio'] = merged
                    self._save(db, m)

            with self.store.transaction() as db:
                m = self.store._get(db, 'wb_meeting', mid)
                merged = dict(m.get('merged_audio') or {})
                require(m['state'] == 'ended' and merged.get('state') == 'merging'
                        and merged.get('stage') == stage and merged.get('prepared') == prepared,
                        '完整音频合成状态已变化', 409)
                writer = self.writer_for(m)
                current = self._playable_live_recordings(m)
                current_groups, _ = self._merge_groups(writer, m, current)
                require(self._same_merge_inputs(prepared, current_groups, [r['id'] for r in current]),
                        '分轨录音已变化，无法确认上次合成；原始文件已保留，可将同名文件另存后重试', 409)
                require(writer.path(stage['path']) == stage_dir
                        and same_persisted_dir_inode(stage['inode'], identity(stage_dir)[:2])
                        and staged_m4a.is_file() and not staged_m4a.is_symlink()
                        and same_persisted_identity(prepared['identity'], identity(staged_m4a)),
                        '暂存的完整音频无法核实；原始文件已保留', 409)
                rel_path = f"{m['directory']}/{self.MERGED_FILENAME}"
                dst = writer.path(rel_path)
                replaceable_id = merged.get('identity') or merged.get('replaceable_unregistered_identity')
                if not dst.exists() and not dst.is_symlink():
                    os.link(staged_m4a, dst)
                elif not dst.is_symlink() and same_persisted_identity(prepared['identity'], identity(dst)):
                    pass  # This exact verified inode was linked by the previous run.
                elif not dst.is_symlink() and replaceable_id and same_persisted_identity(replaceable_id, identity(dst)):
                    # Replacing a prior registered version or our own uncommitted staged link must not consume verified.m4a.
                    replacement = writer.path(str(stage_dir.relative_to(writer.root) / 'replacement.m4a'))
                    if replacement.exists():
                        require(same_persisted_identity(prepared['identity'], identity(replacement)), '暂存的完整音频已变化', 409)
                    else:
                        os.link(staged_m4a, replacement)
                    os.replace(replacement, dst)
                else:
                    raise FileExistsError(dst)
                require(same_persisted_identity(prepared['identity'], identity(dst)), '完整音频已变化；原始文件已保留', 409)
                m['merged_audio'] = {
                    key: value for key, value in prepared.items()
                    if key not in {'inputs', 'input_identities'}
                }
                if any(not audio_file_identity(m, record, writer.root) for record in current):
                    m['merged_audio']['unverified_source'] = True
                m['merged_audio'].update(state='saved', path=rel_path, stage=stage, updated_at=time.time())
                self._event(db, m, 'recording.merged', {'epoch_count': prepared['epoch_count'],
                                                        'duration_ms': prepared['duration_ms']})
                self._save(db, m)
            succeeded = True
        except (AudioCodecError, OSError, LiveError) as err:
            with self.store.transaction() as db:
                try:
                    m = self.store._get(db, 'wb_meeting', mid)
                except LiveError:
                    return False
                merged = dict(m.get('merged_audio') or {})
                if (m['state'] != 'ended' or merged.get('state') not in {'pending', 'merging'}
                        or (stage is not None and merged.get('stage') not in (None, stage))):
                    return False
                if not merged.get('prepared'):
                    try:
                        clean_audio_stage(self.writer_for(m), merged, key='stage')
                        self._cleanup_deferred_cafs(self.writer_for(m), m)
                    except (LiveError, OSError):
                        pass
                    merged.pop('stage', None)
                merged['state'] = 'failed'
                merged['error'] = _archive_error_message(
                    err, duplicate_message='已有同名文件，但无法核实为本次合成；原文件已保留。如需重试，请先移走同名文件',
                    codec_message='完整会议音频合成或校验失败', io_message='本机录音文件无法读写')
                m['merged_audio'] = merged
                self._event(db, m, 'recording.merge_failed', {'error': merged['error']})
                self._save(db, m)
        self.finalize_merged_audio(mid)
        return succeeded
