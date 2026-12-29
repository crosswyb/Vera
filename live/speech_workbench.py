"""Meeting audio upload scope, short-lived permissions, and capture completion."""

import json
import os
import sqlite3
import stat
import threading
import time
import weakref

from live.recording_archive import identity, same_persisted_identity
from live.speech_settings import (
    DASHSCOPE_VOCABULARY_PATH,
    LOCAL_SPEECH_PROVIDERS,
    PROVIDER_KINDS,
    DashScopeVocabularySync,
)
from live.store import require


SPEECH_LEASE_SECONDS = 30
CAPTURE_SAVED = {'complete', 'with_gaps', 'no_audio'}
_VOCAB_SYNC_LOCK = threading.Lock()


class SpeechWorkbench:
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
            else:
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
        require(all(epoch['state'] in CAPTURE_SAVED for epoch in epochs.values()), '请先完成上一轮录音收尾', 409)
        require(value.recording_id not in epochs, '录音标识已使用', 409)
        speech = self._configured_speech(meeting, value.provider, 'live', value.sources, value.settings_revision)
        if value.provider not in LOCAL_SPEECH_PROVIDERS:
            require(meeting['speech_authorization'].get('source_revision') == value.source_revision,
                    '收听音源已变化，请重新确认', 409)
        epochs[value.recording_id] = {**speech, 'state': 'recording', 'sources': sorted(value.sources), 'gaps': [],
                                      'started_at': time.time()}

    def _validate_speech_session(self, db, principal, mid, value, *, renew):
        meeting = self._meeting(db, principal, mid, True)
        self.store._acl(db, principal, meeting['project_id'], {'agent'})
        require(meeting['state'] == 'active', '会议已结束', 409)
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
            require(task.get('lease_until', 0) > time.time(), '音频上传授权已到期，请重新开始', 409)
            # Reconfirmation may update the grant, but the native task still
            # holds the endpoint and credentials issued at its own revision.
            issued = task.get('settings_revision')
            changed = self.provider_settings.speech_lease_revisions[(task['provider'], value.kind)]
            require(type(issued) is int and changed <= issued <= self.provider_settings.current.revision,
                    '语音设置已更新，请重新确认音频上传并重新开始', 409)
            return meeting, task, {}, False, None
        settings = self.provider_settings.current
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
            task['lease_until'] = time.time() + SPEECH_LEASE_SECONDS
            self._save(db, meeting)
            return {**result, 'lease_seconds': SPEECH_LEASE_SECONDS}

    def _collect_hotwords(self, db, meeting, *, settings=None):
        if meeting.get('data_scope') != 'real' or getattr(self, 'provider_settings', None) is None:
            return []
        if settings is None:
            settings = self.provider_settings.current
        return settings.speech.cloud_hotwords_for_scope('dashscope', 'live')

    def capture_finish(self, principal, mid, value):
        with self.store.transaction() as db:
            meeting = self._meeting(db, principal, mid, True)
            self.store._acl(db, principal, meeting['project_id'], {'agent'})
            epoch = meeting.get('capture_epochs', {}).get(value.capture_epoch)
            require(epoch is not None, '未登记此轮录音', 409)
            if epoch['state'] in CAPTURE_SAVED:
                return {'state': epoch['state'], 'gaps': epoch['gaps']}
            require(meeting['state'] == 'active', '会议已结束', 409)
            recordings = [r for r in meeting.get('recordings', []) if r['epoch'] == value.capture_epoch]
            state = 'failed'
            if value.no_audio and all(r['state'] != 'failed' for r in recordings):
                has_audio = any(r.get('frames_received', 0) or r.get('bytes', 0) or self.writer_for(meeting).path(r['path']).exists()
                                for r in recordings)
                require(not has_audio and not epoch.get('observed_audio'), '本轮已有录音内容，必须先保存', 409)
                for recording in recordings:
                    recording['state'] = 'missing'
                state = 'no_audio'
            elif not value.no_audio and {r['source'] for r in recordings} == set(epoch['sources']):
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
        require(epoch['state'] not in CAPTURE_SAVED, '本轮录音已收尾', 409)
        control = value.stream_id == 'control-' + value.capture_epoch and value.type.startswith('audio.')
        require(control or value.source in epoch['sources'], '音源不属于本轮录音', 409)
        if value.type.startswith('transcript.') or value.frames_received or value.audio_end_ms:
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
