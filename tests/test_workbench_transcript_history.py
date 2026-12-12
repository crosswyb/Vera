import tempfile
import unittest
from pathlib import Path

from live.workbench_contracts import AudioEvent, NewMeeting
from live_api import create_app


class TranscriptHistoryTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        app = create_app(root / 'state.db', {'TESTING': True, 'WORKBENCH_ROOT': root / 'out'})
        self.client = app.test_client()
        self.store = app.extensions['live_store']
        self.wb = app.extensions['workbench']
        users = self.store.seed(fixture=True)['members']
        self.owner, _, _, self.agent = [self.store.authenticate(u['token']) for u in users]
        self.mid = self.wb.create(self.owner, NewMeeting(title='合成历史', data_scope='synthetic'))['id']
        self.uri = '/live/v2/meetings/' + self.mid
        self.headers = {'Authorization': 'Bearer ' + users[0]['token']}

    def ingest(self, n, segment, revision=1, kind='final'):
        self.wb.audio(self.agent, self.mid, AudioEvent(meeting_id=self.mid, capture_epoch='demo',
            stream_id='mic', seq=n, source='microphone', type='transcript.' + kind,
            segment_id=str(segment), revision=revision, occurred_at='2026-11-18T00:00:00Z',
            audio_start_ms=n, audio_end_ms=n+1, text='' if kind == 'retracted' else '本机合成发言'))

    def test_paragraph_offsets_preserve_the_original_segment_through_history(self):
        self.ingest(1, 1)
        original = '先聊 A🌱。接着说第二件事。'
        self.wb.audio(self.agent, self.mid, AudioEvent(
            meeting_id=self.mid, capture_epoch='demo', stream_id='mic', seq=2,
            source='microphone', type='transcript.final', segment_id='2', revision=1,
            occurred_at='2026-11-18T00:00:00Z', audio_start_ms=1000, audio_end_ms=3200,
            text=original, paragraph_breaks=[0, original.index('接')]))
        snapshot = self.client.get(self.uri + '/snapshot', headers=self.headers).get_json()
        history = self.client.get(self.uri + '/segments?before=100', headers=self.headers).get_json()
        for page in (snapshot, history):
            legacy, segment = page['segments']
            self.assertNotIn('paragraph_breaks', legacy)
            self.assertEqual(segment['paragraph_breaks'], [0, 6])
            self.assertEqual(segment['text'], original)
            self.assertEqual((segment['segment_id'], segment['revision'], segment['audio_end_ms']),
                             ('demo:mic:2', 1, 3200))

    def test_page_to_start_without_gaps_then_retract_an_old_final(self):
        for n in range(1, 246):
            self.ingest(n, n)
        snap = self.client.get(self.uri + '/snapshot', headers=self.headers).get_json()
        head, page = snap['segments'], snap['transcript_page']
        self.assertEqual((len(head), page['has_more'], page['revision_epoch']), (120, True, 0))
        ids = [s['id'] for s in head]
        for length in (120, 5):
            page = self.client.get(self.uri + '/segments?before=' + str(page['next_before']), headers=self.headers).get_json()
            self.assertEqual(len(page['segments']), length)
            ids = [s['id'] for s in page['segments']] + ids
        self.assertEqual(ids, ['demo:mic:' + str(n) for n in range(1, 246)])
        self.assertFalse(page['has_more'])
        self.assertIsNone(page['next_before'])
        after_read = self.client.get(self.uri + '/snapshot', headers=self.headers).get_json()
        self.assertEqual((snap['meeting']['seq'], snap['questions']), (after_read['meeting']['seq'], after_read['questions']))
        self.ingest(246, 3, 2, 'retracted')
        self.ingest(247, 4, 2, 'final')
        after_edit = self.client.get(self.uri + '/snapshot', headers=self.headers).get_json()
        self.assertEqual(after_edit['transcript_page']['revision_epoch'], 2)
        self.assertEqual(after_edit['transcript_page']['changes'], [
            {'epoch': 1, 'segment_id': 'demo:mic:3', 'revision': 2},
            {'epoch': 2, 'segment_id': 'demo:mic:4', 'revision': 2},
        ])
        self.assertEqual(after_edit['segments'][-1]['id'], 'demo:mic:4')
        older = self.client.get(self.uri + '/segments?before=15', headers=self.headers).get_json()
        self.assertEqual(older['revision_epoch'], 2)
        self.assertFalse({'demo:mic:3', 'demo:mic:4'} & {s['id'] for s in older['segments']})

    def test_cursor_is_bounded_and_other_project_cannot_read(self):
        for query in ('', '?before=0', '?before=q', '?before=9223372036854775808',
                      '?before=10&after=-1', '?before=10&after=10', '?before=10&after=15',
                      '?before=10&after=bad', '?before=10&after=9223372036854775808'):
            self.assertEqual(self.client.get(self.uri + '/segments' + query, headers=self.headers).status_code, 400)
        path = self.uri + '/segments?before=999'
        self.assertEqual(self.client.get(path).status_code, 401)
        other = self.store.seed()['members'][0]['token']
        self.assertEqual(self.client.get(path, headers={'Authorization': 'Bearer ' + other}).status_code, 403)

    def test_disjoint_gap_backfill_interval_and_retracted_ids_snapshot_contract(self):
        for n in range(1, 351):
            self.ingest(n, n)
        # Retract an early segment (seq 12) and a gap-range segment (seq 180)
        self.ingest(351, 12, 2, 'retracted')
        self.ingest(352, 180, 2, 'retracted')

        snap = self.client.get(self.uri + '/snapshot', headers=self.headers).get_json()
        tp = snap['transcript_page']
        self.assertEqual(set(tp['retracted_ids']), {'demo:mic:12', 'demo:mic:180'})
        # changes keeps strict 3-key backward-compatible contract
        self.assertTrue(all(set(c.keys()) == {'epoch', 'segment_id', 'revision'} for c in tp['changes']))

        # Disjoint range backfill: open interval (after_seq, before_seq) excluding retracted seq 180
        all_before = self.client.get(
            self.uri + '/segments?before=9999&after=1', headers=self.headers,
        ).get_json()['segments']
        seq_by_id = {s['id']: s['event_seq'] for s in all_before}
        after_seq = seq_by_id['demo:mic:150']
        before_seq = seq_by_id['demo:mic:231']
        gap_page = self.client.get(
            f'{self.uri}/segments?before={before_seq}&after={after_seq}',
            headers=self.headers,
        ).get_json()
        expected_ids = [f'demo:mic:{n}' for n in range(151, 231) if n != 180]
        self.assertEqual([s['id'] for s in gap_page['segments']], expected_ids)
        self.assertFalse(gap_page['has_more'])
        self.assertIsNone(gap_page['next_before'])
