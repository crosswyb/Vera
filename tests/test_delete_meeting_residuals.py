"""Device-independent deletion checks for legacy meeting rows and stale projections."""
import tempfile
import unittest
from pathlib import Path

from live.meeting_archive import SUMMARY_REVISION_RECORD
from live.store import LiveStore
from live.workbench import Workbench
from live.workbench_contracts import NewMeeting


class MeetingDeletionOwnershipTest(unittest.TestCase):
    kinds = ('wb_segment', 'wb_question', 'wb_document')

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.store = LiveStore(self.root / 'workbench.sqlite3')
        self.addCleanup(self.store.close)
        self.wb = Workbench(self.store, self.root / 'meetings')
        self.owner = self.store.authenticate(self.store.seed(fixture=True)['members'][0]['token'])
        self.target, self.keep = [
            self.wb.create(self.owner, NewMeeting(title=title, data_scope='synthetic'))['id']
            for title in ('删除测试', '保留测试')
        ]
        with self.store.transaction() as db:
            for prefix, mid in [('old', self.target), ('keep', self.keep)]:
                for kind in self.kinds:
                    key = prefix + '-' + kind  # Includes a legacy segment with no meeting-id prefix.
                    row = {'id': key, 'meeting_id': mid}
                    if kind == 'wb_segment':
                        row.update(type='transcript.final', event_seq=1, segment_id=key, text=prefix, revision=1)
                    elif kind == 'wb_question':
                        row.update(title=prefix, state='done', generation=1)
                    else:
                        row.update(state='saved', question_id=prefix + '-wb_question')
                    self.store._put(db, kind, key, row)
            self.store.sync_dirty_segment_fts(db)
            self.survivors = self.read_survivors(db)

    def read_survivors(self, db):
        return [tuple(row) for row in db.execute(
            "SELECT kind, id, data FROM records WHERE json_extract(data, '$.meeting_id')=? ORDER BY kind, id",
            (self.keep,))]

    def check_deletion(self):
        self.assertTrue(self.wb.delete_meeting(self.owner, self.target, self.target)['deleted'])
        with self.store.read_transaction(fenced=True) as db:
            self.assertEqual(self.read_survivors(db), self.survivors)
            residual = db.execute(
                "SELECT kind,id FROM records WHERE json_extract(data, '$.meeting_id')=?", (self.target,))
            self.assertEqual([tuple(row) for row in residual], [])
            for kind in self.kinds:
                rows = db.execute(f'SELECT id, meeting_id FROM {kind}_meta WHERE meeting_id IN (?, ?)',
                                  (self.target, self.keep))
                self.assertEqual([tuple(row) for row in rows], [('keep-' + kind, self.keep)])
            self.assertFalse(db.execute('SELECT 1 FROM wb_segment_fts WHERE mid=?', (self.target,)).fetchone())
            self.assertEqual(db.execute('PRAGMA integrity_check').fetchone()[0], 'ok')

    def test_projection_missing_at_deletion_cannot_leave_content_behind(self):
        with self.store.transaction() as db:
            for kind in self.kinds:
                db.execute(f'DELETE FROM {kind}_meta WHERE meeting_id=?', (self.target,))
        self.check_deletion()

    def test_equal_projection_counts_after_reopen_cannot_delete_another_meeting(self):
        with self.store.transaction() as db:
            for kind in self.kinds:
                db.execute(f'UPDATE {kind}_meta SET meeting_id=CASE WHEN meeting_id=? THEN ? ELSE ? END '
                           'WHERE meeting_id IN (?, ?)',
                           (self.target, self.keep, self.target, self.target, self.keep))
        # Startup's count checks alone cannot detect exchanged meeting associations.
        self.store.close()
        self.store = LiveStore(self.root / 'workbench.sqlite3')
        self.addCleanup(self.store.close)
        self.wb = Workbench(self.store, self.root / 'meetings')
        self.check_deletion()

    def test_missing_triggers_with_swapped_owners_repair_the_survivor(self):
        with self.store.transaction() as db:
            for name in ('trg_wb_q_meta_del_v2', 'trg_wb_d_meta_del_v2', 'trg_wb_seg_meta_del_v5'):
                db.execute(f'DROP TRIGGER {name}')
            for kind in self.kinds:
                db.execute(f'UPDATE {kind}_meta SET meeting_id=CASE WHEN meeting_id=? THEN ? ELSE ? END',
                           (self.target, self.keep, self.target))
        self.check_deletion()
        with self.store.read_transaction() as db:
            self.assertEqual([tuple(row) for row in db.execute('SELECT seg_key, mid FROM wb_segment_fts')],
                             [('keep-wb_segment', self.keep)])
            self.assertEqual([row[0] for row in db.execute('SELECT id FROM wb_segment_fts_state')],
                             ['keep-wb_segment'])

    def test_missing_fts_state_cannot_leave_transcript_tokens_behind(self):
        with self.store.transaction() as db:
            db.execute("DELETE FROM wb_segment_fts_state WHERE id='old-wb_segment'")
        self.check_deletion()

    def test_swapped_fts_rowids_cannot_delete_another_meetings_index(self):
        with self.store.transaction() as db:
            ids = [row[0] for row in db.execute("SELECT rowid FROM wb_segment_fts_state")]
            self.assertEqual(len(ids), 2)
            db.execute("UPDATE wb_segment_fts_state SET rowid=-rowid")
            db.execute("UPDATE wb_segment_fts_state SET rowid=?+rowid", (sum(ids),))
        self.check_deletion()
        with self.store.read_transaction() as db:
            self.assertEqual([tuple(row) for row in db.execute('SELECT seg_key, mid FROM wb_segment_fts')],
                             [('keep-wb_segment', self.keep)])

    def test_same_name_trigger_missing_the_fts_cleanup_is_repaired(self):
        with self.store.transaction() as db:
            db.execute("DROP TRIGGER trg_wb_seg_meta_del_v5")
            db.execute("""CREATE TRIGGER trg_wb_seg_meta_del_v5 AFTER DELETE ON records
                       WHEN OLD.kind='wb_segment' BEGIN
                       DELETE FROM wb_segment_meta WHERE id=OLD.id; END""")
        self.check_deletion()

    def test_explicit_owner_takes_priority_over_a_stale_prefix(self):
        with self.store.transaction() as db:
            key = self.target + ':legacy'
            self.store._put(db, 'wb_segment', key, {
                'meeting_id': self.keep, 'segment_id': 'legacy', 'event_seq': 2,
                'type': 'transcript.final', 'text': '保留发言', 'revision': 1,
            })
            for kind in ('wb_retranscript', SUMMARY_REVISION_RECORD):
                self.store._put(db, kind, key, {'meeting_id': self.keep})
            self.store.sync_dirty_segment_fts(db)
            expected = self.read_survivors(db)
        self.assertTrue(self.wb.delete_meeting(self.owner, self.target, self.target)['deleted'])
        with self.store.read_transaction() as db:
            self.assertEqual(self.read_survivors(db), expected)
            self.assertEqual(db.execute('SELECT mid FROM wb_segment_fts WHERE seg_key=?', (key,)).fetchone()[0],
                             self.keep)
