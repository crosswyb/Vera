"""Exercise cloud scope and capture completion through the local backend."""

import hashlib
import json
import os
import sqlite3
import tempfile
import unittest

from live.speech_settings import TEST_SAMPLE_VERSION
from pathlib import Path
from unittest.mock import patch

from live.workbench_contracts import AudioEvent, AudioImport, AudioImportFinish, AudioImportResume, NewMeeting, SpeechAuthorization
from live_api import create_app
from live.store import LiveError


class SpeechSessionTest(unittest.TestCase):
    dash_key = 'fixture-dashscope-key'
    deepseek_key = 'fixture-deepseek-key'
    owner_headers = {'Authorization': 'Bearer fixture-owner-0'}
    now = '2026-11-21T02:00:00Z'

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        settings_path = self.root / 'providers.json'
        verified = {'text': '语音转写，完整识别', 'duration_ms': 1200, 'tested_at': 1.0,
                    'sample_version': TEST_SAMPLE_VERSION}
        settings_path.write_text(json.dumps({'revision': 1, 'model': {}, 'search': {}, 'speech': {
            'live_provider': 'dashscope', 'file_provider': 'deepseek',
            'providers': {
                'dashscope': {'base_url': 'https://dashscope.aliyuncs.com', 'api_key': self.dash_key},
                'deepseek': {'api_key': self.deepseek_key},
            },
            'verification': {'dashscope': {'live': verified, 'file': verified}, 'deepseek': {'file': verified}},
        }}))
        with patch.dict(os.environ, {}, clear=True):
            app = create_app(self.root / 'state.sqlite3', {
                'TESTING': True, 'WORKBENCH_SETTINGS_PATH': settings_path,
                'WORKBENCH_ROOT': self.root / 'meetings', 'WORKBENCH_CAPABILITIES': {'audio_enabled': True},
                'WORKBENCH_SPEECH_TOKEN': 'fixture-speech-token',
            })
        self.wb = app.extensions['workbench']
        store = self.wb.store
        members = store.seed(fixture=True)['members']
        self.owner = store.authenticate(members[0]['token'])
        self.agent = store.authenticate(members[-1]['token'])
        self.agent_headers = {'Authorization': 'Bearer ' + members[-1]['token']}
        self.native_headers = {**self.agent_headers, 'X-ZSJH-Speech-Token': 'fixture-speech-token'}
        self.client = app.test_client()
        self.meeting = self.wb.create(self.owner, NewMeeting(title='语音转写测试'))
        self.mid = self.meeting['id']

    def url(self, action, internal=False):
        return f"{'/internal' if internal else ''}/live/v2/meetings/{self.mid}/{action}"

    def authorize(self, provider='dashscope', kind='live', sources=('system',), **changes):
        return self.client.put(self.url('speech-authorization'), headers=self.owner_headers, json={
            'provider': provider, 'kind': kind, 'sources': list(sources),
            'revision': self.wb.provider_settings.current.revision, **changes,
        })

    def capture(self, epoch='run-1', provider='dashscope', sources=('system',), headers=None):
        return self.client.post(self.url('recordings', internal=True), headers=headers or self.native_headers, json={
            'provider': provider, 'recording_id': epoch, 'sources': list(sources),
            'settings_revision': self.wb.provider_settings.current.revision,
        })

    def session(self, epoch='run-1', kind='live', sources=('system',), renew=False, headers=None):
        return self.client.post(self.url('speech-session/lease' if renew else 'speech-session'),
                                headers=headers or self.native_headers,
                                json={'kind': kind, 'task_id': epoch, 'sources': list(sources)})

    def send(self, event):
        return self.client.post(self.url('audio-events', internal=True), headers=self.agent_headers, json=event)

    def event(self, event_type, epoch='run-1', source='system', seq=1, **fields):
        return {'meeting_id': self.mid, 'capture_epoch': epoch, 'source': source, 'stream_id': source,
                'seq': seq, 'occurred_at': self.now, 'type': event_type, **fields}

    def seal(self, epoch='run-1', saved=True, no_audio=False):
        return self.client.post(self.url('capture/finish'), headers=self.native_headers,
                                json={'capture_epoch': epoch, 'saved': saved, 'no_audio': no_audio})

    def end(self):
        return self.client.post(self.url('controls'), json={'action': 'end'}, headers=self.owner_headers)

    def snapshot(self):
        return self.wb.snapshot(self.owner, self.mid)

    def confirm_recording(self, source, epoch='run-1', seq=1):
        recording = next(r for r in self.snapshot()['meeting']['recordings']
                         if r['source'] == source and r['epoch'] == epoch)
        path = self.wb.writer_for(self.meeting).path(recording['path'])
        path.write_bytes(b'fixture closed recording')
        response = self.send(self.event('audio.recording', epoch=epoch, source=source, seq=seq,
                                        state='saved', frames_received=16_000, audio_end_ms=1000))
        self.assertEqual(response.status_code, 200, response.get_json())
        return path


    def _failed_file_import(self, provider='deepseek'):
        meeting = self.wb.create(self.owner, NewMeeting(title='可恢复文件', input_kind='audio_file'))
        mid = meeting['id']
        revision = self.wb.provider_settings.current.revision
        digest = hashlib.sha256(b'original audio').hexdigest()
        self.wb.speech_authorize(self.owner, mid, SpeechAuthorization(
            provider=provider, kind='file', sources=['file'], revision=revision, audio_digest=digest))
        job = AudioImport(import_id='resume-file', file_name='会议.m4a', duration_ms=120000,
                          bytes=4096, provider=provider, settings_revision=revision, audio_digest=digest)
        self.wb.begin_import(self.agent, mid, job)
        current = self.wb.snapshot(self.owner, mid)['meeting']
        path = self.wb.writer_for(current).path(current['audio_import']['original_path'])
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b'original audio')
        agent = self.agent
        self.wb.audio(agent, mid, AudioEvent(
            meeting_id=mid, capture_epoch='resume-file', stream_id='archive-resume-file', seq=1,
            type='audio.recording', source='file', occurred_at=self.now, state='saved',
            audio_end_ms=120000, frames_received=1920000))
        self.wb.audio(agent, mid, AudioEvent(
            meeting_id=mid, capture_epoch='resume-file', stream_id='file-resume-file', seq=1,
            type='transcript.final', source='file', occurred_at=self.now, segment_id='chunk-0-0',
            revision=1, text='已确认的合成转写。', audio_start_ms=0, audio_end_ms=60000))
        self.wb.audio(agent, mid, AudioEvent(
            meeting_id=mid, capture_epoch='resume-file', stream_id='file-resume-file', seq=2,
            type='import.progress', source='file', occurred_at=self.now, audio_end_ms=60000))
        self.wb.finish_import(agent, mid, AudioImportFinish(import_id='resume-file', state='failed', error='网络中断'))
        return mid, agent, path

    def test_changed_file_cannot_use_original_grant_or_resume_checkpoint(self):
        mid, agent, path = self._failed_file_import()
        path.write_bytes(b'replaced audio')
        with self.assertRaisesRegex(LiveError, '归档录音已变化'):
            self.wb.resume_import(agent, mid, AudioImportResume(import_id='resume-file'))
        self.assertEqual(self.wb.snapshot(self.owner, mid)['meeting']['audio_import']['state'], 'failed')

    def test_file_import_resume_refreshes_authorization_and_cleans_checkpoint(self):
        mid, agent, _ = self._failed_file_import()
        settings = self.wb.provider_settings.current
        self.wb.provider_settings.commit(settings.model_copy(update={'revision': settings.revision + 1}))
        current_revision = self.wb.provider_settings.current.revision
        self.wb.speech_authorize(self.owner, mid, SpeechAuthorization(revoke=True))
        self.wb.speech_authorize(self.owner, mid, SpeechAuthorization(
            provider='deepseek', kind='file', sources=['file'], revision=current_revision))
        resumed = self.wb.resume_import(agent, mid, AudioImportResume(import_id='resume-file'))
        job = resumed['audio_import']
        self.assertEqual(job['state'], 'processing')
        self.assertEqual(job['processed_ms'], 60000)
        self.assertEqual(job['resume_from_ms'], 60000)
        self.assertEqual(job['resume_count'], 1)
        self.assertEqual(job['settings_revision'], current_revision)
        self.assertEqual(job['authorization_version'], 3)
        self.wb.audio(agent, mid, AudioEvent(
            meeting_id=mid, capture_epoch='resume-file', stream_id='file-resume-file', seq=3,
            type='import.progress', source='file', occurred_at=self.now, audio_end_ms=120000))
        completed = self.wb.finish_import(agent, mid, AudioImportFinish(import_id='resume-file', state='completed'))
        self.assertEqual(completed['audio_import']['state'], 'completed')
        self.assertNotIn('failed_at_ms', completed['audio_import'])
        self.assertNotIn('resume_from_ms', completed['audio_import'])

    def test_resumed_native_sequence_continues_after_last_acknowledged_event(self):
        mid, agent, _ = self._failed_file_import()
        # Old imports have persisted transcript events but no sequence checkpoint.
        with self.wb.store.transaction() as db:
            meeting = self.wb.store._get(db, 'wb_meeting', mid)
            meeting['audio_import'].pop('last_event_seq', None)
            self.wb.store._put(db, 'wb_meeting', mid, meeting)
        job = self.wb.resume_import(agent, mid, AudioImportResume(import_id='resume-file'))['audio_import']
        sequence = job.get('last_event_seq', 0) + 1
        self.wb.audio(agent, mid, AudioEvent(
            meeting_id=mid, capture_epoch='resume-file', stream_id='file-resume-file', seq=sequence,
            type='transcript.final', source='file', occurred_at=self.now, segment_id='chunk-60000-0',
            revision=2, text='继续识别的合成转写。', audio_start_ms=60000, audio_end_ms=120000))
        self.assertEqual(self.wb.transcript(self.owner, mid)['segment_count'], 2)

    def test_resume_preserves_partial_transcript_and_saves_complete_version(self):
        mid, agent, _ = self._failed_file_import()
        first = self.wb.snapshot(self.owner, mid)['meeting']['audio_import']['transcript_path']
        writer = self.wb.writer_for(self.wb.snapshot(self.owner, mid)['meeting'])
        partial = writer.path(first).read_bytes()
        self.wb.resume_import(agent, mid, AudioImportResume(import_id='resume-file'))
        self.wb.audio(agent, mid, AudioEvent(
            meeting_id=mid, capture_epoch='resume-file', stream_id='file-resume-file', seq=3,
            type='transcript.final', source='file', occurred_at=self.now, segment_id='chunk-60000-0',
            revision=2, text='恢复后的合成转写。', audio_start_ms=60000, audio_end_ms=120000))
        self.wb.audio(agent, mid, AudioEvent(
            meeting_id=mid, capture_epoch='resume-file', stream_id='file-resume-file', seq=4,
            type='import.progress', source='file', occurred_at=self.now, audio_end_ms=120000))
        result = self.wb.finish_import(agent, mid, AudioImportFinish(import_id='resume-file', state='completed'))
        job = result['audio_import']
        self.assertEqual(job['transcript_state'], 'saved')
        self.assertNotEqual(job['transcript_path'], first)
        self.assertEqual(writer.path(first).read_bytes(), partial)
        self.assertIn('恢复后的合成转写', writer.path(job['transcript_path']).read_text())

    def test_file_import_resume_rejects_local_provider_and_missing_original(self):
        meeting = self.wb.create(self.owner, NewMeeting(title='本机文件', input_kind='audio_file'))
        mid = meeting['id']
        job = AudioImport(import_id='local-file', file_name='会议.m4a', duration_ms=120000,
                          bytes=4096, provider='apple_local')
        agent = self.agent
        self.wb.begin_import(agent, mid, job)
        with self.assertRaises(Exception):
            self.wb.resume_import(agent, mid, AudioImportResume(import_id='local-file'))

    def test_resume_can_finalize_an_import_already_acknowledged_through_eof(self):
        mid, agent, _ = self._failed_file_import()
        self.wb.resume_import(agent, mid, AudioImportResume(import_id='resume-file'))
        self.wb.audio(agent, mid, AudioEvent(
            meeting_id=mid, capture_epoch='resume-file', stream_id='file-resume-file', seq=3,
            type='import.progress', source='file', occurred_at=self.now, audio_end_ms=120000))
        self.wb.finish_import(agent, mid, AudioImportFinish(import_id='resume-file', state='failed', error='收尾请求中断'))
        job = self.wb.resume_import(agent, mid, AudioImportResume(import_id='resume-file'))['audio_import']
        self.assertEqual(job['resume_from_ms'], 120000)
        completed = self.wb.finish_import(agent, mid, AudioImportFinish(import_id='resume-file', state='completed'))
        self.assertEqual(completed['audio_import']['transcript_state'], 'saved')

    def test_live_source_revision_must_match_after_relaunch(self):
        def register(source_revision):
            return self.client.post(self.url('recordings', internal=True), headers=self.native_headers, json={
                'provider': 'dashscope', 'recording_id': 'run-1', 'sources': ['system'],
                'settings_revision': self.wb.provider_settings.current.revision, 'source_revision': source_revision,
            })

        self.assertEqual(self.authorize().status_code, 200)
        self.assertEqual(register(0).status_code, 409)
        first = self.authorize(source_revision=0).get_json()
        self.assertEqual(first['source_revision'], 0)
        self.assertEqual(self.capture().status_code, 409)
        # A different host session has switched to microphone and back.
        self.assertEqual(register(2).status_code, 409)
        refreshed = self.authorize(source_revision=2).get_json()
        self.assertEqual(refreshed['version'], first['version'])
        self.assertEqual(self.snapshot()['meeting']['speech_authorization']['source_revision'], 2)
        self.assertEqual(self.authorize(source_revision=2).get_json(), refreshed)
        self.assertEqual(register(0).status_code, 409)
        self.assertEqual(register(2).status_code, 200)
        self.assertEqual(self.session().status_code, 200)

    def test_physical_source_switch_requires_new_grant_and_rejects_old_renewal(self):
        self.assertEqual(self.authorize().status_code, 200)
        self.assertEqual(self.capture().status_code, 200)
        self.assertEqual(self.session().status_code, 200)
        def resume(revision):
            return self.client.post(self.url('speech-session'), headers=self.native_headers,
                                    json={'kind': 'live', 'task_id': 'run-1', 'sources': ['system'],
                                          'source_revision': revision})
        self.assertEqual(resume(3).status_code, 409)
        self.assertEqual(self.authorize(source_revision=3).status_code, 200)
        self.assertEqual(self.session(renew=True).status_code, 409)
        self.assertEqual(resume(2).status_code, 409)
        self.assertEqual(resume(3).status_code, 200)
        self.assertEqual(resume(3).status_code, 409)
        self.assertEqual(self.session(renew=True).status_code, 200)

    def test_source_revision_is_live_only_and_a_nonnegative_safe_integer(self):
        for invalid in (-1, True, 1.5, 2 ** 53):
            with self.subTest(value=invalid):
                self.assertEqual(self.authorize(source_revision=invalid).status_code, 400)
        self.assertEqual(self.authorize(source_revision=2 ** 53 - 1).status_code, 200)
        self.assertEqual(self.authorize(provider='deepseek', kind='file', sources=('file',),
                                        source_revision=1, audio_digest='a' * 64).status_code, 400)

    def test_new_capture_rechecks_settings_after_local_round_trip(self):
        self.assertEqual(self.authorize().status_code, 200)
        initial = self.wb.provider_settings.current
        local = initial.speech.model_copy(update={'live_provider': 'apple_local'})
        self.wb.provider_settings.commit(initial.model_copy(update={'revision': 2, 'speech': local}))
        self.wb.provider_settings.commit(initial.model_copy(update={'revision': 3}))
        self.assertEqual(self.capture().status_code, 409)
        refreshed = self.authorize().get_json()
        self.assertEqual(refreshed['settings_revision'], 3)
        self.assertEqual(self.authorize().get_json(), refreshed)
        self.assertEqual(self.capture().status_code, 200)
        self.assertEqual(self.session().status_code, 200)

    def test_reconfirming_unchanged_scope_does_not_cut_active_lease(self):
        grant = self.authorize().get_json()
        self.assertEqual(self.capture().status_code, 200)
        self.assertEqual(self.session().status_code, 200)
        initial = self.wb.provider_settings.current
        self.wb.provider_settings.commit(initial.model_copy(update={'revision': 2}))
        self.assertEqual(self.session(renew=True).status_code, 200)
        refreshed = self.authorize().get_json()
        self.assertEqual(refreshed['settings_revision'], 2)
        self.assertEqual(refreshed['version'], grant['version'])
        self.assertEqual(self.session(renew=True).status_code, 200)
        revoke = self.client.put(self.url('speech-authorization'), headers=self.owner_headers, json={'revoke': True})
        self.assertEqual(revoke.status_code, 200)
        self.assertEqual(self.session(renew=True).status_code, 409)

    def test_switching_live_to_local_fences_old_lease_even_after_switching_back(self):
        self.assertEqual(self.authorize().status_code, 200)
        self.assertEqual(self.capture().status_code, 200)
        self.assertEqual(self.session().status_code, 200)
        for revision, provider in [(1, 'apple_local'), (2, 'dashscope')]:
            saved = self.client.put('/live/v2/settings/speech', headers=self.owner_headers, json={
                'revision': revision, 'live_provider': provider, 'file_provider': 'deepseek',
                'fallback_to_apple': True,
            })
            self.assertEqual(saved.status_code, 200, saved.get_json())
            self.assertEqual(self.session(renew=True).status_code, 409)
        self.assertEqual(self.authorize().status_code, 200)
        self.assertEqual(self.session(renew=True).status_code, 409)
        self.confirm_recording('system')
        self.assertEqual(self.seal().get_json()['state'], 'complete')
        self.assertEqual(self.capture(epoch='run-2').status_code, 200)
        self.assertEqual(self.session(epoch='run-2').status_code, 200)

    def test_hotword_edit_preserves_a_live_lease_bound_to_a_fixed_vocabulary(self):
        settings = self.wb.provider_settings
        speech = settings.current.speech
        dash = speech.providers.dashscope.model_copy(update={'vocabulary_id': 'fixture-fixed-terms'})
        dash = dash.model_copy(update={'vocabulary_binding': dash.vocabulary_fingerprint()})
        providers = speech.providers.model_copy(update={'dashscope': dash})
        settings.commit(settings.current.model_copy(update={
            'revision': 2, 'speech': speech.model_copy(update={'providers': providers}),
        }))
        self.assertEqual(self.authorize().get_json()['custom_hotwords'], [])
        self.assertEqual(self.capture().status_code, 200)
        self.assertEqual(self.session().get_json()['vocabulary_id'], 'fixture-fixed-terms')
        saved = self.client.put('/live/v2/settings/speech', headers=self.owner_headers, json={
            'revision': 2, 'live_provider': 'dashscope', 'file_provider': 'deepseek',
            'fallback_to_apple': True, 'custom_hotwords': ['合成云杉'],
        })
        self.assertEqual(saved.status_code, 200, saved.get_json())
        self.assertEqual(self.session(renew=True).status_code, 200)

    def test_live_lease_follows_only_committed_region_changes(self):
        self.assertEqual(self.authorize().status_code, 200)
        self.assertEqual(self.capture().status_code, 200)
        self.assertEqual(self.session().status_code, 200)
        settings = self.wb.provider_settings
        speech = settings.current.speech
        dash = speech.providers.dashscope.model_copy(update={'base_url': 'https://dashscope-intl.aliyuncs.com'})
        providers = speech.providers.model_copy(update={'dashscope': dash})
        candidate = settings.current.model_copy(update={
            'revision': 2, 'speech': speech.model_copy(update={'providers': providers}),
        })
        with patch.object(settings, '_atomic_write', side_effect=OSError('fixture write failure')):
            with self.assertRaises(OSError):
                settings.commit(candidate)
        self.assertEqual(self.session(renew=True).status_code, 200)
        settings.commit(candidate)
        self.assertEqual(self.session(renew=True).status_code, 409)

    def test_file_lease_checks_its_own_provider_and_account_after_settings_save(self):
        self.mid, agent, _ = self._failed_file_import()
        self.wb.resume_import(agent, self.mid, AudioImportResume(import_id='resume-file'))
        task = dict(epoch='resume-file', kind='file', sources=('file',))
        self.assertEqual(self.session(**task).status_code, 200)
        saved = self.client.put('/live/v2/settings/speech', headers=self.owner_headers, json={
            'revision': 1, 'live_provider': 'apple_local', 'file_provider': 'deepseek',
            'fallback_to_apple': True,
        })
        self.assertEqual(saved.status_code, 200, saved.get_json())
        self.assertEqual(self.session(**task, renew=True).status_code, 200)
        settings = self.wb.provider_settings.current
        speech = settings.speech
        replacement = speech.providers.deepseek.model_copy(update={'api_key': 'fixture-other-account'})
        providers = speech.providers.model_copy(update={'deepseek': replacement})
        self.wb.provider_settings.commit(settings.model_copy(update={
            'revision': 3, 'speech': speech.model_copy(update={'providers': providers}),
        }))
        self.assertEqual(self.session(**task, renew=True).status_code, 409)
        self.assertEqual(self.authorize(provider='deepseek', kind='file', sources=('file',)).status_code, 200)
        self.assertEqual(self.session(**task, renew=True).status_code, 409)

    def test_cloud_resume_after_switch_to_local_needs_current_consent(self):
        mid, agent, _ = self._failed_file_import()
        initial = self.wb.provider_settings.current
        local = initial.speech.model_copy(update={'file_provider': 'qwen_local'})
        self.wb.provider_settings.commit(initial.model_copy(update={'revision': 2, 'speech': local}))
        resume = AudioImportResume(import_id='resume-file')
        with self.assertRaisesRegex(LiveError, '确认'):
            self.wb.resume_import(agent, mid, resume)
        job = self.wb.snapshot(self.owner, mid)['meeting']['audio_import']
        self.assertEqual((job['state'], job['processed_ms']), ('failed', 60000))
        self.wb.speech_authorize(self.owner, mid, SpeechAuthorization(
            provider='deepseek', kind='file', sources=['file'], revision=2))
        resumed = self.wb.resume_import(agent, mid, resume)['audio_import']
        self.assertEqual((resumed['provider'], resumed['resume_from_ms']), ('deepseek', 60000))

    def test_legacy_live_grant_needs_confirmation_before_new_capture(self):
        first = self.authorize().get_json()
        with self.wb.store.transaction() as db:
            row = self.wb.store._get(db, 'wb_meeting', self.mid)
            row['speech_authorization'].pop('settings_revision', None)
            self.wb.store._put(db, 'wb_meeting', self.mid, row)
        self.assertEqual(self.capture().status_code, 409)
        self.assertEqual(self.authorize().get_json()['version'], first['version'])
        self.assertEqual(self.capture().status_code, 200)

    def _legacy_checkpoint(self):
        mid, agent, _ = self._failed_file_import()
        with self.wb.store.transaction() as db:
            row = self.wb.store._get(db, 'wb_meeting', mid)
            row['speech_authorization'].pop('settings_revision', None)
            self.wb.store._put(db, 'wb_meeting', mid, row)
        return mid, agent

    def test_legacy_grant_can_resume_at_original_checkpoint_revision(self):
        mid, agent = self._legacy_checkpoint()
        job = self.wb.resume_import(agent, mid, AudioImportResume(import_id='resume-file'))['audio_import']
        self.assertEqual((job['provider'], job['resume_from_ms']), ('deepseek', 60000))

    def test_legacy_checkpoint_cannot_attest_to_a_different_grant(self):
        mid, agent = self._legacy_checkpoint()
        with self.wb.store.transaction() as db:
            row = self.wb.store._get(db, 'wb_meeting', mid)
            row['speech_authorization']['version'] += 1
            self.wb.store._put(db, 'wb_meeting', mid, row)
        with self.assertRaisesRegex(LiveError, '确认'):
            self.wb.resume_import(agent, mid, AudioImportResume(import_id='resume-file'))

    def test_legacy_grant_can_resume_only_at_original_checkpoint_revision(self):
        mid, agent = self._legacy_checkpoint()
        initial = self.wb.provider_settings.current
        self.wb.provider_settings.commit(initial.model_copy(update={'revision': 2}))
        with self.assertRaisesRegex(LiveError, '确认'):
            self.wb.resume_import(agent, mid, AudioImportResume(import_id='resume-file'))

    def test_scope_checks_native_token_provider_destination_and_sources(self):
        self.assertEqual(self.authorize(provider='deepseek').status_code, 400)
        self.assertEqual(self.capture(provider='deepseek').status_code, 400)
        self.assertEqual(self.capture().status_code, 409)
        allowed = self.authorize()
        self.assertEqual(allowed.status_code, 200, allowed.get_json())
        self.assertEqual(self.capture(sources=('system', 'microphone')).status_code, 409)
        self.assertEqual(self.capture(headers=self.agent_headers).status_code, 403)
        # Move to another official endpoint, then prove the earlier consent
        # cannot be used to upload to it, even when the new endpoint is ready.
        settings = self.wb.provider_settings.current
        speech = settings.speech
        dash = speech.providers.dashscope.model_copy(update={'base_url': 'https://dashscope-intl.aliyuncs.com'})
        speech = speech.model_copy(update={'providers': speech.providers.model_copy(update={'dashscope': dash})})
        self.wb.provider_settings.commit(settings.model_copy(update={'revision': 2, 'speech': speech}))
        self.assertEqual(self.capture().status_code, 409)
        self.assertEqual(self.authorize().status_code, 200)
        self.assertEqual(self.capture().status_code, 200)
        self.assertEqual(self.session(epoch='other').status_code, 409)
        self.assertEqual(self.session(sources=('microphone',)).status_code, 409)
        self.assertEqual(self.session(headers=self.agent_headers).status_code, 403)
        private = self.session()
        self.assertEqual(private.status_code, 200)
        self.assertEqual(private.get_json()['api_key'], self.dash_key)
        self.assertEqual(private.get_json()['endpoint'], 'wss://dashscope-intl.aliyuncs.com/api-ws/v1/inference')
        self.assertNotIn(self.dash_key, json.dumps(self.snapshot()))
        self.assertEqual(self.session().status_code, 409)

    def test_withdrawal_and_lease_expiry_stop_renewal_but_preserve_capture(self):
        self.assertEqual(self.authorize().status_code, 200)
        self.assertEqual(self.capture().status_code, 200)
        with patch('live.speech_workbench.time.time', return_value=100.0):
            first = self.session()
            self.assertEqual(first.status_code, 200)
        with patch('live.speech_workbench.time.time', return_value=102.0):
            self.assertEqual(self.authorize().get_json()['version'], 1)
            renewed = self.session(renew=True)
            self.assertEqual(renewed.get_json(), {'lease_seconds': 30})
        with patch('live.speech_workbench.time.time', return_value=132.1):
            self.assertEqual(self.session(renew=True).status_code, 409)
            self.assertEqual(self.session().status_code, 409)
        # Renewal is also denied on revocation while the lease would still be valid.
        denied = self.client.put(self.url('speech-authorization'), headers=self.owner_headers, json={'revoke': True})
        self.assertEqual(denied.get_json()['state'], 'revoked')
        with patch('live.speech_workbench.time.time', return_value=104.0):
            self.assertEqual(self.session(renew=True).status_code, 409)
        path = self.confirm_recording('system')
        self.assertTrue(path.is_file())
        self.assertEqual(self.seal().get_json()['state'], 'complete')

    def test_other_window_cannot_end_until_both_tracks_and_tail_are_acknowledged(self):
        self.assertEqual(self.authorize(sources=('system', 'microphone')).status_code, 200)
        self.assertEqual(self.capture(sources=('system', 'microphone')).status_code, 200)
        self.assertEqual(self.end().status_code, 409)
        self.assertEqual(self.send(self.event('audio.ready', state='ready')).status_code, 200)
        self.assertEqual(self.send(self.event('asr.error', seq=2, provider='dashscope', code='connection')).status_code, 200)
        self.assertEqual(self.snapshot()['meeting']['capture']['status'], 'ready')
        gap = self.event('asr.gap', seq=3, audio_start_ms=20, audio_end_ms=150, code='connection')
        self.assertEqual(self.send(gap).status_code, 200)
        self.assertEqual(self.snapshot()['meeting']['transcription']['system']['provider'], 'dashscope')
        tail = self.event('transcript.final', source='microphone', provider='apple_local', segment_id='last',
                          revision=1, audio_start_ms=120, audio_end_ms=190, text='最后一句已保存')
        self.assertEqual(self.send(tail).status_code, 200)
        system = self.confirm_recording('system', seq=4)
        self.assertEqual(self.seal().get_json()['state'], 'failed')
        self.assertEqual(self.end().status_code, 409)
        mic = self.confirm_recording('microphone', seq=2)
        # Failed final DB acknowledgement must leave the recorded files and
        # original capture fence intact so replay stays safe.
        with patch.object(self.wb, '_save', side_effect=sqlite3.OperationalError('fixture write failure')):
            self.assertEqual(self.seal().status_code, 500)
        self.assertTrue(system.is_file() and mic.is_file())
        self.assertEqual(self.end().status_code, 409)
        result = self.seal().get_json()
        self.assertEqual(result, {'state': 'with_gaps', 'gaps': [{'source': 'system', 'start_ms': 20,
                                                               'end_ms': 150, 'code': 'connection'}]})
        self.assertEqual(self.send(tail).status_code, 200)
        self.assertEqual(self.snapshot()['segment_count'], 1)
        self.assertEqual(self.end().status_code, 200)
        transcript = self.wb.transcript(self.owner, self.mid)['content']
        self.assertIn('最后一句已保存', transcript)
        self.assertIn('Apple', transcript)

    def test_truncated_recording_cannot_be_confirmed_as_saved(self):
        self.assertEqual(self.capture(provider='apple_local').status_code, 200)
        path = self.confirm_recording('system')
        path.write_bytes(b'truncated')
        self.assertEqual(self.seal().get_json()['state'], 'failed')
        self.assertEqual(self.end().status_code, 409)
        self.assertEqual(path.read_bytes(), b'truncated')

    def test_model_diagnostics_do_not_change_active_capture(self):
        self.assertEqual(self.capture(provider='apple_local').status_code, 200)
        running = self.event('audio.status', stream_id='control-run-1', state='running')
        self.assertEqual(self.send(running).status_code, 200)
        capture = self.snapshot()['meeting']['capture']
        self.assertEqual(capture['status'], 'running')

        for seq, kind in enumerate(('audio.model_status', 'model.status'), start=2):
            event = self.event(kind, stream_id='control-run-1', seq=seq, state='downloadable', detail='zh-CN')
            response = self.send(event)
            self.assertEqual(response.status_code, 200, response.get_json())
            self.assertEqual(self.snapshot()['meeting']['capture'], capture)

        paused = self.event('asr.status', provider='apple_local', state='paused', code='speech_model_unavailable')
        self.assertEqual(self.send(paused).status_code, 200)
        meeting = self.snapshot()['meeting']
        self.assertEqual(meeting['capture'], capture)
        self.assertEqual(meeting['transcription']['system']['status'], 'paused')

    def test_snapshot_recovers_speech_failure_chain_from_persisted_events(self):
        self.assertEqual(self.authorize().status_code, 200)
        self.assertEqual(self.capture().status_code, 200)
        events = [
            self.event('asr.error', seq=1, provider='dashscope', code='speech_input_overflow',
                       detail='待转写的音频积压，已停止当前识别。'),
            self.event('asr.status', seq=2, provider='apple_local', state='connecting'),
            self.event('asr.error', seq=3, provider='apple_local', code='speech_model_unavailable',
                       detail='Apple 中文识别无法启动。'),
            self.event('asr.status', seq=4, provider='apple_local', state='paused',
                       code='speech_model_unavailable', detail='转写暂停，录音继续。'),
            self.event('asr.gap', seq=5, provider='apple_local', code='speech_model_unavailable',
                       audio_start_ms=100, audio_end_ms=900),
        ]
        for event in events:
            response = self.send(event)
            self.assertEqual(response.status_code, 200, response.get_json())
        self.confirm_recording('system', seq=6)
        self.assertEqual(self.seal().get_json()['state'], 'with_gaps')
        # The stored gaps use the old shape. Diagnostics must work for existing
        # meetings without rewriting their stored data or relying on 40 recent events.
        with self.wb.store.transaction() as db:
            current = self.wb.store._get(db, 'wb_meeting', self.mid)
            for index in range(45):
                self.wb._event(db, current, 'fixture.event', {'index': index})
            self.wb._save(db, current)
        snapshot = self.snapshot()
        self.assertFalse(any(event['type'] == 'asr.error' for event in snapshot['activity']))
        gap, = snapshot['speech_gaps']
        self.assertEqual((gap['capture_epoch'], gap['source'], gap['start_ms'], gap['end_ms']),
                         ('run-1', 'system', 100, 900))
        self.assertEqual([(cause['provider'], cause['code'], cause['detail']) for cause in gap['causes']], [
            ('dashscope', 'speech_input_overflow', events[0]['detail']),
            ('apple_local', 'speech_model_unavailable', events[2]['detail']),
        ])
        stored_gap, = snapshot['meeting']['capture_epochs']['run-1']['gaps']
        self.assertEqual(set(stored_gap), {'source', 'start_ms', 'end_ms', 'code'})

    def test_speech_gap_causes_do_not_cross_sources_or_successful_recovery(self):
        self.assertEqual(self.capture(provider='apple_local', sources=('system', 'microphone')).status_code, 200)
        events = [
            self.event('asr.error', seq=1, provider='apple_local', code='speech_input_failed', detail='电脑音源识别失败'),
            self.event('asr.error', seq=1, source='microphone', provider='apple_local',
                       code='speech_recognition_failed', detail='麦克风识别失败'),
            self.event('asr.gap', seq=2, code='speech_input_failed', audio_start_ms=0, audio_end_ms=100),
            self.event('asr.status', seq=3, provider='apple_local', state='running'),
            self.event('asr.gap', seq=4, code='speech_finalization_interrupted', audio_start_ms=200, audio_end_ms=300),
            self.event('asr.gap', seq=2, source='microphone', code='speech_recognition_failed',
                       audio_start_ms=0, audio_end_ms=300),
        ]
        for event in events:
            self.assertEqual(self.send(event).status_code, 200)
        system, recovered, microphone = self.snapshot()['speech_gaps']
        self.assertEqual([cause['detail'] for cause in system['causes']], ['电脑音源识别失败'])
        self.assertEqual(recovered['causes'], [])
        self.assertEqual([cause['detail'] for cause in microphone['causes']], ['麦克风识别失败'])

    def test_incomplete_journal_with_verified_recording_finishes_with_explicit_gap(self):
        self.assertEqual(self.capture(provider='apple_local').status_code, 200)
        path = self.confirm_recording('system')
        result = self.seal(saved=False).get_json()
        self.assertEqual(result['state'], 'with_gaps')
        self.assertEqual([gap['code'] for gap in result['gaps']], ['delivery_incomplete'])
        self.assertEqual(self.seal(saved=False).get_json(), result)
        self.assertEqual(self.end().status_code, 200)
        self.assertTrue(path.is_file())

    def test_incomplete_journal_does_not_bypass_unclosed_or_changed_recording(self):
        self.assertEqual(self.capture(provider='apple_local', sources=('system', 'microphone')).status_code, 200)
        system = self.confirm_recording('system')
        self.assertEqual(self.seal(saved=False).get_json()['state'], 'failed')
        self.assertEqual(self.end().status_code, 409)
        self.confirm_recording('microphone')
        system.write_bytes(b'changed after close')
        self.assertEqual(self.seal(saved=False).get_json()['state'], 'failed')
        self.assertEqual(self.end().status_code, 409)
        system.unlink()
        self.assertEqual(self.seal(saved=False).get_json()['state'], 'failed')
        self.assertEqual(self.end().status_code, 409)

    def test_incomplete_journal_accepts_only_explicitly_closed_empty_tracks(self):
        self.assertEqual(self.capture(provider='apple_local', sources=('system', 'microphone')).status_code, 200)
        self.assertEqual(self.seal(saved=False).get_json()['state'], 'failed')
        for source in ('system', 'microphone'):
            self.assertEqual(self.send(self.event('audio.recording', source=source, state='missing',
                                                 frames_received=0, audio_end_ms=0)).status_code, 200)
        self.assertEqual(self.seal(saved=False).get_json()['state'], 'no_audio')
        self.assertEqual(self.end().status_code, 200)

    def test_outbox_replay_after_acknowledgement_loss_is_idempotent(self):
        self.assertEqual(self.capture(provider='apple_local').status_code, 200)
        gap = self.event('asr.gap', code='connection', audio_start_ms=0, audio_end_ms=100)
        self.assertEqual(self.send(gap).status_code, 200)
        self.confirm_recording('system', seq=2)
        self.assertEqual(self.seal().get_json()['state'], 'with_gaps')
        self.assertEqual(self.send(gap).status_code, 200)
        self.assertEqual(len(self.snapshot()['meeting']['capture_epochs']['run-1']['gaps']), 1)
        conflicting = {**gap, 'code': 'another-error'}
        self.assertEqual(self.send(conflicting).status_code, 409)

    def test_explicit_empty_tracks_cannot_erase_observed_audio(self):
        self.assertEqual(self.capture(provider='apple_local').status_code, 200)
        final = self.event('transcript.final', segment_id='heard', revision=1,
                           audio_start_ms=0, audio_end_ms=100, text='确认听到的合成内容')
        self.assertEqual(self.send(final).status_code, 200)
        self.assertEqual(self.send(self.event('audio.recording', seq=2, state='missing',
                                             frames_received=0, audio_end_ms=0)).status_code, 200)
        self.assertEqual(self.seal(saved=False).get_json()['state'], 'failed')
        self.assertEqual(self.end().status_code, 409)

    def test_failed_recording_acknowledges_error_without_allowing_end(self):
        self.assertEqual(self.capture(provider='apple_local', sources=('system', 'microphone')).status_code, 200)
        path = self.confirm_recording('system')
        failure = self.event('audio.recording', source='microphone', state='failed', frames_received=0,
                             code='recording_failed', detail='录音写入失败，无法确认保存。')
        self.assertEqual(self.send(failure).status_code, 200)
        self.assertEqual(self.send(failure).status_code, 200)
        self.assertEqual(self.seal().get_json()['state'], 'failed')
        microphone = next(r for r in self.snapshot()['meeting']['recordings'] if r['source'] == 'microphone')
        self.assertEqual(microphone['state'], 'failed')
        self.assertEqual(microphone['error'], failure['detail'])
        self.assertEqual(self.end().status_code, 409)
        self.assertTrue(path.is_file())

    def test_empty_source_requires_explicit_close(self):
        self.assertEqual(self.capture(provider='apple_local', sources=('system', 'microphone')).status_code, 200)
        path = self.confirm_recording('system')
        self.assertEqual(self.seal().get_json()['state'], 'failed')
        self.assertEqual(self.end().status_code, 409)
        self.wb.recover()
        self.assertEqual(self.seal().get_json()['state'], 'failed')
        empty = self.event('audio.recording', source='microphone', state='missing', frames_received=0, audio_end_ms=0)
        self.assertEqual(self.send(empty).status_code, 200)
        self.assertEqual(self.seal().get_json()['state'], 'with_gaps')
        self.assertEqual(self.end().status_code, 200)
        self.assertTrue(path.is_file())

    def test_route_mapping_seeks_compact_source_and_preserves_next_epoch_offset(self):
        from live.meeting_archive import render_transcript
        from live.recording_archive import transcript_playback
        self.assertEqual(self.capture(provider='apple_local').status_code, 200)
        self.confirm_recording('system')
        meeting = self.snapshot()['meeting']
        meeting['recordings'][0]['duration_ms'] = 57000
        meeting['capture_epochs']['run-1']['gaps'] = [
            {'source': 'system', 'code': 'route_interrupted', 'start_ms': 12000, 'end_ms': 15000}]
        segment = dict(capture_epoch='run-1', source='system', audio_start_ms=20000, audio_end_ms=20500)
        playback = transcript_playback(meeting, segment, self.wb.writer_for(meeting))
        self.assertEqual((playback['playback_start_ms'], playback['playback_end_ms']), (17000, 17500))
        crossing = dict(segment, audio_start_ms=11000)
        self.assertIsNone(transcript_playback(meeting, crossing, self.wb.writer_for(meeting))['recording_id'])
        next_segment = dict(segment, id='fixture', revision=1, text='第二段', capture_epoch='run-2', audio_start_ms=0)
        self.assertIn('00:01:00', render_transcript(meeting, [next_segment]))

    def test_route_gap_is_local_and_does_not_invent_frames_before_first_input(self):
        self.assertEqual(self.capture(provider='apple_local', sources=('system', 'microphone')).status_code, 200)
        self.assertEqual(self.send(self.event('audio.status', state='running')).status_code, 200)
        gap = self.event('audio.gap', source='microphone', code='route_interrupted',
                         audio_start_ms=0, audio_end_ms=3100)
        self.assertEqual(self.send(gap).status_code, 200)
        self.assertEqual(self.snapshot()['meeting']['capture']['status'], 'running')
        for source in ('system', 'microphone'):
            self.assertEqual(self.send(self.event('audio.recording', seq=2, source=source,
                                                  state='missing', frames_received=0)).status_code, 200)
        reply = self.seal(no_audio=True).get_json()
        self.assertEqual(reply['state'], 'no_audio')
        self.assertEqual([g['source'] for g in reply['gaps']], ['microphone'])
        self.assertEqual(self.end().status_code, 200)

    def test_ended_review_only_restores_original_closed_identity(self):
        self.assertEqual(self.capture(provider='apple_local').status_code, 200)
        path = self.confirm_recording('system')
        moved = path.rename(path.with_suffix('.moved'))
        self.assertEqual(self.seal().get_json()['state'], 'failed')
        release = self.client.post(self.url('capture/release', internal=True), headers=self.native_headers,
                                   json={'capture_epoch': 'run-1', 'sources': ['system'], 'evidence': 'helper_exited'})
        self.assertEqual(release.get_json()['state'], 'pending_review')
        self.assertEqual(self.end().status_code, 200)
        path.write_bytes(moved.read_bytes())
        self.assertEqual(self.seal().get_json()['state'], 'pending_review')
        moved.replace(path)
        self.assertEqual(self.seal().get_json()['state'], 'with_gaps')
        self.assertEqual(self.snapshot()['meeting']['state'], 'ended')

    def test_failed_track_needs_native_handoff_but_does_not_lock_next_capture(self):
        sources = ('system', 'microphone')
        self.assertEqual(self.capture(provider='apple_local', sources=sources).status_code, 200)
        path = self.confirm_recording('system')
        self.assertEqual(self.send(self.event('audio.recording', source='microphone', state='failed',
                                            code='recording_unreadable', frames_received=0)).status_code, 200)
        self.assertEqual(self.seal().get_json()['state'], 'failed')
        self.assertEqual(self.end().status_code, 409)
        def release(headers, epoch='run-1'):
            return self.client.post(self.url('capture/release', internal=True), headers=headers,
                                    json={'capture_epoch': epoch, 'sources': list(sources), 'evidence': 'sealed'})
        self.assertEqual(release(self.agent_headers).status_code, 403)
        self.assertEqual(release(self.native_headers, 'other').status_code, 409)
        self.assertEqual(release(self.native_headers).get_json()['state'], 'pending_review')
        self.assertEqual(self.capture('run-2', provider='apple_local').status_code, 200)
        self.assertEqual(release(self.native_headers).get_json()['state'], 'pending_review')
        self.assertEqual(self.end().status_code, 409)
        self.assertEqual(self.send(self.event('audio.status', state='running', seq=3)).status_code, 409)
        self.assertEqual(self.seal('run-2', no_audio=True).get_json()['state'], 'no_audio')
        self.assertEqual(self.end().status_code, 200)
        self.assertEqual(path.read_bytes(), b'fixture closed recording')
        self.assertEqual(release(self.native_headers).get_json()['state'], 'pending_review')
        self.assertEqual(self.snapshot()['meeting']['state'], 'ended')

    def test_write_failure_without_frames_is_not_a_successful_empty_capture(self):
        self.assertEqual(self.capture(provider='apple_local').status_code, 200)
        failure = self.event('audio.recording', state='failed', frames_received=0, code='recording_failed')
        self.assertEqual(self.send(failure).status_code, 200)
        self.assertEqual(self.seal(no_audio=True).get_json()['state'], 'failed')
        self.assertEqual(self.end().status_code, 409)

    def test_old_capture_completion_cannot_release_next_round_and_empty_round_can_end(self):
        self.assertEqual(self.capture(provider='apple_local').status_code, 200)
        self.assertEqual(self.seal(saved=False, no_audio=True).status_code, 400)
        self.assertEqual(self.seal(no_audio=True).get_json()['state'], 'no_audio')
        self.assertEqual(self.capture(epoch='run-2', provider='apple_local').status_code, 200)
        self.assertEqual(self.send(self.event('asr.status', epoch='unknown', provider='dashscope')).status_code, 409)
        self.assertEqual(self.seal(no_audio=True).get_json()['state'], 'no_audio')
        self.assertEqual(self.end().status_code, 409)
        self.assertEqual(self.send(self.event('asr.status', state='ready')).status_code, 409)
        self.assertEqual(self.seal(epoch='run-2', no_audio=True).get_json()['state'], 'no_audio')
        self.assertEqual(self.end().status_code, 200)

    def test_deepseek_import_keeps_original_partial_transcript_and_failed_position(self):
        self.meeting = self.wb.create(self.owner, NewMeeting(title='文件转写测试', input_kind='audio_file'))
        self.mid = self.meeting['id']
        self.assertEqual(self.authorize(provider='deepseek', kind='file', sources=('file',), audio_digest='a'*64).status_code, 200)
        mismatch = AudioImport(import_id='other', file_name='other.wav', duration_ms=1000, bytes=2048,
                               settings_revision=1, provider='deepseek', audio_digest='b'*64)
        with self.assertRaisesRegex(LiveError, '重新确认上传文件'):
            self.wb.begin_import(self.agent, self.mid, mismatch)
        self.assertEqual(self.client.post(self.url('audio-import', internal=True), headers=self.native_headers, json={
            'provider': 'deepseek', 'import_id': 'job-1', 'file_name': '录音.wav',
            'duration_ms': 130_000, 'bytes': 2048, 'settings_revision': 1, 'audio_digest': 'a'*64,
        }).status_code, 200)
        config = self.session(epoch='job-1', kind='file', sources=('file',)).get_json()
        self.assertEqual(config['endpoint'], 'https://api.deepseek.com/v1/tools/asr')
        self.assertEqual(config['api_key'], self.deepseek_key)
        job = self.snapshot()['meeting']['audio_import']
        original = self.wb.writer_for(self.meeting).path(job['original_path'])
        original.write_bytes(b'fixture imported audio')
        self.assertEqual(self.send(self.event('transcript.final', epoch='job-1', source='file', provider='deepseek',
                                             segment_id='chunk-1', revision=1, audio_start_ms=0, audio_end_ms=90_000,
                                             text='已完成的第一段')).status_code, 200)
        self.assertEqual(self.send(self.event('import.progress', epoch='job-1', source='file',
                                             seq=2, audio_end_ms=90_000)).status_code, 200)
        self.assertEqual(self.end().status_code, 409)
        finish_url = self.url('audio-import/finish', internal=True)
        self.assertEqual(self.client.post(finish_url, headers=self.native_headers,
                                         json={'import_id': 'job-1', 'state': 'completed'}).status_code, 409)
        response = self.client.post(finish_url, headers=self.native_headers,
                                    json={'import_id': 'job-1', 'state': 'failed', 'error': '模拟第二段不可用'})
        self.assertEqual(response.status_code, 200, response.get_json())
        self.assertEqual(response.get_json()['audio_import']['failed_at_ms'], 90_000)
        self.assertTrue(original.is_file())
        transcript = self.wb.transcript(self.owner, self.mid)['content']
        self.assertIn('已完成的第一段', transcript)
        self.assertIn('DeepSeek 官方 ASR', transcript)

    def test_cloud_dashscope_syncs_only_custom_hotwords_and_reauthorizes_on_hotword_edit(self):
        with self.wb.store.transaction() as db:
            self.wb.store._put(db, 'wb_business_memory_settings', self.owner['project_id'],
                               {'enabled': True, 'realtime': False})
            self.wb.store._put(db, 'wb_business_memory_entry', 'mem-private-1', {
                'id': 'mem-private-1', 'project_id': self.owner['project_id'],
                'state': 'active', 'kind': 'term', 'subject': 'PrivateProjectX', 'key': 'SecretAliasY',
            })
            self.wb.store._put(db, 'wb_memory_preference', 'pref-private-1', {
                'id': 'pref-private-1', 'project_id': self.owner['project_id'],
                'state': 'active', 'kind': 'term', 'term': 'PrivatePrefTermZ',
            })

        with patch('live.speech_workbench.DashScopeVocabularySync.sync', return_value='vocab-should-not-fire') as sync_mock:
            self.assertEqual(self.authorize(provider='dashscope', kind='live', sources=('system',)).status_code, 200)
            self.assertEqual(self.capture(epoch='run-zero', provider='dashscope').status_code, 200)
            sess_zero = self.session(epoch='run-zero', kind='live', sources=('system',))
            self.assertEqual(sess_zero.status_code, 200, sess_zero.get_json())
            self.assertNotIn('vocabulary_id', sess_zero.get_json())
            sync_mock.assert_not_called()

        settings = self.wb.provider_settings.current
        self.wb.provider_settings.commit(settings.model_copy(update={
            'revision': settings.revision + 1,
            'speech': settings.speech.model_copy(update={'custom_hotwords': ('海若', 'Vera')}),
        }))
        self.assertEqual(self.session(epoch='run-zero', renew=True).status_code, 409)
        self.assertEqual(self.seal(epoch='run-zero', no_audio=True).status_code, 200)
        # Previous authorization had custom_hotwords=[]; adding custom_hotwords must force re-authorization (409)
        self.assertEqual(self.capture(epoch='run-unauth', provider='dashscope').status_code, 409)

        auth_resp = self.authorize(provider='dashscope', kind='live', sources=('system',))
        self.assertEqual(auth_resp.status_code, 200, auth_resp.get_json())
        self.assertEqual(auth_resp.get_json()['custom_hotwords'], ['海若', 'Vera'])

        with patch('live.speech_workbench.DashScopeVocabularySync.sync', return_value='vocab-custom-only') as sync_mock:
            self.assertEqual(self.capture(epoch='run-custom', provider='dashscope').status_code, 200)
            sess_custom = self.session(epoch='run-custom', kind='live', sources=('system',))
            self.assertEqual(sess_custom.status_code, 200, sess_custom.get_json())
            self.assertEqual(sess_custom.get_json()['vocabulary_id'], 'vocab-custom-only')
            sync_mock.assert_called_once()
            synced_terms = sync_mock.call_args[0][3]
            self.assertEqual(synced_terms, ['海若', 'Vera'])
            self.assertNotIn('PrivateProjectX', synced_terms)
            self.assertNotIn('PrivatePrefTermZ', synced_terms)
            self.assertNotIn('语音转写测试', synced_terms)
            self.assertEqual(self.seal(epoch='run-custom', no_audio=True).status_code, 200)

        # Mid-meeting edit to custom_hotwords invalidates existing speech_authorization until re-confirmed
        settings = self.wb.provider_settings.current
        self.wb.provider_settings.commit(settings.model_copy(update={
            'revision': settings.revision + 1,
            'speech': settings.speech.model_copy(update={'custom_hotwords': ('海若', 'Vera', 'MinerU')}),
        }))
        self.assertEqual(self.capture(epoch='run-edited', provider='dashscope').status_code, 409)
        self.assertEqual(self.authorize(provider='dashscope', kind='live', sources=('system',)).status_code, 200)
        self.assertEqual(self.capture(epoch='run-edited', provider='dashscope').status_code, 200)

    def test_dashscope_dynamic_vocabulary_follows_effective_account_at_session_claim(self):
        self.assertEqual(self.client.put('/live/v2/settings/speech', headers=self.owner_headers, json={
            'revision': 1, 'live_provider': 'dashscope', 'file_provider': 'deepseek', 'fallback_to_apple': True,
            'custom_hotwords': ['合成云杉', '合成样机'],
        }).status_code, 200)
        calls = []
        replacement_key = 'fixture-second-dashscope-account'

        def local_transport(url, *, headers, json, **options):
            self.assertEqual(url, 'https://dashscope.aliyuncs.com/api/v1/services/audio/asr/customization')
            self.assertFalse(options['allow_redirects'])
            account = {f'Bearer {self.dash_key}': 'first', f'Bearer {replacement_key}': 'second'}[headers['Authorization']]
            self.assertEqual({item['text'] for item in json['input']['vocabulary']}, {'合成云杉', '合成样机'})
            calls.append(account)

            class Reply:
                status_code = 200

                @staticmethod
                def json():
                    return {'output': {'vocabulary_id': f'fixture-{account}-wordlist'}}

            return Reply()

        def select_scope_and_claim(epoch, expected):
            self.assertEqual(self.authorize().status_code, 200)
            self.assertEqual(self.capture(epoch=epoch).status_code, 200)
            response = self.session(epoch=epoch)
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.get_json()['vocabulary_id'], expected)
            self.assertEqual(self.seal(epoch=epoch, no_audio=True).status_code, 200)

        with patch('requests.Session.post', side_effect=local_transport):
            self.assertEqual(self.capture(epoch='requires-consent').status_code, 409)
            self.assertEqual(calls, [])
            select_scope_and_claim('account-first-1', 'fixture-first-wordlist')
            select_scope_and_claim('account-first-2', 'fixture-first-wordlist')

            test_path = '/live/v2/settings/speech/tests'
            config = {'api_key': replacement_key}
            revision = self.wb.provider_settings.current.revision
            test = self.client.post(test_path, headers=self.owner_headers, json={
                'provider': 'dashscope', 'kind': 'live', 'revision': revision, 'config': config,
            })
            self.assertEqual(test.status_code, 201)
            test_url = test_path + '/' + test.get_json()['test_id']
            test_headers = {**self.owner_headers, 'X-ZSJH-Speech-Token': 'fixture-speech-token'}
            self.assertEqual(self.client.post(test_url + '/session', headers=test_headers, json={}).status_code, 200)
            result = self.client.post(test_url + '/result', headers=test_headers, json={
                'text': '语音转写，完整识别', 'succeeded': True, 'sample_version': TEST_SAMPLE_VERSION,
            })
            self.assertEqual(result.get_json()['status'], 'passed')
            self.assertEqual(self.client.put('/live/v2/settings/speech', headers=self.owner_headers, json={
                'revision': revision, 'provider': 'dashscope', 'config': config, 'live_provider': 'dashscope',
                'file_provider': 'deepseek', 'fallback_to_apple': True, 'test_ids': {'live': test.get_json()['test_id']},
            }).status_code, 200)
            select_scope_and_claim('account-second-1', 'fixture-second-wordlist')
            select_scope_and_claim('account-second-2', 'fixture-second-wordlist')
        self.assertEqual(calls, ['first', 'second'])

    def test_system_sleep_audio_gap_persists_4_key_gaps_links_partial_recording_and_clears_on_resume(self):
        self.assertEqual(self.capture(epoch='run-1', provider='apple_local', sources=('microphone',)).status_code, 200)
        rec = next(r for r in self.snapshot()['meeting']['recordings']
                   if r['source'] == 'microphone' and r['epoch'] == 'run-1')
        rec_path = self.wb.writer_for(self.meeting).path(rec['path'])
        rec_path.write_bytes(b'partial sleep recording bytes')

        sleep_gap = {
            'meeting_id': self.mid,
            'capture_epoch': 'run-1',
            'source': 'system',
            'stream_id': 'control-run-1',
            'seq': 1,
            'occurred_at': self.now,
            'type': 'audio.gap',
            'code': 'system_sleep',
            'detail': '系统休眠，录音已暂停并保存前段可用音频',
            'audio_start_ms': 12_000,
            'audio_end_ms': 12_500,
        }
        self.assertEqual(self.send(sleep_gap).status_code, 200)
        self.assertEqual(self.send({
            'meeting_id': self.mid,
            'capture_epoch': 'run-1',
            'source': 'microphone',
            'stream_id': 'microphone',
            'seq': 1,
            'occurred_at': self.now,
            'type': 'audio.recording',
            'state': 'partial',
            'frames_received': 16_000 * 12,
            'audio_end_ms': 12_000,
        }).status_code, 200)
        self.assertEqual(self.send({
            'meeting_id': self.mid,
            'capture_epoch': 'run-1',
            'source': 'system',
            'stream_id': 'control-run-1',
            'seq': 2,
            'occurred_at': self.now,
            'type': 'audio.status',
            'state': 'stopped',
        }).status_code, 200)

        sealed = self.seal(epoch='run-1', saved=True)
        self.assertEqual(sealed.status_code, 200, sealed.get_json())
        self.assertEqual(sealed.get_json()['state'], 'with_gaps')

        snap = self.snapshot()
        epoch_gaps = snap['meeting']['capture_epochs']['run-1']['gaps']
        self.assertEqual(len(epoch_gaps), 1)
        self.assertEqual(set(epoch_gaps[0].keys()), {'source', 'start_ms', 'end_ms', 'code'})
        self.assertEqual(epoch_gaps[0], {
            'source': 'microphone',
            'start_ms': 12_000,
            'end_ms': 12_500,
            'code': 'system_sleep',
        })
        self.assertEqual(snap['meeting']['capture'].get('interrupted_code'), 'system_sleep')
        self.assertEqual(len(snap['speech_gaps']), 1)
        self.assertEqual(snap['speech_gaps'][0]['code'], 'system_sleep')
        self.assertEqual(snap['speech_gaps'][0]['source'], 'microphone')
        self.assertEqual(snap['speech_gaps'][0]['recording_id'], rec['id'])

        # Starting the next round deterministically clears interrupted_code and interrupted_epoch
        self.assertEqual(self.capture(epoch='run-2', provider='apple_local', sources=('microphone',)).status_code, 200)
        snap_resumed = self.snapshot()
        self.assertNotIn('interrupted_code', snap_resumed['meeting'].get('capture') or {})
        self.assertNotIn('interrupted_epoch', snap_resumed['meeting'].get('capture') or {})

    def test_vocabulary_destination_disclosure_dual_to_single_reconsent_and_multi_sleep_epoch_attribution(self):
        # 1. Public speech settings expose DashScope vocabulary customization URL
        public_settings = self.client.get('/live/v2/settings', headers=self.owner_headers).get_json()
        dash_dest = public_settings['speech']['providers']['dashscope']['destinations']
        self.assertEqual(dash_dest['vocabulary'], 'https://dashscope.aliyuncs.com/api/v1/services/audio/asr/customization')

        # Configure custom hotwords so vocabulary_destination participates in authorization scope
        settings = self.wb.provider_settings.current
        self.wb.provider_settings.commit(settings.model_copy(update={
            'revision': settings.revision + 1,
            'speech': settings.speech.model_copy(update={'custom_hotwords': ('海若', 'Vera')}),
        }))

        # 2. Authorize dual-source ('system', 'microphone'), then verify narrowing to single source forces 409 re-authorization
        dual_auth = self.authorize(provider='dashscope', kind='live', sources=('system', 'microphone'))
        self.assertEqual(dual_auth.status_code, 200, dual_auth.get_json())
        self.assertEqual(
            dual_auth.get_json()['vocabulary_destination'],
            'https://dashscope.aliyuncs.com/api/v1/services/audio/asr/customization',
        )
        self.assertEqual(self.capture(epoch='narrow-sys', provider='dashscope', sources=('system',)).status_code, 409)
        self.assertEqual(self.capture(epoch='narrow-mic', provider='dashscope', sources=('microphone',)).status_code, 409)
        # Re-authorizing exact single source succeeds
        self.assertEqual(self.authorize(provider='dashscope', kind='live', sources=('system',)).status_code, 200)

        # 3. Multi-round sleep: Round 1 saves partial audio; Round 2 sleeps immediately with no_audio
        self.assertEqual(self.capture(epoch='sleep-r1', provider='apple_local', sources=('microphone',)).status_code, 200)
        rec1 = next(r for r in self.snapshot()['meeting']['recordings']
                    if r['source'] == 'microphone' and r['epoch'] == 'sleep-r1')
        self.wb.writer_for(self.meeting).path(rec1['path']).write_bytes(b'round 1 saved audio')
        self.assertEqual(self.send({
            'meeting_id': self.mid, 'capture_epoch': 'sleep-r1', 'source': 'system',
            'stream_id': 'control-sleep-r1', 'seq': 1, 'occurred_at': self.now,
            'type': 'audio.gap', 'code': 'system_sleep', 'audio_start_ms': 5000, 'audio_end_ms': 5200,
        }).status_code, 200)
        self.assertEqual(self.send({
            'meeting_id': self.mid, 'capture_epoch': 'sleep-r1', 'source': 'microphone',
            'stream_id': 'microphone', 'seq': 1, 'occurred_at': self.now,
            'type': 'audio.recording', 'state': 'partial', 'frames_received': 80_000, 'audio_end_ms': 5000,
        }).status_code, 200)
        self.assertEqual(self.seal(epoch='sleep-r1', saved=True).get_json()['state'], 'with_gaps')

        self.assertEqual(self.capture(epoch='sleep-r2', provider='apple_local', sources=('microphone',)).status_code, 200)
        self.assertEqual(self.send({
            'meeting_id': self.mid, 'capture_epoch': 'sleep-r2', 'source': 'system',
            'stream_id': 'control-sleep-r2', 'seq': 1, 'occurred_at': self.now,
            'type': 'audio.gap', 'code': 'system_sleep', 'audio_start_ms': 0, 'audio_end_ms': 0,
        }).status_code, 200)
        self.assertEqual(self.send({
            'meeting_id': self.mid, 'capture_epoch': 'sleep-r2', 'source': 'microphone',
            'stream_id': 'microphone', 'seq': 1, 'occurred_at': self.now,
            'type': 'audio.recording', 'state': 'missing', 'frames_received': 0, 'audio_end_ms': 0,
        }).status_code, 200)
        self.assertEqual(self.seal(epoch='sleep-r2', saved=True, no_audio=True).get_json()['state'], 'no_audio')

        snap = self.snapshot()
        self.assertEqual(snap['meeting']['capture']['interrupted_code'], 'system_sleep')
        self.assertEqual(snap['meeting']['capture']['interrupted_epoch'], 'sleep-r2')
        gaps_by_epoch = {g['capture_epoch']: g for g in snap['speech_gaps']}
        self.assertEqual(gaps_by_epoch['sleep-r1']['epoch_state'], 'with_gaps')
        self.assertEqual(gaps_by_epoch['sleep-r1']['recording_state'], 'partial')
        self.assertEqual(gaps_by_epoch['sleep-r2']['epoch_state'], 'no_audio')
        self.assertEqual(gaps_by_epoch['sleep-r2']['recording_state'], 'missing')

    def test_unrelated_caf_and_model_saves_preserve_cloud_and_local_speech_restart_including_concurrent_hotword_sync(self):
        from live.provider_settings import ProviderSettings

        settings = self.wb.provider_settings
        settings.commit(settings.current.model_copy(update={
            'revision': settings.current.revision + 1,
            'speech': settings.current.speech.model_copy(update={'custom_hotwords': ('合成云杉',)}),
        }))
        self.assertEqual(self.authorize(source_revision=0).status_code, 200)
        self.assertEqual(self.client.post(self.url('recordings', internal=True), headers=self.native_headers, json={
            'provider': 'dashscope', 'recording_id': 'run-1', 'sources': ['system'],
            'settings_revision': settings.current.revision, 'source_revision': 0,
        }).status_code, 200)
        self.confirm_recording('system', epoch='run-1')
        self.assertEqual(self.seal(epoch='run-1').get_json()['state'], 'complete')

        # Save unrelated CAF archive setting and model timeout setting.
        caf_resp = self.client.put('/live/v2/settings/archive', headers=self.owner_headers, json={
            'revision': settings.current.revision, 'keep_original_caf': True,
        })
        self.assertEqual(caf_resp.status_code, 200, caf_resp.get_json())
        model_draft = settings.current.model_dump()
        model_draft['model']['api_key'] = None
        model_draft['search']['api_key'] = None
        model_draft['model']['timeout_seconds'] = 240
        save_resp = self.client.put('/live/v2/settings', headers=self.owner_headers, json=model_draft)
        self.assertEqual(save_resp.status_code, 200, save_resp.get_json())
        self.assertEqual(save_resp.get_json()['speech']['lease_revisions']['dashscope']['live'], 2)
        self.assertEqual(settings.current.revision, 4)

        # Simulate process restart with persisted .speech-state.json; restart capture without re-authorizing.
        reopened = ProviderSettings(settings.path)
        self.assertEqual(reopened.speech_lease_revisions[('dashscope', 'live')], 2)
        self.wb.provider_settings = reopened
        self.assertEqual(self.client.post(self.url('recordings', internal=True), headers=self.native_headers, json={
            'provider': 'dashscope', 'recording_id': 'run-2', 'sources': ['system'],
            'settings_revision': reopened.current.revision, 'source_revision': 0,
        }).status_code, 200)

        # Concurrent CAF flip while DashScope hotword sync runs outside locks must not 409 speech_session.
        def sync_with_concurrent_caf(_base, _key, _model, _terms):
            reopened.commit(reopened.current.model_copy(update={
                'revision': reopened.current.revision + 1, 'keep_original_caf': False,
            }))
            return 'vocab-synthetic-1'

        with patch.object(self.wb._get_vocab_sync(), 'sync', side_effect=sync_with_concurrent_caf):
            sess = self.session(epoch='run-2')
        self.assertEqual(sess.status_code, 200, sess.get_json())
        self.assertEqual(sess.get_json()['vocabulary_id'], 'vocab-synthetic-1')
        self.confirm_recording('system', epoch='run-2', seq=2)
        self.assertEqual(self.seal(epoch='run-2').get_json()['state'], 'complete')

        # Simulate N-1 rollback advancing providers.json revision on disk without .speech-state.json update.
        raw_disk = json.loads(reopened.path.read_text(encoding='utf-8'))
        raw_disk['revision'] = reopened.current.revision + 1
        reopened.path.write_text(json.dumps(raw_disk), encoding='utf-8')
        self.wb.provider_settings = ProviderSettings(reopened.path)
        self.assertEqual(self.client.post(self.url('recordings', internal=True), headers=self.native_headers, json={
            'provider': 'dashscope', 'recording_id': 'run-3', 'sources': ['system'],
            'settings_revision': self.wb.provider_settings.current.revision, 'source_revision': 0,
        }).status_code, 409)
