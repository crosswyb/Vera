"""Archive closed live tracks locally. The capture path stays playable until commit."""

import errno
import json
import os
import shutil
import tempfile
import time
from pathlib import Path

from live.store import LiveError, require
from live.workbench_audio_codec import AudioCodecError, encode_caf, merge_audio_tracks, verify_caf_archive


def identity(path):
    st = path.lstat()
    return [st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns]


def clean_audio_stage(writer, recording, key='archive_stage'):
    stage = recording.get(key)
    if stage:
        directory = writer.path(stage['path'])
        if directory.is_dir() and identity(directory)[:2] == stage['inode']:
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


class RecordingArchive:
    MERGED_FILENAME = '01-完整会议音频.m4a'

    def next_audio_archive(self):
        with self.store.read_transaction() as db:
            rows = db.execute(
                "SELECT data FROM records WHERE kind='wb_meeting' AND json_extract(data,'$.state')='ended' "
                "AND (data LIKE '%\"archive_state\":\"pending\"%' OR data LIKE '%\"archive_state\":\"converting\"%' OR data LIKE '%\"archive_state\":\"cleanup\"%')"
            )
            for (raw,) in rows:
                meeting = json.loads(raw)
                if meeting['state'] != 'ended':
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
                "SELECT data FROM records WHERE kind='wb_meeting' AND json_extract(data,'$.state')='ended' "
                "AND data LIKE '%\"merged_audio\"%' AND json_extract(data,'$.merged_audio.state') IN ('pending','merging')"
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
                    if not r.get('archive_stage'):
                        original = identity(src)
                        directory = Path(tempfile.mkdtemp(prefix='.zsjh-aac-', dir=src.parent))
                        r['archive_stage'] = {'path': str(directory.relative_to(self.writer_for(m).root)),
                                              'inode': identity(directory)[:2], 'source': original}
                    stage = r['archive_stage']
                    directory = self.writer_for(m).path(stage['path'])
                    require(directory.is_dir() and identity(directory)[:2] == stage['inode'] and identity(src) == stage['source'],
                            '录音或暂存目录已变化', 409)
                    staged = directory / 'verified.m4a'
                    r['archive_state'] = 'converting'
                    self._save(db, m)
            if not cleanup:
                if not staged.exists():
                    encode_caf(src, staged)
                else:  # Staging recovered after an interrupted publication.
                    verify_caf_archive(src, staged)
                with self.store.transaction() as db:
                    m, r = self._archive_track(db, mid, rid)
                    require(r.get('archive_stage') == stage and identity(src) == stage['source'] and not staged.is_symlink(),
                            '录音在归档期间已变化', 409)
                    # A crash between the link and commit can leave our own inode at dst.
                    if not (dst.exists() and dst.samefile(staged)):
                        os.link(staged, dst)
                    r.update(raw_path=r['path'], path=str(dst.relative_to(self.writer_for(m).root)), bytes=dst.stat().st_size,
                             archive_state='cleanup', archive_identity=identity(dst))
                    self._event(db, m, 'recording.archived', {'recording_id': rid})
                    self._save(db, m)
            # Only after the playback path is durably committed may we remove the CAF.
            with self.store.transaction() as db:
                m, r = self._archive_track(db, mid, rid)
                primary = self.writer_for(m).path(r['path'])
                require(identity(primary) == r['archive_identity'], 'M4A 文件在归档期间已变化', 409)
                raw = self.writer_for(m).path(r['raw_path'])
                defer_for_merge = (
                    not r['keep_original_caf']
                    and (m.get('merged_audio') or {}).get('state') in {'pending', 'merging'}
                )
                if not r['keep_original_caf']:
                    if defer_for_merge and raw.exists() and identity(raw) == r['archive_stage']['source']:
                        r['deferred_caf'] = {'path': r['raw_path'], 'source': r['archive_stage']['source']}
                    elif raw.exists():
                        require(identity(raw) == r['archive_stage']['source'], 'CAF 文件在归档期间已变化', 409)
                        raw.unlink()
                    r.pop('raw_path')
                clean_audio_stage(self.writer_for(m), r)
                r.pop('archive_stage'); r.pop('archive_identity')
                r.update(archive_state='saved')
                self._save(db, m)
            self.publish_index(mid)
        except (AudioCodecError, OSError, LiveError) as err:
            with self.store.transaction() as db:
                try:
                    m, r = self._archive_track(db, mid, rid)
                except LiveError:  # The user deleted the meeting while the encoder was running.
                    return
                after_commit = r['archive_state'] == 'cleanup'
                r.update(archive_state='cleanup_failed' if after_commit else 'failed',
                         archive_error=_archive_error_message(
                             err, duplicate_message='归档文件重名',
                             codec_message='本机音频转码或完整性校验失败', io_message='本机录音文件无法读写'))
                if not after_commit and r.get('archive_stage'):
                    try:
                        clean_audio_stage(self.writer_for(m), r)
                        r.pop('archive_stage')
                    except (LiveError, OSError):
                        pass  # Preserve ownership for subsequent cleanup.
                self._event(db, m, 'recording.archive_failed', {'recording_id': rid})
                self._save(db, m)
            self.publish_index(mid)

    @staticmethod
    def _cleanup_deferred_cafs(writer, meeting):
        for rec in meeting.get('recordings', []):
            deferred = rec.pop('deferred_caf', None)
            if isinstance(deferred, dict) and not rec.get('keep_original_caf'):
                try:
                    caf_path = writer.path(deferred['path'])
                    if caf_path.is_file() and identity(caf_path) == deferred.get('source'):
                        caf_path.unlink()
                except (LiveError, OSError):
                    pass

    def _merge_groups(self, writer, meeting, playable):
        meeting_dir = writer.path(meeting['directory'])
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
            durations = []
            for rec in grouped[ep]['records']:
                path = writer.path(rec['path'])
                require(path.parent == meeting_dir and path.is_file(), '分轨录音文件缺失或路径无效', 409)
                mix_path = path
                if rec.get('raw_path'):
                    raw_candidate = writer.path(rec['raw_path'])
                    if raw_candidate.parent == meeting_dir and raw_candidate.is_file():
                        mix_path = raw_candidate
                elif isinstance(rec.get('deferred_caf'), dict):
                    deferred = rec['deferred_caf']
                    raw_candidate = writer.path(deferred['path'])
                    if (raw_candidate.parent == meeting_dir and raw_candidate.is_file()
                            and identity(raw_candidate) == deferred.get('source')):
                        mix_path = raw_candidate
                tracks[rec['source']] = mix_path
                if rec.get('duration_ms'):
                    durations.append(rec['duration_ms'])
            if len(durations) >= 2 and abs(max(durations) - min(durations)) > 5000:
                alignment_warning = True
            epoch_groups.append({'tracks': tracks})
        return epoch_groups, alignment_warning

    def merge_meeting_audio(self, mid):
        try:
            with self.store.transaction() as db:
                m = self.store._get(db, 'wb_meeting', mid)
                require(m['state'] == 'ended', '会议尚未结束或已清理', 409)
                merged = m.get('merged_audio') or {}
                require(merged.get('state') in {'pending', 'merging'}, '完整音频无需合成', 409)
                require(self._merge_candidate(m) and self._tracks_settled_for_merge(m), '分轨录音尚未准备就绪', 409)
                writer = self.writer_for(m)
                playable = self._playable_live_recordings(m)
                epoch_groups, alignment_warning = self._merge_groups(writer, m, playable)
                meeting_dir = writer.path(m['directory'])
                if merged.get('stage'):
                    try:
                        clean_audio_stage(writer, merged, key='stage')
                    except (LiveError, OSError):
                        pass
                stage_dir = Path(tempfile.mkdtemp(prefix='.zsjh-merge-', dir=meeting_dir))
                stage = {'path': str(stage_dir.relative_to(writer.root)), 'inode': identity(stage_dir)[:2]}
                merged = dict(merged)
                merged.update(state='merging', stage=stage)
                merged.pop('error', None)
                m['merged_audio'] = merged
                self._save(db, m)
                staged_m4a = stage_dir / 'verified.m4a'
                source_ids = [r['id'] for r in playable]
            stats = merge_audio_tracks(epoch_groups, staged_m4a)
            with self.store.transaction() as db:
                m = self.store._get(db, 'wb_meeting', mid)
                require(m['state'] == 'ended', '会议在合成期间已结束或删除', 409)
                writer = self.writer_for(m)
                merged = dict(m.get('merged_audio') or {})
                require(merged.get('state') == 'merging' and merged.get('stage') == stage and not staged_m4a.is_symlink(),
                        '完整音频合成状态已变化', 409)
                rel_path = f"{m['directory']}/{self.MERGED_FILENAME}"
                dst = writer.path(rel_path)
                if dst.exists():
                    previous_id = merged.get('identity')
                    if dst.samefile(staged_m4a):
                        pass
                    elif previous_id and identity(dst) == previous_id:
                        os.replace(staged_m4a, dst)
                    else:
                        raise FileExistsError(dst)
                else:
                    os.link(staged_m4a, dst)
                clean_audio_stage(writer, merged, key='stage')
                self._cleanup_deferred_cafs(writer, m)
                m['merged_audio'] = {
                    'state': 'saved',
                    'path': rel_path,
                    'bytes': stats['bytes'],
                    'duration_ms': stats['duration_ms'],
                    'sample_rate': stats['sample_rate'],
                    'source_ids': source_ids,
                    'epoch_count': len(epoch_groups),
                    'alignment_warning': alignment_warning,
                    'identity': identity(dst),
                    'updated_at': time.time(),
                }
                self._event(db, m, 'recording.merged', {'epoch_count': len(epoch_groups), 'duration_ms': stats['duration_ms']})
                self._save(db, m)
            self.publish_index(mid)
        except (AudioCodecError, OSError, LiveError) as err:
            with self.store.transaction() as db:
                try:
                    m = self.store._get(db, 'wb_meeting', mid)
                except LiveError:
                    return
                if m['state'] != 'ended':
                    return
                merged = dict(m.get('merged_audio') or {})
                if merged.get('stage'):
                    try:
                        clean_audio_stage(self.writer_for(m), merged, key='stage')
                    except (LiveError, OSError):
                        pass
                    merged.pop('stage', None)
                try:
                    self._cleanup_deferred_cafs(self.writer_for(m), m)
                except (LiveError, OSError):
                    pass
                merged['state'] = 'failed'
                merged['error'] = _archive_error_message(
                    err, duplicate_message='完整会议音频文件已存在，请先移走同名文件',
                    codec_message='完整会议音频合成或校验失败', io_message='本机录音文件无法读写')
                m['merged_audio'] = merged
                self._event(db, m, 'recording.merge_failed', {'error': merged['error']})
                self._save(db, m)
            self.publish_index(mid)
