"""Regression coverage for evidence boundaries and long live queues."""

import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from live.minutes_service import verified_cards
from live.store import LiveStore
from live.workbench_contracts import MeetingPermissions, NewMeeting
from live_api import create_app


class VerifiedCardBoundaries(unittest.TestCase):
    def test_known_fields_can_still_contain_local_provenance(self):
        segment = dict(id="s", text="核对公开材料。", revision=1)
        question = dict(id="q", project_id="p", meeting_id="m", state="completed", evidence_need="public",
                        detection_context="meeting", answer_context="no_memory", title="合成公开问题",
                        source_refs=[{"segment_id": "s", "revision": 1}])
        meeting = {"id": "m", "project_id": "p"}
        wb = Mock()
        wb._items.return_value = [question]
        self.assertEqual(len(verified_cards(wb, None, meeting, [segment])), 1)
        local = {"doc_id": "local-synthetic"}
        for field in [
            {"original_target": {"metadata": local}},
            {"history": [{"result": {"meeting_evidence": [local]}}]},
            {"result": {"sources": [{"author": local}]}},
            {"result": {"provider": local}},
            {"result": [local]},
        ]:
            with self.subTest(field=field):
                wb._items.return_value = [{**question, **field}]
                self.assertEqual(verified_cards(wb, None, meeting, [segment]), [])


