"""Speaker recovery and incremental updates across older SQLite writers."""

import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from live.speaker_attribution import _stream_audio_end_ms
from live.speaker_live_match_qa import SpeakerLiveMatchQA
from live.speaker_local import (
    LIVE_SEG_KIND, MEETING_KIND, SETTINGS_KIND, UNDO_KIND,
    NativeLiveSegment, SpeakerLocalService,
)
from live.store import LiveStore


class SpeakerRecoveryTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.store = LiveStore(Path(tmp.name) / "speaker.sqlite3")
        self.addCleanup(self.store.close)
        self.wb = SimpleNamespace(store=self.store, boot_id="boot-a")
        self.service = SpeakerLocalService(self.wb, now=lambda: 1_700_000_000.0)

    def test_empty_candidate_set_still_purges_orphans(self):
        with self.store.transaction() as db:
            self.store._put(db, UNDO_KIND, "orphan", {"entries": [{"group_suggestions": {"g1": {}}}]})
            self.service.recover_in(db)
            self.assertEqual(db.execute("SELECT id FROM records WHERE kind=?", (UNDO_KIND,)).fetchall(), [])

    def test_recovery_uses_durable_meeting_and_revokes_incomplete_grant(self):
        with self.store.transaction() as db:
            for mid in ("alpha", "beta", "legacy", "interrupted"):
                meeting = {"id": mid, "project_id": "project-" + mid, "state": "active", "recordings": []}
                self.store._put(db, "wb_meeting", mid, meeting)
                state = self.service._empty_meeting_state(meeting, "owner-" + mid, {})
                if mid == "legacy":
                    state["schema_version"] = "2"
                if mid == "interrupted":
                    state["active_live_session"] = {"capture_epoch": "ep"}
                    state["capture_grants"] = {"ep": {"full": True}}
                self.store._put(db, MEETING_KIND, mid, state)
            self.store._put(db, LIVE_SEG_KIND, "alpha:seg", {
                "meeting_id": "beta", "segment_id": "seg", "info": {"group": "g1"},
            })
            # Recovery must work even if best-effort index creation failed.
            db.execute("DROP INDEX idx_spk_legacy_schema")
            self.service.recover_in(db)
            self.assertEqual(self.store._get(db, MEETING_KIND, "alpha")["segments"], {"seg": {"group": "g1"}})
            self.assertEqual(self.store._get(db, MEETING_KIND, "beta")["segments"], {})
            self.assertEqual(db.execute("SELECT id FROM records WHERE kind=?", (LIVE_SEG_KIND,)).fetchall(), [])
            self.assertEqual(self.store._get(db, MEETING_KIND, "legacy")["schema_version"], 3)
            state = self.store._get(db, MEETING_KIND, "interrupted")
            self.assertIsNone(state["active_live_session"])
            self.assertFalse(state["capture_grants"]["ep"]["full"])
            self.assertIn("interrupted_at", state["capture_grants"]["ep"])

    def test_audio_end_preserves_key_scope_and_uses_both_indexes_after_analyze(self):
        scope = SimpleNamespace(capture_epoch="ep", stream_id="microphone-ep")
        qa = SpeakerLiveMatchQA(SimpleNamespace(wb=self.wb, speaker=None))
        with self.store.transaction() as db:
            row = {"meeting_id": "m", **vars(scope), "type": "transcript.final", "audio_end_ms": 2000}
            self.store._put(db, "wb_segment", "m:ep:microphone-ep:s1", row)
            self.store._put(db, "wb_segment", "m:ep:microphone-ep:s2",
                            {"type": "transcript.final", "audio_end_ms": 3000})
            self.store._put(db, "wb_segment", "m:ep:microphone-ep:s3",
                            {**row, "transcript_disputed": True, "audio_end_ms": 4000})
            self.store._put(db, "wb_segment", "other:ep:microphone-ep:s4", {**row, "audio_end_ms": 5000})
            db.execute("ANALYZE")
            queries = []
            db.set_trace_callback(queries.append)
            try:
                self.assertEqual(_stream_audio_end_ms(db, "m", scope, final_only=True), 3000)
                self.assertEqual(qa._watermark(db, "m", scope, {"through_ms": 0}), 4000 * 16)
            finally:
                db.set_trace_callback(None)
            self.assertEqual(len(queries), 2)
            for sql in queries:
                plan = " ".join(r[3] for r in db.execute("EXPLAIN QUERY PLAN " + sql))
                self.assertIn("idx_wb_seg_stream_audio_end", plan)
                self.assertIn("idx_wb_seg_stream_legacy", plan)
            db.execute("DROP INDEX idx_wb_seg_stream_legacy")
            self.assertEqual(_stream_audio_end_ms(db, "m", scope, final_only=True), 3000)
            self.assertEqual(qa._watermark(db, "m", scope, {"through_ms": 0}), 4000 * 16)

    def _seed_anchor(self):
        creds = self.store.seed(fixture=True)
        owner = self.store.authenticate(creds["members"][0]["token"])
        self.agent = self.store.authenticate(creds["members"][-1]["token"])
        self.meeting = {
            "id": "m", "project_id": owner["project_id"], "state": "active", "recordings": [],
            "capture_epochs": {"ep": {"sources": ["microphone"], "state": "recording"}},
        }
        self.ids = [f"ep:microphone-ep:s{i}" for i in range(3)]
        with self.store.transaction() as db:
            self.store._put(db, SETTINGS_KIND, "default", {"enabled": True})
            self.store._put(db, "wb_meeting", "m", self.meeting)
            for i, sid in enumerate(self.ids):
                self.store._put(db, "wb_segment", "m:" + sid, {
                    "segment_id": sid, "meeting_id": "m", "source": "microphone", "capture_epoch": "ep",
                    "stream_id": "microphone-ep", "type": "transcript.final", "acoustic_revision": 1,
                    "revision": 1, "event_seq": i + 1, "audio_start_ms": 2000 * i,
                    "audio_end_ms": 2000 * (i + 1), "text": "合成测试",
                })
            state = self.service._empty_meeting_state(self.meeting, owner["id"], {})
            state["enabled"] = True
            self.session = self.service._allocate_session(
                db, state, self.service._settings_in(db), "ep", ["microphone"], from_start=True,
            )
        self.assertTrue(self._ingest(0)["accepted"])
        with self.store.transaction() as db:
            state = self.store._get(db, MEETING_KIND, "m")
            self.assertTrue(state.get("last_reconciled_watermark"))
            state["confirmed_segments"][self.ids[0]] = {
                "basis": ["ep", "microphone", 0, 2000], "acoustic_revision": 1, "display_name": "合成甲",
            }
            state["group_labels"]["L1_m_g1"] = {"display_name": "合成甲"}
            self.store._put(db, MEETING_KIND, "m", state)

    def _ingest(self, i):
        return self.service.ingest_live_segment(self.agent, "m", NativeLiveSegment(
            live_session_id=self.session, capture_epoch="ep", source="microphone", segment_id=self.ids[i],
            revision=1, audio_start_ms=2000 * i, audio_end_ms=2000 * (i + 1),
            quality="speech", group=f"g{i + 1}", voiced_ms=1800,
        ))

    def _recut_other_segment(self):
        with self.store.transaction() as db:
            key = "m:" + self.ids[1]
            local = self.store._get(db, "wb_segment", key)
            local.update(audio_start_ms=2100, acoustic_revision=2, revision=2)
            self.store._put(db, "wb_segment", key, local)
            self.service.reconcile_changed_audio_in(db, self.meeting, segment_id=self.ids[1], segment=local)

    def test_external_recut_cannot_survive_local_recut_as_worker_anchor(self):
        self._seed_anchor()
        with closing(sqlite3.connect(self.store.path)) as writer, writer:
            writer.execute(
                """UPDATE records SET data=json_set(data,'$.audio_start_ms',100,'$.acoustic_revision',2,'$.revision',2)
                   WHERE kind='wb_segment' AND id=?""", ("m:" + self.ids[0],),
            )
        self._recut_other_segment()
        self.assertEqual(self._ingest(2)["anchored_groups"], [])
        with self.store.read_transaction() as db:
            state = self.store._get(db, MEETING_KIND, "m")
            self.assertNotIn(self.ids[0], state["confirmed_segments"])
            self.assertIn(self.ids[0], state["legacy_review_segments"])

    def test_same_boot_local_recut_keeps_incremental_path_and_anchor(self):
        self._seed_anchor()
        with patch.object(self.service, "_meeting_segments", side_effect=AssertionError("unnecessary full scan")):
            self._recut_other_segment()
            self.assertEqual(self._ingest(2)["anchored_groups"], ["g1"])

    def test_restart_or_unknown_generation_cannot_certify_earlier_watermark(self):
        self._seed_anchor()
        with patch.object(self.service, "_reconcile_boot", "boot-b"), patch.object(
            self.service, "_meeting_segments", wraps=self.service._meeting_segments,
        ) as scan:
            self.assertTrue(self._ingest(1)["accepted"])
            scan.assert_called_once()
            scan.reset_mock()
            with patch.object(self.store, "snapshot_external_version", return_value=None):
                self.assertTrue(self._ingest(2)["accepted"])
            scan.assert_called_once()
        with self.store.read_transaction() as db:
            self.assertNotIn("last_reconciled_watermark", self.store._get(db, MEETING_KIND, "m"))
