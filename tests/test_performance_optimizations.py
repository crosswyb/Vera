"""Regression and query-plan tests for Vera performance and storage optimizations."""

import json
import sqlite3
import stat
import tempfile
import threading
import unittest
from pathlib import Path

from filelock import FileLock

from live.store import LiveError
from live.workbench_cli import compact_database
from live.workbench_contracts import AudioEvent, NewMeeting, NewQuestion, QuestionAction, Utterance
from live.workbench_runtime import WorkbenchRuntime
from tests.workbench_search_fixture import create_app


class PerformanceOptimizationTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.db_path = self.root / "test.sqlite3"
        self.app = create_app(
            self.db_path,
            {
                "TESTING": True,
                "WORKBENCH_ROOT": self.root / "meetings",
                "WORKBENCH_CAPABILITIES": {"model_enabled": True, "search_enabled": True},
            },
        )
        self.store = self.app.extensions["live_store"]
        self.seed = self.store.seed(fixture=True)
        self.owner, self.member, _, self.agent = [self.store.authenticate(m["token"]) for m in self.seed["members"]]
        self.wb = self.app.extensions["workbench"]
        self.client = self.app.test_client()
        self.owner_headers = {"Authorization": f"Bearer {self.seed['members'][0]['token']}"}
        self.agent_headers = {"Authorization": f"Bearer {self.seed['members'][3]['token']}"}

    def _explain(self, sql, params=()):
        with self.store.read_transaction() as db:
            rows = db.execute("EXPLAIN QUERY PLAN " + sql, params).fetchall()
            return " | ".join(str(r[3]) for r in rows)

    def test_query_plans_hit_primary_key_and_partial_indexes(self):
        m1 = self.wb.create(self.owner, NewMeeting(title="索引计划测试 1"))
        m2 = self.wb.create(self.owner, NewMeeting(title="索引计划测试 2"))
        mid = m1["id"]
        for i in range(15):
            target_mid = mid if i < 3 else m2["id"]
            self.wb.question(self.owner, target_mid, NewQuestion(title=f"问题 {i}"))
            self.wb.utterance(self.owner, target_mid, Utterance(text=f"发言 {i}", segment_id=f"s{i}"))
        with self.store.transaction() as db:
            for i in range(250):
                db.execute(
                    "INSERT INTO events VALUES (?,?,?,?)",
                    (mid, 100 + i, f"interim:{i}", json.dumps({"type": "transcript.interim", "text": "x"})),
                )
            for i in range(45):
                db.execute(
                    "INSERT INTO events VALUES (?,?,?,?)",
                    (mid, 500 + i, f"gap:{i}", json.dumps({"type": "asr.gap", "text": "g"})),
                )
            db.execute("ANALYZE")

        seg_plan = self._explain(
            "SELECT data FROM records WHERE kind='wb_segment' AND id>=? AND id<?",
            (mid + ":", mid + ";"),
        )
        self.assertTrue("sqlite_autoindex_records_1" in seg_plan or "PRIMARY KEY" in seg_plan, seg_plan)

        q_plan = self._explain(
            "SELECT data FROM records WHERE kind=? AND json_extract(data, '$.meeting_id')=?",
            ("wb_question", mid),
        )
        self.assertIn("idx_records_meeting_id", q_plan)

        d_plan = self._explain(
            "SELECT data FROM records WHERE kind=? AND json_extract(data, '$.meeting_id')=?",
            ("wb_document", mid),
        )
        self.assertIn("idx_records_meeting_id", d_plan)

        claim_plan = self._explain(
            "SELECT data FROM records WHERE kind='wb_question' AND json_extract(data,'$.state') IN ('running','queued','backlog','candidate')"
        )
        self.assertIn("idx_records_state", claim_plan)

        pending_doc_plan = self._explain(
            "SELECT id FROM records WHERE kind='wb_document' AND json_extract(data,'$.state')='pending'"
        )
        self.assertIn("idx_records_state", pending_doc_plan)

        bm_plan = self._explain(
            "SELECT 1 FROM records WHERE kind='wb_business_memory_job' AND json_extract(data,'$.status') IN ('queued','running') LIMIT 1"
        )
        self.assertIn("idx_records_bm_job_status", bm_plan)

        activity_plan = self._explain(
            "SELECT data FROM events WHERE meeting=? AND json_extract(data,'$.type') NOT IN ('transcript.interim','audio.level') ORDER BY seq DESC LIMIT 40",
            (mid,),
        )
        self.assertIn("idx_events_non_interim", activity_plan)

        gaps_plan = self._explain(
            "SELECT data FROM events WHERE meeting=? AND json_extract(data,'$.type') NOT IN ('transcript.interim','audio.level') AND json_extract(data,'$.type') IN ('asr.error','asr.status','asr.gap') ORDER BY seq",
            (mid,),
        )
        self.assertIn("idx_events_non_interim", gaps_plan)

        diag_plan = self._explain(
            "SELECT data FROM events WHERE meeting=? AND json_extract(data,'$.type') NOT IN ('transcript.interim','audio.level') AND json_extract(data,'$.type') IN ('research.failed','research.started','research.searching','research.synthesizing') ORDER BY seq",
            (mid,),
        )
        self.assertIn("idx_events_non_interim", diag_plan)

        project_plan = self._explain(
            """SELECT id, data FROM records
               WHERE kind IN ('member','wb_voice_local_meeting','wb_voice_local_profile','wb_voice_local_sample')
                 AND kind=? AND json_extract(data,'$.project_id')=?""",
            ("wb_voice_local_sample", self.owner["project_id"]),
        )
        self.assertIn("idx_records_project_id", project_plan)

        active_meeting_plan = self._explain(
            """SELECT id, data FROM records
               WHERE kind IN ('member','wb_voice_local_meeting','wb_voice_local_profile','wb_voice_local_sample')
                 AND kind='wb_voice_local_meeting'
                 AND json_extract(data, '$.project_id')=?
                 AND (
                     json_extract(data, '$.analysis_job.state') IN ('queued', 'running')
                     OR json_extract(data, '$.active_live_session.session_id') IS NOT NULL
                 )""",
            (self.owner["project_id"],),
        )
        self.assertIn("idx_records_project_id", active_meeting_plan)

        orig_win_plan = self._explain(
            "SELECT data FROM events WHERE meeting=? AND json_extract(data,'$.type') NOT IN ('transcript.interim','audio.level') AND json_extract(data,'$.type') IN ('transcript.final','transcript.retracted') ORDER BY seq",
            (mid,),
        )
        self.assertIn("idx_events_non_interim", orig_win_plan)

    def test_wal_durability_permissions_and_readonly_transactions(self):
        with self.store.read_transaction() as db:
            self.assertEqual(db.execute("PRAGMA journal_mode").fetchone()[0].lower(), "wal")
            self.assertEqual(db.execute("PRAGMA query_only").fetchone()[0], 1)
            with self.assertRaises(sqlite3.OperationalError):
                db.execute("INSERT INTO records VALUES ('k','id','{}')")
        with self.store.transaction() as db:
            self.assertEqual(db.execute("PRAGMA synchronous").fetchone()[0], 2)  # FULL

        self.assertEqual(stat.S_IMODE(self.db_path.stat().st_mode), 0o600)
        for suffix in ("-wal", "-shm"):
            sidecar = Path(str(self.db_path) + suffix)
            if sidecar.exists():
                self.assertEqual(stat.S_IMODE(sidecar.stat().st_mode), 0o600)

        v0 = self.store.write_version
        with self.store.transaction() as db:
            db.execute("SELECT 1").fetchone()
        self.assertEqual(self.store.write_version, v0)
        self.wb.create(self.owner, NewMeeting(title="版本递增测试"))
        self.assertGreater(self.store.write_version, v0)

    def test_recover_is_idempotent_on_settled_ended_meetings(self):
        m = self.wb.create(self.owner, NewMeeting(title="恢复幂等测试"))
        q = self.wb.question(self.owner, m["id"], NewQuestion(title="待暂停问题"))
        self.wb.action(self.owner, q["id"], QuestionAction(action="approve", expected_version=1))
        self.wb.control(self.owner, m["id"], "end")

        # First recover sees paused question on ended+research_paused meeting -> settled, no redundant writes on 2nd recover
        self.wb.recover(publish=False)
        ver_after_first = self.store.write_version
        self.wb.recover(publish=False)
        self.assertEqual(self.store.write_version, ver_after_first)

    def test_etag_304_update_readiness_and_home_summary_trim(self):
        m = self.wb.create(self.owner, NewMeeting(title="ETag 测试会议"))
        mid = m["id"]
        self.wb.utterance(self.owner, mid, Utterance(text="先记录一条讨论内容"))
        self.wb.control(self.owner, mid, "end")
        with self.store.transaction() as db:
            stored = self.store._get(db, "wb_meeting", mid)
            stored["summary"] = {"state": "completed", "result": {"overview": "大段纪要正文"}}
            self.store._put(db, "wb_meeting", mid, stored)

        # home() keeps summary.state but strips summary.result
        r1 = self.client.get("/live/v2/home", headers=self.owner_headers)
        self.assertEqual(r1.status_code, 200)
        etag1 = r1.headers.get("ETag")
        self.assertTrue(etag1)
        meeting_in_home = next(row for row in r1.json["meetings"] if row["id"] == mid)
        self.assertEqual(meeting_in_home["summary"]["state"], "completed")
        self.assertNotIn("result", meeting_in_home["summary"])

        # Matching If-None-Match returns 304
        r2 = self.client.get("/live/v2/home", headers={**self.owner_headers, "If-None-Match": etag1})
        self.assertEqual(r2.status_code, 304)

        # update-readiness endpoint matches home()["update_readiness"]
        ur = self.client.get("/live/v2/update-readiness", headers=self.owner_headers)
        self.assertEqual(ur.status_code, 200)
        self.assertEqual(ur.json, r1.json["update_readiness"])

        # Snapshot ETag + 304 + invalidation on write + 404 preservation
        s1 = self.client.get(f"/live/v2/meetings/{mid}/snapshot", headers=self.owner_headers)
        self.assertEqual(s1.status_code, 200)
        setag1 = s1.headers.get("ETag")
        self.assertTrue(setag1)
        s2 = self.client.get(f"/live/v2/meetings/{mid}/snapshot", headers={**self.owner_headers, "If-None-Match": setag1})
        self.assertEqual(s2.status_code, 304)

        # Writing to DB invalidates both ETags
        self.wb.rename_meeting(self.owner, mid, "ETag 已失效")
        s3 = self.client.get(f"/live/v2/meetings/{mid}/snapshot", headers={**self.owner_headers, "If-None-Match": setag1})
        self.assertEqual(s3.status_code, 200)
        self.assertNotEqual(s3.headers.get("ETag"), setag1)
        r3 = self.client.get("/live/v2/home", headers={**self.owner_headers, "If-None-Match": etag1})
        self.assertEqual(r3.status_code, 200)

        # Missing meeting still returns 404 even with stale/bogus If-None-Match
        missing = self.client.get("/live/v2/meetings/wb-missing/snapshot", headers={**self.owner_headers, "If-None-Match": setag1})
        self.assertEqual(missing.status_code, 404)

    def test_transcript_interim_skips_events_table_while_preserving_idempotency_and_final(self):
        m = self.wb.create(self.owner, NewMeeting(title="Interim 不写 events"))
        mid = m["id"]
        interim1 = AudioEvent(
            meeting_id=mid, capture_epoch="ep1", stream_id="system", seq=1,
            type="transcript.interim", source="system", occurred_at="2026-12-08T08:00:00Z",
            segment_id="seg1", revision=1, audio_start_ms=0, audio_end_ms=500, text="初步转写",
        )
        ev1 = self.wb.audio(self.agent, mid, interim1)
        ev1_dup = self.wb.audio(self.agent, mid, interim1)
        self.assertEqual(ev1, ev1_dup)

        # Conflicting payload with same source event id raises 409
        interim1_conflict = interim1.model_copy(update={"text": "冲突文本"})
        with self.assertRaises(LiveError) as ctx:
            self.wb.audio(self.agent, mid, interim1_conflict)
        self.assertEqual(ctx.exception.status, 409)

        # Stale revision raises 409
        interim_stale = AudioEvent(
            meeting_id=mid, capture_epoch="ep1", stream_id="system", seq=2,
            type="transcript.interim", source="system", occurred_at="2026-12-08T08:00:01Z",
            segment_id="seg1", revision=1, audio_start_ms=0, audio_end_ms=600, text="旧修订",
        )
        with self.assertRaises(LiveError):
            self.wb.audio(self.agent, mid, interim_stale)

        # Verify events table contains NO transcript.interim row, while snapshot still shows the live interim segment
        with self.store.read_transaction() as db:
            interim_rows = db.execute(
                "SELECT COUNT(*) FROM events WHERE meeting=? AND json_extract(data,'$.type')='transcript.interim'",
                (mid,),
            ).fetchone()[0]
        self.assertEqual(interim_rows, 0)
        snap = self.wb.snapshot(self.owner, mid)
        self.assertEqual([s["text"] for s in snap["segments"]], ["初步转写"])
        self.assertNotIn("interim_payload", snap["segments"][0])

        # Subsequent transcript.final appends to events and marks coordinator pending
        final_ev = AudioEvent(
            meeting_id=mid, capture_epoch="ep1", stream_id="system", seq=3,
            type="transcript.final", source="system", occurred_at="2026-12-08T08:00:02Z",
            segment_id="seg1", revision=2, audio_start_ms=0, audio_end_ms=1000, text="最终定稿",
        )
        self.wb.audio(self.agent, mid, final_ev)
        with self.store.read_transaction() as db:
            final_rows = db.execute(
                "SELECT COUNT(*) FROM events WHERE meeting=? AND json_extract(data,'$.type')='transcript.final'",
                (mid,),
            ).fetchone()[0]
        self.assertEqual(final_rows, 1)
        self.assertEqual(self.wb.snapshot(self.owner, mid)["meeting"]["coordinator_state"], "pending")

    def test_compact_database_reclaims_legacy_interim_events_and_respects_lock(self):
        m = self.wb.create(self.owner, NewMeeting(title="Compact 测试"))
        mid = m["id"]
        self.wb.utterance(self.owner, mid, Utterance(text="保留的正式发言"))
        # Inject synthetic legacy transcript.interim rows directly into events
        with self.store.transaction() as db:
            for i in range(1, 201):
                payload = json.dumps({"type": "transcript.interim", "seq": i, "text": "x" * 500})
                db.execute(
                    "INSERT INTO events VALUES (?,?,?,?)",
                    (mid, 1000 + i, f"legacy:{i}", payload),
                )

        # Refuses to run when runtime lock is held
        lock = FileLock(str(self.db_path) + ".workbench-runtime.lock")
        with lock:
            with self.assertRaises(SystemExit):
                compact_database(self.db_path, dry_run=False)

        dry = compact_database(self.db_path, dry_run=True)
        self.assertTrue(dry["dry_run"])
        self.assertEqual(dry["interim_rows"], 200)

        res = compact_database(self.db_path, dry_run=False)
        self.assertFalse(res["dry_run"])
        self.assertEqual(res["deleted_rows"], 200)
        self.assertLess(res["after_bytes"], res["before_bytes"])
        self.assertEqual(stat.S_IMODE(self.db_path.stat().st_mode), 0o600)

        with self.store.read_transaction() as db:
            rem_interim = db.execute(
                "SELECT COUNT(*) FROM events WHERE json_extract(data,'$.type')='transcript.interim'"
            ).fetchone()[0]
            rem_final = db.execute(
                "SELECT COUNT(*) FROM events WHERE meeting=? AND json_extract(data,'$.type')='transcript.final'",
                (mid,),
            ).fetchone()[0]
        self.assertEqual(rem_interim, 0)
        self.assertEqual(rem_final, 1)

    def test_runtime_tick_allows_idle_backoff_while_background_worker_runs(self):
        runtime = WorkbenchRuntime(self.wb)
        self.addCleanup(runtime.close)
        gate = threading.Event()
        released = threading.Event()

        def slow_worker(_actor, _work, _service):
            gate.wait(timeout=5)
            released.set()

        runtime.wake_event.clear()
        future = runtime._submit_worker(
            runtime.learning_pool,
            "learning",
            slow_worker,
            self.agent,
            {"meeting_id": "wb-none", "recipient_id": "rec-1"},
            None,
        )
        runtime.learning_job = future
        try:
            # With no active meeting and a long-running background worker in flight,
            # tick() should return False so _run() can back off instead of polling at 4 Hz.
            self.assertFalse(runtime.tick())
            self.assertFalse(runtime.wake_event.is_set())
        finally:
            gate.set()

        self.assertTrue(released.wait(timeout=5))
        future.result(timeout=5)
        self.assertTrue(runtime.wake_event.wait(timeout=5))
        # Reaping the completed worker marks submitted=True and clears worker_tasks.
        self.assertTrue(runtime.tick())
        self.assertEqual(runtime.worker_tasks, {})

    def test_ephemeral_level_and_model_delta_skip_sqlite_writes_and_isolate_home_etag(self):
        m = self.wb.create(self.owner, NewMeeting(title="瞬态内存隔离测试", data_scope="synthetic"))
        mid = m["id"]
        self.wb.audio(
            self.agent, mid,
            AudioEvent(meeting_id=mid, capture_epoch="ep1", stream_id="sys", seq=1,
                       type="audio.ready", source="system", occurred_at="2026-12-09T00:00:00Z"),
        )
        q = self.wb.question(self.owner, mid, NewQuestion(title="合成问题", public_query="workflow"))
        self.wb.action(self.owner, q["id"], QuestionAction(action="approve", expected_version=1))
        work = self.wb.claim(self.agent)

        home1 = self.client.get("/live/v2/home", headers=self.owner_headers)
        home_etag = home1.headers["ETag"]
        snap1 = self.client.get(f"/live/v2/meetings/{mid}/snapshot", headers=self.owner_headers)
        snap_etag1 = snap1.headers["ETag"]
        v_before = self.store.write_version

        for i in range(10):
            self.wb.audio(
                self.agent, mid,
                AudioEvent(meeting_id=mid, capture_epoch="ep1", stream_id="sys", seq=2 + i,
                           type="audio.level", source="system", occurred_at="2026-12-09T00:00:01Z", rms=0.42),
            )
            self.wb.progress(self.agent, work, "model_delta", {
                "mode": "stream", "phase": "answering", "answer_chars": 20 + i, "draft": f"草稿-{i}",
            })

        self.assertEqual(self.store.write_version, v_before)
        home2 = self.client.get("/live/v2/home", headers={**self.owner_headers, "If-None-Match": home_etag})
        self.assertEqual(home2.status_code, 304)

        snap2 = self.client.get(f"/live/v2/meetings/{mid}/snapshot", headers={**self.owner_headers, "If-None-Match": snap_etag1})
        self.assertEqual(snap2.status_code, 200)
        self.assertNotEqual(snap2.headers["ETag"], snap_etag1)
        self.assertAlmostEqual(snap2.json["meeting"]["capture"]["level"], 0.42)
        self.assertEqual(snap2.json["questions"][0]["progress"]["model"]["draft"], "草稿-9")

        snap3 = self.client.get(f"/live/v2/meetings/{mid}/snapshot", headers={**self.owner_headers, "If-None-Match": snap2.headers["ETag"]})
        self.assertEqual(snap3.status_code, 304)

    def test_derived_meta_cold_source_offload_http_trim_and_clean_deletion(self):
        from live.source_reader import DemoResearcher
        m = self.wb.create(self.owner, NewMeeting(title="冷热分离与删除清理", data_scope="synthetic"))
        mid = m["id"]
        self.wb.demo(self.owner, mid)
        q = self.wb.question(self.owner, mid, NewQuestion(title="切流核验标准", public_query="gateway rollout"))
        self.wb.action(self.owner, q["id"], QuestionAction(action="approve", expected_version=1))
        work = self.wb.claim(self.agent)
        res = DemoResearcher().run(work["meeting"], work["question"], lambda _s: None)
        finished = self.wb.finish(self.agent, work, res)

        # Cold source text is stripped from wb_question and retired write-only wb_question_source_text is not written
        self.assertTrue(all("text" not in s for s in finished["result"]["sources"]))
        with self.store.read_transaction() as db:
            self.assertEqual(
                db.execute("SELECT COUNT(*) FROM records WHERE kind='wb_question_source_text' AND id=?", (q["id"],)).fetchone()[0],
                0,
            )

        # HTTP /snapshot trims document.content, while Python wb.snapshot() and /artifacts/<did> retain it
        http_snap = self.client.get(f"/live/v2/meetings/{mid}/snapshot", headers=self.owner_headers).json
        self.assertNotIn("content", http_snap["documents"][0])
        py_snap = self.wb.snapshot(self.owner, mid)
        self.assertIn("content", py_snap["documents"][0])
        did = http_snap["documents"][0]["id"]
        art = self.client.get(f"/live/v2/artifacts/{did}", headers=self.owner_headers).json
        self.assertTrue(art["content"])

        # Deleting meeting leaves zero orphan rows in any derived or cold table
        self.wb.control(self.owner, mid, "end")
        self.wb.delete_meeting(self.owner, mid, mid)
        with self.store.read_transaction() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM wb_question_meta WHERE meeting_id=?", (mid,)).fetchone()[0], 0)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM wb_document_meta WHERE meeting_id=?", (mid,)).fetchone()[0], 0)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM wb_segment_meta WHERE meeting_id=?", (mid,)).fetchone()[0], 0)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM wb_segment_fts WHERE mid=?", (mid,)).fetchone()[0], 0)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM records WHERE kind='wb_question_source_text' AND id=?", (q["id"],)).fetchone()[0], 0)

    def test_model_sessions_pool_vdsp_limiter_and_recent_pairs(self):
        from concurrent.futures import ThreadPoolExecutor
        import ctypes as C
        import gc
        import math
        from live.business_memory import _recent_pairs
        from live.model_transport import ModelSessions
        from live.workbench_audio_codec import _soft_limit_slice, _vdsp_api

        sessions = ModelSessions()
        for _ in range(8):
            with ThreadPoolExecutor(max_workers=3) as pool:
                list(pool.map(lambda _: (lambda ctx: (ctx.__enter__(), ctx.__exit__(None, None, None)))(sessions.acquire()), range(3)))
        gc.collect()
        self.assertLessEqual(len(sessions.sessions), 3)
        sessions.close()
        self.assertEqual(len(sessions.sessions), 0)

        samples = [-2.2, -1.1, -0.85, -0.4, 0.0, 0.4, 0.85, 0.95, 1.8]
        arr = (C.c_float * len(samples))(*samples)
        peak = C.c_float()
        _soft_limit_slice(_vdsp_api(), arr, 0, len(samples), peak)
        for orig, got in zip(samples, arr):
            expected = orig if abs(orig) <= 0.85 else math.copysign(0.85 + 0.14 * math.tanh((abs(orig) - 0.85) / 0.14), orig)
            self.assertAlmostEqual(got, expected, places=5)

        long_text = "".join(f"a{i:03d}" for i in range(400)) + "星桥网关鸿蒙验收"
        recent = _recent_pairs(long_text, limit=800)
        for bigram in ("星桥", "网关", "鸿蒙", "验收"):
            self.assertIn(bigram, recent)

    def test_fts5_ask_evidence_matches_linear_scan_parity(self):
        from unittest.mock import patch
        from live.meeting_ask_evidence import MeetingAskEvidence

        samples = [
            ("星桥网关灰度评审", "星桥网关切流阈值定为异常率低于千分之五，由张工负责。"),
            ("海若模型算力排期", "训练集群使用 H800 与国产备选算力双通道保障。"),
            ("安全网关审计复盘", "DeepSeek-V3.2 接口网关启用双向证书校验。"),
        ]
        for title, text in samples:
            m = self.wb.create(self.owner, NewMeeting(title=title, data_scope="synthetic"))
            self.wb.utterance(self.owner, m["id"], Utterance(text=text))
            self.wb.control(self.owner, m["id"], "end")

        ev = MeetingAskEvidence(self.wb)
        for query in ("星桥网关切流阈值是多少？", "DeepSeek-V3.2 证书校验怎么定的？", "国产备选算力怎么安排？"):
            fts_res = ev.global_candidates(self.owner, query)
            with patch.object(ev, "_prefilter_fts_hits", return_value=None):
                linear_res = ev.global_candidates(self.owner, query)
            self.assertEqual(fts_res, linear_res)

    def test_idle_recipient_lookup_and_obsidian_retry_skip_write_transactions(self):
        from types import SimpleNamespace
        from unittest.mock import patch
        from live import obsidian_retry

        # Ensure active_recipient is already initialized once.
        expected_rid = self.wb.meeting_ask.current_recipient()["recipient_id"]
        runtime = WorkbenchRuntime(self.wb)
        self.addCleanup(runtime.close)
        model_cfg = self.wb.provider_settings.current.model

        class _StubModel:
            config = model_cfg

        # Calling _recipient_for on steady-state config and obsidian_retry.step when idle
        # must NEVER escalate to a BEGIN IMMEDIATE write transaction.
        with patch.object(self.store, "transaction", side_effect=AssertionError("unexpected write lock")):
            got_rid = runtime._recipient_for(_StubModel())
            self.assertEqual(got_rid, expected_rid)
            self.assertFalse(obsidian_retry.step(SimpleNamespace(store=self.store)))

    def test_partial_project_index_upgrades_cleanly_with_unrelated_malformed_json(self):
        from live.store import LiveStore

        # Simulate upgrading an existing database that does not yet have idx_records_project_id.
        with self.store.transaction() as db:
            db.execute("DROP INDEX IF EXISTS idx_records_project_id")
        self.store.close()
        reopened = LiveStore(self.db_path)
        self.addCleanup(reopened.close)
        with reopened.read_transaction() as db:
            idx_row = db.execute(
                "SELECT sql FROM sqlite_master WHERE type='index' AND name='idx_records_project_id'"
            ).fetchone()
            self.assertIsNotNone(idx_row)
            self.assertIn("wb_voice_local_meeting", idx_row[0])

        # With idx_records_project_id active (and non-partial indexes absent as in corruption-recovery tests),
        # writing malformed JSON to an unrelated kind (wb_feishu_settings) must not trigger OperationalError.
        with reopened.transaction() as db:
            db.execute("DROP INDEX IF EXISTS idx_records_meeting_id")
            db.execute("DROP INDEX IF EXISTS idx_records_state")
            db.execute("INSERT OR REPLACE INTO records VALUES ('wb_feishu_settings', 'broken', '{malformed-json')")
