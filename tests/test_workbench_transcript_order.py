import tempfile
import unittest
from pathlib import Path

from live.feishu_sync import _SnapshotProjectionCache, _shareable_question
from live.source_reader import restricted_meeting_context
from live.workbench_contracts import NewMeeting, TranscriptCorrection, Utterance
from tests.workbench_search_fixture import create_app


class TranscriptOrderBackendTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.app = create_app(
            root / "state.sqlite3",
            {
                "TESTING": True,
                "WORKBENCH_ROOT": root / "meetings",
                "WORKBENCH_CAPABILITIES": {
                    "model_enabled": True,
                    "search_enabled": True,
                    "claim_audit_enabled": True,
                    "scene_gate_enabled": True,
                },
            },
        )
        self.wb = self.app.extensions["workbench"]
        seed = self.wb.store.seed(fixture=True)
        self.owner = self.wb.store.authenticate(seed["members"][0]["token"])

    def test_discussion_context_and_restricted_guard_follow_transcript_order(self):
        m = self.wb.create(self.owner, NewMeeting(title="合成时序切片测试", data_scope="real"))
        mid = m["id"]
        texts = [
            ("s1", "先讨论一下开源网关的默认超时参数怎么配置。"),
            ("s2", "注意这份内部客户报价单和合同底价属于保密材料不要外发。"),
            ("s3", "第三个议题是前端界面字号和间距规范。"),
            ("s4", "第四个议题是测试环境的日志归档周期。"),
            ("s5", "最后安排下周例会时间，今天先到这里。"),
        ]
        seg_ids = []
        for sid, text in texts:
            self.wb.utterance(self.owner, mid, Utterance(segment_id=sid, text=text))
            seg_ids.append(f"manual:{self.owner['id']}:{sid}")

        # End meeting and manually correct s1, advancing s1.event_seq past s5 while preserving transcript_order.
        self.wb.control(self.owner, mid, "end")
        self.wb.correct_transcript(
            self.owner,
            mid,
            seg_ids[0],
            TranscriptCorrection(
                expected_revision=1,
                text="先讨论一下开源网关的默认超时参数怎么配置？",
            ),
        )

        with self.wb.store.read_transaction() as db:
            meeting = self.wb.store._get(db, "wb_meeting", mid)
            by_event = self.wb._final_utterances(db, meeting)
            ordered = self.wb._ordered_final_utterances(db, meeting)

            self.assertEqual(by_event[-1]["id"], seg_ids[0])
            self.assertEqual([s["id"] for s in ordered], seg_ids)

            s1_ref = [{"segment_id": seg_ids[0], "revision": 2}]
            ctx = self.wb._discussion_context(db, meeting, {"source_refs": s1_ref})
            ctx_ids = [item["segment_id"] for item in ctx]
            self.assertIn(seg_ids[0], ctx_ids)
            self.assertIn(seg_ids[1], ctx_ids)
            self.assertNotIn(seg_ids[4], ctx_ids)
            self.assertTrue(restricted_meeting_context(ordered, s1_ref))

            question = {
                "id": "q-1",
                "meeting_id": mid,
                "title": "开源网关默认超时参数是多少？",
                "state": "completed",
                "version": 1,
                "generation": 1,
                "evidence_need": "public",
                "public_query": "open source gateway default timeout",
                "source_refs": s1_ref,
                "result": {
                    "answer": "默认超时为 30 秒。",
                    "evidence_status": "supported",
                    "claims": [{"text": "默认超时 30 秒", "source_id": "src-1", "quote": "30s"}],
                    "sources": [{"id": "src-1", "title": "Gateway Docs", "url": "https://example.com"}],
                },
            }
            self.assertFalse(_shareable_question(db, meeting, question))
            cache = _SnapshotProjectionCache(db, meeting, {"q-1": question}, {}, authorized=True)
            self.assertFalse(_shareable_question(db, meeting, question, _cache=cache))


if __name__ == "__main__":
    unittest.main()
