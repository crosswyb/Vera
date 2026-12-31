"""Meeting audio upload scope, short-lived permissions, local-only switch, and capture completion."""

from contextlib import contextmanager, nullcontext
from datetime import datetime, timezone
import functools
import json
import math
import os
import sqlite3
import stat
import threading
import time
from uuid import uuid4
import weakref

from live.artifact_writer import digest
from live.recording_archive import identity, same_persisted_identity
from live.source_reader import is_grounded_explanation, needs_internal_records
from live.speech_settings import (
    DASHSCOPE_VOCABULARY_PATH,
    LOCAL_SPEECH_PROVIDERS,
    PROVIDER_KINDS,
    DashScopeVocabularySync,
)
from live.store import LiveError, encode, require
from live.workbench_audio_codec import AudioCodecError, verify_interrupted_caf
from live.workbench_contracts import has_consent_receipt


SPEECH_LEASE_SECONDS = 30
CAPTURE_SAVED = {'complete', 'with_gaps', 'no_audio'}
CLOUD_SPEECH_PROVIDERS = {'dashscope', 'deepseek'}
LOCAL_ONLY_LABELS = {
    'stopping_external': '正在停止外部处理',
    'local_only': '仅本机',
    'pending_verification': '停止状态待核实',
    'resuming_cloud': '正在确认云转写恢复…',
    'restored_external': '已恢复外部处理',
    'normal': '常规模式',
    'inactive': '常规模式',
}
_VOCAB_SYNC_LOCK = threading.Lock()


def capture_released(epoch):
    return (epoch['state'] in CAPTURE_SAVED or
            (epoch['state'] == 'pending_review' and bool(epoch.get('release_evidence'))))


