"""Regression, N-1->N upgrade, EXPLAIN QUERY PLAN, and harsh-condition tests for 50WH SQLite & workers."""

import json
import sqlite3
import tempfile
import threading
import time
import unittest
from difflib import SequenceMatcher
from pathlib import Path
from unittest.mock import patch

from live.artifact_writer import digest
from live.feishu_sync import (
    FeishuSync,
    _restricted_meeting_context_windowed,
    project_meeting_pending,
)
from live.meeting_archive import _BLEED_NONWORD_RE, _BLEED_QUALIFIER_RE, distinct_utterances
from live.source_reader import restricted_meeting_context
from live.store import (
    LiveError,
    LiveStore,
    WB_MEETING_AUDIO_ARCHIVE_PENDING_WHERE,
    WB_MEETING_AUDIT_ACTIVE_WHERE,
    WB_MEETING_COORD_ACTIVE_WHERE,
    WB_MEETING_MERGED_ACTIVE_WHERE,
    WB_MEETING_NESTED_PATH_WHERE,
    WB_MEETING_NO_OUTPUT_ROOT_WHERE,
    WB_MEETING_RECOVER_EXTRA_WHERE,
    WB_MEETING_SUMMARY_ACTIVE_WHERE,
    WB_SEG_REORDERED_MID_EXPR,
    WB_SEG_REORDERED_WHERE,
    encode,
)
from tests.workbench_search_fixture import offline_workbench
from live.workbench_contracts import AudioEvent, NewMeeting, NewQuestion, QuestionAction, Utterance
from live.workbench_runtime import WorkbenchRuntime


def _reference_distinct_utterances(segments):
    """Simple O(N^2) reference oracle matching original distinct_utterances semantics."""
    kept = {}
    tracks = {}
    for segment in sorted(segments, key=lambda s: s.get("event_seq", 0)):
        source = segment.get("source")
        epoch = segment.get("capture_epoch")
        start, end = segment.get("audio_start_ms"), segment.get("audio_end_ms")
        duplicate = False
        if source in {"microphone", "system"} and epoch and start is not None and end is not None and end > start:
            raw = segment["text"].lower()
            text = _BLEED_NONWORD_RE.sub("", raw)
            text_len = len(text)
            qualifiers = _BLEED_QUALIFIER_RE.findall(raw)
            other_source = "system" if source == "microphone" else "microphone"
            dur = end - start
            for other_start, other_end, other_text, other_qualifiers in reversed(tracks.get((epoch, other_source), ())):
                if text_len < 12 or len(other_text) < 12:
                    continue
                overlap = min(end, other_end) - max(start, other_start)
                other_dur = other_end - other_start
                if overlap < 0.65 * min(dur, other_dur):
                    continue
                if qualifiers == other_qualifiers and SequenceMatcher(None, text, other_text, autojunk=False).ratio() >= 0.88:
                    duplicate = True
                    break
            if not duplicate:
                tracks.setdefault((epoch, source), []).append((start, end, text, qualifiers))
        if not duplicate:
            kept[segment["id"]] = segment
    return [s for s in segments if s["id"] in kept]


class FiftyWhSqliteWorkersTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.root.chmod(0o700)
        self.state_dir = self.root / "state"
        self.output_root = self.root / "output"
        self.state_dir.mkdir(mode=0o700)
        self.output_root.mkdir(mode=0o700)
        self.db_path = self.state_dir / "test.sqlite3"
        self.store = LiveStore(self.db_path)
        self.addCleanup(self.store.close)
        self.seed = self.store.seed(title="合成 50WH 验证项目", fixture=True)
        self.owner = self.store.authenticate(self.seed["members"][0]["token"])
        self.agent = self.store.authenticate(self.seed["members"][3]["token"])
        self.pid = self.seed["project_id"]
        self.wb = offline_workbench(
            self.store,
            self.output_root,
            capabilities={
                "model_enabled": True,
                "search_enabled": True,
                "live_asr_refinement": True,
                "debounce_seconds": 0.0,
            },
        )
        self.sync = FeishuSync(self.store, cli=None)
        self.wb.feishu_sync = self.sync

    def _explain(self, sql, params=()):
        with self.store.read_transaction() as db:
            return " | ".join(str(r[3]) for r in db.execute("EXPLAIN QUERY PLAN " + sql, params).fetchall())

    def test_n_minus_1_to_n_dirty_state_upgrade_and_legacy_audio_archive(self):
        """Old N-1 DB (without new indexes or audio_archive_pending) upgrades cleanly with zero lost jobs."""
        now = 1_800_000_000.0
        out_str = str(self.output_root.resolve())

        # Create meetings via current code, then downgrade schema & rows to N-1 shape.
        m_audio = self.wb.create(self.owner, NewMeeting(title="旧版待归档录音会议", data_scope="synthetic"))
        m_crash = self.wb.create(self.owner, NewMeeting(title="旧版中断崩溃会议", data_scope="synthetic"))
        m_del = self.wb.create(self.owner, NewMeeting(title="旧版删除中断会议", data_scope="synthetic"))
        m_no_root = self.wb.create(self.owner, NewMeeting(title="旧版缺根目录会议", data_scope="synthetic"))
        m_disconn = self.wb.create(self.owner, NewMeeting(title="旧版已断开会议", data_scope="synthetic"))

        with self.store.transaction() as db:
            # Strip audio_archive_pending to mimic N-1 payloads
            row_a = self.store._get(db, "wb_meeting", m_audio["id"])
            row_a.pop("audio_archive_pending", None)
            row_a["state"] = "ended"
            row_a["research_paused"] = True
            row_a["capture"] = {"status": "disconnected"}
            row_a["recordings"] = [{
                "id": "ep1:system", "epoch": "ep1", "source": "system",
                "state": "saved", "archive_state": "pending",
                "path": f"{row_a['directory']}/01-原始音频-system-ep1.caf",
            }]
            self.store._put(db, "wb_meeting", m_audio["id"], row_a)

            row_c = self.store._get(db, "wb_meeting", m_crash["id"])
            row_c.pop("audio_archive_pending", None)
            row_c["state"] = "ended"
            row_c["coordinator_state"] = "running"
            row_c["summary"] = {"state": "running", "has_result": False, "attempt": {"trigger": "manual"}}
            row_c["claim_audit"] = {"state": "running", "lease_id": "a1", "generation": 1}
            row_c["merged_audio"] = {"state": "merging"}
            row_c["audio_retranscription"] = {"state": "processing", "import_id": "r1"}
            self.store._put(db, "wb_meeting", m_crash["id"], row_c)
            self.store._put(db, "wb_question", "q-crash-1", {
                "id": "q-crash-1", "meeting_id": m_crash["id"], "project_id": self.pid,
                "title": "中断查证任务", "state": "running", "origin": "manual",
                "version": 1, "generation": 1, "basis_stale": False,
                "created_at": now, "updated_at": now, "source_refs": [],
            })

            row_d = self.store._get(db, "wb_meeting", m_del["id"])
            row_d.pop("audio_archive_pending", None)
            row_d["state"] = "deleting"
            self.store._put(db, "wb_meeting", m_del["id"], row_d)

            row_nr = self.store._get(db, "wb_meeting", m_no_root["id"])
            row_nr.pop("audio_archive_pending", None)
            row_nr.pop("output_root", None)
            row_nr["state"] = "ended"
            row_nr["research_paused"] = True
            row_nr["capture"] = {"status": "disconnected"}
            self.store._put(db, "wb_meeting", m_no_root["id"], row_nr)

            row_dc = self.store._get(db, "wb_meeting", m_disconn["id"])
            row_dc.pop("audio_archive_pending", None)
            row_dc["state"] = "ended"
            row_dc["research_paused"] = True
            row_dc["capture"] = {"status": "disconnected", "updated_at": 1_700_000_123.0}
            self.store._put(db, "wb_meeting", m_disconn["id"], row_dc)

            # Downgrade indexes to N-1 layout
            for idx in (
                "idx_events_non_interim_seq", "idx_wb_m_summary_state_v2", "idx_wb_m_audit_state_v2",
                "idx_wb_m_coord_state_v2", "idx_wb_m_merged_state_v2", "idx_wb_doc_meta_unsaved",
                "idx_wb_m_active_del", "idx_wb_m_audio_arch_pend_v2", "idx_wb_m_no_output_root",
                "idx_wb_m_recover_extra", "idx_wb_seg_reordered_v2", "idx_wb_m_dir",
                "idx_wb_m_out_root", "idx_wb_m_nested_path_v2",
            ):
                db.execute(f"DROP INDEX IF EXISTS {idx}")
            db.execute(
                "CREATE INDEX IF NOT EXISTS idx_events_non_interim ON events(meeting, json_extract(data,'$.type'), seq) "
                "WHERE json_extract(data,'$.type') NOT IN ('transcript.interim','audio.level')"
            )

        self.store.close()

        # Re-open with upgraded N code
        store2 = LiveStore(self.db_path)
        self.addCleanup(store2.close)
        wb2 = offline_workbench(store2, self.output_root, capabilities={"model_enabled": True, "search_enabled": True})

        with store2.read_transaction() as db:
            idxs = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='index'")}
            self.assertNotIn("idx_events_non_interim", idxs)
            for expected in (
                "idx_events_non_interim_seq", "idx_wb_m_summary_state_v2", "idx_wb_m_audit_state_v2",
                "idx_wb_m_coord_state_v2", "idx_wb_m_merged_state_v2", "idx_wb_doc_meta_unsaved",
                "idx_wb_m_active_del", "idx_wb_m_audio_arch_pend_v2", "idx_wb_m_no_output_root",
                "idx_wb_m_recover_extra", "idx_wb_seg_reordered_v2", "idx_wb_m_nested_path_v2",
                "wb_feishu_dispatch",
            ):
                self.assertIn(expected, idxs)
            # Missing output_root backfilled by _init_storage()
            self.assertEqual(store2._get(db, "wb_meeting", m_no_root["id"])["output_root"], out_str)

        # next_audio_archive finds legacy pending audio immediately without derived field
        self.assertEqual(wb2.next_audio_archive(), (m_audio["id"], "ep1:system"))

        # Even a stale N-1 row with audio_archive_pending=False is still found via native archive_state
        with store2.transaction() as db:
            raw_m = store2._get(db, "wb_meeting", m_audio["id"])
            raw_m["audio_archive_pending"] = False
            store2._put(db, "wb_meeting", m_audio["id"], raw_m)
        self.assertEqual(wb2.next_audio_archive(), (m_audio["id"], "ep1:system"))

        # recover() recovers every crashed job and preserves disconnected capture.updated_at
        wb2.recover(publish=False)
        with store2.read_transaction() as db:
            mc = store2._get(db, "wb_meeting", m_crash["id"])
            self.assertEqual(mc["summary"]["state"], "outcome_unknown")
            self.assertEqual(mc["claim_audit"]["state"], "outcome_unknown")
            self.assertEqual(mc["merged_audio"]["state"], "pending")
            self.assertEqual(mc["coordinator_state"], "outcome_unknown")
            self.assertEqual(mc["audio_retranscription"]["state"], "interrupted")
            self.assertEqual(store2._get(db, "wb_question", "q-crash-1")["state"], "outcome_unknown")
            self.assertEqual(store2._get(db, "wb_meeting", m_del["id"])["state"], "delete_failed")
            self.assertEqual(
                store2._get(db, "wb_meeting", m_disconn["id"])["capture"],
                {"status": "disconnected", "updated_at": 1_700_000_123.0},
            )

        # Second recover() performs zero redundant writes
        ver_after = store2.write_version
        wb2.recover(publish=False)
        self.assertEqual(store2.write_version, ver_after)

        # Upgraded DB supports normal read, rename, and delete cleanly
        owner2 = store2.authenticate(self.seed["members"][0]["token"])
        renamed = wb2.rename_meeting(owner2, m_disconn["id"], "升级后重命名会议")
        self.assertEqual(renamed["title"], "升级后重命名会议")
        self.assertNotIn("audio_archive_pending", renamed)
        wb2.delete_meeting(owner2, m_disconn["id"], m_disconn["id"])
        with store2.read_transaction() as db:
            self.assertIsNone(db.execute("SELECT 1 FROM records WHERE kind='wb_meeting' AND id=?", (m_disconn["id"],)).fetchone())

    def test_explain_query_plans_hit_all_leading_key_and_partial_indexes(self):
        """Every worker and poll query hits its target partial/expression index, never idx_records_state."""
        now = 1_800_000_000.0
        out_str = str(self.output_root.resolve())
        with self.store.transaction() as db:
            for i in range(120):
                mid = f"wb-plan-{i:04d}"
                m = {
                    "id": mid, "project_id": self.pid, "title": f"计划测试 {i}",
                    "data_scope": "synthetic", "mode": "live", "input_kind": "live",
                    "state": "ended", "research_paused": True, "created_at": now + i,
                    "seq": 10, "semantic_seq": 10, "coordinator_cursor": 10,
                    "coordinator_state": "idle", "capture": {"status": "disconnected"},
                    "generation": 2, "output_root": out_str, "directory": f"dir-{mid[-8:]}",
                    "summary": {"state": "completed"}, "claim_audit": {"state": "completed"},
                    "merged_audio": {"state": "saved"}, "audio_archive_pending": False,
                }
                self.store._put(db, "wb_meeting", mid, m)
                self.store._put(db, "wb_document", f"d-{i}", {
                    "id": f"d-{i}", "meeting_id": mid, "question_id": f"q-{i}",
                    "question_version": 1, "state": "saved", "basis_stale": False,
                    "path": "a.md", "hash": "h", "created_at": now + i,
                })
                self.store._put(db, "wb_feishu_job", f"fj-{i}", {
                    "id": f"fj-{i}", "project_id": self.pid, "meeting_id": mid,
                    "state": "sent", "updated_at": now + i,
                })
            for seq in range(1, 201):
                etype = "transcript.interim" if seq % 4 else "transcript.final"
                db.execute("INSERT INTO events VALUES (?,?,?,?)", ("wb-plan-0000", seq, f"s:{seq}", encode({"type": etype, "seq": seq})))
            db.execute("ANALYZE")

        activity_plan = self._explain(
            "SELECT data FROM events WHERE meeting=? AND json_extract(data,'$.type') NOT IN ('transcript.interim','audio.level') ORDER BY seq DESC LIMIT 40",
            ("wb-plan-0000",),
        )
        self.assertIn("idx_events_non_interim_seq", activity_plan)
        self.assertNotIn("TEMP B-TREE", activity_plan)

        checks = [
            (
                "idx_wb_m_summary_state_v2",
                f"SELECT 1 FROM records INDEXED BY idx_wb_m_summary_state_v2 WHERE {WB_MEETING_SUMMARY_ACTIVE_WHERE} AND json_extract(data,'$.summary.state')='pending' AND json_extract(data,'$.state')='ended' AND json_extract(data,'$.project_id')=? LIMIT 1",
                (self.pid,),
            ),
            (
                "idx_wb_m_audit_state_v2",
                f"SELECT 1 FROM records INDEXED BY idx_wb_m_audit_state_v2 WHERE {WB_MEETING_AUDIT_ACTIVE_WHERE} AND json_extract(data,'$.claim_audit.state')='pending' AND json_extract(data,'$.state')='ended' AND json_extract(data,'$.project_id')=? LIMIT 1",
                (self.pid,),
            ),
            (
                "idx_wb_m_coord_state_v2",
                f"SELECT data FROM records INDEXED BY idx_wb_m_coord_state_v2 WHERE {WB_MEETING_COORD_ACTIVE_WHERE} AND json_extract(data,'$.coordinator_state') IN ('pending','retry_wait') AND json_extract(data,'$.state') IN ('active','ended') AND json_extract(data,'$.project_id')=?",
                (self.pid,),
            ),
            (
                "idx_wb_m_merged_state_v2",
                f"SELECT data FROM records INDEXED BY idx_wb_m_merged_state_v2 WHERE {WB_MEETING_MERGED_ACTIVE_WHERE} AND json_extract(data,'$.state')='ended'",
                (),
            ),
            (
                "idx_wb_m_active_del",
                "SELECT 1 FROM records INDEXED BY idx_wb_m_active_del WHERE kind='wb_meeting' AND json_extract(data,'$.state') IN ('active','deleting') AND json_extract(data,'$.state')='active' LIMIT 1",
                (),
            ),
            (
                "idx_wb_m_audio_arch_pend_v2",
                f"SELECT data FROM records INDEXED BY idx_wb_m_audio_arch_pend_v2 WHERE {WB_MEETING_AUDIO_ARCHIVE_PENDING_WHERE}",
                (),
            ),
            (
                "idx_wb_doc_meta_unsaved",
                "SELECT 1 FROM wb_document_meta WHERE state IN ('pending','save_failed') LIMIT 1",
                (),
            ),
            (
                "idx_wb_m_no_output_root",
                f"SELECT id FROM records INDEXED BY idx_wb_m_no_output_root WHERE {WB_MEETING_NO_OUTPUT_ROOT_WHERE}",
                (),
            ),
            (
                "idx_wb_m_recover_extra",
                f"SELECT id FROM records INDEXED BY idx_wb_m_recover_extra WHERE {WB_MEETING_RECOVER_EXTRA_WHERE}",
                (),
            ),
            (
                "idx_wb_seg_reordered_v2",
                f"SELECT id FROM records INDEXED BY idx_wb_seg_reordered_v2 WHERE {WB_SEG_REORDERED_WHERE} AND {WB_SEG_REORDERED_MID_EXPR}=?",
                ("wb-plan-0000",),
            ),
            (
                "idx_wb_m_dir",
                "SELECT id FROM records INDEXED BY idx_wb_m_dir WHERE kind='wb_meeting' AND json_extract(data,'$.directory')=?",
                ("dir-0000",),
            ),
            (
                "idx_wb_m_out_root",
                "SELECT id FROM records INDEXED BY idx_wb_m_out_root WHERE kind='wb_meeting' AND json_extract(data,'$.output_root')=?",
                (out_str,),
            ),
            (
                "idx_wb_m_nested_path_v2",
                f"SELECT id FROM records INDEXED BY idx_wb_m_nested_path_v2 WHERE {WB_MEETING_NESTED_PATH_WHERE}",
                (),
            ),
            (
                "wb_feishu_dispatch",
                "SELECT id FROM records INDEXED BY wb_feishu_dispatch WHERE kind='wb_feishu_job' AND json_extract(data,'$.state')='queued' ORDER BY json_extract(data,'$.updated_at'), id LIMIT 1",
                (),
            ),
        ]
        for expected_idx, sql, params in checks:
            plan = self._explain(sql, params)
            self.assertIn(expected_idx, plan, f"{expected_idx} missing from plan: {plan}")
            self.assertNotIn("idx_records_state", plan, f"Planner fell back to idx_records_state: {plan}")

    def test_secure_delete_pool_leak_fixed_and_pragmas_hygienic(self):
        """PRAGMA secure_delete=ON never leaks into pooled connections; cache/temp_store PRAGMAs apply."""
        with self.store.transaction() as db:
            self.assertEqual(db.execute("PRAGMA cache_size").fetchone()[0], -8192)
            self.assertEqual(db.execute("PRAGMA temp_store").fetchone()[0], 2)  # MEMORY
            self.assertEqual(db.execute("PRAGMA secure_delete").fetchone()[0], 0)
            db.execute("PRAGMA secure_delete=ON")
            self.assertEqual(db.execute("PRAGMA secure_delete").fetchone()[0], 1)

        # Next pooled write connection must have secure_delete reset to OFF
        with self.store.transaction() as db:
            self.assertEqual(db.execute("PRAGMA secure_delete").fetchone()[0], 0)

        # Real delete_meeting sets secure_delete=ON internally, then pooled conn resets to OFF
        m = self.wb.create(self.owner, NewMeeting(title="安全删除池重置验证", data_scope="synthetic"))
        self.wb.utterance(self.owner, m["id"], Utterance(segment_id="s1", text="需要彻底擦除的合成原话"))
        self.wb.control(self.owner, m["id"], "end")
        self.wb.delete_meeting(self.owner, m["id"], m["id"])
        with self.store.transaction() as db:
            self.assertEqual(db.execute("PRAGMA secure_delete").fetchone()[0], 0)
            self.store.optimize_segment_fts(db, incremental=True)
            self.store.optimize_segment_fts(db, incremental=False)

    def test_offline_storm_zero_redundant_writes_and_zero_begin_immediate(self):
        """10 blocked queued questions + 5 pending detection tasks + retry_wait coordinator -> 0 writes across repeated ticks."""
        m = self.wb.create(self.owner, NewMeeting(title="离线风暴压测", data_scope="synthetic"))
        mid = m["id"]
        self.wb.utterance(self.owner, mid, Utterance(segment_id="s1", text="讨论系统离线降级策略与熔断恢复。"))
        now = time.time()
        with self.store.transaction() as db:
            mm = self.store._get(db, "wb_meeting", mid)
            mm["coordinator_state"] = "retry_wait"
            mm["coordinator_retry"] = {"attempts": 1, "next_at": now + 60.0}
            self.wb._save(db, mm)
            for i in range(10):
                qid = f"q-storm-{i}"
                self.store._put(db, "wb_question", qid, {
                    "id": qid, "meeting_id": mid, "project_id": self.pid,
                    "title": f"离线问题 {i}", "state": "queued", "stage": "等待研究",
                    "origin": "manual", "manual_requested": True, "version": 1, "generation": 1,
                    "basis_stale": False, "created_at": now + i, "updated_at": now + i, "source_refs": [],
                })
            for i in range(5):
                tid = f"dt-storm-{i}"
                self.store._put(db, "wb_detection_task", tid, {
                    "id": tid, "meeting_id": mid, "project_id": self.pid,
                    "family": "f1", "kind": "scan", "state": "pending",
                    "attempts": 0, "issues": [], "created_at": now + i,
                    "source_refs": [{"segment_id": "s1", "revision": 1}],
                    "context_refs": [{"segment_id": "s1", "revision": 1}],
                })

        # Simulate offline / disabled model
        self.wb.capabilities["model_enabled"] = False
        # First claim writes blocked stage once
        self.assertIsNone(self.wb.claim(self.agent))
        ver_before = self.store.write_version

        with patch.object(self.store, "transaction", wraps=self.store.transaction) as tx_spy, \
             patch.object(self.store, "_put", wraps=self.store._put) as put_spy:
            for _ in range(25):
                self.assertIsNone(self.wb.claim(self.agent))
                self.assertIsNone(self.wb.detection_recovery_work(self.agent))
                self.assertIsNone(self.wb.coordinator_work(self.agent, lane="realtime"))
                self.assertIsNone(self.wb.coordinator_work(self.agent, lane="background"))
                self.assertIsNone(self.wb.summary_work(self.agent))
                self.assertIsNone(self.wb.claim_audit_work(self.agent))
                self.assertIsNone(self.wb.refiner_work(self.agent))
                self.assertIsNone(self.sync._claim())
            self.assertEqual(tx_spy.call_count, 0, f"Expected 0 write transactions during offline storm, got {tx_spy.call_count}")
            self.assertEqual(put_spy.call_count, 0, f"Expected 0 _put calls during offline storm, got {put_spy.call_count}")
        self.assertEqual(self.store.write_version, ver_before)

    def test_update_readiness_parity_across_all_blocking_states(self):
        """Indexed update_readiness() matches _update_readiness() across every blocking reason."""
        m = self.wb.create(self.owner, NewMeeting(title="就绪状态校验", data_scope="synthetic"))
        mid = m["id"]
        # 1. Active meeting blocks
        self.assertFalse(self.wb.update_readiness(self.owner)["can_install"])
        self.assertIn("进行中的会议", self.wb.update_readiness(self.owner)["reason"])

        # End meeting -> settled -> can_install=True
        self.wb.control(self.owner, mid, "end")
        self.assertEqual(self.wb.update_readiness(self.owner), {"can_install": True, "reason": ""})

        # 2. Deleting meeting blocks
        with self.store.transaction() as db:
            mm = self.store._get(db, "wb_meeting", mid)
            mm["state"] = "deleting"
            self.wb._save(db, mm)
        self.assertIn("正在清理会议", self.wb.update_readiness(self.owner)["reason"])

        # 3. Coordinator running / summary pending / claim_audit pending block
        for field, val in (
            ("coordinator_state", "running"),
            ("summary", {"state": "pending"}),
            ("claim_audit", {"state": "pending"}),
        ):
            with self.store.transaction() as db:
                mm = self.store._get(db, "wb_meeting", mid)
                mm["state"] = "ended"
                mm["coordinator_state"] = "idle"
                mm["summary"] = {"state": "completed"}
                mm["claim_audit"] = {"state": "completed"}
                mm[field] = val
                self.wb._save(db, mm)
            r = self.wb.update_readiness(self.owner)
            self.assertFalse(r["can_install"], field)
            self.assertIn("问题识别、会议总结或风险审校", r["reason"], field)

        # Reset meeting to clean ended
        with self.store.transaction() as db:
            mm = self.store._get(db, "wb_meeting", mid)
            mm["summary"] = {"state": "completed"}
            mm["claim_audit"] = {"state": "completed"}
            self.wb._save(db, mm)
        self.assertTrue(self.wb.update_readiness(self.owner)["can_install"])

        # 4. Queued manual question blocks; once completed, unblocks
        q_id = "q-readiness-1"
        with self.store.transaction() as db:
            self.store._put(db, "wb_question", q_id, {
                "id": q_id, "meeting_id": mid, "project_id": self.pid,
                "title": "更新前查证", "state": "queued", "origin": "manual",
                "manual_requested": True, "version": 1, "generation": 1,
                "basis_stale": False, "created_at": time.time(), "updated_at": time.time(),
                "source_refs": [],
            })
        self.assertIn("查证任务尚未完成", self.wb.update_readiness(self.owner)["reason"])
        with self.store.transaction() as db:
            qq = self.store._get(db, "wb_question", q_id)
            qq["state"] = "completed"
            self.store._put(db, "wb_question", q_id, qq)
        self.assertTrue(self.wb.update_readiness(self.owner)["can_install"])

        # 5. Unsaved document blocks
        with self.store.transaction() as db:
            self.store._put(db, "wb_document", "doc-unsaved-1", {
                "id": "doc-unsaved-1", "meeting_id": mid, "question_id": q_id,
                "question_version": 1, "state": "save_failed", "basis_stale": False,
                "path": "x.md", "hash": "h", "created_at": time.time(),
            })
        self.assertIn("文档未保存", self.wb.update_readiness(self.owner)["reason"])

    def test_search_meeting_fts_prefilter_exact_parity_with_linear_scan(self):
        """search_meeting() FTS5 prefilter preserves exact literal substring semantics across edge cases."""
        m = self.wb.create(self.owner, NewMeeting(title="搜索等价性验证", data_scope="synthetic"))
        mid = m["id"]
        texts = [
            "星桥网关灰度切流阈值在版本 v0.2.3 下通过压测。",
            "讨论 subgateway 架构与 gateway 路由策略？",
            "普通发言：今天下午同步排期。",
            "全角测试 ｖ０．２．３ 与普通字符混合。",
            "单独汉字：王工确认了最终上线窗口。",
        ]
        for idx, text in enumerate(texts, start=1):
            self.wb.utterance(self.owner, mid, Utterance(segment_id=f"seg{idx}", text=text))
        # Flush FTS so prefilter path activates
        self.store.flush_dirty_segment_fts()

        for query in ("星桥网关", "v0.2.3", "way", "gateway", "subgateway", "王", "？", "排期", "v0.2"):
            with self.store.read_transaction() as db:
                expected_total = db.execute(
                    """SELECT COUNT(*) FROM records WHERE kind='wb_segment'
                       AND id>=? AND id<? AND json_extract(data,'$.type')='transcript.final'
                       AND instr(lower(json_extract(data,'$.text')),lower(?))>0""",
                    (mid + ":", mid + ";", query),
                ).fetchone()[0]
            got = self.wb.search_meeting(self.owner, mid, query)
            self.assertEqual(got["segment_total"], expected_total, f"Mismatch for query={query!r}")

    def test_joined_claim_windows_use_record_id_as_tie_breaker(self):
        m = self.wb.create(self.owner, NewMeeting(title="同序分段", data_scope="synthetic"))
        mid = m["id"]
        with self.store.transaction() as db:
            for i in range(12):
                sid = f"s{i:02d}"
                self.store._put(db, "wb_segment", f"{mid}:{sid}", {
                    "id": sid, "segment_id": sid, "meeting_id": mid, "type": "transcript.final",
                    "revision": 1, "event_seq": 7, "text": sid, "received_at": 1_800_000_000.0,
                })
            refs = [{"segment_id": "s10"}, {"segment_id": "s04"}]
            rows = self.wb._claim_window_segments(db, m, refs)
            self.assertEqual([s["id"] for s in rows], [f"s{i:02d}" for i in range(12)])

    def test_archive_pending_lookup_accepts_alternate_json_spacing(self):
        m = self.wb.create(self.owner, NewMeeting(title="兼容资料", data_scope="synthetic"))
        with self.store.transaction() as db:
            row = self.store._get(db, "wb_meeting", m["id"])
            row.update(state="ended", recordings=[{"id": "track", "source": "microphone",
                                                   "state": "saved", "archive_state": "pending"}])
            db.execute("UPDATE records SET data=? WHERE kind='wb_meeting' AND id=?",
                       (json.dumps(row, separators=(",", " :  ")), m["id"]))
        self.assertEqual(self.wb.next_audio_archive(), (m["id"], "track"))

    def test_feishu_windowed_restricted_context_matches_full_scan_with_reordered_segments(self):
        """Windowed [-4, +1] neighbor lookup matches brute-force restricted_meeting_context even with reordered segments."""
        m = self.wb.create(self.owner, NewMeeting(title="飞书窗口重排等价性", data_scope="synthetic"))
        mid = m["id"]
        # Insert 30 final segments, then reorder several segments so transcript_order != event_seq
        with self.store.transaction() as db:
            for i in range(1, 31):
                sid = f"s{i:02d}"
                text = f"常规发言第 {i} 句。"
                if i == 10:
                    text = "这段话不要外发，内部保密讨论。"  # triggers restricted_speech
                seg = {
                    "id": sid, "segment_id": sid, "meeting_id": mid,
                    "type": "transcript.final", "revision": 1, "event_seq": i,
                    "text": text, "received_at": 1_800_000_000.0 + i,
                }
                self.store._put(db, "wb_segment", f"{mid}:{sid}", seg)
            # Reorder s10 (restricted) to high event_seq=200 while keeping transcript_order=10!
            s10 = self.store._get(db, "wb_segment", f"{mid}:s10")
            s10["transcript_order"] = 10
            s10["event_seq"] = 200
            self.store._put(db, "wb_segment", f"{mid}:s10", s10)
            # Reorder s12 to event_seq=205 while keeping transcript_order=12!
            s12 = self.store._get(db, "wb_segment", f"{mid}:s12")
            s12["transcript_order"] = 12
            s12["event_seq"] = 205
            self.store._put(db, "wb_segment", f"{mid}:s12", s12)
            # Insert a retracted segment between s10 and s11
            self.store._put(db, "wb_segment", f"{mid}:s_ret", {
                "id": "s_ret", "segment_id": "s_ret", "meeting_id": mid,
                "type": "transcript.retracted", "revision": 2, "event_seq": 11,
                "text": "不要外发", "received_at": 1_800_000_011.0,
            })

        with self.store.read_transaction() as db:
            meeting = self.store._get(db, "wb_meeting", mid)
            all_final = sorted(
                (
                    json.loads(r[0]) for r in db.execute(
                        "SELECT data FROM records WHERE kind='wb_segment' AND id>=? AND id<? AND json_extract(data,'$.type')='transcript.final'",
                        (mid + ":", mid + ";"),
                    )
                ),
                key=lambda s: (s.get("transcript_order", s.get("event_seq", 0)), s.get("event_seq", 0)),
            )
            # Test every single segment index as ref (boundaries 1..30 + missing ref)
            for i in range(1, 31):
                refs = [{"segment_id": f"s{i:02d}", "revision": 1}]
                expected = restricted_meeting_context(all_final, refs)
                actual = _restricted_meeting_context_windowed(db, meeting, refs)
                self.assertEqual(actual, expected, f"Window mismatch for s{i:02d}")
            # Missing / retracted ref
            self.assertFalse(_restricted_meeting_context_windowed(db, meeting, [{"segment_id": "s_ret", "revision": 2}]))
            self.assertFalse(_restricted_meeting_context_windowed(db, meeting, [{"segment_id": "missing", "revision": 1}]))

    def test_distinct_utterances_heap_matches_oracle_under_long_and_out_of_order_segments(self):
        """Heap-based distinct_utterances matches O(N^2) oracle on worst-case long segments and out-of-order edits."""
        segments = [
            # Long early segment that previously broke prefix_max_end
            {"id": "long0", "event_seq": 1, "source": "system", "capture_epoch": "e1",
             "audio_start_ms": 0, "audio_end_ms": 500_000,
             "text": "这是一个跨度非常长的会议背景总览发言，内容与其他段完全无关。"},
            # Real bleed pair
            {"id": "sys1", "event_seq": 2, "source": "system", "capture_epoch": "e1",
             "audio_start_ms": 10_000, "audio_end_ms": 14_000,
             "text": "星桥网关灰度切流异常率阈值定为千分之五并由值班团队监控。"},
            {"id": "mic1_bleed", "event_seq": 3, "source": "microphone", "capture_epoch": "e1",
             "audio_start_ms": 10_100, "audio_end_ms": 14_100,
             "text": "星桥网关灰度切流异常率阈值定为千分之五并由值班团队监控"},
            # Qualifier mismatch must NOT be deduplicated
            {"id": "sys2", "event_seq": 4, "source": "system", "capture_epoch": "e1",
             "audio_start_ms": 20_000, "audio_end_ms": 24_000,
             "text": "本次升级方案不需要停机切换，直接灰度发布即可完成。"},
            {"id": "mic2_diff_qual", "event_seq": 5, "source": "microphone", "capture_epoch": "e1",
             "audio_start_ms": 20_100, "audio_end_ms": 24_100,
             "text": "本次升级方案需要停机切换，直接灰度发布即可完成。"},
            # Short segment (<12 chars) never deduplicated
            {"id": "sys3_short", "event_seq": 6, "source": "system", "capture_epoch": "e1",
             "audio_start_ms": 30_000, "audio_end_ms": 32_000, "text": "好的没问题"},
            {"id": "mic3_short", "event_seq": 7, "source": "microphone", "capture_epoch": "e1",
             "audio_start_ms": 30_050, "audio_end_ms": 32_050, "text": "好的没问题"},
            # Later normal segments advancing floor to 100_000
            {"id": "sys4", "event_seq": 8, "source": "system", "capture_epoch": "e1",
             "audio_start_ms": 100_000, "audio_end_ms": 105_000,
             "text": "数据库索引优化完成后的回归验证指标全部符合预期标准。"},
            # Out-of-order late-edited segment jumping BACK to 10_000 (must still detect bleed against expired sys1!)
            {"id": "mic_ooo_bleed", "event_seq": 99, "source": "microphone", "capture_epoch": "e1",
             "audio_start_ms": 10_050, "audio_end_ms": 14_050,
             "text": "星桥网关灰度切流异常率阈值定为千分之五并由值班团队监控。"},
        ]
        got_ids = [s["id"] for s in distinct_utterances(segments)]
        exp_ids = [s["id"] for s in _reference_distinct_utterances(segments)]
        self.assertEqual(got_ids, exp_ids)
        self.assertNotIn("mic1_bleed", got_ids)
        self.assertNotIn("mic_ooo_bleed", got_ids)
        self.assertIn("mic2_diff_qual", got_ids)

    def test_stage_retranscription_caches_allowed_tokens_once_per_job(self):
        """Qwen retranscription extracts transcript reference model tokens once per job instead of per utterance."""
        m = self.wb.create(self.owner, NewMeeting(title="重转写缓存验证", data_scope="synthetic"))
        mid = m["id"]
        self.wb.utterance(self.owner, mid, Utterance(segment_id="s1", text="集群采用 X900 与 K320 双节点方案。"))
        with self.store.transaction() as db:
            mm = self.store._get(db, "wb_meeting", mid)
            mm["audio_retranscription"] = {
                "import_id": "rt-1", "state": "processing", "provider": "qwen_local",
                "duration_ms": 60_000, "original_path": "a.m4a", "audio_digest": "abc",
                "processed_ms": 0, "base_epoch": 0,
            }
            self.wb._save(db, mm)

        with patch.object(self.wb, "_items", wraps=self.wb._items) as items_spy:
            with self.store.transaction() as db:
                mm = self.store._get(db, "wb_meeting", mid)
                for k in range(10):
                    ev = AudioEvent(
                        meeting_id=mid, capture_epoch="rt-1", stream_id="file",
                        seq=k + 1, type="transcript.final", source="file",
                        occurred_at="2026-12-26T00:00:00Z", segment_id=f"rs{k}", revision=1,
                        audio_start_ms=k * 1000, audio_end_ms=k * 1000 + 500,
                        text="这里使用 X 九零零 与 K 三二零 节点。", provider="qwen_local",
                    )
                    self.wb._stage_retranscription(db, mm, ev, ev.model_dump())
            # _items("wb_segment", mid) called ONCE across all 10 utterances!
            seg_calls = [c for c in items_spy.call_args_list if len(c.args) >= 2 and c.args[1] == "wb_segment"]
            self.assertEqual(len(seg_calls), 1)
        with self.store.read_transaction() as db:
            staged = self.store._get(db, "wb_retranscript", f"{mid}:rt-1:file:rs9")
            self.assertIn("X900", staged["text"])
            self.assertIn("K320", staged["text"])

    def test_deletion_preview_counts_and_overlap_guard(self):
        """deletion_preview uses indexed COUNT(*) and blocks overlapping meeting directories."""
        m1 = self.wb.create(self.owner, NewMeeting(title="删除预览主会议", data_scope="synthetic"))
        m2 = self.wb.create(self.owner, NewMeeting(title="删除预览其他会议", data_scope="synthetic"))
        for i in range(5):
            self.wb.utterance(self.owner, m1["id"], Utterance(segment_id=f"s{i}", text=f"发言 {i}"))
        self.wb.question(self.owner, m1["id"], NewQuestion(title="预览问题 1"))
        preview = self.wb.deletion_preview(self.owner, m1["id"])
        self.assertEqual(preview["question_count"], 1)
        self.assertEqual(preview["segment_count"], 5)

        # Inject an overlapping output_root on m2 pointing inside m1's directory -> must reject with 409!
        with self.store.transaction() as db:
            mm2 = self.store._get(db, "wb_meeting", m2["id"])
            mm2["output_root"] = str(self.output_root.resolve() / m1["directory"])
            self.wb._save(db, mm2)
        with self.assertRaises(LiveError) as ctx:
            self.wb.deletion_preview(self.owner, m1["id"])
        self.assertEqual(ctx.exception.status, 409)

    def test_constrained_device_small_cache_and_concurrent_writer_contention(self):
        """Under tiny 512KB SQLite cache + continuous WAL writer contention, all pollers succeed with 0 lock errors."""
        m = self.wb.create(self.owner, NewMeeting(title="受限设备并发压测", data_scope="synthetic"))
        mid = m["id"]
        for i in range(40):
            self.wb.utterance(self.owner, mid, Utterance(segment_id=f"s{i}", text=f"受限设备发言第 {i} 句星桥网关验证。"))
        self.store.flush_dirty_segment_fts()

        stop = threading.Event()
        errors = []

        def writer_loop():
            i = 0
            while not stop.is_set():
                try:
                    with self.store.transaction() as db:
                        self.store._put(db, "wb_test_noise", f"n{i % 10}", {"i": i})
                    i += 1
                    time.sleep(0.002)
                except Exception as exc:
                    errors.append(f"writer: {exc}")

        t = threading.Thread(target=writer_loop, daemon=True)
        t.start()
        try:
            with self.store.read_transaction() as db:
                db.execute("PRAGMA cache_size=-512")
            for _ in range(15):
                self.wb.update_readiness(self.owner)
                self.wb.next_audio_archive()
                self.wb.next_audio_merge()
                self.wb.summary_work(self.agent)
                self.wb.claim_audit_work(self.agent)
                res = self.wb.search_meeting(self.owner, mid, "星桥网关")
                self.assertEqual(res["segment_total"], 40)
                snap = self.wb.snapshot(self.owner, mid, include_document_content=False)
                self.assertEqual(snap["segment_count"], 40)
        finally:
            stop.set()
            t.join(timeout=5)
        self.assertEqual(errors, [])

    def test_claim_audit_precheck_skips_when_summary_running(self):
        """claim_audit_work does not enter BEGIN IMMEDIATE while summary is still pending/running."""
        m = self.wb.create(self.owner, NewMeeting(title="审校前置等待验证", data_scope="synthetic"))
        mid = m["id"]
        with self.store.transaction() as db:
            mm = self.store._get(db, "wb_meeting", mid)
            mm["state"] = "ended"
            mm["research_paused"] = True
            mm["summary"] = {"state": "running"}
            mm["claim_audit"] = {"state": "pending", "generation": 1}
            self.wb._save(db, mm)
        with patch.object(self.store, "transaction", wraps=self.store.transaction) as tx_spy:
            self.assertIsNone(self.wb.claim_audit_work(self.agent))
            self.assertEqual(tx_spy.call_count, 0)


if __name__ == "__main__":
    unittest.main()
