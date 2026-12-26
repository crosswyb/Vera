"""A search must not depend on matching documents in an unrelated meeting."""
import tempfile
import unittest
from pathlib import Path

from live.store import LiveStore
from live.workbench import Workbench
from live.workbench_contracts import NewMeeting


class ReferenceSearchParityTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.store = LiveStore(root / "state.sqlite3")
        self.addCleanup(self.store.close)
        self.wb = Workbench(self.store, root / "meetings")
        self.store.seed(fixture=True)
        self.owner = self.store.authenticate("fixture-owner-0")
        self.mid, self.other = [
            self.wb.create(self.owner, NewMeeting(title=title, data_scope="synthetic"))["id"]
            for title in ("资料检索", "另一场会议")
        ]

    def add_document(self, mid, doc_id, texts):
        with self.store.transaction() as db:
            db.execute(
                "INSERT INTO wb_local_material VALUES(?,?,?,?,?,?)",
                (doc_id, mid, doc_id + ".md", len(texts), 100.0, ""),
            )
            db.executemany(
                "INSERT INTO wb_local_passage VALUES(?,?,?,?,?,?)",
                [(mid, doc_id, f"chunk-{i}", i, f"段落{i}", text) for i, text in enumerate(texts)],
            )

    def assert_search_matches_fts(self, query):
        result = self.wb.local_materials.search(self.owner, self.mid, query)
        with self.store.read_transaction(fenced=True) as db:
            expected = [dict(row) for row in db.execute(
                """SELECT p.doc_id, d.file_name, p.chunk_id, p.locator_label, p.text
                   FROM wb_local_passage p JOIN wb_local_material d
                     ON p.meeting_id=d.meeting_id AND p.doc_id=d.doc_id
                   WHERE p.meeting_id=? AND p.text MATCH ?
                   ORDER BY d.created_at, p.ordinal, p.rowid LIMIT 31""",
                (self.mid, '"' + query.replace('"', '""') + '"'),
            )]
        self.assertTrue(expected)
        self.assertEqual(result["hits"], expected[:30])
        self.assertEqual(result["more"], len(expected) > 30)

    def test_unicode_matching_is_stable_across_size_and_frequency_cutoffs(self):
        self.add_document(self.mid, "main", ["样品 10 µmol", "温标 Kelvin", "οσοσ"])
        for stage in ("small", "rare", "frequent"):
            if stage == "rare":
                self.add_document(self.mid, "padding", ["无关段落"] * 2000)
            if stage == "frequent":
                self.add_document(self.other, "unrelated", ["μmol kelvin ΟΣΟΣ"] * 251)
            for query in ("μmol", "kelvin", "ΟΣΟΣ"):
                with self.subTest(stage=stage, query=query):
                    self.assert_search_matches_fts(query)

    def test_tied_document_dates_keep_passage_order_at_the_result_limit(self):
        # Old imports can share timestamps. Row order deliberately differs from doc_id order.
        for name in ("z-first", "a-second", "n-third", "b-fourth"):
            self.add_document(self.mid, name, ["目标片段"] * 501)
        self.assert_search_matches_fts("目标片段")
        short = self.wb.local_materials.search(self.owner, self.mid, "目标")
        self.assertTrue(short["more"])
        self.assertEqual([hit["doc_id"] for hit in short["hits"][:4]],
                         ["z-first", "a-second", "n-third", "b-fourth"])

    def test_other_meeting_between_local_rowids_does_not_affect_the_limit(self):
        # Legacy imports can interleave rowids. Only the 30 local hits count.
        self.add_document(self.mid, "first", ["目标片段"] * 15)
        self.add_document(self.other, "foreign", ["目标片段"] * 251)
        self.add_document(self.mid, "last", ["目标片段"] * 15 + ["无关段落"] * 2000)
        self.assert_search_matches_fts("目标片段")