class SpeechWorkbench:
    @property
    def speech(self):
        return self

    def _get_local_only_serial_lock(self):
        lock = getattr(self, '_local_only_serial_lock', None)
        if lock is not None:
            return lock
        with _VOCAB_SYNC_LOCK:
            lock = getattr(self, '_local_only_serial_lock', None)
            if lock is None:
                lock = threading.RLock()
                self._local_only_serial_lock = lock
            return lock

    @contextmanager
    def _local_only_write_lock(self):
        """Acquire settings lock -> local_only serial RLock in fixed global lock order."""
        ask = getattr(self, 'meeting_ask', None)
        outer = ask.settings.lock if ask is not None else nullcontext()
        serial = self._get_local_only_serial_lock()
        with outer, serial:
            yield

    def _invalidate_business_memory_caches_in_tx(self, db, project_id: str):
        bm = getattr(self, 'business_memory', None)
        if bm is None:
            return
        bump_mem = getattr(bm, '_bump_memory', None)
        if callable(bump_mem):
            bump_mem(db, project_id)
        clear_v31_cache = getattr(bm, '_clear_v31_lookup_cache', None)
        if callable(clear_v31_cache):
            clear_v31_cache()
    def _get_vocab_sync(self):
        sync = getattr(self, '_vocab_sync', None)
        if sync is not None:
            return sync
        with _VOCAB_SYNC_LOCK:
            sync = getattr(self, '_vocab_sync', None)
            if sync is None:
                sync = DashScopeVocabularySync()
                self._vocab_sync = sync
                weakref.finalize(self, sync.close)
                store = getattr(self, 'store', None)
                add_close_hook = getattr(store, 'add_close_hook', None)
                if callable(add_close_hook):
                    add_close_hook(weakref.WeakMethod(self.close_vocab_sync))
            return sync

    def close_vocab_sync(self):
        with _VOCAB_SYNC_LOCK:
            sync = getattr(self, '_vocab_sync', None)
            self._vocab_sync = None
        if sync is not None:
            sync.close()

    @staticmethod
    def _cloud_vocabulary_destination_for_scope(settings, provider, kind, custom_hotwords):
        if (provider == 'dashscope' and kind == 'live' and custom_hotwords
                and settings.speech.providers.dashscope.base_url):
            return settings.speech.providers.dashscope.base_url.rstrip('/') + DASHSCOPE_VOCABULARY_PATH
        return ''

    def _speech_gaps(self, db, meeting):
        """Join saved gaps to their durable ASR and native audio control events."""
        gaps = [{**gap, 'capture_epoch': epoch_id}
                for epoch_id, epoch in meeting.get('capture_epochs', {}).items()
                for gap in epoch.get('gaps', [])]
        job = meeting.get('audio_import')
        if job:
            gaps.extend({**gap, 'capture_epoch': job['import_id']}
                        for gap in meeting.get('transcription', {}).get('file', {}).get('gaps', []))
        if not gaps:
            return []
        bindings = {(gap['capture_epoch'], gap.get('source')) for gap in gaps}
        failures, diagnostics = {}, {}
        diag_where = (
            "WHERE meeting=? AND json_extract(data,'$.type') "
            "IN ('asr.error','asr.status','asr.gap','audio.error','audio.gap') ORDER BY seq"
        )
        try:
            rows = db.execute(
                f"SELECT data FROM events INDEXED BY idx_events_speech_diag {diag_where}",
                (meeting['id'],),
            )
        except sqlite3.OperationalError as exc:
            msg = str(exc).lower()
            if (
                "no such index" not in msg
                and "no query solution" not in msg
                and "cannot use index" not in msg
            ):
                raise
            rows = db.execute(f"SELECT data FROM events {diag_where}", (meeting['id'],))
        for row in rows:
            event = json.loads(row[0])
            value = event['payload']
            epoch_id = value.get('capture_epoch')
            is_control = (
                event['type'] in {'audio.error', 'audio.gap'}
                and epoch_id
                and value.get('stream_id') == 'control-' + str(epoch_id)
            )
            if is_control:
                target_bindings = [b for b in bindings if b[0] == epoch_id]
            else:
                candidate = (epoch_id, value.get('source'))
                target_bindings = [candidate] if candidate in bindings else []
            for binding in target_bindings:
                causes = failures.setdefault(binding, [])
                if event['type'] in {'asr.error', 'audio.error'}:
                    cause = {key: value.get(key) for key in ('provider', 'code', 'detail')}
                    if not causes or causes[-1] != cause:
                        causes.append(cause)
                elif event['type'] == 'asr.status' and (value.get('state') or value.get('status')) in {
                        'running', 'ready', 'recognizing', 'local', 'degraded'}:
                    causes.clear()
                elif event['type'] in {'asr.gap', 'audio.gap'}:
                    key = (*binding, value.get('audio_start_ms'), value.get('audio_end_ms'), value.get('code'))
                    diag = {'causes': list(causes)}
                    if value.get('provider') is not None:
                        diag['provider'] = value.get('provider')
                    if value.get('detail') is not None:
                        diag['detail'] = value.get('detail')
                    diagnostics[key] = diag
        epochs_by_id = meeting.get('capture_epochs', {})
        recording_record_by_binding = {
            (r.get('epoch'), r.get('source')): r
            for r in meeting.get('recordings', [])
            if r.get('epoch') and r.get('source')
        }
        recording_by_binding = {
            binding: r['id']
            for binding, r in recording_record_by_binding.items()
            if r.get('id') and r.get('state') in {'saved', 'partial'}
        }
        enriched = []
        for gap in gaps:
            binding = (gap['capture_epoch'], gap.get('source'))
            item = {**gap, **diagnostics.get((*binding, gap.get('start_ms'), gap.get('end_ms'), gap.get('code')), {})}
            epoch_state = (epochs_by_id.get(gap['capture_epoch']) or {}).get('state')
            if epoch_state:
                item['epoch_state'] = epoch_state
            rec_state = (recording_record_by_binding.get(binding) or {}).get('state')
            if rec_state:
                item['recording_state'] = rec_state
            rec_id = recording_by_binding.get(binding)
            if rec_id and not item.get('recording_id'):
                item['recording_id'] = rec_id
            enriched.append(item)
        return enriched

    def speech_authorize(self, principal, mid, value):
        with self.store.transaction() as db:
            meeting = self._meeting(db, principal, mid, True)
            self.store._acl(db, principal, meeting['project_id'], {'owner'})
            require(meeting['state'] == 'active', '会议已结束', 409)
            previous = meeting.get('speech_authorization', {})
            version = previous.get('version', 0) + 1
            if value.revoke:
                scope = {'state': 'revoked', 'version': version}
                lo_info = meeting.get('local_only')
                if isinstance(lo_info, dict) and lo_info.get('cloud_audio_resumed'):
                    lo_info['cloud_audio_resumed'] = False
                    lo_info['cloud_audio_resume_gen'] = 0
                    lo_info['cloud_audio_sendable_segment_ids'] = []
                    ch = dict(lo_info.get('channels_enabled') or {})
                    ch['cloud_audio'] = False
                    lo_info['channels_enabled'] = ch
            else:
                require(not self._is_cloud_audio_fenced_by_local_only(meeting),
                        '本场处于仅本机或尚未恢复云端音频通道，禁止开启云端音频上传', 409)
                settings = self.provider_settings.current
                require(value.revision == settings.revision, '设置已更新，请重新确认音频发送地址', 409)
                kind = 'file' if meeting.get('input_kind') == 'audio_file' else 'live'
                require(value.kind == kind and kind in PROVIDER_KINDS[value.provider], '服务不支持本场转写用途', 400)
                require(meeting.get('data_scope') == 'real', '此会议不允许上传音频', 409)
                require(settings.speech.available(value.provider, kind), '语音服务还未通过测试', 409)
                destination = settings.speech.session(value.provider, kind)['endpoint']
                custom_hotwords = settings.speech.cloud_hotwords_for_scope(value.provider, kind)
                vocab_dest = self._cloud_vocabulary_destination_for_scope(
                    settings, value.provider, kind, custom_hotwords)
                scope = {'state': 'authorized', 'provider': value.provider, 'kind': kind,
                         'destination': destination, 'sources': sorted(set(value.sources)),
                         'custom_hotwords': custom_hotwords, 'settings_revision': settings.revision,
                         'vocabulary_destination': vocab_dest, 'version': version}
                if value.source_revision is not None:
                    scope['source_revision'] = value.source_revision
                # Showing the same scope twice must not invalidate a running lease.
                if kind == 'file':
                    existing_digest = meeting.get('audio_import', {}).get('audio_digest')
                    scope['audio_digest'] = value.audio_digest or existing_digest
                    require(scope['audio_digest'], '请选择音频后重新确认上传', 409)
                    require(not existing_digest or scope['audio_digest'] == existing_digest,
                            '音频与本场原始录音不一致，请重新选择', 409)
                if (previous.get('version') is not None
                        and all(previous.get(key) == scope[key]
                                for key in ('state', 'provider', 'kind', 'destination', 'sources'))
                        and previous.get('audio_digest') == scope.get('audio_digest')
                        and previous.get('custom_hotwords', []) == custom_hotwords
                        and previous.get('vocabulary_destination', '') == vocab_dest):
                    if (previous.get('settings_revision') == settings.revision
                            and previous.get('source_revision') == value.source_revision):
                        return previous
                    # Reconfirming the same scope preserves its version. Renewal
                    # separately checks the native task's original settings.
                    scope['version'] = previous['version']
            scope.update(updated_at=time.time(), actor_id=principal['id'])
            meeting['speech_authorization'] = scope
            self._event(db, meeting, 'speech.authorization', scope)
            self._save(db, meeting)
            return scope

    def _configured_speech(self, meeting, provider, kind, sources, revision, *, settings=None, resume=False):
        """Validate registration while the meeting transaction is held."""
        if settings is None:
            settings = self.provider_settings.current
        require(kind in PROVIDER_KINDS[provider], '服务不支持本场转写用途', 400)
        changed = self.provider_settings.speech_lease_revisions.get((provider, kind), settings.revision)
        if revision is not None:
            require(type(revision) is int and changed <= revision <= settings.revision,
                    '设置已更新，请重新选择语音转写服务', 409)
        if provider in LOCAL_SPEECH_PROVIDERS:
            return {'provider': provider}
        require(not self._is_cloud_audio_fenced_by_local_only(meeting),
                '本场处于仅本机或尚未恢复云端音频通道，禁止开启云端语音转写服务', 409)
        require(type(revision) is int and changed <= revision <= settings.revision,
                '设置已更新，请重新选择语音转写服务', 409)
        require(meeting.get('data_scope') == 'real', '此会议不允许上传音频', 409)
        require(settings.speech.available(provider, kind), '语音服务还未通过测试', 409)
        session = settings.speech.session(provider, kind)
        scope = meeting.get('speech_authorization', {})
        confirmed_revision = scope.get('settings_revision')
        legacy_unversioned = False
        if resume and 'settings_revision' not in scope:
            # Older grants have no revision. Only the already registered job
            # can attest to the settings used with this exact authorization.
            legacy_unversioned = True
            job = meeting.get('audio_import', {})
            if scope.get('version') is not None and job.get('authorization_version') == scope['version']:
                confirmed_revision = job.get('settings_revision')
        if legacy_unversioned:
            require(confirmed_revision == settings.revision, '请主持人重新确认本场音频上传服务和音源', 409)
        else:
            require(type(confirmed_revision) is int and changed <= confirmed_revision <= settings.revision,
                    '请主持人重新确认本场音频上传服务和音源', 409)
        expected_hotwords = settings.speech.cloud_hotwords_for_scope(provider, kind)
        expected_vocab_dest = self._cloud_vocabulary_destination_for_scope(
            settings, provider, kind, expected_hotwords)
        require(scope.get('state') == 'authorized' and scope.get('provider') == provider and scope.get('kind') == kind
                and scope.get('destination') == session['endpoint']
                and sorted(set(sources)) == sorted(set(scope.get('sources', [])))
                and scope.get('custom_hotwords', []) == expected_hotwords
                and scope.get('vocabulary_destination', '') == expected_vocab_dest,
                '请主持人确认本场音频上传服务和音源', 409)
        return {'provider': provider, 'authorization_version': scope['version'], 'destination': session['endpoint'],
                'settings_revision': settings.revision}

    def _register_speech_capture(self, meeting, value):
        epochs = meeting.setdefault('capture_epochs', {})
        require(all(capture_released(epoch) for epoch in epochs.values()), '请先完成上一轮录音收尾', 409)
        require(value.recording_id not in epochs, '录音标识已使用', 409)
        speech = self._configured_speech(meeting, value.provider, 'live', value.sources, value.settings_revision)
        if value.provider not in LOCAL_SPEECH_PROVIDERS:
            require(meeting['speech_authorization'].get('source_revision') == value.source_revision,
                    '收听音源已变化，请重新确认', 409)
            speech['source_revision'] = value.source_revision
        epochs[value.recording_id] = {**speech, 'state': 'recording', 'sources': sorted(value.sources), 'gaps': [],
                                      'started_at': time.time()}

    def _validate_speech_session(self, db, principal, mid, value, *, renew):
        meeting = self._meeting(db, principal, mid, True)
        self.store._acl(db, principal, meeting['project_id'], {'agent'})
        require(meeting['state'] == 'active', '会议已结束', 409)
        require(not self._is_cloud_audio_fenced_by_local_only(meeting),
                '本场处于仅本机或尚未恢复云端音频通道，云端音频上传已停用', 409)
        if value.kind == 'live':
            task = meeting.get('capture_epochs', {}).get(value.task_id, {})
            require(task.get('state') == 'recording' and sorted(value.sources) == task.get('sources'),
                    '不是当前采音轮次或音源不匹配', 409)
        else:
            task = meeting.get('audio_import', {})
            require(task.get('import_id') == value.task_id and task.get('state') == 'processing' and value.sources == ['file'],
                    '不是当前音频导入任务或音源不匹配', 409)
        require(task.get('provider') in {'dashscope', 'deepseek'}, '本任务没有云端会话', 409)
        scope = meeting.get('speech_authorization', {})
        require(scope.get('state') == 'authorized' and scope.get('version') == task.get('authorization_version'),
                '音频上传授权已撤回或变更', 409)
        if renew:
            require(value.source_revision is None and task.get('source_revision') == scope.get('source_revision'),
                    '收听音源已变化，请重新确认', 409)
            require(task.get('lease_until', 0) > time.time(), '音频上传授权已到期，请重新开始', 409)
            # Reconfirmation may update the grant, but the native task still
            # holds the endpoint and credentials issued at its own revision.
            issued = task.get('settings_revision')
            changed = self.provider_settings.speech_lease_revisions[(task['provider'], value.kind)]
            require(type(issued) is int and changed <= issued <= self.provider_settings.current.revision,
                    '语音设置已更新，请重新确认音频上传并重新开始', 409)
            return meeting, task, {}, False, None
        settings = self.provider_settings.current
        if value.source_revision is not None:
            require(value.kind == 'live' and task.get('lease_until')
                    and value.source_revision == scope.get('source_revision')
                    and value.source_revision != task.get('source_revision'),
                    '请重新确认新的音频输入', 409)
        else:
            require(not task.get('lease_until'), '本任务已领取会话', 409)
        self._configured_speech(meeting, task['provider'], value.kind, value.sources,
                                task['settings_revision'], settings=settings)
        result = {**settings.speech.session(task['provider'], value.kind), 'revision': settings.revision,
                  'fallback_to_apple': settings.speech.fallback_to_apple}
        need_vocab = (task['provider'] == 'dashscope' and value.kind == 'live'
                      and not result.get('vocabulary_id') and meeting.get('data_scope') == 'real')
        return meeting, task, result, need_vocab, settings

    def speech_session(self, principal, mid, value, *, renew):
        if renew:
            with self.provider_settings.lock, self.store.transaction() as db:
                meeting, task, result, _, _ = self._validate_speech_session(db, principal, mid, value, renew=True)
                task['lease_until'] = time.time() + SPEECH_LEASE_SECONDS
                self._save(db, meeting)
                return {**result, 'lease_seconds': SPEECH_LEASE_SECONDS}

        terms = []
        base_url = api_key = target_model = ''
        with self.store.read_transaction() as db:
            meeting, _task, pre_result, need_vocab, pre_settings = self._validate_speech_session(
                db, principal, mid, value, renew=False
            )
            if need_vocab:
                # One immutable settings snapshot binds the authorized terms to the
                # same account and endpoint, even if settings change during preflight.
                terms = self._collect_hotwords(db, meeting, settings=pre_settings)
                if terms:
                    base_url = pre_settings.speech.providers.dashscope.base_url
                    api_key = pre_result['api_key']
                    target_model = pre_result['model']

        # Execute blocking DashScope vocabulary sync strictly outside SQLite locks.
        vocab_id = ''
        if terms:
            sync = self._get_vocab_sync()
            require(self.provider_settings.current.speech == pre_settings.speech, '语音设置已更新，请重试', 409)
            vocab_id = sync.sync(base_url, api_key, target_model, terms)

        with self.provider_settings.lock, self.store.transaction() as db:
            meeting, task, result, need_vocab, settings = self._validate_speech_session(
                db, principal, mid, value, renew=False
            )
            require(self.provider_settings.current is settings and settings.speech == pre_settings.speech,
                    '语音设置已更新，请重试', 409)
            if terms:
                require(
                    need_vocab
                    and result.get('api_key') == api_key
                    and result.get('model') == target_model
                    and self._collect_hotwords(db, meeting, settings=settings) == terms,
                    '语音设置已更新，请重试',
                    409,
                )
                if vocab_id:
                    result['vocabulary_id'] = vocab_id
            elif need_vocab and self._collect_hotwords(db, meeting, settings=settings):
                require(False, '语音设置已更新，请重试', 409)
            if value.source_revision is not None:
                task['source_revision'] = value.source_revision
            task['lease_until'] = time.time() + SPEECH_LEASE_SECONDS
            self._save(db, meeting)
            return {**result, 'lease_seconds': SPEECH_LEASE_SECONDS}

    def _collect_hotwords(self, db, meeting, *, settings=None):
        if meeting.get('data_scope') != 'real' or getattr(self, 'provider_settings', None) is None:
            return []
        if settings is None:
            settings = self.provider_settings.current
        return settings.speech.cloud_hotwords_for_scope('dashscope', 'live')

    def capture_release(self, principal, mid, value):
        """The native owner has released the devices and retained the epoch journal.

        Never infer this from a timeout, file absence or a failed finish. The
        registration UUID is single use, even across retries and app restarts.
        """
        with self.store.transaction() as db:
            meeting = self._meeting(db, principal, mid, True)
            self.store._acl(db, principal, meeting['project_id'], {'agent'})
            key = value.capture_epoch
            epoch = meeting.get('capture_epochs', {}).get(key)
            require(epoch and sorted(value.sources) == sorted(epoch['sources']), '录音轮次或音源已变化', 409)
            require(meeting['state'] in {'active', 'ended'}, '会议已清理', 409)
            if capture_released(epoch):
                return {'state': epoch['state']}
            require(meeting['state'] == 'active', '会议已结束', 409)
            if value.evidence == 'sealed':
                require(epoch['state'] == 'failed', '尚未收到录音核验结果', 409)
            tracks = [r for r in meeting.get('recordings', []) if r['epoch'] == key]
            require(sorted(r['source'] for r in tracks) == sorted(value.sources), '录音登记不完整', 409)
            now = time.time()
            for track in tracks:
                if self._recording_still_present(meeting, track):
                    # Retain the original until all sources can be verified.
                    track['state'] = 'partial'
                elif not self._recording_closed_without_audio(meeting, track):
                    if not track.get('closed_identity'):
                        try:
                            path = self.writer_for(meeting).path(track['path'])
                            if path.is_file() and not path.is_symlink():
                                track['recovery_identity'] = identity(path)
                        except (LiveError, OSError, ValueError, RuntimeError):
                            pass
                    track.update(state='failed', recovery_pending=True, finished_at=now,
                                 error='录音待核验，已保留本机记录。')
            epoch.update(state='pending_review', release_evidence=value.evidence, finished_at=now)
            epoch.pop('lease_until', None)
            meeting['capture'] = {'status': 'stopped', 'updated_at': now}
            if speakers := getattr(self, 'speaker_local', None):
                speakers.finish_capture_in(db, mid, key, 'failed')
            self._event(db, meeting, 'capture.released', {'capture_epoch': key, 'state': 'pending_review'})
            self._save(db, meeting)
            return {'state': 'pending_review'}

    def _review_interrupted_tracks(self, principal, mid, key):
        # Decode without holding a transaction. Recheck the frozen identity
        # under the write lock before publishing a playable partial recording.
        with self.store.read_transaction() as db:
            meeting = self._meeting(db, principal, mid)
            self.store._acl(db, principal, meeting['project_id'], {'agent'})
            if meeting.get('capture_epochs', {}).get(key, {}).get('state') != 'pending_review':
                return {}
        verified = {}
        for r in meeting.get('recordings', ()):
            frozen = r.get('recovery_identity')
            if r['epoch'] != key or not r.get('recovery_pending') or not frozen:
                continue
            if not self._recording_still_present(meeting, dict(r, state='partial', closed_identity=frozen)):
                continue
            try:
                info = verify_interrupted_caf(self.writer_for(meeting).path(r['path']))
                if not r.get('frames_received') or info.frames == r['frames_received']:
                    verified[r['id']] = (frozen, info)
            except (AudioCodecError, LiveError, OSError, ValueError, RuntimeError):
                continue
        return verified

    def capture_finish(self, principal, mid, value):
        verified = self._review_interrupted_tracks(principal, mid, value.capture_epoch)
        with self.store.transaction() as db:
            meeting = self._meeting(db, principal, mid, True)
            self.store._acl(db, principal, meeting['project_id'], {'agent'})
            epoch = meeting.get('capture_epochs', {}).get(value.capture_epoch)
            require(epoch is not None, '未登记此轮录音', 409)
            if epoch['state'] in CAPTURE_SAVED:
                return {'state': epoch['state'], 'gaps': epoch['gaps']}
            reviewing = epoch['state'] == 'pending_review'
            require(meeting['state'] == 'active' or (reviewing and meeting['state'] == 'ended'), '会议已结束', 409)
            recordings = [r for r in meeting.get('recordings', []) if r['epoch'] == value.capture_epoch]
            if reviewing:
                # Only restore the exact closed file, never accept a replacement
                # or reinterpret an unknown/missing track as an empty one.
                for r in recordings:
                    if r['id'] in verified and r.get('recovery_pending'):
                        frozen, info = verified[r['id']]
                        if frozen == r.get('recovery_identity') and self._recording_still_present(
                                meeting, dict(r, state='partial', closed_identity=frozen)):
                            r.update(closed_identity=frozen, bytes=frozen[2], frames_received=info.frames,
                                     duration_ms=round(info.frames * 1000 / info.rate))
                            r.pop('recovery_identity', None)
                    if r.get('recovery_pending') and self._recording_still_present(meeting, dict(r, state='partial')):
                        r.update(state='partial')
                        r.pop('recovery_pending', None)
                        r.pop('error', None)
            state = 'failed'
            if not reviewing and value.no_audio and all(r['state'] != 'failed' for r in recordings):
                has_audio = any(r.get('frames_received', 0) or r.get('bytes', 0) or self.writer_for(meeting).path(r['path']).exists()
                                for r in recordings)
                require(not has_audio and not epoch.get('observed_audio'), '本轮已有录音内容，必须先保存', 409)
                for recording in recordings:
                    recording['state'] = 'missing'
                state = 'no_audio'
            elif (reviewing or not value.no_audio) and {r['source'] for r in recordings} == set(epoch['sources']):
                confirmed = [r for r in recordings if self._recording_still_present(meeting, r)]
                empty = [r for r in recordings if self._recording_closed_without_audio(meeting, r)]
                if confirmed and len(confirmed) + len(empty) == len(recordings):
                    # A journal failure does not invalidate independently closed,
                    # identity-checked recordings. Preserve the warning instead
                    # of fencing this otherwise saved meeting forever.
                    if not value.saved:
                        epoch['gaps'].extend({'source': r['source'], 'start_ms': None, 'end_ms': None,
                                              'code': 'delivery_incomplete'} for r in confirmed)
                    incomplete = not value.saved or empty or epoch['gaps'] or any(r['state'] == 'partial' for r in confirmed)
                    state = 'with_gaps' if incomplete else 'complete'
                elif len(empty) == len(recordings) and not epoch.get('observed_audio'):
                    # Every selected source explicitly closed before receiving
                    # audio. Unknown/missing files alone never establish this.
                    state = 'no_audio'
            if reviewing:
                if state == 'failed':
                    self._save(db, meeting)
                    return {'state': 'pending_review', 'gaps': epoch['gaps']}
                if meeting['state'] == 'ended':
                    self._schedule_merged_audio_if_needed(meeting)
                    self.store.notify_after_commit(db, lambda: self._notify_work('audio'))
            epoch.update(state=state, finished_at=time.time())
            if speakers := getattr(self, "speaker_local", None):
                speakers.finish_capture_in(db, mid, value.capture_epoch, state)
            self._event(db, meeting, 'capture.finish', {'capture_epoch': value.capture_epoch, 'state': state})
            self._save(db, meeting)
            return {'state': state, 'gaps': epoch['gaps']}

    def _recording_still_present(self, meeting, recording):
        if recording['state'] not in {'saved', 'partial'} or not recording.get('closed_identity'):
            return False
        writer = self.writer_for(meeting)
        try:
            path = writer.path(recording['path'])
            root_info = writer.root.lstat()
            info = path.lstat()
            return (
                stat.S_ISREG(info.st_mode)
                and info.st_uid == os.getuid()
                and info.st_dev == root_info.st_dev
                and same_persisted_identity(
                    recording['closed_identity'],
                    [info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns],
                )
            )
        except Exception:
            return False

    def _recording_closed_without_audio(self, meeting, recording):
        # Recovery can also mark a track missing. Only the helper can confirm
        # that the source closed cleanly without receiving any frames.
        if recording['state'] != 'missing' or not recording.get('closed_without_audio'):
            return False
        try:
            self.writer_for(meeting).path(recording['path']).stat()
        except FileNotFoundError:
            return True
        except OSError:
            pass
        return False

    def _capture_event_binding(self, meeting, value):
        epochs = meeting.get('capture_epochs', {})
        epoch = epochs.get(value.capture_epoch)
        if epoch is None:
            speech_event = value.type.startswith('asr.') or value.provider in {'dashscope', 'deepseek'}
            legacy_recording = any(r['epoch'] == value.capture_epoch for r in meeting.get('recordings', []))
            require(not speech_event and (not epochs or legacy_recording), '不是已登记的采音轮次', 409)
            return None
        require(not capture_released(epoch), '本轮录音已收尾', 409)
        control = value.stream_id == 'control-' + value.capture_epoch and value.type.startswith('audio.')
        require(control or value.source in epoch['sources'], '音源不属于本轮录音', 409)
        # Route downtime is a logical interval even if no input ever produced a frame.
        route_gap = value.type == 'audio.gap' and value.code == 'route_interrupted'
        if value.type.startswith('transcript.') or value.frames_received or (value.audio_end_ms and not route_gap):
            epoch['observed_audio'] = True
        return epoch

    def _apply_speech_event(self, meeting, value, epoch):
        normalized = value.state or value.status or value.type.removeprefix('asr.')
        source = meeting.setdefault('transcription', {}).setdefault(value.source, {})
        source.setdefault('gaps', [])
        if source.get('capture_epoch') != value.capture_epoch:
            source.clear()
            source.update(capture_epoch=value.capture_epoch, gaps=[])
        if value.provider is not None:
            source['provider'] = value.provider
        source['updated_at'] = time.time()
        if value.type == 'asr.gap':
            gap = {'source': value.source, 'start_ms': value.audio_start_ms, 'end_ms': value.audio_end_ms, 'code': value.code}
            if epoch is not None:
                epoch['gaps'].append(gap)
            source['gaps'].append(gap)
        else:
            source.update(status=normalized, code=value.code, detail=value.detail)

    # -------------------------------------------------------------------------
    # V3.1 Stage B (F4 / §9.3 / M32 / M33): Mid-Meeting Local-Only Hard Fence
    # -------------------------------------------------------------------------

    @staticmethod
    def _is_meeting_local_only_active(meeting) -> bool:
        if not isinstance(meeting, dict):
            return False
        info = meeting.get('local_only')
        if isinstance(info, dict) and info.get('active') is True:
            return True
        perms = meeting.get('permissions')
        return bool(isinstance(perms, dict) and perms.get('local_only') is True)

    @classmethod
    def _is_cloud_audio_fenced_by_local_only(cls, meeting) -> bool:
        if cls._is_meeting_local_only_active(meeting):
            return True
        if not isinstance(meeting, dict):
            return False
        info = meeting.get('local_only')
        if not isinstance(info, dict):
            return False
        if info.get('has_resumed_from_local_only') is True:
            cur_gen = int(info.get('resume_gen') or 0)
            cloud_gen = int(info.get('cloud_audio_resume_gen') or 0)
            return not (cur_gen > 0 and cloud_gen == cur_gen and info.get('cloud_audio_resumed') is True)
        return False

    @staticmethod
    def _has_unapproved_local_only_segments(meeting) -> bool:
        if not isinstance(meeting, dict):
            return False
        info = meeting.get('local_only')
        if not isinstance(info, dict):
            return False
        if info.get('allow_post_meeting_restricted_segments') is True:
            return False
        return bool(
            info.get('restricted_segment_ids')
            or info.get('restricted_seq_ranges')
            or info.get('has_resumed_from_local_only')
        )

    @staticmethod
    def _is_local_only_restricted_segment(meeting, segment) -> bool:
        if not isinstance(segment, dict):
            return False
        if segment.get('local_only_restricted') is True:
            if isinstance(meeting, dict) and (meeting.get('local_only') or {}).get('allow_post_meeting_restricted_segments') is True:
                return False
            return True
        if not isinstance(meeting, dict):
            return False
        info = meeting.get('local_only')
        if not isinstance(info, dict) or info.get('allow_post_meeting_restricted_segments') is True:
            return False
        sid = segment.get('segment_id') or segment.get('id')
        if sid and sid in set(info.get('restricted_segment_ids') or ()):
            return True
        seq = segment.get('event_seq')
        if type(seq) is int:
            for item in info.get('restricted_seq_ranges') or ():
                if isinstance(item, (list, tuple)) and len(item) == 2:
                    lo, hi = item
                    if type(lo) is int and seq >= lo and (hi is None or (type(hi) is int and seq <= hi)):
                        return True
        # Codex R4-M1 + M33: Once a meeting has resumed from local_only, strictly isolate
        # both pre-resume/local_only segments and segments from earlier resume generations
        # or non-text single-channel resumes. Only segments created in the currently active
        # text_model_resume_gen with allowed_for_text_model=True are sendable.
        if info.get('has_resumed_from_local_only') is True:
            active_text_gen = int(info.get('text_model_resume_gen') or 0)
            if active_text_gen <= 0:
                return True
            allowed_sids = set(info.get('text_model_sendable_segment_ids') or ())
            if 'created_after_resume' in segment or 'resume_gen' in segment or 'allowed_for_text_model' in segment:
                if not (
                    segment.get('created_after_resume') is True
                    and int(segment.get('resume_gen') or 0) == active_text_gen
                    and segment.get('allowed_for_text_model') is True
                ):
                    return True
            elif sid:
                if sid not in allowed_sids:
                    return True
            else:
                return True
        return False

    @staticmethod
    def _active_native_capture_epoch(meeting) -> str | None:
        if not isinstance(meeting, dict):
            return None
        for ep_id, ep in (meeting.get('capture_epochs') or {}).items():
            if isinstance(ep, dict) and ep.get('state') == 'recording':
                return ep_id
        imp = meeting.get('audio_import')
        if isinstance(imp, dict) and imp.get('state') == 'processing' and imp.get('import_id'):
            return imp['import_id']
        return None

    def _compute_cloud_speech_target(self, meeting) -> dict | None:
        if not isinstance(meeting, dict):
            return None
        if meeting.get('state') != 'active' or meeting.get('data_scope') != 'real' or meeting.get('mode') == 'demo':
            return None
        prov_mgr = getattr(self, 'provider_settings', None)
        if prov_mgr is None:
            return None
        speech_settings = prov_mgr.current
        speech_kind = 'file' if meeting.get('input_kind') == 'audio_file' else 'live'
        configured_prov = (
            speech_settings.speech.file_provider
            if speech_kind == 'file'
            else speech_settings.speech.live_provider
        )
        if (
            configured_prov not in CLOUD_SPEECH_PROVIDERS
            or speech_kind not in PROVIDER_KINDS.get(configured_prov, ())
            or not speech_settings.speech.available(configured_prov, speech_kind)
        ):
            return None
        if speech_kind == 'file':
            existing_digest = (
                (meeting.get('audio_import') or {}).get('audio_digest')
                or (meeting.get('speech_authorization') or {}).get('audio_digest')
            )
            if not existing_digest:
                return None
        destination = speech_settings.speech.session(configured_prov, speech_kind)['endpoint']
        active_ep_id = self._active_native_capture_epoch(meeting)
        if speech_kind == 'live':
            epochs = meeting.get('capture_epochs') or {}
            active_ep = epochs.get(active_ep_id) if active_ep_id else None
            if isinstance(active_ep, dict) and active_ep.get('state') == 'recording' and active_ep_id:
                sources = sorted(set(active_ep.get('sources') or []))
                target_epoch = active_ep_id if sources else None
            else:
                target_epoch = None
                sources = []
        else:
            imp = meeting.get('audio_import') if isinstance(meeting.get('audio_import'), dict) else {}
            target_epoch = active_ep_id or imp.get('import_id')
            sources = ['file'] if target_epoch else []
        return {
            'provider': configured_prov,
            'destination': destination,
            'settings_revision': int(speech_settings.revision),
            'capture_epoch': target_epoch,
            'sources': sources,
        }

    def _public_local_only_status(self, meeting, role: str = 'owner') -> dict | None:
        info = (meeting or {}).get('local_only')
        if not isinstance(info, dict):
            return None
        state = info.get('state') or ('local_only' if info.get('verified') else 'stopping_external')
        restricted_ids = list(info.get('restricted_segment_ids') or ())
        resume_gen = int(info.get('resume_gen') or 0)
        text_gen = int(info.get('text_model_resume_gen') or 0)
        cloud_gen = int(info.get('cloud_audio_resume_gen') or 0)
        speech_auth_ok = ((meeting or {}).get('speech_authorization') or {}).get('state') == 'authorized'
        text_resumed = bool(not info.get('active') and resume_gen > 0 and text_gen == resume_gen and info.get('text_model_resumed'))
        cloud_resumed = bool(
            not info.get('active')
            and resume_gen > 0
            and cloud_gen == resume_gen
            and info.get('cloud_audio_resumed')
            and speech_auth_ok
        )
        raw_channels = dict(info.get('channels_enabled') or {})
        effective_channels = {
            'text_model': text_resumed,
            'cloud_audio': cloud_resumed,
            'search': bool(raw_channels.get('search')) if not info.get('active') else False,
        }
        text_sendable = list(info.get('text_model_sendable_segment_ids') or ()) if text_resumed else []
        cloud_sendable = list(info.get('cloud_audio_sendable_segment_ids') or ()) if cloud_resumed else []
        public = {
            'active': bool(info.get('active')),
            'state': state,
            'ui_label': LOCAL_ONLY_LABELS.get(state, '停止状态待核实'),
            'verified': bool(info.get('verified')),
            'authorization_generation': int(
                info.get('authorization_generation', (meeting or {}).get('authorization_generation', 0))
            ),
            'expected_capture_epoch': info.get('expected_capture_epoch'),
            'verification_reason': info.get('verification_reason'),
            'receipt': info.get('receipt'),
            'restricted_segment_count': len(restricted_ids),
            'restricted_segment_ids': restricted_ids,
            'post_meeting_restricted_locked': bool(
                (restricted_ids or info.get('restricted_seq_ranges') or info.get('has_resumed_from_local_only'))
                and not info.get('allow_post_meeting_restricted_segments')
            ),
            'has_resumed_from_local_only': bool(info.get('has_resumed_from_local_only')),
            'resume_gen': resume_gen,
            'text_model_resume_gen': text_gen,
            'cloud_audio_resume_gen': cloud_gen,
            'text_model_resumed': text_resumed,
            'cloud_audio_resumed': cloud_resumed,
            'channels_enabled': effective_channels,
            'cloud_speech_target': self._compute_cloud_speech_target(meeting),
            'text_model_sendable_segment_ids': text_sendable,
            'cloud_audio_sendable_segment_ids': cloud_sendable,
            'last_restored_outbound_summary': info.get('last_restored_outbound_summary'),
            'switched_at': info.get('switched_at'),
            'verified_at': info.get('verified_at'),
            'restored_at': info.get('restored_at'),
        }
        if role != 'owner':
            for private_key in (
                'receipt',
                'cloud_speech_target',
                'restricted_segment_ids',
                'text_model_sendable_segment_ids',
                'cloud_audio_sendable_segment_ids',
            ):
                public.pop(private_key, None)
        return public

    def _fence_all_outbound_in_tx(self, db, meeting, *, actor_id: str, now: float, requested_epoch: str | None = None):
        mid = meeting['id']
        project_id = meeting['project_id']
        prev_info = meeting.get('local_only') if isinstance(meeting.get('local_only'), dict) else {}
        already_active = bool(prev_info.get('active'))

        if not already_active:
            auth_gen = int(meeting.get('authorization_generation', 0)) + 1
            meeting['authorization_generation'] = auth_gen
            meeting['generation'] = int(meeting.get('generation', 0)) + 1
        else:
            auth_gen = int(meeting.get('authorization_generation', max(1, prev_info.get('authorization_generation', 1))))
            meeting['authorization_generation'] = auth_gen

        # 1. Revoke cloud speech authorization & expire any active cloud speech leases immediately.
        prev_speech = meeting.get('speech_authorization') or {}
        if prev_speech.get('state') != 'revoked' or not already_active:
            speech_ver = int(prev_speech.get('version', 0)) + 1
            speech_scope = {
                'state': 'revoked',
                'version': speech_ver,
                'reason': 'local_only',
                'authorization_generation': auth_gen,
                'updated_at': now,
                'actor_id': actor_id,
            }
            meeting['speech_authorization'] = speech_scope
            self._event(db, meeting, 'speech.authorization', speech_scope)

        for _ep_id, ep in (meeting.get('capture_epochs') or {}).items():
            if isinstance(ep, dict) and ep.get('provider') not in LOCAL_SPEECH_PROVIDERS:
                ep['lease_until'] = 0
                ep['revoked_by_local_only'] = True
                ep['local_only_generation'] = auth_gen
        for job_key in ('audio_import', 'audio_retranscription'):
            job = meeting.get(job_key)
            if isinstance(job, dict) and job.get('provider') not in LOCAL_SPEECH_PROVIDERS:
                job['lease_until'] = 0
                job['revoked_by_local_only'] = True
                job['local_only_generation'] = auth_gen

        # 2. Revoke external text model, search, auto_search, and auto_summary permissions.
        previous_perms = meeting.get('permissions') or {}
        had_model = bool(previous_perms.get('model'))
        meeting['permissions'] = {
            'model': False,
            'search': False,
            'auto_search': False,
            'auto_summary': False,
            'local_only': True,
            'authorization_generation': auth_gen,
            'updated_at': now,
            'actor_id': actor_id,
        }

        # 3. Cancel / pause multi-page minutes drafts, summary, claim audit, detection tasks & questions.
        if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='wb_minutes_page'").fetchone():
            db.execute("DELETE FROM wb_minutes_page WHERE project=? AND mid=?", (project_id, mid))
        if hasattr(self, '_stop_pending_summary'):
            self._stop_pending_summary(db, meeting)
        if hasattr(self, '_stop_pending_claim_audit'):
            self._stop_pending_claim_audit(db, meeting)
        if hasattr(self, '_detection_tasks'):
            for task in self._detection_tasks(db, mid):
                if task.get('state') in {'pending', 'running'}:
                    task.update(state='needs_review', lease=None, updated_at=now)
                    self.store._put(db, 'wb_detection_task', task['id'], task)
        paused_qids = []
        if hasattr(self, '_items'):
            for q in self._items(db, 'wb_question', mid):
                dirty = False
                if q.get('public_query_origin') == 'model':
                    q.update(public_query='', public_query_origin='')
                    dirty = True
                if q.get('state') in {'running', 'queued', 'backlog', 'candidate', 'waiting_dependency'}:
                    if hasattr(self, '_apply_ephemeral_question'):
                        self._apply_ephemeral_question(q)
                    if hasattr(self, '_clear_ephemeral_question'):
                        self._clear_ephemeral_question(q['id'], mid)
                    q.update(
                        state='paused',
                        generation=int(q.get('generation', 0)) + 1,
                        lease_id=None,
                        stage='本场已切换为仅本机，外部查证已停止',
                        updated_at=now,
                    )
                    paused_qids.append(q['id'])
                    dirty = True
                if dirty:
                    self.store._put(db, 'wb_question', q['id'], q)

        # Advance coordinator & refiner cursors past all pre-switch unread backlog so backlog is never auto-sent.
        meeting['coordinator_cursor'] = int(meeting.get('semantic_seq', 0))
        meeting['refiner_cursor'] = int(meeting.get('seq', 0))
        meeting['coordinator_state'] = 'idle'
        meeting['coordinator_error'] = None
        meeting['coordinator_continuations'] = 0
        meeting.pop('coordinator_retry', None)

        # 4. Stop chaptered business-memory learning (v10 wb_business_memory_job & v11 wb_memory_fact_job)
        #    and fence this meeting source against automatic post-meeting learning.
        bm = getattr(self, 'business_memory', None)
        if bm is not None:
            src_key = f"{project_id}:{mid}"
            if hasattr(bm, 'invalidate_source') and had_model:
                bm.invalidate_source(db, meeting)
            if hasattr(bm, '_revoke_artifact_sources'):
                bm._revoke_artifact_sources(db, src_key)
            if hasattr(bm, '_cancel'):
                bm._cancel(db, project_id, mid)
            self.store._put(db, 'wb_business_memory_source', src_key, {
                'excluded': True,
                'recipient_id': '',
                'permission': None,
                'reason': 'local_only',
            })
            # B4 companion: unconditionally bump memory_revision & clear M24 _lookup_target_cache
            # even when had_model == False so local-only exclusion takes effect immediately.
            self._invalidate_business_memory_caches_in_tx(db, project_id)
        # Also cancel any V3.1 wb_memory_fact_job rows for this meeting (direct SQL, zero coupling).
        for row_id, raw_job in db.execute(
            """SELECT id, data FROM records
               WHERE kind='wb_memory_fact_job'
                 AND json_extract(data,'$.project_id')=?
                 AND json_extract(data,'$.meeting_id')=?""",
            (project_id, mid),
        ).fetchall():
            fact_job = json.loads(raw_job)
            if fact_job.get('status') in {'queued', 'running', 'paused'}:
                fact_job.update(status='cancelled', lease='', dispatched=False, error='local_only')
                self.store._put(db, 'wb_memory_fact_job', row_id, fact_job)

        # 5. Cancel automatic & awaiting Feishu deliveries, revoke raw history grant, and fence Obsidian sync / retries.
        db.execute(
            """DELETE FROM records
               WHERE kind='wb_history_grant'
                 AND json_extract(data,'$.project_id')=?
                 AND json_extract(data,'$.meeting_id')=?""",
            (project_id, mid),
        )
        db.execute(
            """UPDATE records
               SET data=json_set(data,'$.state','cancelled','$.error',?,'$.updated_at',?)
               WHERE kind='wb_feishu_job'
                 AND json_extract(data,'$.project_id')=?
                 AND json_extract(data,'$.meeting_id')=?
                 AND json_extract(data,'$.state') IN ('queued','awaiting')""",
            ('本场已切换为仅本机，已停止外发同步', now, project_id, mid),
        )
        db.execute(
            """DELETE FROM records
               WHERE kind IN ('wb_obsidian_preview','wb_obsidian_retry')
                 AND json_extract(data,'$.project_id')=?
                 AND json_extract(data,'$.meeting_id')=?""",
            (project_id, mid),
        )
        affected_vault_ids = []
        try:
            from live.obsidian_render import opaque as obs_opaque
            for vid, raw_grant in db.execute(
                """SELECT id, data FROM records
                   WHERE kind='wb_obsidian_grant'
                     AND json_extract(data,'$.project_id')=?""",
                (project_id,),
            ).fetchall():
                grant = json.loads(raw_grant)
                owner_id = grant.get('owner') or actor_id
                excl_id = obs_opaque(vid, mid)
                prev_excl = db.execute(
                    "SELECT data FROM records WHERE kind='wb_obsidian_exclusion' AND id=?",
                    (excl_id,),
                ).fetchone()
                was_excluded = bool(prev_excl and json.loads(prev_excl[0]).get('excluded'))
                if not was_excluded:
                    grant['epoch'] = int(grant.get('epoch', 0)) + 1
                    self.store._put(db, 'wb_obsidian_grant', vid, grant)
                self.store._put(db, 'wb_obsidian_exclusion', excl_id, {
                    'owner': owner_id,
                    'project_id': project_id,
                    'vault_id': vid,
                    'meeting_id': mid,
                    'excluded': True,
                })
                affected_vault_ids.append(vid)
        except ImportError:
            pass

        # 6. Maintain restricted sequence range & native stop receipt verification state.
        active_epoch = self._active_native_capture_epoch(meeting)
        expected_epoch = active_epoch or (requested_epoch if requested_epoch and requested_epoch != 'idle' else None)
        ranges = [list(r) for r in (prev_info.get('restricted_seq_ranges') or ())
                  if isinstance(r, (list, tuple)) and len(r) == 2]
        if not ranges or ranges[-1][1] is not None:
            ranges.append([int(meeting.get('seq', 0)) + 1, None])
        restricted_sids = list(dict.fromkeys(prev_info.get('restricted_segment_ids') or ()))

        existing_receipt = prev_info.get('receipt') if isinstance(prev_info.get('receipt'), dict) else None
        already_verified = bool(
            already_active
            and prev_info.get('verified') is True
            and existing_receipt
            and (expected_epoch is None or existing_receipt.get('capture_epoch') == expected_epoch)
        )
        next_state = 'local_only' if already_verified else 'stopping_external'
        info = {
            'active': True,
            'state': next_state,
            'verified': already_verified,
            'authorization_generation': auth_gen,
            'expected_capture_epoch': expected_epoch,
            'verification_reason': None if already_verified else prev_info.get('verification_reason'),
            'receipt': existing_receipt if already_verified else None,
            'restricted_seq_ranges': ranges,
            'restricted_segment_ids': restricted_sids,
            'allow_post_meeting_restricted_segments': False,
            # Preserve monotonic resume_gen across multi-cycle local_only switches; reset active per-channel gens to 0.
            'has_resumed_from_local_only': bool(prev_info.get('has_resumed_from_local_only', False)),
            'resume_gen': int(prev_info.get('resume_gen') or 0),
            'text_model_resume_gen': 0,
            'cloud_audio_resume_gen': 0,
            'text_model_resumed': False,
            'cloud_audio_resumed': False,
            'channels_enabled': {
                'text_model': False,
                'cloud_audio': False,
                'search': False,
            },
            'text_model_sendable_segment_ids': [],
            'cloud_audio_sendable_segment_ids': [],
            'last_restored_outbound_summary': None,
            'switched_at': prev_info.get('switched_at') if already_active else now,
            'verified_at': prev_info.get('verified_at') if already_verified else None,
            'restored_at': None,
            'actor_id': actor_id,
        }
        meeting['local_only'] = info
        if not already_active:
            self._event(db, meeting, 'meeting.local_only', {
                'active': True,
                'state': next_state,
                'authorization_generation': auth_gen,
                'expected_capture_epoch': expected_epoch,
            })
        self._save(db, meeting)
        return info, paused_qids, affected_vault_ids

    def _post_commit_obsidian_cache_drop(self, vault_ids):
        obs = getattr(self, 'obsidian', None)
        if obs is None or not vault_ids:
            return
        for vid in vault_ids:
            for attr in ('indexes', 'entity_indexes', '_vera_id_cache'):
                cache = getattr(obs, attr, None)
                if cache is not None and hasattr(cache, 'drop'):
                    cache.drop(vid)
            if hasattr(obs, 'shares') and hasattr(obs.shares, 'forget'):
                obs.shares.forget(vid)
        for attr in ('_knowledge_active_cache', '_artifact_suppression_cache'):
            cache = getattr(obs, attr, None)
            if cache is not None and hasattr(cache, 'clear'):
                cache.clear()

    def switch_to_local_only(self, principal, mid: str, *, capture_epoch: str | None = None, reason: str | None = None):
        now = time.time()
        with self._local_only_write_lock(), self.store.transaction() as db:
            meeting = self._meeting(db, principal, mid, True)
            self.store._acl(db, principal, meeting['project_id'], {'owner'})
            require(meeting['state'] in {'active', 'ended'}, '会议已清理或正在删除，无法切换模式', 409)
            info, _paused, affected_vids = self._fence_all_outbound_in_tx(
                db, meeting, actor_id=principal['id'], now=now, requested_epoch=capture_epoch,
            )
            if reason:
                info['switch_reason'] = reason[:120]
                self._save(db, meeting)
            status = self._public_local_only_status(meeting, 'owner')
        self._post_commit_obsidian_cache_drop(affected_vids)
        if hasattr(self, '_notify_work'):
            self._notify_work('learning')
        return status

    def record_local_only_receipt(self, principal, mid: str, receipt):
        require(receipt.meeting_id == mid, '原生停发回执的会议标识不匹配', 409)
        now = time.time()
        affected_vids = []
        with self._local_only_write_lock(), self.store.transaction() as db:
            meeting = self._meeting(db, principal, mid, True)
            self.store._acl(db, principal, meeting['project_id'], {'owner', 'agent'})
            require(meeting['state'] in {'active', 'ended'}, '会议已清理或正在删除', 409)
            info = meeting.get('local_only')
            if not isinstance(info, dict) or not info.get('active'):
                # Native receipt arrived ahead of the frontend HTTP /local-only request:
                # enforce the full outbound fence atomically first so no race window exists.
                info, _paused, affected_vids = self._fence_all_outbound_in_tx(
                    db, meeting, actor_id=principal['id'], now=now, requested_epoch=receipt.capture_epoch,
                )

            active_epoch = self._active_native_capture_epoch(meeting)
            expected_epoch = active_epoch or info.get('expected_capture_epoch')
            epoch_ok = (expected_epoch is None) or (receipt.capture_epoch == expected_epoch)
            verified = bool(epoch_ok and receipt.cloud_stopped is True and receipt.buffer_cleared is True)

            receipt_record = {
                'meeting_id': mid,
                'capture_epoch': receipt.capture_epoch,
                'cloud_stopped': bool(receipt.cloud_stopped),
                'buffer_cleared': bool(receipt.buffer_cleared),
                'fallback_provider': receipt.fallback_provider,
                'received_at': now,
            }
            info['receipt'] = receipt_record
            if verified:
                info['state'] = 'local_only'
                info['verified'] = True
                info['verification_reason'] = None
                info['verified_at'] = now
            else:
                info['state'] = 'pending_verification'
                info['verified'] = False
                info['verification_reason'] = (
                    'capture_epoch_mismatch' if not epoch_ok
                    else 'cloud_not_stopped' if not receipt.cloud_stopped
                    else 'buffer_not_cleared'
                )

            # Update per-epoch / transcription metadata for clear UI & diagnostics.
            ep_obj = (meeting.get('capture_epochs') or {}).get(receipt.capture_epoch)
            if isinstance(ep_obj, dict):
                ep_obj['local_only_receipt'] = receipt_record
                if verified and receipt.fallback_provider in LOCAL_SPEECH_PROVIDERS:
                    ep_obj['fallback_provider'] = receipt.fallback_provider
            if verified and receipt.fallback_provider == 'local_asr_unavailable' and isinstance(ep_obj, dict):
                tx = meeting.setdefault('transcription', {})
                for src in ep_obj.get('sources') or ():
                    src_state = tx.setdefault(src, {})
                    src_state.update(
                        capture_epoch=receipt.capture_epoch,
                        provider='local_asr_unavailable',
                        status='paused',
                        code='local_asr_unavailable',
                        detail='云转写已停，本机转写暂不可用，本机录音继续保存。',
                        updated_at=now,
                    )

            if meeting.get('post_minutes_wait'):
                from live.post_minutes import consume_stop
                consume_stop(self, db, meeting, verified)
            self._event(db, meeting, 'meeting.local_only_receipt', {
                **receipt_record,
                'state': info['state'],
                'verified': verified,
                'authorization_generation': info.get('authorization_generation', meeting.get('authorization_generation', 1)),
            })
            self._save(db, meeting)
            status = self._public_local_only_status(meeting, 'owner')
        self._post_commit_obsidian_cache_drop(affected_vids)
        return status

    def mark_local_only_unverified(self, principal, mid: str, *, capture_epoch: str | None = None, reason: str = 'native_receipt_timeout'):
        now = time.time()
        affected_vids = []
        with self._local_only_write_lock(), self.store.transaction() as db:
            meeting = self._meeting(db, principal, mid, True)
            self.store._acl(db, principal, meeting['project_id'], {'owner', 'agent'})
            require(meeting['state'] in {'active', 'ended'}, '会议已清理或正在删除', 409)
            info = meeting.get('local_only')
            if not isinstance(info, dict) or not info.get('active'):
                info, _paused, affected_vids = self._fence_all_outbound_in_tx(
                    db, meeting, actor_id=principal['id'], now=now, requested_epoch=capture_epoch,
                )
            if not info.get('verified'):
                info['state'] = 'pending_verification'
                info['verified'] = False
                info['verification_reason'] = (reason or 'native_receipt_timeout')[:120]
                meeting.pop('post_minutes_wait', None)
                self._event(db, meeting, 'meeting.local_only_unverified', {
                    'capture_epoch': capture_epoch or info.get('expected_capture_epoch'),
                    'reason': info['verification_reason'],
                    'authorization_generation': info.get('authorization_generation', meeting.get('authorization_generation', 1)),
                })
                self._save(db, meeting)
            status = self._public_local_only_status(meeting, 'owner')
        self._post_commit_obsidian_cache_drop(affected_vids)
        return status

    def local_only_status(self, principal, mid: str) -> dict:
        with self.store.read_transaction() as db:
            meeting = self._meeting(db, principal, mid)
            actor = self.store._acl(db, principal, meeting['project_id'])
            status = self._public_local_only_status(meeting, actor['role'])
            if status is not None:
                return status
            return {
                'active': False,
                'state': 'inactive',
                'ui_label': '常规模式',
                'verified': False,
                'authorization_generation': int(meeting.get('authorization_generation', 0)),
                'expected_capture_epoch': None,
                'verification_reason': None,
                'receipt': None,
                'restricted_segment_count': 0,
                'restricted_segment_ids': [],
                'post_meeting_restricted_locked': False,
                'has_resumed_from_local_only': False,
                'resume_gen': 0,
                'text_model_resume_gen': 0,
                'cloud_audio_resume_gen': 0,
                'text_model_resumed': False,
                'cloud_audio_resumed': False,
                'channels_enabled': {
                    'text_model': bool((meeting.get('permissions') or {}).get('model')),
                    'cloud_audio': bool((meeting.get('speech_authorization') or {}).get('state') == 'authorized'),
                    'search': bool((meeting.get('permissions') or {}).get('search')),
                },
                'cloud_speech_target': self._compute_cloud_speech_target(meeting) if actor['role'] == 'owner' else None,
                'text_model_sendable_segment_ids': [],
                'cloud_audio_sendable_segment_ids': [],
                'last_restored_outbound_summary': None,
                'switched_at': None,
                'verified_at': None,
                'restored_at': None,
            }

    def _resolve_local_only_actor_in_tx(self, db, mid: str, mid_or_principal, mid_positional: str | None, actor):
        if isinstance(mid_or_principal, dict) and isinstance(mid_positional, str):
            return mid_or_principal, mid_positional
        require(isinstance(mid_or_principal, str) and bool(mid_or_principal), '缺少有效的会议标识', 400)
        resolved_mid = mid_or_principal
        if isinstance(actor, dict) and 'id' in actor and 'project_id' in actor:
            return actor, resolved_mid
        raw_meeting = self.store._get(db, 'wb_meeting', resolved_mid)
        project_id = raw_meeting['project_id']
        if isinstance(actor, str) and actor and actor != 'owner':
            row = db.execute(
                """SELECT data FROM records
                   WHERE kind='wb_member'
                     AND (id=? OR json_extract(data,'$.id')=?)
                     AND json_extract(data,'$.project_id')=?
                   LIMIT 1""",
                (actor, actor, project_id),
            ).fetchone()
            require(row is not None, '找不到执行恢复操作的工作区成员', 403)
            return json.loads(row[0]), resolved_mid
        row = db.execute(
            """SELECT data FROM records
               WHERE kind='wb_member'
                 AND json_extract(data,'$.project_id')=?
                 AND json_extract(data,'$.role')='owner'
                 AND json_extract(data,'$.enabled')=1
               LIMIT 1""",
            (project_id,),
        ).fetchone()
        require(row is not None, '找不到本工作区主持人身份', 403)
        return json.loads(row[0]), resolved_mid

    def resume_local_only(
        self,
        mid_or_principal,
        mid_positional: str | None = None,
        *,
        resume_text_model: bool = False,
        resume_cloud_audio: bool = False,
        actor=None,
        model_recipient: str | None = None,
        capture_epoch: str | None = None,
        speech_provider: str | None = None,
        speech_destination: str | None = None,
        speech_settings_revision: int | None = None,
        speech_sources: list[str] | None = None,
    ) -> dict:
        """Per-channel resume from `local_only` with monotonic `resume_gen` isolation (M33 + Codex R4-M1).

        Supports both `wb.speech.resume_local_only(mid, resume_text_model=..., resume_cloud_audio=..., actor=actor)`
        and `wb.resume_local_only(principal, mid, resume_text_model=..., resume_cloud_audio=...)`.
        """
        require(
            type(resume_text_model) is bool and type(resume_cloud_audio) is bool,
            '恢复通道参数必须为布尔值',
            400,
        )
        require(
            resume_text_model or resume_cloud_audio,
            '请至少选择一个要恢复的外部处理通道',
            400,
        )
        ask = getattr(self, 'meeting_ask', None)
        now = time.time()
        with self._local_only_write_lock(), self.store.transaction() as db:
            principal, mid = self._resolve_local_only_actor_in_tx(
                db, '', mid_or_principal, mid_positional, actor,
            )
            meeting = self._meeting(db, principal, mid, True)
            self.store._acl(db, principal, meeting['project_id'], {'owner'})
            require(meeting['state'] in {'active', 'ended'}, '会议已清理或正在删除，无法恢复外部处理', 409)
            require(meeting.get('mode') != 'demo', '内置演示不启用联网服务', 409)
            info = meeting.get('local_only')
            require(
                isinstance(info, dict) and self._is_meeting_local_only_active(meeting),
                '当前会议未处于仅本机模式',
                409,
            )

            current_active_epoch = self._active_native_capture_epoch(meeting)
            if not resume_cloud_audio and capture_epoch is not None:
                if current_active_epoch is not None:
                    require(
                        capture_epoch == current_active_epoch,
                        '当前采音轮次已变更，请刷新后重新确认恢复范围',
                        409,
                    )
                elif capture_epoch != 'idle' and capture_epoch != info.get('expected_capture_epoch'):
                    require(False, '当前采音轮次已变更，请刷新后重新确认恢复范围', 409)

            resolved_recipient_id = None
            if resume_text_model:
                require(self.capabilities.get('model_enabled'), '请先在设置中配置并启用文字模型', 409)
                recipient = ask._recipient(db, allow_write=False) if ask is not None else None
                require(recipient and recipient.get('recipient_id'), '请先在设置中配置并启用文字模型', 409)
                if model_recipient is not None:
                    require(
                        model_recipient == recipient['recipient_id'],
                        '模型接收方已变更，请重新核验并确认当前接收方',
                        409,
                    )
                resolved_recipient_id = recipient['recipient_id']

            cloud_provider = None
            speech_settings = None
            destination = None
            auth_sources = None
            source_rev = None
            active_ep = None
            speech_kind = 'file' if meeting.get('input_kind') == 'audio_file' else 'live'
            if resume_cloud_audio:
                require(meeting['state'] == 'active', '会议已结束，无法恢复实时云端音频转写', 409)
                require(meeting.get('data_scope') == 'real', '此会议不允许上传音频至云端', 409)
                prov_mgr = getattr(self, 'provider_settings', None)
                require(prov_mgr is not None, '语音转写设置尚未就绪，无法恢复云端音频转写', 409)
                speech_settings = prov_mgr.current
                configured_prov = (
                    speech_settings.speech.file_provider
                    if speech_kind == 'file'
                    else speech_settings.speech.live_provider
                )
                require(
                    configured_prov in CLOUD_SPEECH_PROVIDERS
                    and speech_kind in PROVIDER_KINDS.get(configured_prov, ()),
                    '当前语音设置未启用受支持的云端语音转写服务，请先在语音设置中选择并验证云端转写',
                    409,
                )
                require(
                    speech_settings.speech.available(configured_prov, speech_kind),
                    '云端语音转写服务尚未配置完整或未通过连接测试，无法恢复云端音频转写',
                    409,
                )
                cloud_provider = configured_prov
                destination = speech_settings.speech.session(cloud_provider, speech_kind)['endpoint']
                prev_speech = meeting.get('speech_authorization') or {}
                # B3 / B3-R1: Live cloud audio resume strictly requires an active recording capture_epoch
                # (idle live meetings MUST fail closed with HTTP 409 and NEVER pre-authorize arbitrary sources),
                # explicit capture_epoch equality, and exact track-set equality against active_ep['sources'].
                if speech_kind == 'live':
                    epochs = meeting.get('capture_epochs') or {}
                    active_ep = epochs.get(current_active_epoch) if current_active_epoch else None
                    require(
                        bool(current_active_epoch)
                        and isinstance(active_ep, dict)
                        and active_ep.get('state') == 'recording',
                        '当前未处于实时采音状态，无法恢复实时云端转写',
                        409,
                    )
                    auth_sources = sorted(set(active_ep.get('sources') or []))
                    require(
                        bool(auth_sources) and set(auth_sources) <= {'system', 'microphone'},
                        '当前未处于实时采音状态，无法恢复实时云端转写',
                        409,
                    )
                    source_rev = active_ep.get('source_revision', prev_speech.get('source_revision', 0))
                    require(
                        isinstance(capture_epoch, str)
                        and bool(capture_epoch)
                        and capture_epoch == current_active_epoch,
                        '恢复云端音频转写必须绑定当前活跃采音轮次，请刷新后重新确认',
                        409,
                    )
                else:
                    imp = meeting.get('audio_import') if isinstance(meeting.get('audio_import'), dict) else {}
                    existing_digest = imp.get('audio_digest') or prev_speech.get('audio_digest')
                    require(bool(existing_digest), '缺少已核实的导入音频摘要，请重新确认音频文件后再开启云端转写', 409)
                    expected_file_epoch = current_active_epoch or imp.get('import_id')
                    require(
                        bool(expected_file_epoch),
                        '缺少导入任务轮次标识，请重新确认音频文件后再开启云端转写',
                        409,
                    )
                    require(
                        isinstance(capture_epoch, str)
                        and bool(capture_epoch)
                        and capture_epoch == expected_file_epoch,
                        '恢复云端音频转写必须绑定当前导入轮次，请刷新后重新确认',
                        409,
                    )
                    auth_sources = ['file']
                    source_rev = prev_speech.get('source_revision', 0)

                require(
                    isinstance(speech_provider, str) and bool(speech_provider.strip()),
                    '恢复云端音频转写必须明确确认云端语音服务商',
                    409,
                )
                require(
                    speech_provider == cloud_provider,
                    '云端语音服务商已变更，请重新确认后再恢复',
                    409,
                )
                require(
                    isinstance(speech_destination, str) and bool(speech_destination.strip()),
                    '恢复云端音频转写必须明确确认云端语音发送目标地址',
                    409,
                )
                require(
                    speech_destination == destination,
                    '云端语音发送目标地址已变更，请重新确认后再恢复',
                    409,
                )
                require(
                    type(speech_settings_revision) is int,
                    '恢复云端音频转写必须绑定当前语音转写设置版本',
                    409,
                )
                require(
                    speech_settings_revision == int(speech_settings.revision),
                    '语音转写设置版本已更新，请重新确认后再恢复',
                    409,
                )
                require(
                    isinstance(speech_sources, list)
                    and len(speech_sources) > 0
                    and all(isinstance(src, str) for src in speech_sources),
                    '恢复云端音频转写必须明确确认采音音源范围',
                    409,
                )
                normalized_sources = sorted(set(speech_sources))
                require(
                    len(normalized_sources) == len(speech_sources)
                    and normalized_sources == auth_sources,
                    '当前采音音源范围与确认内容不一致，请重新确认后再恢复',
                    409,
                )

            auth_gen = int(meeting.get('authorization_generation', 0)) + 1
            meeting['authorization_generation'] = auth_gen
            meeting['generation'] = int(meeting.get('generation', 0)) + 1

            # Restore `speech_authorization` atomically when `resume_cloud_audio=True` (F4 fail-closed parity with `speech_authorize`),
            # and clear local-only lease block markers on the active capture epoch so native DesktopHost can immediately issue `/speech-session`.
            if resume_cloud_audio and cloud_provider is not None and speech_settings is not None:
                prev_speech = meeting.get('speech_authorization') or {}
                speech_ver = int(prev_speech.get('version') or 0) + 1
                custom_hotwords = speech_settings.speech.cloud_hotwords_for_scope(cloud_provider, speech_kind)
                vocab_dest = self._cloud_vocabulary_destination_for_scope(
                    speech_settings, cloud_provider, speech_kind, custom_hotwords,
                )
                target_ep_id = current_active_epoch if speech_kind == 'live' else None

                speech_scope = {
                    'state': 'authorized',
                    'provider': cloud_provider,
                    'kind': speech_kind,
                    'destination': destination,
                    'sources': auth_sources,
                    'custom_hotwords': custom_hotwords,
                    'settings_revision': speech_settings.revision,
                    'vocabulary_destination': vocab_dest,
                    'version': speech_ver,
                    'authorization_generation': auth_gen,
                    'authorized_at': now,
                    'updated_at': now,
                    'actor_id': principal['id'],
                }
                if speech_kind == 'live' and source_rev is not None:
                    speech_scope['source_revision'] = source_rev
                if speech_kind == 'file':
                    existing_digest = (
                        (meeting.get('audio_import') or {}).get('audio_digest')
                        or prev_speech.get('audio_digest')
                    )
                    if existing_digest:
                        speech_scope['audio_digest'] = existing_digest
                meeting['speech_authorization'] = speech_scope
                self._event(db, meeting, 'speech.authorization', speech_scope)

                if isinstance(active_ep, dict):
                    active_ep.update(
                        provider=cloud_provider,
                        authorization_version=speech_ver,
                        destination=destination,
                        settings_revision=speech_settings.revision,
                        lease_until=0,
                    )
                    if source_rev is not None:
                        active_ep['source_revision'] = source_rev
                    active_ep.pop('revoked_by_local_only', None)
                    active_ep.pop('local_only_generation', None)
                    active_ep.pop('fallback_provider', None)
                    tx_map = meeting.setdefault('transcription', {})
                    for src in auth_sources:
                        src_state = tx_map.setdefault(src, {})
                        src_state.update(
                            capture_epoch=target_ep_id,
                            provider=cloud_provider,
                            status='connecting',
                            code=None,
                            detail='已恢复云端音频授权，正在重新连接云端语音转写服务。',
                            updated_at=now,
                        )
                elif speech_kind == 'file' and isinstance(meeting.get('audio_import'), dict):
                    imp = meeting['audio_import']
                    if imp.get('state') in {'processing', 'failed', 'cancelled', 'interrupted'}:
                        imp.update(
                            provider=cloud_provider,
                            authorization_version=speech_ver,
                            destination=destination,
                            settings_revision=speech_settings.revision,
                            lease_until=0,
                        )
                        imp.pop('revoked_by_local_only', None)
                        imp.pop('local_only_generation', None)

            # Monotonic resume_gen: strictly increments on every resume, never resets on re-entering local_only.
            next_resume_gen = int(info.get('resume_gen') or 0) + 1
            text_gen = next_resume_gen if resume_text_model else 0
            cloud_gen = next_resume_gen if resume_cloud_audio else 0

            ranges = info.get('restricted_seq_ranges') or []
            if ranges and ranges[-1][1] is None:
                ranges[-1][1] = int(meeting.get('seq', 0))

            perms = {
                'model': bool(resume_text_model),
                'search': False,
                'auto_search': False,
                'auto_summary': bool(resume_text_model) and 'post_minutes' not in meeting,
                'authorization_generation': auth_gen,
                'updated_at': now,
                'actor_id': principal['id'],
            }
            if resume_text_model and resolved_recipient_id:
                perms['model_recipient'] = resolved_recipient_id
                perms['model_granted_at'] = now
                if meeting.get('data_scope') == 'synthetic':
                    perms['example_consent_version'] = 1
            meeting['permissions'] = perms

            # M33 + R4-M1: Advance unread cursors and reset sendable sets to [] so zero
            # restricted or prior-generation segments are ever auto-backfilled!
            meeting['coordinator_cursor'] = int(meeting.get('semantic_seq', 0))
            meeting['refiner_cursor'] = int(meeting.get('seq', 0))
            meeting['coordinator_state'] = 'idle'
            meeting['coordinator_error'] = None
            meeting['coordinator_continuations'] = 0
            meeting.pop('coordinator_retry', None)

            src_key = f"{meeting['project_id']}:{mid}"
            if resume_text_model:
                self.store._put(db, 'wb_business_memory_source', src_key, {
                    'excluded': False,
                    'reopen_id': uuid4().hex,
                    'reason': 'local_only_restricted_segments',
                })
            else:
                self.store._put(db, 'wb_business_memory_source', src_key, {
                    'excluded': True,
                    'recipient_id': '',
                    'permission': None,
                    'reason': 'local_only_text_not_resumed',
                })
            self._invalidate_business_memory_caches_in_tx(db, meeting['project_id'])

            if resume_text_model and resume_cloud_audio:
                summary = '已按确认恢复文字模型与云端音频转写，仅本机及历史代次受限片段未补发。'
            elif resume_cloud_audio:
                summary = '已仅恢复云端音频转写，文字模型保持关闭，仅本机及历史代次受限片段未补发。'
            else:
                summary = '已仅恢复文字模型，音频继续保持本机处理，仅本机及历史代次受限片段未补发。'

            info.update(
                active=False,
                state='restored_external',
                authorization_generation=auth_gen,
                restored_at=now,
                has_resumed_from_local_only=True,
                resume_gen=next_resume_gen,
                text_model_resume_gen=text_gen,
                cloud_audio_resume_gen=cloud_gen,
                text_model_resumed=bool(resume_text_model),
                cloud_audio_resumed=bool(resume_cloud_audio),
                channels_enabled={
                    'text_model': bool(resume_text_model),
                    'cloud_audio': bool(resume_cloud_audio),
                    'search': False,
                },
                text_model_sendable_segment_ids=[],
                cloud_audio_sendable_segment_ids=[],
                resume_floor_seq=int(meeting.get('seq', 0)),
                last_restored_outbound_summary=summary,
                actor_id=principal['id'],
            )
            self._event(db, meeting, 'meeting.local_only_resumed', {
                'authorization_generation': auth_gen,
                'resume_gen': next_resume_gen,
                'text_model_resume_gen': text_gen,
                'cloud_audio_resume_gen': cloud_gen,
                'resume_text_model': bool(resume_text_model),
                'resume_cloud_audio': bool(resume_cloud_audio),
                'restricted_segment_count': len(info.get('restricted_segment_ids') or ()),
            })
            self._save(db, meeting)
            return self._public_local_only_status(meeting, 'owner')

    def get_channel_post_resume_segments(self, principal, mid: str, channel: str) -> list[dict]:
        """Return durable final segments sendable under the current per-channel `resume_gen` (Codex R4-M1)."""
        require(channel in {'text_model', 'cloud_audio'}, '不支持的通道类型', 400)
        with self.store.read_transaction() as db:
            meeting = self._meeting(db, principal, mid)
            self.store._acl(db, principal, meeting['project_id'], {'owner', 'agent'})
            info = meeting.get('local_only')
            if not isinstance(info, dict) or info.get('active') or not info.get('has_resumed_from_local_only'):
                return []
            is_text = (channel == 'text_model')
            active_gen = int(info.get('text_model_resume_gen' if is_text else 'cloud_audio_resume_gen') or 0)
            enabled = bool(info.get('text_model_resumed' if is_text else 'cloud_audio_resumed'))
            if not enabled or active_gen <= 0:
                return []
            allow_key = 'allowed_for_text_model' if is_text else 'allowed_for_cloud_audio'
            restricted_ids = set(info.get('restricted_segment_ids') or ())
            rows = db.execute(
                """SELECT data FROM records
                   WHERE kind='wb_segment' AND id>=? AND id<?
                   ORDER BY json_extract(data,'$.event_seq') ASC""",
                (mid + ':', mid + ';'),
            ).fetchall()
            matched = []
            for (raw,) in rows:
                seg = json.loads(raw)
                if seg.get('type') != 'transcript.final':
                    continue
                sid = seg.get('segment_id') or seg.get('id')
                if seg.get('local_only_restricted') or (sid and sid in restricted_ids):
                    continue
                if (
                    seg.get('created_after_resume') is True
                    and int(seg.get('resume_gen') or 0) == active_gen
                    and seg.get(allow_key) is True
                ):
                    matched.append(seg)
            return matched

    def authorize_local_only_post_meeting_scope(self, principal, mid: str, *, allow_restricted_segments: bool, model_recipient: str):
        """Explicit post-meeting owner consent to process segments recorded during a local-only window (§9.3.4)."""
        ask = getattr(self, 'meeting_ask', None)
        with self._local_only_write_lock(), self.store.transaction() as db:
            meeting = self._meeting(db, principal, mid, True)
            self.store._acl(db, principal, meeting['project_id'], {'owner'})
            require(meeting['state'] == 'ended', '请在会议结束后再明确选择仅本机受限片段的处理范围', 409)
            require(not self._is_meeting_local_only_active(meeting), '请先恢复本场外部处理并核验接收方', 409)
            recipient = ask._recipient(db, allow_write=False) if ask is not None else None
            require(recipient and recipient.get('recipient_id') == model_recipient
                    and (meeting.get('permissions') or {}).get('model')
                    and (meeting.get('permissions') or {}).get('model_recipient') == model_recipient,
                    '模型接收方未匹配或未获确认，请重新核对接收方', 409)
            info = meeting.get('local_only')
            require(isinstance(info, dict), '本场没有仅本机受限片段记录', 409)
            info['allow_post_meeting_restricted_segments'] = bool(allow_restricted_segments)
            info['post_meeting_scope_updated_at'] = time.time()
            meeting['authorization_generation'] = int(meeting.get('authorization_generation', 0)) + 1
            self._event(db, meeting, 'meeting.local_only_post_scope', {
                'allow_restricted_segments': bool(allow_restricted_segments),
                'authorization_generation': meeting['authorization_generation'],
            })
            self._save(db, meeting)
            return self._public_local_only_status(meeting, 'owner')

    def __init_subclass__(cls, **kwargs):
        super().__init_subclass__(**kwargs)
        if getattr(cls, '_local_only_fences_installed', False):
            return
        cls._local_only_fences_installed = True

        if 'meeting_model_allowed' in cls.__dict__:
            orig_model_allowed = cls.__dict__['meeting_model_allowed']

            @functools.wraps(orig_model_allowed)
            def _guarded_model_allowed(self, db, meeting, claimed=None, *, _recipient_cache=None):
                if self._is_meeting_local_only_active(meeting):
                    return False
                if claimed is not None:
                    if self._is_meeting_local_only_active(claimed):
                        return False
                    if int(meeting.get('authorization_generation', 0)) != int(claimed.get('authorization_generation', 0)):
                        return False
                return orig_model_allowed(self, db, meeting, claimed, _recipient_cache=_recipient_cache)

            cls.meeting_model_allowed = _guarded_model_allowed

        if 'meeting_search_allowed' in cls.__dict__:
            orig_search_allowed = cls.__dict__['meeting_search_allowed']

            @functools.wraps(orig_search_allowed)
            def _guarded_search_allowed(self, db, meeting, claimed=None, *, _recipient_cache=None):
                if self._is_meeting_local_only_active(meeting):
                    return False
                if claimed is not None:
                    if self._is_meeting_local_only_active(claimed):
                        return False
                    if int(meeting.get('authorization_generation', 0)) != int(claimed.get('authorization_generation', 0)):
                        return False
                return orig_search_allowed(self, db, meeting, claimed, _recipient_cache=_recipient_cache)

            cls.meeting_search_allowed = _guarded_search_allowed

        if 'blocked_reason' in cls.__dict__:
            orig_blocked_reason = cls.__dict__['blocked_reason']

            @functools.wraps(orig_blocked_reason)
            def _guarded_blocked_reason(self, meeting, question=None, *, db=None, _recipient_cache=None):
                if self._is_meeting_local_only_active(meeting):
                    return '本场已切换为仅本机，外部模型与联网搜索已停用'
                if question and self._has_unapproved_local_only_segments(meeting):
                    if any(self._is_local_only_restricted_segment(meeting, ref) for ref in (question.get('source_refs') or ())):
                        return '该问题引用了仅本机期间的受限片段，须另行明确选择外发范围'
                return orig_blocked_reason(self, meeting, question, db=db, _recipient_cache=_recipient_cache)

            cls.blocked_reason = _guarded_blocked_reason

        if 'permissions' in cls.__dict__:
            orig_permissions = cls.__dict__['permissions']

            @functools.wraps(orig_permissions)
            def _guarded_permissions(self, principal, mid, value, *, require_recipient=False, audio_digest=None):
                enabling_external = bool(value.model or value.search or value.auto_search or value.auto_summary)
                # B3a & B3b: Execute local_only verification, recipient enforcement, and permission update
                # inside ONE single serial lock + ONE single BEGIN IMMEDIATE write transaction (zero TOCTOU).
                with self._local_only_write_lock(), self.store.transaction() as db:
                    m = self._meeting(db, principal, mid, True)
                    self.store._acl(db, principal, m['project_id'], {'owner'})
                    require(m['state'] in {'active', 'ended'}, '会议数据已清理，无法查证', 409)
                    if audio_digest:
                        self._check_audio_import(db, m['project_id'], audio_digest, target=m)
                    require(
                        m.get('mode') != 'demo' or not enabling_external,
                        '内置演示不启用联网服务，请新建会议使用查证',
                        409,
                    )
                    self._validate_permissions(value)

                    info = m.get('local_only') if isinstance(m.get('local_only'), dict) else None
                    was_local_only_active = self._is_meeting_local_only_active(m)

                    # B3b: If the meeting resumed ONLY cloud audio (`has_resumed_from_local_only` & `not text_model_resumed`),
                    # block enabling text model / search via `/permissions` so `permissions.model` and `text_model_resumed`
                    # can never split; owner must go through explicit `POST /local-only/resume` (`resume_local_only`).
                    if (
                        not was_local_only_active
                        and info is not None
                        and info.get('has_resumed_from_local_only') is True
                        and not info.get('text_model_resumed')
                        and enabling_external
                    ):
                        require(
                            False,
                            '本场仅恢复了云端音频通道，文字模型仍受仅本机保护；请通过恢复外部处理入口显式确认恢复文字通道',
                            409,
                        )

                    if was_local_only_active and enabling_external:
                        # §9.3(4): Restoring external processing after local_only requires explicit recipient verification.
                        require(
                            (not value.model or bool(value.model_recipient))
                            and (not value.search or bool(value.search_recipient)),
                            '从仅本机恢复外部处理时，必须重新核验并确认当前接收方',
                            409,
                        )
                        require_recipient = True

                    now = time.time()
                    previous = m.get('permissions') or {}
                    valid_previous_format = has_consent_receipt(m)
                    dumped = value.model_dump()
                    if dumped.get('auto_summary') is None:
                        dumped['auto_summary'] = bool(value.model)
                    prev_auto_summary = (
                        bool(previous.get('model'))
                        if previous.get('auto_summary') is None
                        else bool(previous.get('auto_summary'))
                    )
                    m['permissions'] = {**dumped, 'updated_at': now, 'actor_id': principal['id']}
                    self._bind_model(db, m, value, require_recipient)
                    self._bind_search(db, m, value, require_recipient)
                    new_search = m['permissions'].get('search_recipient')
                    changed_search = bool(
                        previous.get('search_recipient') != new_search
                        or previous.get('search') != value.search
                        or (new_search and not previous.get('search_grant_id'))
                    )
                    if new_search and not changed_search and previous.get('search_grant_id'):
                        m['permissions']['search_grant_id'] = previous['search_grant_id']
                    changed = previous.get('model') and (
                        not valid_previous_format
                        or not value.model
                        or previous.get('model_recipient') != m['permissions'].get('model_recipient')
                    )
                    if not was_local_only_active and previous.get('model') and previous.get('updated_at') and not changed:
                        if (
                            not changed_search
                            and prev_auto_summary == dumped['auto_summary']
                            and all(previous.get(key) == flag for key, flag in dumped.items() if key != 'auto_summary')
                        ):
                            m['permissions'] = previous
                            return m
                        m['permissions']['model_granted_at'] = previous.get('model_granted_at', previous.get('updated_at'))
                    if changed:
                        if 'post_minutes' in m:
                            m['post_minutes']['enabled'] = False
                        if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='wb_minutes_page'").fetchone():
                            db.execute("DELETE FROM wb_minutes_page WHERE project=? AND mid=?", (m['project_id'], mid))
                        self._stop_pending_summary(db, m)
                        self._stop_pending_claim_audit(db, m)
                        for task in self._detection_tasks(db, mid):
                            if task['state'] in {'pending', 'running'}:
                                task.update(state='needs_review', lease=None, updated_at=now)
                                self.store._put(db, 'wb_detection_task', task['id'], task)
                    for q in self._items(db, 'wb_question', mid):
                        automatic_query_revoked = not value.auto_search and q.get('public_query_origin') == 'model'
                        if automatic_query_revoked:
                            q.update(public_query='', public_query_origin='')
                        if (
                            (q['state'] == 'running' and (
                                not value.model
                                or automatic_query_revoked
                                or ((not value.search or changed_search) and (
                                    q.get('web_search_requested')
                                    or not (needs_internal_records(q) or is_grounded_explanation(q))
                                ))
                            ))
                            or (changed and q['state'] in {'running', 'queued', 'backlog', 'candidate', 'waiting_dependency'})
                        ):
                            self._apply_ephemeral_question(q)
                            self._clear_ephemeral_question(q['id'], mid)
                            q.update(
                                state='paused',
                                generation=q['generation'] + 1,
                                stage='本场联网授权已变更，请确认后重试',
                                updated_at=now,
                            )
                        self.store._put(db, 'wb_question', q['id'], q)
                    m.update(generation=m['generation'] + 1, coordinator_error=None, coordinator_continuations=0)
                    m['coordinator_state'] = 'pending' if m['semantic_seq'] > m['coordinator_cursor'] else 'idle'
                    from live.meeting_archive import runtime_identity
                    perm_event = value.model_dump(exclude_none=True)
                    if os.environ.get('VERA_DISABLE_SUMMARY_DIAGNOSTICS') != '1':
                        perm_event['phase'] = 'permissions_updated'
                        perm_event['runtime'] = runtime_identity(include_backend=True)
                    self._event(db, m, 'meeting.permissions', perm_event)
                    old_model = (previous.get('model'), previous.get('model_recipient'))
                    new_model = (m['permissions'].get('model'), m['permissions'].get('model_recipient'))
                    if old_model == new_model and previous.get('updated_at') is not None:
                        m['permissions']['memory_source_version'] = previous.get('memory_source_version', previous['updated_at'])

                    if was_local_only_active and enabling_external:
                        if info is None:
                            info = m.setdefault('local_only', {})
                        auth_gen = int(m.get('authorization_generation', 0)) + 1
                        m['authorization_generation'] = auth_gen
                        m['permissions']['authorization_generation'] = auth_gen
                        m['permissions'].pop('local_only', None)
                        if value.model:
                            m['permissions']['model_granted_at'] = now
                        next_resume_gen = int(info.get('resume_gen') or 0) + 1
                        text_gen = next_resume_gen if bool(value.model) else 0
                        ranges = info.get('restricted_seq_ranges') or []
                        if ranges and ranges[-1][1] is None:
                            ranges[-1][1] = int(m.get('seq', 0))
                        info.update(
                            active=False,
                            state='restored_external',
                            authorization_generation=auth_gen,
                            restored_at=now,
                            has_resumed_from_local_only=True,
                            resume_gen=next_resume_gen,
                            text_model_resume_gen=text_gen,
                            cloud_audio_resume_gen=0,
                            text_model_resumed=bool(value.model),
                            cloud_audio_resumed=False,
                            channels_enabled={
                                'text_model': bool(value.model),
                                'cloud_audio': False,
                                'search': bool(value.search),
                            },
                            text_model_sendable_segment_ids=[],
                            cloud_audio_sendable_segment_ids=[],
                            resume_floor_seq=int(m.get('seq', 0)),
                            last_restored_outbound_summary='已恢复文字处理通道，云端音频保持关闭，仅本机受限片段未补发。',
                        )
                        # M33: Never auto-backfill speech or backlog from before/during local_only!
                        m['coordinator_cursor'] = int(m.get('semantic_seq', 0))
                        m['refiner_cursor'] = int(m.get('seq', 0))
                        m['coordinator_state'] = 'idle'
                        m['coordinator_error'] = None
                        m['coordinator_continuations'] = 0
                        m.pop('coordinator_retry', None)
                        src_key = f"{m['project_id']}:{mid}"
                        self.store._put(db, 'wb_business_memory_source', src_key, {
                            'excluded': False,
                            'reopen_id': uuid4().hex,
                            'reason': 'local_only_restricted_segments',
                        })
                        self._invalidate_business_memory_caches_in_tx(db, m['project_id'])
                        self._event(db, m, 'meeting.local_only_restored', {
                            'authorization_generation': auth_gen,
                            'restricted_segment_count': len(info.get('restricted_segment_ids') or ()),
                        })
                    elif was_local_only_active and not enabling_external:
                        m['permissions']['local_only'] = True
                        m['permissions']['authorization_generation'] = int(m.get('authorization_generation', 1))
                        m['coordinator_cursor'] = int(m.get('semantic_seq', 0))
                        m['refiner_cursor'] = int(m.get('seq', 0))
                        m['coordinator_state'] = 'idle'
                    elif info is not None and info.get('has_resumed_from_local_only') is True and not value.model:
                        # Owner turned text model back off via /permissions after resuming; reflect in channels_enabled.
                        info['text_model_resumed'] = False
                        info['text_model_resume_gen'] = 0
                        info['text_model_sendable_segment_ids'] = []
                        ch = dict(info.get('channels_enabled') or {})
                        ch['text_model'] = False
                        ch['search'] = False
                        info['channels_enabled'] = ch

                    self._save(db, m)
                    if old_model != new_model and not was_local_only_active:
                        self.business_memory.invalidate_source(db, m)
                self._notify_work('learning')
                return m

            cls.permissions = _guarded_permissions

        if '_audio_item_in_tx' in cls.__dict__:
            orig_audio_item = cls.__dict__['_audio_item_in_tx']

            @functools.wraps(orig_audio_item)
            def _guarded_audio_item_in_tx(self, db, principal, mid, value, *, m, pending_interims, manual=False, event_id=''):
                if not self._is_meeting_local_only_active(m):
                    info = m.get('local_only')
                    if not (isinstance(info, dict) and info.get('has_resumed_from_local_only') is True):
                        return orig_audio_item(
                            self, db, principal, mid, value, m=m, pending_interims=pending_interims,
                            manual=manual, event_id=event_id,
                        )
                    # Post-resume segment generation stamping (Codex R4-M1 + M33):
                    # Preserve older segments' generation metadata on revision so prior-gen or
                    # local_only segments never upgrade into the current resume_gen.
                    sid = (
                        f"{value.capture_epoch}:{value.stream_id}:{value.segment_id}"
                        if value.type.startswith('transcript.') and value.segment_id
                        else None
                    )
                    seg_key = f"{mid}:{sid}" if sid else None
                    prior_seg = None
                    if seg_key:
                        prior_row = db.execute(
                            "SELECT data FROM records WHERE kind='wb_segment' AND id=?",
                            (seg_key,),
                        ).fetchone()
                        if prior_row:
                            prior_seg = json.loads(prior_row[0])
                        elif sid in pending_interims and isinstance(pending_interims[sid], dict):
                            prior_seg = dict(pending_interims[sid])

                    was_coord_caught_up = int(m.get('coordinator_cursor', 0)) >= int(m.get('semantic_seq', 0))
                    was_refiner_caught_up = int(m.get('refiner_cursor', 0)) >= int(m.get('seq', 0))

                    event, effects = orig_audio_item(
                        self, db, principal, mid, value, m=m, pending_interims=pending_interims,
                        manual=manual, event_id=event_id,
                    )
                    if sid and value.type.startswith('transcript.') and value.type != 'transcript.retracted':
                        cur_gen = int(info.get('resume_gen') or 0)
                        text_gen = int(info.get('text_model_resume_gen') or 0)
                        cloud_gen = int(info.get('cloud_audio_resume_gen') or 0)
                        # B3c: ANY pre-existing segment (`prior_seg is not None`, including segments spoken BEFORE
                        # entering `local_only` that lack `local_only_restricted` / `resume_gen` keys!) MUST retain
                        # its pre-resume origin and NEVER upgrade into `created_after_resume=True` on revision!
                        if prior_seg is not None:
                            stamp = {
                                'local_only_restricted': bool(
                                    prior_seg.get('local_only_restricted')
                                    or sid in set(info.get('restricted_segment_ids') or ())
                                ),
                                'created_after_resume': bool(prior_seg.get('created_after_resume', False)),
                                'resume_gen': int(prior_seg.get('resume_gen') or 0),
                                'allowed_for_text_model': bool(prior_seg.get('allowed_for_text_model', False)),
                                'allowed_for_cloud_audio': bool(prior_seg.get('allowed_for_cloud_audio', False)),
                            }
                        else:
                            # B2 Fail-Closed Provenance Check:
                            # Interactive manual utterances (`manual=True`) occur synchronously at submission time.
                            # Native audio events (`manual=False`) may arrive late out of CaptureEventOutbox after resume;
                            # require BOTH capture-time `authorization_generation >= resumed_auth_gen` AND capture interval
                            # `[capture_started_at, capture_ended_at]` strictly `>= restored_at` (plus `occurred_at` not
                            # predating `floor(restored_at)`). Missing or earlier generation/timestamp defaults fail-closed
                            # to restricted isolation!
                            resumed_auth_gen = int(info.get('authorization_generation') or m.get('authorization_generation') or 1)
                            current_auth_gen = int(m.get('authorization_generation') or resumed_auth_gen)
                            restored_at = float(info.get('restored_at') or 0.0)
                            proven_post_resume = False
                            if manual:
                                proven_post_resume = cur_gen > 0
                            else:
                                ev_auth_gen = getattr(value, 'authorization_generation', None)
                                cap_start = getattr(value, 'capture_started_at', None)
                                cap_end = getattr(value, 'capture_ended_at', None)
                                occ_ok = True
                                raw_occ = getattr(value, 'occurred_at', None)
                                if isinstance(raw_occ, str) and raw_occ.strip() and restored_at > 0:
                                    try:
                                        norm_occ = raw_occ[:-1] + '+00:00' if raw_occ.endswith(('Z', 'z')) else raw_occ
                                        occ_dt = datetime.fromisoformat(norm_occ)
                                        if occ_dt.tzinfo is None:
                                            occ_dt = occ_dt.replace(tzinfo=timezone.utc)
                                        # ISO8601 UTC strings from AudioEvent have whole-second floor precision.
                                        if occ_dt.timestamp() < math.floor(restored_at):
                                            occ_ok = False
                                    except ValueError:
                                        occ_ok = False
                                if (
                                    cur_gen > 0
                                    and ev_auth_gen is not None
                                    and int(ev_auth_gen) == current_auth_gen
                                    and current_auth_gen >= resumed_auth_gen
                                    and cap_start is not None
                                    and cap_end is not None
                                    and float(cap_end) >= float(cap_start) >= restored_at
                                    and occ_ok
                                ):
                                    proven_post_resume = True

                            if not proven_post_resume:
                                r_sids = info.setdefault('restricted_segment_ids', [])
                                if sid not in r_sids:
                                    r_sids.append(sid)
                                stamp = {
                                    'local_only_restricted': True,
                                    'created_after_resume': False,
                                    'resume_gen': 0,
                                    'allowed_for_text_model': False,
                                    'allowed_for_cloud_audio': False,
                                }
                            else:
                                allow_text = bool(
                                    cur_gen > 0
                                    and text_gen == cur_gen
                                    and info.get('text_model_resumed') is True
                                )
                                allow_cloud = bool(
                                    cur_gen > 0
                                    and cloud_gen == cur_gen
                                    and info.get('cloud_audio_resumed') is True
                                )
                                stamp = {
                                    'local_only_restricted': False,
                                    'created_after_resume': cur_gen > 0,
                                    'resume_gen': cur_gen,
                                    'allowed_for_text_model': allow_text,
                                    'allowed_for_cloud_audio': allow_cloud,
                                }
                        if sid in pending_interims and isinstance(pending_interims[sid], dict):
                            pending_interims[sid].update(stamp)
                        seg_row = db.execute(
                            "SELECT data FROM records WHERE kind='wb_segment' AND id=?",
                            (seg_key,),
                        ).fetchone()
                        if seg_row:
                            seg_data = json.loads(seg_row[0])
                            seg_data.update(stamp)
                            self.store._put(db, 'wb_segment', seg_key, seg_data)
                        if (
                            not stamp['local_only_restricted']
                            and stamp['created_after_resume']
                            and stamp['resume_gen'] == cur_gen
                        ):
                            if stamp['allowed_for_text_model']:
                                t_list = info.setdefault('text_model_sendable_segment_ids', [])
                                if sid not in t_list:
                                    t_list.append(sid)
                            if stamp['allowed_for_cloud_audio']:
                                c_list = info.setdefault('cloud_audio_sendable_segment_ids', [])
                                if sid not in c_list:
                                    c_list.append(sid)
                            effects['meeting_dirty'] = True
                        if not (
                            not stamp['local_only_restricted']
                            and stamp['created_after_resume']
                            and stamp['resume_gen'] == text_gen
                            and text_gen > 0
                            and stamp['allowed_for_text_model']
                        ):
                            # Text model was not enabled for this segment's generation; advance unread text cursors
                            # if no current-gen text-model segments remain unread.
                            if not info.get('text_model_resumed') or text_gen <= 0 or was_coord_caught_up:
                                m['coordinator_cursor'] = int(m.get('semantic_seq', 0))
                                m['coordinator_state'] = 'idle'
                                effects['meeting_dirty'] = True
                            if not info.get('text_model_resumed') or text_gen <= 0 or was_refiner_caught_up:
                                m['refiner_cursor'] = int(m.get('seq', 0))
                                effects['meeting_dirty'] = True
                    return event, effects
                # M32 / §9.3(3): Drop late cloud ASR transcript results without writing to SQLite or triggering steps.
                if not manual and value.type in {'transcript.final', 'transcript.interim'}:
                    is_cloud_provider = value.provider in CLOUD_SPEECH_PROVIDERS
                    if not is_cloud_provider and value.provider not in LOCAL_SPEECH_PROVIDERS:
                        if value.source == 'file':
                            is_cloud_provider = (m.get('audio_import') or {}).get('provider') in CLOUD_SPEECH_PROVIDERS
                        else:
                            ep = (m.get('capture_epochs') or {}).get(value.capture_epoch) or {}
                            is_cloud_provider = ep.get('provider') in CLOUD_SPEECH_PROVIDERS
                    if is_cloud_provider:
                        return ({
                            'type': value.type,
                            'accepted': False,
                            'dropped': 'local_only_late_cloud_result',
                            'meeting_id': mid,
                            'source_event_id': f"audio:{value.capture_epoch}:{value.stream_id}:{value.seq}",
                        }, {
                            'is_pure_interim': False,
                            'refresh_index': False,
                            'archive_meeting': False,
                            'notify_work': None,
                            'ephemeral_level': None,
                            'meeting_dirty': False,
                        })

                event, effects = orig_audio_item(
                    self, db, principal, mid, value, m=m, pending_interims=pending_interims,
                    manual=manual, event_id=event_id,
                )
                # M33: Permanently mark segments produced/revised during local_only so they are never auto-backfilled.
                if value.type.startswith('transcript.') and value.type != 'transcript.retracted':
                    sid = f"{value.capture_epoch}:{value.stream_id}:{value.segment_id}"
                    info = m.setdefault('local_only', {'active': True, 'state': 'stopping_external', 'verified': False})
                    r_sids = info.setdefault('restricted_segment_ids', [])
                    if sid not in r_sids:
                        r_sids.append(sid)
                    ranges = info.setdefault('restricted_seq_ranges', [])
                    cur_seq = int(m.get('seq', 0))
                    if not ranges or ranges[-1][1] is not None:
                        ranges.append([cur_seq, None])
                    if sid in pending_interims and isinstance(pending_interims[sid], dict):
                        pending_interims[sid].update(
                            local_only_restricted=True,
                            created_after_resume=False,
                            resume_gen=0,
                            allowed_for_text_model=False,
                            allowed_for_cloud_audio=False,
                        )
                    seg_key = f"{mid}:{sid}"
                    seg_row = db.execute("SELECT data FROM records WHERE kind='wb_segment' AND id=?", (seg_key,)).fetchone()
                    if seg_row:
                        seg_data = json.loads(seg_row[0])
                        seg_data.update(
                            local_only_restricted=True,
                            created_after_resume=False,
                            resume_gen=0,
                            allowed_for_text_model=False,
                            allowed_for_cloud_audio=False,
                        )
                        self.store._put(db, 'wb_segment', seg_key, seg_data)
                    m['coordinator_cursor'] = int(m.get('semantic_seq', 0))
                    m['refiner_cursor'] = int(m.get('seq', 0))
                    m['coordinator_state'] = 'idle'
                    effects['meeting_dirty'] = True
                return event, effects

            cls._audio_item_in_tx = _guarded_audio_item_in_tx

        if 'coordinator_work' in cls.__dict__:
            orig_coord_work = cls.__dict__['coordinator_work']

            @functools.wraps(orig_coord_work)
            def _guarded_coordinator_work(self, principal, lane=None):
                work = orig_coord_work(self, principal, lane=lane)
                if not work or not self._has_unapproved_local_only_segments(work.get('meeting')):
                    return work
                m = work['meeting']
                allowed_segs = [s for s in work.get('segments', ()) if not self._is_local_only_restricted_segment(m, s)]
                cursor_seq = int(m.get('coordinator_cursor', 0))
                has_allowed_unread = any(int(s.get('event_seq', 0)) > cursor_seq for s in allowed_segs)
                if not has_allowed_unread:
                    with self.store.transaction() as db:
                        fresh = self._meeting(db, principal, m['id'], True)
                        next_cur = max(int(fresh.get('coordinator_cursor', 0)), int(work.get('cursor', 0)))
                        fresh['coordinator_cursor'] = next_cur
                        fresh['coordinator_state'] = 'pending' if int(fresh.get('semantic_seq', 0)) > next_cur else 'idle'
                        self._save(db, fresh)
                    return None
                return {**work, 'segments': allowed_segs}

            cls.coordinator_work = _guarded_coordinator_work

        if 'refiner_work' in cls.__dict__:
            orig_refiner_work = cls.__dict__['refiner_work']

            @functools.wraps(orig_refiner_work)
            def _guarded_refiner_work(self, principal):
                work = orig_refiner_work(self, principal)
                if not work or not self._has_unapproved_local_only_segments(work.get('meeting')):
                    return work
                m = work['meeting']
                allowed = [s for s in work.get('segments', ()) if not self._is_local_only_restricted_segment(m, s)]
                if 'context' in work and isinstance(work['context'], list):
                    work = {**work, 'context': [s for s in work['context'] if not self._is_local_only_restricted_segment(m, s)]}
                if not allowed:
                    with self.store.transaction() as db:
                        fresh = self._meeting(db, principal, m['id'], True)
                        fresh['refiner_cursor'] = max(int(fresh.get('refiner_cursor', 0)), int(work.get('cursor', 0)))
                        self._save(db, fresh)
                    return None
                return {**work, 'segments': allowed}

            cls.refiner_work = _guarded_refiner_work

        if '_claim_window_segments' in cls.__dict__:
            orig_claim_window = cls.__dict__['_claim_window_segments']

            @functools.wraps(orig_claim_window)
            def _guarded_claim_window(self, db, m, refs):
                segs = orig_claim_window(self, db, m, refs)
                if not self._has_unapproved_local_only_segments(m):
                    return segs
                return [s for s in segs if not self._is_local_only_restricted_segment(m, s)]

            cls._claim_window_segments = _guarded_claim_window

        if 'claim' in cls.__dict__:
            orig_claim = cls.__dict__['claim']

            @functools.wraps(orig_claim)
            def _guarded_claim(self, principal):
                work = orig_claim(self, principal)
                if not work or not self._has_unapproved_local_only_segments(work.get('meeting')):
                    return work
                m = work['meeting']
                q = dict(work['question'])
                q['discussion_context'] = [
                    ref for ref in q.get('discussion_context', ())
                    if not self._is_local_only_restricted_segment(m, ref)
                ]
                q['related_context'] = [
                    ref for ref in q.get('related_context', ())
                    if not self._is_local_only_restricted_segment(m, ref)
                ]
                return {**work, 'question': q}

            cls.claim = _guarded_claim

        orig_retry_det = getattr(cls, 'retry_detection_task', None)
        if callable(orig_retry_det):
            @functools.wraps(orig_retry_det)
            def _guarded_retry_detection_task(self, principal, mid, tid):
                with self.store.read_transaction() as db:
                    m = self._meeting(db, principal, mid)
                    require(not self._is_meeting_local_only_active(m), '本场处于仅本机模式，无法发起外部补充识别', 409)
                    if self._has_unapproved_local_only_segments(m):
                        task = self.store._get(db, 'wb_detection_task', tid)
                        require(
                            not any(self._is_local_only_restricted_segment(m, ref) for ref in (task.get('source_refs') or ())),
                            '该识别项包含仅本机或历史代次受限片段，须另行明确选择外发范围',
                            409,
                        )
                res = orig_retry_det(self, principal, mid, tid)
                with self.store.transaction() as db:
                    m = self._meeting(db, principal, mid)
                    if self._has_unapproved_local_only_segments(m):
                        task = self.store._get(db, 'wb_detection_task', tid)
                        filtered = [
                            r for r in (task.get('context_refs') or ())
                            if not self._is_local_only_restricted_segment(m, r)
                        ]
                        if len(filtered) != len(task.get('context_refs') or ()):
                            task['context_refs'] = filtered
                            self.store._put(db, 'wb_detection_task', tid, task)
                return res

            cls.retry_detection_task = _guarded_retry_detection_task

        orig_control = cls.__dict__.get('control')
        if callable(orig_control):
            @functools.wraps(orig_control)
            def _guarded_control(self, principal, mid, action, *args, **kwargs):
                res = orig_control(self, principal, mid, action, *args, **kwargs)
                if action == 'end':
                    reprojected = None
                    with self.store.transaction() as db:
                        m = self._meeting(db, principal, mid, True)
                        actor = self.store._acl(db, principal, m['project_id'], {'owner', 'member', 'agent'})
                        if self._is_meeting_local_only_active(m) or self._has_unapproved_local_only_segments(m):
                            dirty = False
                            summary = m.get('summary') or {}
                            if (summary.get('state') in {'pending', 'running'}
                                    and not (summary.get('draft_grant') and self._grant_current(db, m))):
                                self._stop_pending_summary(db, m)
                                dirty = True
                            if (m.get('claim_audit') or {}).get('state') in {'pending', 'running'}:
                                self._stop_pending_claim_audit(db, m)
                                dirty = True
                            if hasattr(self, 'business_memory'):
                                self.business_memory._cancel(db, m['project_id'], mid)
                            if dirty:
                                self._save(db, m)
                                reprojected = self._prepare_meeting_for_snapshot(db, m, actor)
                    if reprojected is not None and isinstance(res, dict) and 'id' in res:
                        res = reprojected
                return res

            cls.control = _guarded_control

        orig_summary_work = getattr(cls, 'summary_work', None)
        if callable(orig_summary_work):
            @functools.wraps(orig_summary_work)
            def _guarded_summary_work(self, principal):
                work = orig_summary_work(self, principal)
                if not work:
                    return None
                m = work.get('meeting') or {}
                if work.get('draft_only') and m.get('summary', {}).get('draft_grant'):
                    # The archive checked the scoped grant in the claiming transaction.
                    return work
                if self._is_meeting_local_only_active(m) or self._has_unapproved_local_only_segments(m):
                    with self.store.transaction() as db:
                        fresh = self._meeting(db, principal, m['id'], True)
                        self._stop_pending_summary(db, fresh)
                        self._save(db, fresh)
                    return None
                return work

            cls.summary_work = _guarded_summary_work

        orig_retry_summary = getattr(cls, 'retry_summary', None)
        if callable(orig_retry_summary):
            @functools.wraps(orig_retry_summary)
            def _guarded_retry_summary(self, principal, mid, *args, **kwargs):
                if kwargs.get('scope') and kwargs.get('draft_only') and kwargs.get('v2'):
                    return orig_retry_summary(self, principal, mid, *args, **kwargs)
                with self.store.read_transaction() as db:
                    m = self._meeting(db, principal, mid)
                    require(not self._is_meeting_local_only_active(m), '本场处于仅本机模式，已停止向外部模型发送纪要请求', 409)
                    require(not self._has_unapproved_local_only_segments(m),
                            '本场含仅本机期间的发言，请在会议纪要页生成本场纪要', 409)
                return orig_retry_summary(self, principal, mid, *args, **kwargs)

            cls.retry_summary = _guarded_retry_summary

        orig_claim_audit = cls.__dict__.get('run_claim_audit')
        if callable(orig_claim_audit):
            @functools.wraps(orig_claim_audit)
            def _guarded_run_claim_audit(self, principal, mid, *args, **kwargs):
                with self.store.read_transaction() as db:
                    m = self._meeting(db, principal, mid)
                    require(not self._is_meeting_local_only_active(m), '本场处于仅本机模式，无法发起外部核查', 409)
                    require(not self._has_unapproved_local_only_segments(m),
                            '本场包含仅本机期间的受限片段，外发核查须另行明确选择范围', 409)
                return orig_claim_audit(self, principal, mid, *args, **kwargs)

            cls.run_claim_audit = _guarded_run_claim_audit

        if '_prepare_meeting_for_snapshot' in cls.__dict__:
            orig_prepare = cls.__dict__['_prepare_meeting_for_snapshot']

            @functools.wraps(orig_prepare)
            def _guarded_prepare_snapshot(self, db, raw_meeting, actor, *args, **kwargs):
                projected = orig_prepare(self, db, raw_meeting, actor, *args, **kwargs)
                if isinstance(raw_meeting.get('local_only'), dict):
                    projected['local_only'] = self._public_local_only_status(raw_meeting, actor['role'])
                if 'authorization_generation' in raw_meeting:
                    projected['authorization_generation'] = int(raw_meeting['authorization_generation'])
                return projected

            cls._prepare_meeting_for_snapshot = _guarded_prepare_snapshot
