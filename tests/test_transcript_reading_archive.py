"""Product lifecycle and publication fencing, using only synthetic records."""

import hashlib
import os
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

from live.store import LiveError
from live.transcript_reading import render_reading_html
from live.transcript_reading_archive import _sound_offsets
from live_api import create_app


class InterruptedPublication(BaseException):
    pass


class TranscriptReadingArchiveTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        with patch.dict(os.environ, {}, clear=True):
            self.app = create_app(self.root / 'state.sqlite3', {
                'TESTING': True, 'WORKBENCH_ROOT': self.root / 'meetings',
                'WORKBENCH_CAPABILITIES': {'audio_enabled': True},
                'WORKBENCH_SPEECH_TOKEN': 'fixture-speech-token',
                'WORKBENCH_SETTINGS_PATH': self.root / 'provider_settings.json',
            })
        self.wb = self.app.extensions['workbench']
        members = self.wb.store.seed(fixture=True)['members']
        self.owner = {'Authorization': 'Bearer ' + members[0]['token']}
        self.member = {'Authorization': 'Bearer ' + members[1]['token']}
        self.agent = {'Authorization': 'Bearer ' + members[-1]['token']}
        self.speech = {**self.agent, 'X-ZSJH-Speech-Token': 'fixture-speech-token'}
        self.client = self.app.test_client()

    def get(self, path, expected=200, headers=None):
        response = self.client.get(path, headers=headers if headers is not None else self.owner)
        self.assertEqual(response.status_code, expected, response.get_json())
        return response.get_json()

    def post(self, path, payload, expected=200, headers=None):
        response = self.client.post(path, json=payload, headers=headers if headers is not None else self.owner)
        self.assertEqual(response.status_code, expected, response.get_json())
        return response.get_json()

    def new(self, title='合成阅读版标题', kind='live'):
        return self.post('/live/v2/meetings', {'title': title, 'input_kind': kind,
                         'data_scope': 'synthetic', 'permissions': {}}, expected=201)['id']

    def base(self, mid):
        return f'/live/v2/meetings/{mid}'

    def meeting(self, mid):
        return self.get(self.base(mid) + '/snapshot')['meeting']

    def folder(self, mid):
        return self.root / 'meetings' / self.meeting(mid)['directory']

    def current(self, mid):
        return self.folder(mid) / self.get(self.base(mid) + '/transcript-reading')['filename']

    def end(self, mid, expected=200):
        return self.post(self.base(mid) + '/controls', {'action': 'end'}, expected=expected)

    def manual(self, mid, text='本条是合成文字补充。'):
        return self.post(self.base(mid) + '/utterances', {'text': text})

    def event(self, mid, n, kind='transcript.final', source='microphone', epoch='track', expected=200, **extra):
        base = dict(meeting_id=mid, capture_epoch=epoch, source=source, stream_id=f'{source}-{epoch}',
                    seq=n, type=kind, occurred_at='2026-12-21T09:00:00Z')
        if kind.startswith('transcript.'):
            base.update(audio_start_ms=0, audio_end_ms=900, text='金额不是 12 万元，正在讨论 120 万元。',
                        revision=1, segment_id=f's{n}')
        return self.post('/internal' + self.base(mid) + '/audio-events', {**base, **extra},
                         expected=expected, headers=self.agent)

    def recording(self, mid, *, tracked=True):
        args = {'recording_id': 'track', 'sources': ['microphone'], 'provider': 'apple_local'}
        if tracked:
            args['settings_revision'] = self.wb.provider_settings.current.revision
        self.post('/internal' + self.base(mid) + '/recordings', args, headers=self.speech)
        row = self.meeting(mid)['recordings'][0]
        path = self.root / 'meetings' / row['path']
        path.write_bytes(b'synthetic closed container, no microphone access')
        return path

    def seal(self, mid):
        self.event(mid, 8, 'audio.recording', state='saved', frames_received=32000, audio_end_ms=2000)
        self.event(mid, 9, 'audio.status', state='stopped')
        seal = self.post(self.base(mid) + '/capture/finish', {'capture_epoch': 'track', 'saved': True},
                         headers=self.speech)
        self.assertEqual(seal['state'], 'complete')

    def make_due(self, mid, seconds=16):
        clock = self.meeting(mid).get('ended_at', 0) + seconds
        with patch('live.transcript_reading_archive.time.time', return_value=clock):
            return self.wb.publish_due_transcript_readings()

    def begin_import(self, mid, *, write_source=True):
        audio = b'synthetic source file, not a real recording:' + mid.encode('ascii')
        job = {'import_id': 'import', 'file_name': '合成音频.wav', 'duration_ms': 2000,
               'bytes': len(audio), 'audio_digest': hashlib.sha256(audio).hexdigest()}
        self.post('/internal' + self.base(mid) + '/audio-import', job, headers=self.agent)
        if write_source:
            imported = self.meeting(mid)['audio_import']
            (self.root / 'meetings' / imported['original_path']).write_bytes(audio)
            self.event(mid, 9, 'audio.recording', source='file', epoch='import',
                       state='saved', frames_received=32000, audio_end_ms=2000)
        return job

    def finish(self, mid, state='completed', job='import'):
        return self.post('/internal' + self.base(mid) + '/audio-import/finish', {
            'import_id': job, 'state': state}, headers=self.agent)

    def test_realtime_waits_for_shared_tail_and_does_not_change_raw_bytes(self):
        mid = self.new()
        self.recording(mid)
        self.event(mid, 1)
        self.event(mid, 2, kind='transcript.interim', text='不应该进入文件')
        self.end(mid, expected=409)
        self.seal(mid)
        raw_before = (self.folder(mid) / '02-全量转录.md').read_bytes()
        self.assertEqual(list(self.folder(mid).glob('*.html')), [])
        self.end(mid)
        self.assertEqual(self.meeting(mid)['transcript_reading'], {'state': 'pending'})
        self.assertFalse(self.make_due(mid, 5))
        self.assertTrue(self.make_due(mid, 5.01))
        result = self.current(mid)
        code = result.read_text()
        self.assertIn('00:00:00', code)
        self.assertNotIn('不应该进入文件', code)
        self.assertIn('金额不是 12 万元，正在讨论 120 万元。', code)
        self.assertEqual((self.folder(mid) / '02-全量转录.md').read_bytes(), raw_before)
        self.assertIn('S0001', self.get(self.base(mid) + '/transcript')['content'])
        self.assertNotIn('S0001', code)
        index = self.meeting(mid)
        self.assertEqual(index['index_state'], 'saved')
        self.assertIn('转写阅读版（HTML，本次当前稿）', (self.root / 'meetings' / index['index_path']).read_text())
        self.assertEqual(result.stat().st_mode & 0o777, 0o600)
        self.assertFalse(self.make_due(mid))

    def test_legacy_tail_revision_retraction_and_duplicate_ingest(self):
        mid = self.new()
        self.recording(mid, tracked=False)
        self.event(mid, 1, text="旧版将会更新。")
        self.event(mid, 2, text="不可继续转发的合成旧字句")
        self.end(mid)
        self.event(mid, 4, text="尾部有效稿。", segment_id='s1', revision=2)
        self.event(mid, 5, kind='transcript.retracted', text='', segment_id='s2', revision=2)
        self.event(mid, 5, kind='transcript.retracted', text='', segment_id='s2', revision=2)
        self.event(mid, 8, kind='audio.recording', state='saved', frames_received=32000, audio_end_ms=2000)
        self.assertFalse(self.make_due(mid, 15))
        self.assertTrue(self.make_due(mid, 15.01))
        text = self.current(mid).read_text()
        self.assertIn("尾部有效稿。", text)
        self.assertNotIn("不可继续转发的合成旧字句", text)
        self.assertNotIn("旧版将会更新。", text)
        self.assertNotIn('aria-label="录音相对时间', text)

    def test_audio_import_produces_ready_in_active_and_never_on_failed_manual_end(self):
        mid = self.new(kind='audio_file')
        self.begin_import(mid)
        self.event(mid, 1, source='file', epoch='import')
        self.assertEqual(list(self.folder(mid).glob('*.html')), [])
        self.finish(mid)
        self.assertEqual(self.meeting(mid)['state'], 'active')
        first = self.current(mid)
        self.assertIn('00:00:00', first.read_text())

        for terminal in ('failed', 'cancelled'):
            with self.subTest(terminal=terminal):
                other = self.new(kind='audio_file')
                self.begin_import(other, write_source=False)
                self.event(other, 1, source='file', epoch='import')
                self.finish(other, terminal)
                self.end(other)
                self.assertNotIn('transcript_reading', self.meeting(other))
                self.assertFalse(self.make_due(other))
                self.assertEqual(list(self.folder(other).glob('*.html')), [])

    def test_failed_retranscription_retains_current_and_accepted_change_updates(self):
        mid = self.new(kind='audio_file')
        job = self.begin_import(mid)
        self.event(mid, 1, source='file', epoch='import', text='按合同办理。')
        self.finish(mid)
        first = self.current(mid)
        self.end(mid)
        for status in ('failed', 'completed'):
            self.post('/internal' + self.base(mid) + '/audio-import/retranscribe',
                      {**job, 'import_id': 'redo-' + status}, headers=self.speech)
            self.event(mid, 1, source='file', epoch='redo-' + status, text='按计划办理。')
            self.finish(mid, status, job='redo-' + status)
            if status == 'failed':
                self.assertEqual(self.current(mid), first)
        second = self.current(mid)
        self.assertNotEqual(first, second)
        self.assertIn('转写待核对', second.read_text())
        self.assertIn('按合同办理。', second.read_text())
        self.assertNotIn('按计划办理。', second.read_text())
        self.assertTrue(first.is_file())

    def test_active_import_adds_manual_text_and_keeps_original_archive_anchors(self):
        mid = self.new(kind='audio_file')
        self.begin_import(mid)
        self.event(mid, 1, source='file', epoch='import')
        self.finish(mid)
        old = self.current(mid).read_bytes()
        self.manual(mid, '附言：原文里说的是 12/120。')
        self.assertEqual(self.meeting(mid)['transcript_reading']['state'], 'pending')
        self.get(self.base(mid) + '/transcript-reading', expected=409)
        self.wb.publish_due_transcript_readings()
        new = self.current(mid).read_text()
        self.assertNotEqual(new.encode(), old)
        self.assertIn('附言：原文里说的是 12/120。', new)
        self.assertEqual(new.count('aria-label="录音相对时间'), 1)

    def test_forbidden_http_and_history_are_read_only(self):
        mid = self.new(kind='audio_file')
        self.begin_import(mid)
        self.event(mid, 1, source='file', epoch='import')
        self.finish(mid)
        endpoint = self.base(mid) + '/transcript-reading'
        self.get(endpoint, expected=403, headers=self.member)
        self.assertNotIn('transcript_reading', self.get(self.base(mid) + '/snapshot', headers=self.member)['meeting'])
        self.post(endpoint + '/retry', {}, expected=403, headers=self.member)
        strangers = self.wb.store.seed(synthetic=True)['members']
        self.get(endpoint, expected=403, headers={'Authorization':'Bearer '+strangers[0]['token']})

        owner = self.wb.store.authenticate(self.owner['Authorization'].split()[-1])
        with self.wb.store.transaction() as db:
            row = self.wb.store._get(db, 'wb_meeting', mid)
            old_path = self.root / 'meetings' / row['directory'] / row['transcript_reading']['last_saved']['filename']
            row.pop('transcript_reading')  # Represents a pre-upgrade meeting.
            self.wb._save(db, row)
        old_path.unlink()
        self.wb.rename_meeting(owner, mid, '改名的历史会议')
        self.end(mid)
        self.wb.recover()
        self.assertFalse(self.make_due(mid))
        self.assertEqual(list(self.folder(mid).glob('*.html')), [])

    def test_disk_failure_retries_locally_and_never_overwrites_user_file(self):
        mid = self.new()
        self.manual(mid)
        self.end(mid)
        occupied = self.folder(mid) / '02-转写阅读版.html'
        occupied.write_bytes('用户已经有的文件'.encode())
        with patch('live.transcript_reading_archive._publish_no_clobber', side_effect=OSError):
            self.assertTrue(self.make_due(mid))
        self.assertEqual(self.meeting(mid)['transcript_reading'], {'state':'save_failed','failure':'html'})
        self.assertIn("本条是合成文字补充。", self.get(self.base(mid) + '/files/transcript')['content'])
        due = self.meeting(mid)['ended_at'] + 16
        with patch('live.transcript_reading_archive.time.time', return_value=due):
            self.post(self.base(mid) + '/transcript-reading/retry', {})
        new = self.current(mid)
        self.assertEqual(new.name, '02-转写阅读版-v2.html')
        self.assertEqual(occupied.read_bytes(), '用户已经有的文件'.encode())
        new.write_text('用户在应用外手改')
        self.get(self.base(mid) + '/transcript-reading', expected=409)
        with patch('live.transcript_reading_archive.time.time', return_value=due):
            self.post(self.base(mid) + '/transcript-reading/retry', {})
        self.assertEqual(self.current(mid).name, '02-转写阅读版-v3.html')
        self.assertEqual(new.read_text(), '用户在应用外手改')

    def test_durable_plan_recovers_same_published_orphan_after_interruption(self):
        mid = self.new()
        self.manual(mid)
        self.end(mid)
        with patch('live.transcript_reading_archive._sync_directory', side_effect=InterruptedPublication):
            with self.assertRaises(InterruptedPublication):
                self.make_due(mid)
        files = list(self.folder(mid).glob('*.html'))
        self.assertEqual(len(files), 1)
        self.assertEqual(self.meeting(mid)['transcript_reading']['state'], 'pending')
        original_inode = files[0].stat().st_ino
        self.assertTrue(self.make_due(mid))
        self.assertEqual(list(self.folder(mid).glob('*.html')), files)
        self.assertEqual(self.current(mid).stat().st_ino, original_inode)

    def test_approved_deletion_removes_current_share_and_fences_old_work(self):
        mid = self.new(kind='audio_file')
        self.begin_import(mid)
        self.event(mid, 1, source='file', epoch='import')
        self.finish(mid)
        path = self.current(mid)
        response = self.client.delete(self.base(mid), json={'confirmation': mid}, headers=self.owner)
        self.assertEqual(response.status_code, 200, response.get_json())
        self.assertFalse(path.exists())
        self.wb.publish_transcript_reading(mid)
        self.assertFalse(path.parent.exists())

    def test_pending_first_publish_recovered_by_production_tick_without_history(self):
        from live.workbench_runtime import WorkbenchRuntime
        m = self.new()
        self.manual(m)
        self.end(m)
        self.assertEqual(self.meeting(m)['transcript_reading']['state'], 'pending')
        plain = self.new()
        self.manual(plain)
        # Existing startup changes unrelated capture runtime state only; the
        # due job remains durable and the unregistered meeting stays untouched.
        self.wb.recover()
        run = WorkbenchRuntime(self.wb, None, None)
        self.addCleanup(run.close)
        with patch('live.transcript_reading_archive.time.time', return_value=self.meeting(m)['ended_at'] + 16):
            run.tick()
        self.assertTrue(self.current(m).is_file())
        self.assertNotIn('transcript_reading', self.meeting(plain))

    def test_no_complete_html_if_original_failed_or_all_rows_absent(self):
        no_text = self.new()
        self.end(no_text)
        self.make_due(no_text)
        self.assertEqual(self.meeting(no_text)['transcript_reading'], {'state':'empty'})
        self.assertEqual(list(self.folder(no_text).glob('*.html')), [])
        m = self.new(kind='audio_file')
        self.begin_import(m)
        self.event(m, 1, source='file', epoch='import')
        with patch.object(self.wb, '_archive_file', return_value={'state':'save_failed'}):
            self.finish(m)
        self.assertEqual(self.meeting(m)['transcript_reading'], {'state':'save_failed','failure':'original'})
        self.assertEqual(list(self.folder(m).glob('*.html')), [])
        self.post(self.base(m) + '/transcript-reading/retry', {})
        self.assertTrue(self.current(m).is_file())

    def test_time_binding_rejects_other_tracks_and_escaping_is_literal(self):
        job = {'input_kind':'live','recordings':[{'state':'saved','source':'microphone','epoch':'e1',
                 'closed_identity':[1,2,3], 'duration_ms':5000}],
                 'capture_epochs':{'e1':{'state':'complete','sources':['microphone']}}}
        base = {'type':'transcript.final','source':'microphone','capture_epoch':'e1',
                'audio_start_ms':0,'audio_end_ms':1000, 'text':'　原话 12/120，不是 12%。<确认> & 下一行。'}
        self.assertEqual(_sound_offsets(job, [base]), {0:0})
        self.assertEqual(_sound_offsets(job, [base, {**base, 'source':'system'}]), {})
        self.assertEqual(_sound_offsets(job, [{**base, 'audio_end_ms':6000}]), {})
        self.assertEqual(_sound_offsets(job, [{**base, 'capture_epoch':'manual'}]), {})
        result = render_reading_html({'title':'<复核> & 记录','created_at':datetime(2026,12,21,12).timestamp()},
                                    [base],version=1,sound_offsets={0:0})
        self.assertIn('　原话 12/120，不是 12%。&lt;确认&gt; &amp; 下一行。', result)
        self.assertIn('&lt;复核&gt; &amp; 记录', result)
        self.assertIn('00:00:00', result)