class LiveQueueBoundaries(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        with patch.dict("os.environ", ZSJH_LIVE_MODEL_PROVIDER="openai_compatible",
                        ZSJH_LIVE_MODEL_ENDPOINT="http://127.0.0.1:1/v1", ZSJH_LIVE_MODEL_NAME="fixture",
                        ZSJH_LIVE_MODEL_API_KEY="synthetic-fixture", ZSJH_WB_MODEL_APPROVED="true"):
            app = create_app(root / "state.sqlite3", {
                "TESTING": True, "WORKBENCH_ROOT": root / "meetings",
                "WORKBENCH_SETTINGS_PATH": root / "providers.json",
                "WORKBENCH_CAPABILITIES": {"model_enabled": True, "search_enabled": False,
                                           "debounce_seconds": 0.65, "live_asr_refinement": True},
            })
        self.wb = app.extensions["workbench"]
        self.store = self.wb.store
        self.addCleanup(self.store.close)
        members = self.store.seed(fixture=True)["members"]
        owner = self.store.authenticate(members[0]["token"])
        self.agent = self.store.authenticate(members[3]["token"])
        self.mid = self.wb.create(owner, NewMeeting(
            title="合成队列", data_scope="real", permissions=MeetingPermissions(model=True),
        ))["id"]
        self.now = time.time()
        with self.store.transaction() as db:
            for i in range(1, 81):
                sid = f"seg-{i}"
                received = self.now - 10 + i * .1
                row = dict(id=sid, segment_id=sid, meeting_id=self.mid, type="transcript.final", source="system",
                           capture_epoch="epoch", stream_id="system-epoch", revision=1, event_seq=i,
                           audio_start_ms=i * 100, audio_end_ms=i * 100 + 90, text=f"合成句子第{i}条",
                           received_at=received, first_received_at=received, provider="apple_local")
                self.store._put(db, "wb_segment", f"{self.mid}:{sid}", row)
            meeting = self.store._get(db, "wb_meeting", self.mid)
            meeting.update(semantic_seq=80, coordinator_state="pending", coordinator_cursor=0,
                           refiner_cursor=0, pending_since=self.now - .1)
            self.store._put(db, "wb_meeting", self.mid, meeting)

    def update_segment(self, db, i, **changes):
        key = f"{self.mid}:seg-{i}"
        row = self.store._get(db, "wb_segment", key)
        self.store._put(db, "wb_segment", key, {**row, **changes})

    def test_malformed_card_does_not_block_other_hints_or_their_recheck(self):
        with self.store.read_transaction() as db:
            meeting = self.store._get(db, "wb_meeting", self.mid)
            valid = dict(id="q", meeting_id=self.mid, project_id=meeting["project_id"],
                         state="completed", evidence_need="public", detection_context="meeting",
                         answer_context="no_memory", version=1, generation=1, title="合成公开问题",
                         source_refs=[{"segment_id": "seg-1", "revision": 1}],
                         result={"evidence_status": "supported", "brief": {"short_answer": "已核实"}})
            for field in [
                {"result": ["legacy"]},
                {"result": {"evidence_status": "supported", "brief": ["legacy"]}},
                {"transcript_dependencies": 42},
                {"source_refs": [{"segment_id": ["seg-1"], "revision": 1}]},
            ]:
                with self.subTest(field=field):
                    questions = [dict(valid, id="malformed", **field), valid]
                    segments = self.wb._fetch_summary_hint_segments(db, meeting, questions)
                    hints = self.wb._summary_card_hints(db, meeting, segments, questions=questions)
                    self.assertEqual(hints["summary_card_inputs"], {"q": [1, 1]})
                    with patch.object(self.wb, "_items", return_value=questions):
                        self.assertTrue(self.wb._summary_card_hints_current(db, meeting, hints))

    def test_refiner_waits_for_pending_segment_between_first_batch_and_tail(self):
        with self.store.transaction() as db:
            self.update_segment(db, 47, asr_state="pending_refinement")
        with patch("live.workbench.time.time", return_value=self.now):
            self.assertIsNone(self.wb.refiner_work(self.agent))
        with patch("live.workbench.time.time", return_value=self.now + 16):
            self.assertIsNotNone(self.wb.refiner_work(self.agent))

    def test_debounce_includes_new_speech_before_a_burst_of_late_revisions(self):
        with self.store.transaction() as db:
            self.update_segment(db, 47, received_at=self.now - .05, first_received_at=self.now - .05)
            for i in range(48, 81):
                self.update_segment(db, i, received_at=self.now - .03, revision=2, asr_state="refined",
                                    asr_refined=True, provider="qwen_local")
        with patch("live.workbench.time.time", return_value=self.now):
            self.assertIsNone(self.wb.coordinator_work(self.agent, lane="realtime"))
        with patch("live.workbench.time.time", return_value=self.now + 1):
            work = self.wb.coordinator_work(self.agent, lane="realtime")
        self.assertEqual(work["cursor"], 16)

    def test_dual_pass_can_be_confined_to_the_middle_of_unread_speech(self):
        with self.store.transaction() as db:
            meeting = self.store._get(db, "wb_meeting", self.mid)
            self.store._put(db, "wb_meeting", self.mid, {**meeting, "pending_since": self.now - 3.25})
            self.update_segment(db, 47, provider="qwen_local")
            self.update_segment(db, 80, received_at=self.now - .05, first_received_at=self.now - .05)
        with patch("live.workbench.time.time", return_value=self.now):
            self.assertIsNone(self.wb.coordinator_work(self.agent, lane="realtime"))
            with self.store.transaction() as db:
                self.update_segment(db, 47, transcript_disputed=True)
            self.assertIsNotNone(self.wb.coordinator_work(self.agent, lane="realtime"))

    def test_pending_legacy_row_is_found_without_index_and_on_reopen(self):
        with self.store.transaction() as db:
            db.execute("DROP INDEX IF EXISTS idx_wb_seg_dual_pass")
            key = f"{self.mid}:seg-47"
            legacy = self.store._get(db, "wb_segment", key)
            legacy.pop("meeting_id")
            self.store._put(db, "wb_segment", key, {**legacy, "asr_state": "pending_refinement"})
        with patch("live.workbench.time.time", return_value=self.now):
            self.assertIsNone(self.wb.refiner_work(self.agent))
        reopened = LiveStore(self.store.path)
        self.addCleanup(reopened.close)
        with reopened.read_transaction() as db:
            self.assertIsNotNone(db.execute(
                "SELECT 1 FROM sqlite_master WHERE type='index' AND name='idx_wb_seg_dual_pass'"
            ).fetchone())
        with patch("live.workbench.time.time", return_value=self.now):
            self.assertIsNone(self.wb.refiner_work(self.agent))
            with self.store.transaction() as db:
                self.update_segment(db, 47, first_received_at=self.now - 16, received_at=self.now - .1)
            self.assertIsNotNone(self.wb.refiner_work(self.agent))
