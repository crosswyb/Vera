"""A high posting count must not change which meetings can supply evidence."""

import json
import sqlite3
import tempfile
import unittest
from pathlib import Path

from live.meeting_ask_evidence import MeetingAskEvidence
from live.store import LiveStore, fts_segment_tokens
from live.workbench import Workbench


class AskRankCompatibilityTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        self.store = LiveStore(root / "state.sqlite3")
        self.addCleanup(self.store.close)
        self.evidence = MeetingAskEvidence(Workbench(self.store, root / "meetings"))

    def test_one_more_unrelated_segment_cannot_hide_the_only_exact_phrase(self):
        owner = self.store.seed(fixture=True)["members"][0]

        def add(db, mid, index, text):
            sid = f"s{index:04d}"
            self.store._put(db, "wb_segment", f"{mid}:{sid}", {
                "id": sid, "segment_id": sid, "meeting_id": mid, "revision": 1,
                "event_seq": index + 1, "type": "transcript.final", "text": text,
                "audio_start_ms": index * 1000, "audio_end_ms": index * 1000 + 800,
                "source": "file",
            })

        with self.store.transaction() as db:
            for index, mid in enumerate(("old", "recent", "origin")):
                self.store._put(db, "wb_meeting", mid, {
                    "id": mid, "project_id": owner["project_id"], "title": f"周会{index}",
                    "state": "active" if mid == "origin" else "ended", "data_scope": "synthetic",
                    "created_at": 1770000000 + index, "permissions": {}, "recordings": [],
                })
            add(db, "old", 0, "华为云。")
            for index in range(1999):
                add(db, "recent", index, "华为设备专项排期" if index % 2 == 0 else "为云平台提供支持")
        for count in (2000, 2001):
            if count == 2001:
                with self.store.transaction() as db:
                    add(db, "recent", 1999, "为云平台提供支持")
            self.store.flush_dirty_segment_fts()
            with self.store.read_transaction() as db:
                self.assertIsNone(db.execute("SELECT 1 FROM wb_segment_fts_state WHERE dirty=1").fetchone())
                self.assertEqual(db.execute("SELECT count(*) FROM wb_segment_fts").fetchone()[0], count)
            question = "上次华为云怎么定的？"
            history = self.evidence.candidates(owner, "origin", question)
            global_hits, ambiguous = self.evidence.global_candidates(owner, question)
            with self.subTest(hits=count):
                self.assertEqual(([h["meeting_id"] for h in history],
                                  [h["meeting_id"] for h in global_hits], ambiguous),
                                 (["old"], ["old"], False))

    def assert_rank(self, db, query, allowed=None):
        condition = " AND mid IN (SELECT value FROM json_each(?))" if allowed is not None else ""
        params = [query]
        if allowed is not None:
            params.append(json.dumps(sorted(allowed)))
        expected = db.execute(
            "SELECT seg_key, mid FROM wb_segment_fts WHERE wb_segment_fts MATCH ?" + condition
            + " ORDER BY bm25(wb_segment_fts), rowid DESC LIMIT 100", params,
        ).fetchall()
        actual = self.evidence._run_fts_query(db, query, allowed or set(), 100, filter_mid_in_sql=allowed is not None)
        self.assertEqual([tuple(row) for row in actual], [tuple(row) for row in expected])

    def test_phase_two_keeps_a_joint_hit_across_the_df_boundary(self):
        # Each half alone ranks the longer exact phrase below every distractor.
        # Ranking the union gives the only joint hit its proper boost.
        needles = (("华为云",), (), ("华为", "为云"), ())
        with self.store.transaction() as db:
            for index in range(4001):
                if not index:
                    mid, text = "old", "华为云端"
                else:
                    mid, text = "recent", "华为甲" if index % 2 else "乙为云"
                key = f"{mid}:{index}"
                self.store._put(db, "wb_segment", key, {
                    "meeting_id": mid, "segment_id": str(index), "event_seq": index + 1,
                    "revision": 1, "type": "transcript.final", "text": text,
                })
                if index not in (2000, 3999, 4000):
                    continue
                self.store.sync_dirty_segment_fts(db)
                with self.subTest(hits=index + 1):
                    best = db.execute(
                        "SELECT seg_key FROM wb_segment_fts WHERE wb_segment_fts MATCH ? "
                        "ORDER BY bm25(wb_segment_fts), rowid DESC LIMIT 1",
                        ('"华为" OR "为云"',),
                    ).fetchone()[0]
                    self.assertEqual(best, "old:0")
                    hits, segments, _ = self.evidence._prefilter_fts_hits(db, {mid, "old"}, needles)
                    self.assertIn(best, hits.get("old", []))
                    self.assertEqual(segments[best]["text"], "华为云端")

    def test_high_frequency_ranking_matches_bm25_across_ties_lengths_and_filters(self):
        db = sqlite3.connect(":memory:")
        self.addCleanup(db.close)
        db.execute("CREATE VIRTUAL TABLE wb_segment_fts USING fts5(seg_key UNINDEXED, mid UNINDEXED, tokens, tokenize='unicode61')")
        # Include ties on both sides of the one-byte FTS5 size boundary.
        tokens = [
            fts_segment_tokens("常规 讨论 讨论 " + " ".join(f"w{i}" for i in range(size - 2)))
            for size in (126, 127, 128, 129)
        ]
        rows = ((f"key-{i}", f"m{i % 2}", tokens[i % 4]) for i in range(2100))
        db.executemany("INSERT INTO wb_segment_fts VALUES(?,?,?)", rows)
        for query in ('"常规"', '"常规" AND "讨论"', '"常规" OR "w125"'):
            for allowed in (None, {"m1"}, {f"m{i}" for i in range(901)}):
                with self.subTest(query=query, filtered=None if allowed is None else len(allowed)):
                    self.assert_rank(db, query, allowed)

    def test_noncanonical_tokens_and_legacy_columnsize_layout_keep_native_ranking(self):
        for option in ("", ", columnsize=0"):
            with self.subTest(option=option):
                db = sqlite3.connect(":memory:")
                self.addCleanup(db.close)
                db.execute("CREATE VIRTUAL TABLE wb_segment_fts USING fts5("
                           "seg_key UNINDEXED, mid UNINDEXED, tokens, tokenize='unicode61'" + option + ")")
                data = [("repeated", "m", "alpha alpha alpha alpha beta"),
                        ("accented", "m", "alpha ÁLPHA"),
                        ("punctuated", "m", "alpha-alpha"),
                        ("repeated-han", "m", "常规-常规 常规"),
                        ("empty", "m", None)]
                data.extend((f"noise-{i}", "m", "alpha 常规") for i in range(2001))
                db.executemany("INSERT INTO wb_segment_fts VALUES(?,?,?)", data)
                self.assert_rank(db, '"alpha"')
                self.assert_rank(db, '"常规"')
