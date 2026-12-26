"""Device-independent deletion checks for legacy meeting rows and stale projections."""
import tempfile
import unittest
from pathlib import Path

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
