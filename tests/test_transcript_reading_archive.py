"""Product lifecycle and publication fencing, using only synthetic records."""

import hashlib
import os
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, contextmanager
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

from live.store import LiveError
from live.transcript_refiner import TranscriptRefinementEdit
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

    @contextmanager
    def no_new_dispatch(self):
        with ExitStack() as stack:
            gates = [stack.enter_context(patch.object(owner, name)) for owner, name in (
                (self.wb, "_queue_summary"),
                (self.wb, "_summary_allowed"),
                (self.wb, "_maybe_queue_auto_claim_audit"),
                (self.wb.business_memory, "schedule"),
            )]
            yield
            for gate in gates:
                gate.assert_not_called()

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

    def index(self, mid):
        with self.wb.store.read_transaction() as db:
            meeting = self.wb.store._get(db, "wb_meeting", mid)
            self.assertEqual(meeting['index_state'], 'saved')
            return self.root / 'meetings' / meeting['index_path']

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

    def test_live_stop_end_and_recovery_share_one_background_archive(self):
        self.wb.background_archives = True
        mid = self.new()
        self.recording(mid)
        self.event(mid, 1)
        with patch.object(self.wb, 'archive_meeting', side_effect=AssertionError('inline archive')):
            self.seal(mid)
            self.end(mid)
            self.end(mid, expected=409)
            self.assertEqual(self.meeting(mid)['state'], 'ended')
            self.wb.recover()
            self.assertEqual(self.meeting(mid)['state'], 'ended')
            self.assertNotIn('end_grant', self.meeting(mid)['transcript_reading'])
        with patch.object(self.wb, 'archive_meeting', wraps=self.wb.archive_meeting) as publish:
            self.assertTrue(self.make_due(mid))
            self.assertFalse(self.make_due(mid))
            self.assertEqual(publish.call_count, 1)
        self.assertEqual(self.meeting(mid)['base_files']['transcript']['state'], 'saved')
        self.assertEqual(self.meeting(mid)['transcript_reading']['state'], 'ready')

    def test_desktop_runtime_returns_end_before_archive_and_preserves_next_meeting(self):
        from live.workbench_runtime import WorkbenchRuntime

        mid = self.new()
        self.manual(mid)
        entered, release, completed = threading.Event(), threading.Event(), threading.Event()
        original = self.wb.archive_meeting

        def stalled(target, **kwargs):
            self.assertNotEqual(threading.current_thread(), caller)
            entered.set()
            if not release.wait(10):
                raise TimeoutError('archive was never released')
            result = original(target, **kwargs)
            completed.set()
            return result

        caller = threading.current_thread()
        runtime = WorkbenchRuntime.configured(self.wb).start()
        self.addCleanup(runtime.close)
        with patch.object(self.wb, 'archive_meeting', side_effect=stalled):
            try:
                self.end(mid)
                self.assertEqual(self.meeting(mid)['state'], 'ended')
                self.assertTrue(entered.wait(10))
                self.assertFalse(completed.is_set())
                next_mid = self.new()
            finally:
                release.set()
            self.assertTrue(completed.wait(5))
        self.assertEqual(self.meeting(next_mid)['state'], 'active')
        self.assertEqual(self.meeting(mid)['base_files']['transcript']['state'], 'saved')

    def test_live_pause_is_archived_without_ending_or_enrolling_reading(self):
        self.wb.background_archives = True
        mid = self.new()
        self.recording(mid)
        self.event(mid, 1)
        with patch.object(self.wb, 'archive_meeting', side_effect=AssertionError('inline archive')):
            self.seal(mid)
        with patch('live.transcript_reading_archive.time.time', return_value=self.meeting(mid)['created_at'] + 60):
            self.assertTrue(self.wb.publish_due_transcript_readings())
            self.assertFalse(self.wb.publish_due_transcript_readings())
        m = self.meeting(mid)
        self.assertEqual(m['state'], 'active')
        self.assertNotIn('transcript_reading', m)
        self.assertEqual(m['base_files']['transcript']['state'], 'saved')

    def test_paused_index_contention_preserves_pending_until_retry_or_end(self):
        from live.transcript_reading_archive import _stage_slot
        self.wb.background_archives = True
        publish = self.wb._publish_archive_index
        for end_first in (False, True):
            mid = self.new()
            self.recording(mid)
            self.event(mid, 1)
            self.seal(mid)

            def contend(*args, **kwargs):
                with ExitStack() as stack:
                    with self.wb.store.read_transaction() as db:
                        row = self.wb.store._get(db, 'wb_meeting', mid)
                        peer = stack.enter_context(self.wb._bound_reading_directory(db, row, self.wb.writer_for(row)))
                    with _stage_slot(peer):
                        return publish(*args, **kwargs)

            clock = self.meeting(mid)['created_at'] + 60
            with patch('live.transcript_reading_archive.time.time', return_value=clock):
                with patch.object(self.wb, '_publish_archive_index', side_effect=contend) as blocked:
                    self.assertTrue(self.wb.publish_due_transcript_readings())
                    blocked.assert_called_once()
                self.assertTrue(self.meeting(mid).get('transcript_archive_pending'))
                if end_first:
                    self.manual(mid, '暂停后补充')
                    self.end(mid)
                else:
                    self.wb.recover()
                    self.assertTrue(self.wb.publish_due_transcript_readings())
                    self.assertFalse(self.wb.publish_due_transcript_readings())
                    self.assertIn('全量转录', self.index(mid).read_text())
                    self.end(mid)
            self.assertTrue(self.make_due(mid))
            self.assertFalse(self.make_due(mid))
            self.assertEqual('暂停后补充' in self.current(mid).read_text(), end_first)
            self.assertFalse(self.meeting(mid).get('transcript_archive_pending'))

    @contextmanager
    def stall_archive_file(self, mid, number):
        folder = self.folder(mid).resolve()
        writer = self.wb.writer_for(self.meeting(mid))
        registered = writer._register_temporary
        sync = os.fsync
        staged = []
        blocked, release = threading.Event(), threading.Event()

        def register(path, fd):
            registered(path, fd)
            if Path(path).parent == folder:
                staged.append(os.fstat(fd))

        def stall(fd):
            if ((number and len(staged) == number and os.path.samestat(os.fstat(fd), staged[-1]))
                    or (not number and staged and os.path.samestat(os.fstat(fd), folder.stat()))):
                blocked.set()
                if not release.wait(12):
                    raise AssertionError('test did not release the archive')
            sync(fd)

        with ThreadPoolExecutor(max_workers=1) as pool, \
                patch.object(writer, '_register_temporary', side_effect=register), \
                patch('os.fsync', side_effect=stall):
            job = pool.submit(self.make_due, mid)
            try:
                self.assertTrue(blocked.wait(4), f'file {number} did not start')
                yield
            finally:
                release.set()
                job.result(timeout=6)

    def test_reopened_desktop_with_minutes_storage_publishes_a_pending_end(self):
        from live import minutes_service
        self.wb.background_archives = True
        mid = self.new()
        self.manual(mid)
        self.wb.archive_meeting(mid)
        self.end(mid)
        # The desktop also initializes the protected drafts table, even
        # when this particular meeting has never used a model.
        with self.wb.store.transaction() as db:
            minutes_service.init(db)
        self.wb.recover()
        self.assertTrue(self.make_due(mid))
        self.assertFalse(self.make_due(mid))
        self.assertEqual(self.meeting(mid)['transcript_reading']['state'], 'ready')
        self.assertIn('合成文字补充', self.current(mid).read_text())

    def test_stalled_archive_files_allow_a_second_meeting_to_finish(self):
        self.wb.background_archives = True
        # Original, minutes status, local index, reading HTML, directory sync.
        for number in (1, 2, 3, 4, 0):
            with self.subTest(number=number):
                mid = self.new()
                self.manual(mid)
                self.end(mid)
                with ThreadPoolExecutor(max_workers=1) as pool:
                    with self.stall_archive_file(mid, number):
                        other = pool.submit(self.new).result(timeout=2)
                        pool.submit(self.end, other).result(timeout=2)
                        self.assertEqual(self.meeting(other)['state'], 'ended')
                self.assertIn('合成文字补充', self.current(mid).read_text())
                self.make_due(other)

    def test_existing_index_at_end_sequence_cannot_hide_the_new_transcript(self):
        from live import minutes_service
        self.wb.background_archives = True
        mid = self.new()
        self.recording(mid, tracked=False)
        self.event(mid, 1)
        self.end(mid)
        self.event(mid, 8, 'audio.recording', state='saved', frames_received=32000, audio_end_ms=2000)
        with self.wb.store.transaction() as db:
            minutes_service.init(db)
            m = self.wb.store._get(db, 'wb_meeting', mid)
            db.execute("""INSERT INTO wb_minutes_draft(project,mid,owner,rev,input,body,manual)
                          VALUES(?,?,?,1,?,?,1)""", (m['project_id'], mid, 'synthetic', 'input', '手动稿'))
        self.wb.publish_index(mid)
        self.assertEqual(self.index(mid).name, f"index-{self.meeting(mid)['seq']:08d}.md")
        self.assertNotIn('全量转录', self.index(mid).read_text())
        self.make_due(mid)
        with self.wb.store.read_transaction(fenced=True) as db:
            row = db.execute('SELECT rev,body,manual FROM wb_minutes_draft WHERE mid=?', (mid,)).fetchone()
            self.assertEqual(tuple(row), (1, '手动稿', 1))
        self.assertIn('全量转录', self.index(mid).read_text())
        self.assertFalse(list(self.folder(mid).glob('03-*')))

    def test_competing_publisher_cannot_claim_an_unlocked_new_slot(self):
        self.wb.background_archives = True
        mid = self.new()
        self.manual(mid)
        self.end(mid)
        opened, release = threading.Event(), threading.Event()
        real_open = os.open

        def between_create_and_lock(path, flags, *args, **kwargs):
            fd = real_open(path, flags, *args, **kwargs)
            if flags & os.O_EXCL and str(path).startswith('.zsjh-reading-') and not opened.is_set():
                opened.set()
                if not release.wait(6):
                    raise AssertionError('concurrent publisher did not return')
            return fd

        with patch('os.open', side_effect=between_create_and_lock), ThreadPoolExecutor(1) as pool:
            first = pool.submit(self.make_due, mid)
            try:
                self.assertTrue(opened.wait(4))
                self.wb.publish_due_transcript_readings()
                self.assertTrue(self.meeting(mid).get('transcript_archive_pending'))
            finally:
                release.set()
                first.result(timeout=5)
        self.assertIn('合成文字补充', self.current(mid).read_text())

    def test_publisher_cleans_its_own_file_while_a_peer_probes_the_directory(self):
        from live.transcript_reading_archive import _stage_slot, archive_slot, digest, prepare_file
        mid = self.new()
        with ExitStack() as stack:
            with self.wb.store.read_transaction() as db:
                meeting = self.wb.store._get(db, 'wb_meeting', mid)
                writer = self.wb.writer_for(meeting)
                folder = stack.enter_context(self.wb._bound_reading_directory(db, meeting, writer))
                peer = stack.enter_context(self.wb._bound_reading_directory(db, meeting, writer))
            slot = archive_slot(mid, 'transcript')
            name = '02-全量转录.md'
            content = '合成原件'
            with prepare_file(writer, folder, name, slot, content, digest(content)) as staged:
                staged.publish()
                stack.enter_context(_stage_slot(peer))
            self.assertFalse((folder.path / slot).exists())
            self.assertEqual((folder.path / name).read_text(), content)

    def test_old_publisher_cannot_remove_a_new_registration_at_the_same_name(self):
        from live.transcript_reading_archive import archive_slot, digest, prepare_file
        mid = self.new()
        with ExitStack() as stack:
            with self.wb.store.read_transaction() as db:
                meeting = self.wb.store._get(db, 'wb_meeting', mid)
                writer = self.wb.writer_for(meeting)
                folder = stack.enter_context(self.wb._bound_reading_directory(db, meeting, writer))
            slot = archive_slot(mid, 'transcript')
            name = '02-全量转录.md'
            with prepare_file(writer, folder, name, slot, '旧稿', digest('旧稿')):
                (folder.path / slot).unlink()
                newer = stack.enter_context(prepare_file(writer, folder, name, slot, '新稿', digest('新稿')))
            newer.publish()
            self.assertEqual((folder.path / name).read_text(), '新稿')
        self.assertFalse((folder.path / slot).exists())

    def test_open_during_original_sync_keeps_the_pending_archive(self):
        self.wb.background_archives = True
        mid = self.new()
        self.manual(mid)
        self.end(mid)
        path = self.base(mid) + '/files/transcript'
        with self.stall_archive_file(mid, 1):
            self.get(path, expected=409)
            self.assertTrue(self.meeting(mid).get('transcript_archive_pending'))
        self.assertIn('合成文字补充', self.get(path)['content'])
        self.assertFalse(self.make_due(mid))

    def test_reading_refresh_cannot_consume_an_inflight_end_grant(self):
        self.wb.background_archives = True
        mid = self.new()
        self.manual(mid)
        with patch.object(self.wb, '_auto_summary_enabled', return_value=True), \
                patch.object(self.wb, '_summary_allowed', return_value=True), \
                patch.object(self.wb, '_queue_summary', wraps=self.wb._queue_summary) as summary:
            self.end(mid)
            with self.stall_archive_file(mid, 1):
                self.wb._refresh_original_for_reading(mid)
                self.assertTrue(self.meeting(mid).get('transcript_archive_pending'))
                summary.assert_not_called()
            summary.assert_called_once()
            self.assertFalse(self.make_due(mid))
        self.assertIn('合成文字补充', self.current(mid).read_text())

    def test_staged_archive_cannot_restore_old_title_or_overwrite_manual_file(self):
        self.wb.background_archives = True
        mid = self.new()
        self.manual(mid)
        self.end(mid)
        folder = self.folder(mid)
        owner = self.wb.store.authenticate(self.owner['Authorization'].split()[-1])
        with self.stall_archive_file(mid, 1):
            self.wb.rename_meeting(owner, mid, '修订后的合成会议')
        self.assertFalse(list(folder.glob('02-全量转录*.md')))
        self.assertTrue(self.make_due(mid))
        self.assertIn('修订后的合成会议', self.current(mid).read_text())
        self.assertFalse(list(folder.glob('.zsjh-*.tmp')))

        other = self.new()
        self.manual(other)
        self.end(other)
        occupied = self.folder(other) / '02-全量转录.md'
        with self.stall_archive_file(other, 1):
            occupied.write_text('人工原件')
        self.assertEqual(occupied.read_text(), '人工原件')
        self.assertIn('合成文字补充', self.current(other).read_text())

    def test_deleting_while_staging_cannot_restore_recording_or_leave_private_content(self):
        self.wb.background_archives = True
        mid = self.new()
        self.manual(mid)
        self.end(mid)
        folder = self.folder(mid)
        with self.stall_archive_file(mid, 1):
            deleted = self.client.delete(self.base(mid), json={'confirmation': mid}, headers=self.owner)
            self.assertEqual(deleted.status_code, 200)
        self.assertFalse(list(folder.glob('02-*')))
        self.assertFalse(list(folder.glob('.zsjh-*.tmp')))
        self.assertFalse(self.wb.publish_due_transcript_readings())

    def test_authority_changed_while_staging_does_not_queue_an_old_end(self):
        self.wb.background_archives = True
        mid = self.new()
        self.manual(mid)
        with patch.object(self.wb, '_auto_summary_enabled', return_value=True), \
                patch.object(self.wb, '_summary_allowed', return_value=True), \
                patch.object(self.wb, '_queue_summary') as dispatch:
            self.end(mid)
            with self.stall_archive_file(mid, 1):
                with self.wb.store.transaction() as db:
                    m = self.wb.store._get(db, 'wb_meeting', mid)
                    m['permissions']['model_recipient'] = 'other-synthetic-recipient'
                    self.wb._save(db, m)
            self.assertTrue(self.make_due(mid))
            dispatch.assert_not_called()
            self.assertIn('合成文字补充', self.current(mid).read_text())

    def test_aborted_commit_reuses_immutable_original_and_does_not_dispatch_twice(self):
        self.wb.background_archives = True
        mid = self.new()
        self.manual(mid)
        self.end(mid)
        folder = self.folder(mid)
        with patch.object(self.wb.business_memory, 'schedule', side_effect=InterruptedPublication):
            with self.assertRaises(InterruptedPublication):
                self.make_due(mid)
        original, = folder.glob('02-全量转录*.md')
        inode = original.stat().st_ino
        self.wb.recover()
        self.assertTrue(self.make_due(mid))
        self.assertFalse(self.make_due(mid))
        self.assertEqual(original.stat().st_ino, inode)
        self.assertEqual(list(folder.glob('02-全量转录*.md')), [original])
        self.assertFalse(list(folder.glob('.zsjh-*.tmp')))
        self.assertIn('合成文字补充', self.current(mid).read_text())

    def test_end_after_published_pause_creates_new_version_preserving_the_old_file(self):
        self.wb.background_archives = True
        mid = self.new()
        self.recording(mid)
        self.event(mid, 1)
        self.seal(mid)
        with patch('live.transcript_reading_archive.time.time', return_value=self.meeting(mid)['created_at'] + 60):
            self.assertTrue(self.wb.publish_due_transcript_readings())
        first = self.folder(mid) / '02-全量转录.md'
        first.write_text('合成个人修订')
        self.manual(mid, '第二段合成发言')
        self.end(mid)
        self.assertTrue(self.make_due(mid))
        self.assertEqual(first.read_text(), '合成个人修订')
        self.assertIn('第二段合成发言', self.current(mid).read_text())
        self.assertIn('第二段合成发言', (self.folder(mid) / '02-全量转录-v2.md').read_text())

    def test_shutdown_during_archive_does_not_publish_stale_work(self):
        from live.workbench_runtime import WorkbenchRuntime
        runtime = WorkbenchRuntime.configured(self.wb)
        self.wb.background_archives = True
        mid = self.new()
        self.manual(mid)
        self.end(mid)
        with self.stall_archive_file(mid, 1):
            runtime.close()
        self.assertFalse(list(self.folder(mid).glob('02-全量转录*.md')))
        self.wb.background_archives = True
        self.wb.recover()
        self.assertTrue(self.make_due(mid))
        self.assertIn('合成文字补充', self.current(mid).read_text())

    def test_busy_paused_meetings_do_not_starve_a_later_pause(self):
        from live.transcript_reading_archive import StageBusy
        self.wb.background_archives = True
        meetings = []
        for _ in range(5):
            mid = self.new()
            self.recording(mid)
            self.event(mid, 1)
            self.seal(mid)
            meetings.append(mid)
        blocked = set(sorted(meetings)[:4])
        archive = self.wb.archive_meeting

        def occupy_four(key, **kwargs):
            if key in blocked:
                raise StageBusy
            return archive(key, **kwargs)

        with patch.object(self.wb, 'archive_meeting', side_effect=occupy_four), \
                patch('live.transcript_reading_archive.time.time', return_value=self.meeting(mid)['created_at']+60):
            self.assertTrue(self.wb.publish_due_transcript_readings())
            self.assertTrue(self.wb.publish_due_transcript_readings())
            self.assertFalse(self.meeting(max(meetings)).get('transcript_archive_pending'))

    def test_busy_publishers_do_not_starve_the_next_due_meeting(self):
        from live.transcript_reading_archive import StageBusy
        self.wb.background_archives = True
        meetings = []
        for _ in range(5):
            mid = self.new()
            self.manual(mid)
            self.end(mid)
            meetings.append(mid)
        publish = self.wb._flush_pending_transcript_archive

        def occupy_first_four(mid):
            if mid in meetings[:4]:
                raise StageBusy
            return publish(mid)

        with patch.object(self.wb, '_flush_pending_transcript_archive', side_effect=occupy_first_four):
            self.assertTrue(self.make_due(mid))
            self.assertTrue(self.make_due(mid))
            self.assertIn('合成文字补充', self.current(mid).read_text())
        self.assertTrue(self.make_due(mid))
        self.assertFalse(self.make_due(mid))

    def test_staged_original_replaced_while_flushing_is_neither_published_nor_deleted(self):
        from live.transcript_reading_archive import archive_slot
        self.wb.background_archives = True
        mid = self.new()
        self.manual(mid)
        self.end(mid)
        folder = self.folder(mid)
        name = folder / archive_slot(mid, 'transcript')
        with self.stall_archive_file(mid, 1):
            name.unlink()
            name.write_text('其他文件')
        self.assertEqual(name.read_text(), '其他文件')
        self.assertFalse(list(folder.glob('02-全量转录*.md')))
        self.assertEqual(self.meeting(mid)['transcript_reading']['state'], 'save_failed')

    def test_edit_of_original_during_html_sync_is_not_confirmed_as_current(self):
        self.wb.background_archives = True
        mid = self.new()
        self.manual(mid)
        self.end(mid)
        original = self.folder(mid) / '02-全量转录.md'
        with patch('live.transcript_reading_archive._sync_directory',
                   side_effect=lambda _: original.write_text('用户在发布期间修订')):
            self.make_due(mid)
        reading = self.meeting(mid)['transcript_reading']
        self.assertEqual((reading['state'], reading.get('failure')), ('save_failed', 'original'))
        self.assertEqual(original.read_text(), '用户在发布期间修订')

    def test_replaced_directory_during_prepare_receives_no_archive_files(self):
        self.wb.background_archives = True
        mid = self.new()
        self.manual(mid)
        self.end(mid)
        folder = self.folder(mid)
        old = folder.with_name('原合成目录')
        with self.stall_archive_file(mid, 1):
            folder.rename(old)
            folder.mkdir()
        self.assertEqual(list(folder.iterdir()), [])
        self.assertFalse(list(old.glob('.zsjh-*.tmp')))
        self.assertFalse(list(old.glob('02-全量转录*.md')))
        self.assertEqual(self.meeting(mid)['transcript_reading']['state'], 'save_failed')

    def test_interrupted_index_or_reading_resumes_the_whole_local_archive(self):
        from live.meeting_archive import digest
        self.wb.background_archives = True
        for method in ('_publish_archive_index', '_prepare_reading'):
            with self.subTest(method=method):
                mid = self.new()
                self.manual(mid)
                self.end(mid)
                with patch.object(self.wb, method, side_effect=InterruptedPublication):
                    with self.assertRaises(InterruptedPublication):
                        self.make_due(mid)
                with patch.object(self.wb, '_queue_summary') as queue:
                    self.wb.recover()
                    self.make_due(mid)
                    self.assertFalse(self.make_due(mid))
                    queue.assert_not_called()
                self.assertIn('合成文字补充', self.current(mid).read_text())
                with self.wb.store.read_transaction() as db:
                    meeting, content = self.wb._index_snapshot(db, mid, False, False)
                self.assertTrue(self.wb._index_current(meeting, digest(content)))
                self.assertEqual(self.index(mid).read_text(), content)

    def test_replaced_directory_before_index_recovery_is_not_written(self):
        self.wb.background_archives = True
        mid = self.new()
        self.manual(mid)
        self.end(mid)
        with patch.object(self.wb, '_publish_archive_index', side_effect=InterruptedPublication):
            with self.assertRaises(InterruptedPublication):
                self.make_due(mid)
        folder = self.folder(mid)
        folder.rename(folder.with_name('合成归档原目录'))
        folder.mkdir()
        self.wb.recover()
        self.make_due(mid)
        self.assertFalse(self.make_due(mid))
        self.assertEqual(list(folder.iterdir()), [])
        self.assertEqual(self.meeting(mid)['index_state'], 'save_failed')

    def test_restart_reclaims_a_registered_slot_after_the_archive_commit(self):
        from live.transcript_reading_archive import archive_slot, _clean_registered_stage
        self.wb.background_archives = True
        mid = self.new()
        self.manual(mid)
        self.end(mid)
        folder = self.folder(mid)
        slot = folder / archive_slot(mid, 'index')

        def interrupt(writer, directory, name, expected_identity=None):
            if name == slot.name and slot.is_file():
                raise InterruptedPublication
            return _clean_registered_stage(writer, directory, name, expected_identity)

        with patch('live.transcript_reading_archive._clean_registered_stage', side_effect=interrupt):
            with self.assertRaises(InterruptedPublication):
                self.make_due(mid)
        index, = folder.glob('index-*.md')
        self.assertTrue(slot.samefile(index))
        contents = index.read_bytes()
        other = folder / archive_slot(mid, 'transcript')
        other.write_text('未登记的同名文件')
        self.wb.recover(publish=False)
        self.assertTrue(slot.exists())
        self.wb.recover()
        self.assertFalse(slot.exists())
        self.assertEqual(index.read_bytes(), contents)
        self.assertEqual(other.read_text(), '未登记的同名文件')

    def test_restart_opens_a_cold_custom_root_registry_for_recovery(self):
        from live.transcript_reading_archive import archive_slot
        root = (self.root / 'custom').resolve()
        response = self.client.put('/live/v2/storage', headers=self.owner, json={'output_root': str(root)})
        self.assertEqual(response.status_code, 200)
        mid = self.new()
        writer = self.wb.writer_for(self.meeting(mid))
        self.assertEqual(writer.root, root)
        slot = root / self.meeting(mid)['directory'] / archive_slot(mid, 'transcript')
        with slot.open('xb') as stream:
            writer._register_temporary(slot, stream.fileno())
            stream.write(b'synthetic')
        self.wb._writers.pop(str(root)).close()
        self.wb.recover()
        self.assertFalse(slot.exists())

    def test_concurrent_publisher_does_not_clean_an_inflight_slot(self):
        self.wb.background_archives = True
        mid = self.new()
        self.manual(mid)
        self.end(mid)
        with self.stall_archive_file(mid, 1):
            self.wb.publish_due_transcript_readings()
            self.assertEqual(self.meeting(mid)['transcript_reading']['state'], 'pending')
        self.assertIn('合成文字补充', self.current(mid).read_text())
        self.assertEqual(len(list(self.folder(mid).glob('02-全量转录*.md'))), 1)

    def test_pause_losing_to_end_does_not_flush_early_and_archive_failure_survives(self):
        self.wb.background_archives = True
        mid = self.new()
        self.recording(mid, tracked=False)
        self.event(mid, 1)
        self.event(mid, 8, 'audio.recording', state='saved', frames_received=32000, audio_end_ms=2000)
        self.event(mid, 9, 'audio.status', state='stopped')
        self.end(mid)
        self.assertIsNone(self.wb.archive_meeting(mid, pending='pause'))
        self.event(mid, 10, text='最后一条合成更正', segment_id='s1', revision=2)
        with patch.object(self.wb, '_write_original_transcript', side_effect=OSError('busy')):
            with self.assertRaises(OSError):
                self.make_due(mid)
            self.wb.recover()
            self.assertEqual(self.meeting(mid)['state'], 'ended')
            other = self.new()
            self.assertEqual(self.meeting(other)['state'], 'active')
        self.assertTrue(self.make_due(mid))
        self.assertIn('最后一条合成更正', self.current(mid).read_text())
        self.assertIsNone(self.wb.archive_meeting(mid, pending='reading'))

    def test_later_permissions_cannot_authorize_earlier_end(self):
        self.wb.background_archives = True
        mid = self.new()
        self.manual(mid)
        self.end(mid)
        with patch.object(self.wb, '_auto_summary_enabled', return_value=True), \
             patch.object(self.wb, '_summary_allowed', return_value=True), \
             patch.object(self.wb, '_queue_summary') as summary, \
             patch.object(self.wb, '_maybe_queue_auto_claim_audit') as audit:
            self.assertTrue(self.make_due(mid))
            self.wb.archive_meeting(mid)
            summary.assert_not_called()
            audit.assert_not_called()

    def test_original_end_grant_queues_once_and_is_rechecked(self):
        self.wb.background_archives = True
        for still_allowed in (True, False):
            mid = self.new()
            self.manual(mid)
            with patch.object(self.wb, '_auto_summary_enabled', return_value=True), \
                 patch.object(self.wb, '_summary_allowed', return_value=True) as allowed, \
                 patch.object(self.wb, '_queue_summary', wraps=self.wb._queue_summary) as summary:
                self.end(mid)
                summary.assert_not_called()
                allowed.return_value = still_allowed
                self.assertTrue(self.make_due(mid))
                self.assertFalse(self.make_due(mid))
                self.assertEqual(summary.call_count, int(still_allowed))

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
        self.assertNotIn('02-转写阅读版', (self.root / 'meetings' / index['index_path']).read_text())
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

    def test_legacy_late_recording_length_does_not_require_a_different_raw_file(self):
        mid = self.new()
        self.recording(mid, tracked=False)
        self.event(mid, 1, text='第一轮记录不变。')
        self.event(mid, 8, 'audio.recording', state='saved', frames_received=16000, audio_end_ms=1200)
        self.post('/internal' + self.base(mid) + '/recordings', {
            'recording_id': 'late', 'sources': ['microphone'], 'provider': 'apple_local'}, headers=self.speech)
        second = next(r for r in self.meeting(mid)['recordings'] if r['epoch'] == 'late')
        (self.root / 'meetings' / second['path']).write_bytes(b'synthetic second track data')
        self.event(mid, 1, epoch='late', text='第二轮不伪造累计时钟。')
        self.event(mid, 8, 'audio.recording', epoch='late', state='saved', frames_received=32000, audio_end_ms=2300)
        self.end(mid)
        raw = self.get(self.base(mid) + '/files/transcript')['content']
        self.assertIn('00:00:01', raw)
        self.event(mid, 9, 'audio.recording', state='saved', frames_received=40000, audio_end_ms=4000)
        self.assertIn('00:00:04', self.get(self.base(mid) + '/transcript')['content'])
        self.assertTrue(self.make_due(mid))
        html = self.current(mid).read_text()
        self.assertIn('第二轮不伪造累计时钟。', html)
        self.assertNotIn('aria-label="录音相对时间', html)
        self.assertEqual(self.get(self.base(mid) + '/files/transcript')['content'], raw)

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
                self.post(self.base(other) + '/files/retry-transcript', {}, expected=409)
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
        original = self.folder(mid) / '02-全量转录.md'
        prior_raw = original.read_bytes()
        with self.no_new_dispatch():
            self.manual(mid, '附言：原文里说的是 12/120。')
        self.assertEqual(self.meeting(mid)['transcript_reading']['state'], 'ready')
        self.assertIn('附言：原文里说的是 12/120。', self.get(self.base(mid) + '/files/transcript')['content'])
        self.assertEqual(original.read_bytes(), prior_raw)
        new = self.current(mid).read_text()
        self.assertNotEqual(new.encode(), old)
        self.assertIn('附言：原文里说的是 12/120。', new)
        self.assertEqual(new.count('aria-label="录音相对时间'), 1)

    def test_existing_accepted_refiner_output_refreshes_original_without_new_jobs(self):
        mid = self.new(kind='audio_file')
        self.begin_import(mid)
        old = 'Project Alpha：预算先写 12 万元，不是 120 万元'
        corrected = old + '。'
        self.event(mid, 1, source='file', epoch='import', text=old)
        self.finish(mid)
        prior = self.current(mid)
        prior_index = self.index(mid)
        self.assertIn('[全量转录](02-%E5%85%A8%E9%87%8F%E8%BD%AC%E5%BD%95.md) · saved', prior_index.read_text())
        agent = self.wb.store.authenticate(self.agent['Authorization'].split()[-1])
        owner = self.wb.store.authenticate(self.owner['Authorization'].split()[-1])
        snapshot = self.wb.snapshot(owner, mid)
        seg, = snapshot['segments']
        work = {'meeting': snapshot['meeting'], 'segments': [seg], 'cursor': seg['event_seq']}
        edit = TranscriptRefinementEdit(segment_id=seg['segment_id'], revision=seg['revision'],
                                        corrected_text=corrected, reason='punctuation')
        with (self.no_new_dispatch(),
              patch.object(self.wb, 'publish_index', wraps=self.wb.publish_index) as legacy_index,
              patch.object(self.wb, 'meeting_model_allowed', return_value=True)):
            # Supply a previously accepted synthetic ASR-refinement response;
            # this commit method, not any model, is exercised by the test.
            self.assertEqual(self.wb.apply_transcript_refinements(agent, work, [edit]), [seg['segment_id']])
        legacy_index.assert_called_once_with(mid, reading_refresh=True)
        current_index = self.index(mid)
        self.assertNotEqual(current_index, prior_index)
        self.assertIn('[全量转录](02-%E5%85%A8%E9%87%8F%E8%BD%AC%E5%BD%95-v2.md) · saved', current_index.read_text())
        self.assertNotIn('.html', current_index.read_text())
        self.assertIn(corrected, self.get(self.base(mid) + '/files/transcript')['content'])
        self.assertIn(corrected, self.current(mid).read_text())
        self.assertNotEqual(prior, self.current(mid))
        self.assertTrue(prior.is_file())

    def test_owner_can_restore_ended_meeting_original_without_overwriting_surviving_copy(self):
        from urllib.parse import quote

        for original_replacement in (None, '手工补记：保留这一版。'.encode(), b'\xff formerly a Markdown file'):
            with self.subTest(original_replacement=original_replacement):
                mid = self.new()
                text = 'Project Alpha 不是 120 万元，已确认 12 万元。'
                self.manual(mid, text)
                self.end(mid)
                root = self.folder(mid)
                original = root / '02-全量转录.md'
                raw = self.get(self.base(mid) + '/files/transcript')['content'].encode()
                self.assertEqual(original.read_bytes(), raw)
                if original_replacement is None:
                    original.unlink()
                else:
                    original.write_bytes(original_replacement)
                self.assertTrue(self.make_due(mid))
                self.assertEqual(self.meeting(mid)['transcript_reading'], {'state': 'save_failed', 'failure': 'original'})
                retry_original = self.base(mid) + '/files/retry-transcript'
                self.post(retry_original, {}, expected=403, headers=self.member)
                with (self.no_new_dispatch(),
                      patch('live.transcript_reading_archive.time.time',
                            return_value=self.meeting(mid)['ended_at'] + 16)):
                    self.assertEqual(self.post(retry_original, {})['state'], 'ready')
                expected = original if original_replacement is None else root / '02-全量转录-v2.md'
                self.assertEqual(expected.read_bytes(), raw)
                if original_replacement is not None:
                    self.assertEqual(original.read_bytes(), original_replacement)
                self.assertEqual(self.get(self.base(mid) + '/files/transcript')['content'].encode(), raw)
                index = self.index(mid).read_text()
                self.assertIn(f'[全量转录]({quote(expected.name)}) · saved', index)
                self.assertNotIn('.html', index)
                self.assertIn(text, self.current(mid).read_text())
                self.assertEqual(self.meeting(mid)['state'], 'ended')
                self.post(retry_original, {}, expected=409)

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
        with patch('live.transcript_reading_archive.PreparedFile.publish', side_effect=OSError):
            self.assertTrue(self.make_due(mid))
        self.assertEqual(self.meeting(mid)['transcript_reading'], {'state':'save_failed','failure':'html'})
        self.assertIn("本条是合成文字补充。", self.get(self.base(mid) + '/files/transcript')['content'])
        due = self.meeting(mid)['ended_at'] + 16
        with patch('live.transcript_reading_archive.time.time', return_value=due):
            self.post(self.base(mid) + '/transcript-reading/retry', {})
        new = self.current(mid)
        self.assertEqual(new.name, '02-转写阅读版-v2.html')
        self.assertEqual(occupied.read_bytes(), '用户已经有的文件'.encode())
        index_path = self.root / 'meetings' / self.meeting(mid)['index_path']
        index_before = index_path.read_bytes()
        self.assertNotIn('转写阅读版'.encode(), index_before)
        new.write_text('用户在应用外手改')
        self.get(self.base(mid) + '/transcript-reading', expected=409)
        self.wb.publish_index(mid)
        self.assertEqual(index_path.read_bytes(), index_before)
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

    def test_interruption_before_cleanup_recovers_only_the_registered_temporary(self):
        from live.transcript_reading_archive import _clean_registered_stage
        mid = self.new()
        self.manual(mid)
        self.end(mid)
        folder = self.folder(mid)

        def fail_if_written(writer, directory, name, expected_identity=None):
            temp = directory.path / name
            if temp.is_file() and temp.stat().st_size:
                raise InterruptedPublication
            return _clean_registered_stage(writer, directory, name, expected_identity)

        with patch('live.transcript_reading_archive._clean_registered_stage', side_effect=fail_if_written):
            with self.assertRaises(InterruptedPublication):
                self.make_due(mid)
        owned, = folder.glob('.zsjh-reading-*.tmp')
        self.assertIn('本条是合成文字补充。', owned.read_text())
        self.assertEqual(owned.stat().st_mode & 0o777, 0o600)
        public, = folder.glob('*.html')
        self.assertTrue(public.samefile(owned))
        unregistered = folder / ('.zsjh-reading-' + '0' * 32 + '.tmp')
        unregistered.write_text('应保留的非登记合成测试文件')
        self.wb.recover(publish=False)
        self.assertTrue(owned.is_file())
        self.wb.recover()
        self.assertFalse(owned.exists())
        self.assertEqual(unregistered.read_text(), '应保留的非登记合成测试文件')
        inode = public.stat().st_ino
        self.assertTrue(self.make_due(mid))
        self.assertEqual(self.current(mid).stat().st_ino, inode)

    def test_new_authoritative_title_fences_old_plan_between_two_commits(self):
        mid = self.new()
        self.manual(mid)
        self.end(mid)
        original = self.wb.store.transaction
        owner = self.wb.store.authenticate(self.owner['Authorization'].split()[-1])
        intervened = False

        @contextmanager
        def between_commits():
            nonlocal intervened
            with original() as db:
                yield db
            if not intervened:
                intervened = True
                self.wb.rename_meeting(owner, mid, '这才是当前标题')

        due = self.meeting(mid)['ended_at'] + 16
        with patch('live.transcript_reading_archive.time.time', return_value=due):
            with patch.object(self.wb.store, 'transaction', side_effect=between_commits):
                self.wb.publish_transcript_reading(mid)
        self.assertTrue(intervened)
        self.assertEqual(list(self.folder(mid).glob('*.html')), [])
        self.assertEqual(self.meeting(mid)['transcript_reading']['state'], 'pending')
        self.assertTrue(self.make_due(mid))
        self.assertIn('这才是当前标题', self.current(mid).read_text())

    def test_deletion_between_job_commits_does_not_recreate_the_meeting(self):
        mid = self.new()
        self.manual(mid)
        self.end(mid)
        directory = self.folder(mid)
        original = self.wb.store.transaction
        intervened = False

        @contextmanager
        def between_commits():
            nonlocal intervened
            with original() as db:
                yield db
            if not intervened:
                intervened = True
                deleted = self.client.delete(self.base(mid), json={'confirmation': mid}, headers=self.owner)
                self.assertEqual(deleted.status_code, 200)

        due = self.meeting(mid)['ended_at'] + 16
        with patch('live.transcript_reading_archive.time.time', return_value=due):
            with patch.object(self.wb.store, 'transaction', side_effect=between_commits):
                self.wb.publish_transcript_reading(mid)
        self.assertTrue(intervened)
        self.assertFalse(directory.exists())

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

    def test_crash_before_original_archive_resumes_only_at_startup_not_close(self):
        mid = self.new()
        self.manual(mid)
        with patch.object(self.wb, 'archive_meeting', side_effect=InterruptedPublication):
            with self.assertRaises(InterruptedPublication):
                self.end(mid)
        self.assertEqual(self.meeting(mid)['transcript_reading']['state'], 'pending')
        self.assertEqual(list(self.folder(mid).glob('02-*')), [])
        with patch.object(self.wb, 'archive_meeting', side_effect=AssertionError('shutdown never publishes')):
            self.wb.recover(publish=False)
        self.assertEqual(list(self.folder(mid).glob('02-*')), [])
        with patch.object(self.wb, '_queue_summary') as q_sum, \
                patch.object(self.wb, '_summary_allowed') as s_allow, \
                patch.object(self.wb, '_maybe_queue_auto_claim_audit') as q_audit:
            self.wb.recover()
        q_sum.assert_not_called()
        s_allow.assert_not_called()
        q_audit.assert_not_called()
        with self.wb.store.read_transaction() as db:
            self.assertEqual(
                db.execute("SELECT COUNT(*) FROM records WHERE kind='wb_business_memory_job'").fetchone()[0],
                0,
            )
        self.assertTrue((self.folder(mid) / '02-全量转录.md').is_file())
        self.assertTrue(self.make_due(mid))
        self.assertIn('本条是合成文字补充。', self.current(mid).read_text())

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
        with patch.object(self.wb, '_archive_file', side_effect=AssertionError('HTML retry is read-only on originals')):
            response = self.post(self.base(m) + '/transcript-reading/retry', {})
        self.assertEqual(response, {'state': 'save_failed', 'failure': 'original'})
        self.assertEqual(list(self.folder(m).glob('02-全量转录*')), [])
        retry_original = self.base(m) + '/files/retry-transcript'
        self.post(retry_original, {}, expected=403, headers=self.member)
        self.assertEqual(self.meeting(m)['state'], 'active')
        with patch.object(self.wb, 'archive_meeting', side_effect=AssertionError('do not retry summary or memory')):
            self.assertEqual(self.post(retry_original, {})['state'], 'ready')
        self.assertEqual(self.meeting(m)['state'], 'active')
        self.assertTrue(self.current(m).is_file())
        self.post(retry_original, {}, expected=409)

    def test_unrepresentable_literal_does_not_change_raw_or_offer_disk_retry(self):
        mid = self.new()
        self.manual(mid, '原始转写继续保留，这里有\0一个需要更正的合成字符。')
        self.end(mid)
        original = self.folder(mid) / '02-全量转录.md'
        prior = original.read_bytes()
        self.make_due(mid)
        self.assertEqual(self.meeting(mid)['transcript_reading'], {'state': 'save_failed', 'failure': 'content'})
        self.post(self.base(mid) + '/transcript-reading/retry', {}, expected=409)
        self.assertIn(b'\0', prior)
        self.assertEqual(original.read_bytes(), prior)
        self.assertEqual(list(self.folder(mid).glob('*.html')), [])

    def test_shared_directory_registry_withholds_reading_before_opening_original(self):
        mid = self.new()
        self.manual(mid)
        self.end(mid)
        other = self.new('合成重复归档位置')
        with self.wb.store.transaction() as db:
            owner = self.wb.store._get(db, 'wb_meeting', mid)
            duplicate = self.wb.store._get(db, 'wb_meeting', other)
            duplicate['directory'] = owner['directory']  # An inconsistent folder assignment, not a different source.
            self.wb._save(db, duplicate)
        with patch.object(self.wb, '_current_original', side_effect=AssertionError('shared ownership failed first')):
            self.make_due(mid)
        self.assertEqual(self.meeting(mid)['transcript_reading'], {'state': 'save_failed', 'failure': 'html'})
        self.assertEqual(list(self.folder(mid).glob('*.html')), [])

    def test_disconnected_directory_stops_before_reading_original(self):
        mid = self.new()
        self.manual(mid)
        self.end(mid)
        directory = self.folder(mid)
        moved = directory.with_name(directory.name + '-moved-for-test')
        directory.rename(moved)
        with patch.object(self.wb, '_current_original', side_effect=AssertionError('directory failed before original')):
            self.make_due(mid)
        self.assertEqual(self.meeting(mid)['transcript_reading'], {'state': 'save_failed', 'failure': 'html'})
        self.assertFalse(directory.exists())
        self.assertEqual(list(moved.glob('*.html')), [])

    def test_rename_prepares_new_html_without_changing_original_heading_or_bytes(self):
        mid = self.new(kind='audio_file')
        self.begin_import(mid)
        self.event(mid, 1, source='file', epoch='import')
        self.finish(mid)
        prior = self.current(mid)
        original = self.folder(mid) / '02-全量转录.md'
        raw = original.read_bytes()
        with patch.object(self.wb, '_archive_file', side_effect=AssertionError('rename must not rewrite any raw file')):
            owner = self.wb.store.authenticate(self.owner['Authorization'].split()[-1])
            self.wb.rename_meeting(owner, mid, '改名后只刷新可读稿')
            self.wb.publish_due_transcript_readings()
        self.assertNotEqual(prior, self.current(mid))
        self.assertIn('改名后只刷新可读稿', self.current(mid).read_text())
        self.assertEqual(original.read_bytes(), raw)
        self.assertEqual(list(self.folder(mid).glob('02-全量转录*.md')), [original])

    def test_an_unlabelled_earlier_block_still_fences_later_clock(self):
        meeting = {'title':'较晚的时点先入库','created_at':datetime(2026,12,21,12).timestamp()}
        segments = [{'text':'一段比较长的合成原话。'*16} for _ in range(3)]
        segments[0]['transcript_disputed'] = True  # Still a proven offset; no clock displayed on its annotation.
        out = render_reading_html(meeting, segments, version=1, sound_offsets={0:90_000, 1:10_000, 2:95_000})
        self.assertNotIn('录音相对时间 00:00:10', out)
        self.assertNotIn('录音相对时间 00:01:30', out)
        self.assertIn('录音相对时间 00:01:35', out)
        short = [{'text': f'原话{i}。'} for i in range(4)]
        out = render_reading_html(meeting, short, version=1, sound_offsets={0:0, 1:2000, 2:1000, 3:3000})
        self.assertNotIn('class="reading-clock"', out)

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

    def test_apfs_st_dev_drift_preserves_reading_verification_and_cleans_interrupted_stages(self):
        mid = self.new()
        self.recording(mid)
        self.event(mid, 1)
        self.seal(mid)
        self.end(mid)
        self.make_due(mid)
        self.wb.publish_due_transcript_readings()
        saved_html = self.current(mid)
        self.assertTrue(saved_html.is_file())

        # Simulate APFS reboot st_dev shift on persisted last_saved.directory_id
        with self.wb.store.transaction() as db:
            m = self.wb.store._get(db, "wb_meeting", mid)
            orig_dir_id = list(m["transcript_reading"]["last_saved"]["directory_id"])
            m["transcript_reading"]["last_saved"]["directory_id"] = [orig_dir_id[0] ^ 3, orig_dir_id[1]]
            self.wb._save(db, m)
        verified = self.get(self.base(mid) + "/transcript-reading")
        self.assertEqual(verified["state"], "ready")

        # Inode mismatch on last_saved.directory_id must still fail closed with 409 reading_file_changed
        with self.wb.store.transaction() as db:
            m = self.wb.store._get(db, "wb_meeting", mid)
            m["transcript_reading"]["last_saved"]["directory_id"] = [orig_dir_id[0], orig_dir_id[1] + 1]
            self.wb._save(db, m)
        rejected = self.get(self.base(mid) + "/transcript-reading", expected=409)
        self.assertEqual(rejected["code"], "reading_file_changed")

        # Crash stage cleanup across reboot st_dev shift (both directory_id and temporary_files.device)
        folder = self.folder(mid).resolve()
        stage_name = ".zsjh-reading-" + ("a" * 32) + ".tmp"
        stage_path = folder / stage_name
        with open(stage_path, "wb") as handle:
            handle.write(b"interrupted reading draft")
            self.wb.writer._register_temporary(stage_path, handle.fileno())
        with self.wb.writer._registry_lock:
            reg_db = self.wb.writer._conn()
            reg_db.execute("UPDATE temporary_files SET device = device + 3")
        with self.wb.store.transaction() as db:
            m = self.wb.store._get(db, "wb_meeting", mid)
            m["transcript_reading"]["discard_stage"] = {
                "stage": stage_name,
                "directory_id": [orig_dir_id[0] + 3, orig_dir_id[1]],
            }
            self.wb._recover_reading_stages(db, m)
        self.assertFalse(stage_path.exists())

    def test_summary_file_flushes_deferred_end_archive_and_handles_concurrent_reads(self):
        self.wb.background_archives = object()
        # 1. Standalone GET /files/summary immediately after deferred End must flush and return 200 (never 404).
        mid = self.new()
        self.manual(mid)
        self.end(mid)
        summary = self.get(self.base(mid) + "/files/summary")
        self.assertEqual(summary["filename"], "03-会议纪要-状态.md")
        self.assertTrue(summary["content"].strip())

        # 2. Concurrent GET /files/transcript + GET /files/summary immediately after deferred End both succeed.
        mid2 = self.new()
        self.manual(mid2)
        self.end(mid2)
        with ThreadPoolExecutor(max_workers=2) as pool:
            f_tr = pool.submit(self.get, self.base(mid2) + "/files/transcript")
            f_sum = pool.submit(self.get, self.base(mid2) + "/files/summary")
            tr_res = f_tr.result()
            sum_res = f_sum.result()
        self.assertEqual(tr_res["filename"], "02-全量转录.md")
        self.assertEqual(sum_res["filename"], "03-会议纪要-状态.md")

        # 3. Persistent StageBusy during deferred End returns 409 updating, never a false 404.
        mid3 = self.new()
        self.manual(mid3)
        self.end(mid3)
        owner_principal = self.wb.store.authenticate(self.owner["Authorization"].split()[-1])
        with patch.object(self.wb, "_flush_pending_transcript_archive", return_value=False), \
                patch("live.meeting_archive.time.sleep"):
            busy = self.get(self.base(mid3) + "/files/summary", expected=409)
            self.assertIn("更新", busy.get("error", ""))
            with self.assertRaises(LiveError) as ctx:
                self.wb.meeting_file(owner_principal, mid3, "summary")
            self.assertEqual(ctx.exception.status, 409)
