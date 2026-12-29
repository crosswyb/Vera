"""Synthetic adversarial unit tests for V-31 (P0) and V-33a/b (P1)."""

import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import requests

from live.memory_learning_quality import CHAPTER_CHARS, DIRECT_MEETING_CHARS
from live.model_budget import ModelBudget
from live.model_stream import short_answer_preview
from live.model_transport import ModelHTTPError
from live.original_evidence import target_for, with_original_evidence
from live.output_validation import OutputValidationError
from live.provider_settings import ModelService, ProviderSettings, SearchService, Services
from live.source_reader import Researcher
from live.store import LiveError, LiveStore
from live.workbench import Workbench
from live.workbench_contracts import AudioEvent, Decisions, NewMeeting, Utterance
from live.workbench_runtime import (
    ANSWER_SYSTEM,
    COORDINATOR_SYSTEM,
    OutcomeUnknown,
    TextModel,
    WorkbenchRuntime,
)
from tests.workbench_search_fixture import create_app as create_search_app


class _StubLearningModel(TextModel):
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []
        self.config = ModelService(name="stub-v31", base_url="http://127.0.0.1:9999")

    def call(self, system, content, *, before_request=None, before_dispatch=None, memory_phase=None, **_kwargs):
        if before_request:
            before_request()
        if before_dispatch:
            before_dispatch()
        self.calls.append({"system": system, "content": content, "memory_phase": memory_phase})
        reply = self.responses.pop(0)
        if isinstance(reply, BaseException):
            raise reply
        if callable(reply):
            return reply(content)
        return reply


class V31MemoryThresholdAndFallbackTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.store = LiveStore(self.root / "wb.sqlite3")
        seed = self.store.seed(title="Synthetic V31 Memory")
        self.owner = next(m for m in seed["members"] if m["role"] == "owner")
        self.agent = next(m for m in seed["members"] if m["role"] == "agent")
        self.wb = Workbench(
            self.store,
            self.root / "meetings",
            {"model_enabled": True, "memory_learning_quality_trial": True},
        )
        settings = ProviderSettings(self.root / "providers.json")
        settings.commit(
            Services(
                revision=1,
                model=ModelService(name="stub-v31", base_url="http://127.0.0.1:9999"),
                search=SearchService(),
            )
        )
        self.wb.provider_settings = settings
        from live.meeting_ask import MeetingAsk

        self.wb.meeting_ask = MeetingAsk(self.wb, settings)
        self.wb.meeting_ask.sync_recipient()

    def _recipient_id(self):
        with self.store.transaction() as db:
            return self.wb.meeting_ask._recipient(db)["recipient_id"]

    def _make_ended_meeting(self, utterances):
        meeting = self.wb.create(self.owner, NewMeeting(title="合成评审例会"))
        mid = meeting["id"]
        for idx, text in enumerate(utterances, 1):
            self.wb.audio(
                self.agent,
                mid,
                AudioEvent(
                    meeting_id=mid,
                    capture_epoch="e1",
                    stream_id="system-e1",
                    seq=idx,
                    type="transcript.final",
                    source="system",
                    occurred_at="2026-12-29T01:00:00Z",
                    segment_id=f"s{idx}",
                    revision=1,
                    audio_start_ms=idx * 1000,
                    audio_end_ms=idx * 1000 + 800,
                    text=text,
                ),
            )
        self.wb.control(self.owner, mid, "end")
        with self.store.transaction() as db:
            m = self.store._get(db, "wb_meeting", mid)
            if m.get("summary"):
                m["summary"]["state"] = "local_only"
                self.store._put(db, "wb_meeting", mid, m)
        return mid

    def _enable_and_backfill(self, mid):
        recipient = self._recipient_id()
        self.wb.business_memory.configure(self.owner, recipient, True)
        self.wb.business_memory.backfill(self.owner, recipient, [mid], allow_archive_sources=True)
        return recipient

    def _drain_runtime(self, model, max_steps=16):
        rt = WorkbenchRuntime(self.wb, model=model)
        self.wb.runtime = rt
        recipient = self._recipient_id()
        with patch.object(rt, "_recipient_for", return_value=recipient):
            for _ in range(max_steps):
                work = self.wb.business_memory.claim(self.agent, recipient)
                if not work:
                    break
                rt._run_learning(self.agent, work, model)
        return rt

    def test_v31_thresholds_are_12k_and_18k_meeting_routes_straight_to_chapters_with_parity(self):
        self.assertEqual(DIRECT_MEETING_CHARS, 12000)
        self.assertEqual(CHAPTER_CHARS, 12000)

        # ~18,760 chars across 380 segments (previously <= 28,000, now > 12,000 -> chapter_extract).
        utterances = [
            "第0001段：星桥网关灰度流量初始拟定按百分之十切入数字组织网关。"
        ] + [
            f"第{i:04d}段：北辰模块例行核对网关容灾演练与配置校验状态正常，保持双活监控。"
            for i in range(2, 380)
        ] + [
            "第0380段：最终确认星桥网关灰度流量统一按百分之二十切入数字组织网关。"
        ]
        total_chars = sum(len(u) for u in utterances)
        self.assertGreater(total_chars, 12000)
        self.assertLess(total_chars, 22000)

        mid = self._make_ended_meeting(utterances)
        self._enable_and_backfill(mid)
        bm = self.wb.business_memory
        pid = self.owner["project_id"]
        key = f"{pid}:{mid}"

        # Parity check between wb_segment_meta fast path and _ordered_segments fallback path.
        with self.store.transaction() as db:
            meeting = self.store._get(db, "wb_meeting", mid)
            base_job = dict(bm._read(db, "wb_business_memory_job", key))
            self.assertTrue(bm._can_use_seq_meta_order(db, mid, meeting))

            job_fast = dict(base_job)
            work_fast = bm._claim_direct(db, pid, key, job_fast, meeting, time.time(), None)
            self.assertEqual(work_fast["phase"], "chapter_extract")
            self.assertEqual(work_fast["chapter_total"], 2)

            job_slow = dict(base_job)
            with patch.object(bm, "_can_use_seq_meta_order", return_value=False):
                work_slow = bm._claim_direct(db, pid, key, job_slow, meeting, time.time(), None)
            self.assertEqual(work_slow["phase"], "chapter_extract")
            self.assertEqual(job_fast["chapter_ranges"], job_slow["chapter_ranges"])
            self.assertEqual(work_fast["segments"], work_slow["segments"])
            self.assertEqual(work_fast["before"], work_slow["before"])
            self.assertEqual(work_fast["after"], work_slow["after"])

            # Restore clean queued base_job before end-to-end drain.
            self.store._put(db, "wb_business_memory_job", key, base_job)

        def chapter_or_reduce_reply(prompt):
            segs = prompt["segments"]
            final_seg = next((s for s in segs if "百分之二十切入数字组织网关" in s["text"] and "id" in s), None)
            early_seg = next((s for s in segs if "百分之十切入数字组织网关" in s["text"] and "id" in s), None)
            if final_seg:
                return {
                    "entries": [
                        {
                            "kind": "rule",
                            "subject": "星桥网关",
                            "key": "灰度切入比例",
                            "text": "星桥网关灰度流量最终确认统一按百分之二十切入数字组织网关。",
                            "evidence_ids": [final_seg["id"]],
                        }
                    ]
                }
            if early_seg:
                return {
                    "entries": [
                        {
                            "kind": "rule",
                            "subject": "星桥网关",
                            "key": "灰度切入比例",
                            "text": "星桥网关灰度流量初始拟定按百分之十切入数字组织网关。",
                            "evidence_ids": [early_seg["id"]],
                        }
                    ]
                }
            return {"entries": []}

        model = _StubLearningModel([chapter_or_reduce_reply, chapter_or_reduce_reply, chapter_or_reduce_reply])
        self._drain_runtime(model)
        self.assertEqual([c["memory_phase"] for c in model.calls], ["collect", "collect", "review"])
        entries = bm.settings(self.owner, self._recipient_id())["entries"]
        self.assertEqual(len(entries), 1)
        self.assertIn("百分之二十", entries[0]["text"])

    def test_v31_sub_12k_direct_extract_http_504_408_413_fallback_once_to_force_chapter_with_parity(self):
        recoverable_errors = [
            ModelHTTPError(504),
            ModelHTTPError(408),
            ModelHTTPError(413),
        ]
        for err in recoverable_errors:
            with self.subTest(error=repr(err)):
                mid = self._make_ended_meeting([
                    "第一段：星桥网关首批仅面向数字组织开放灰度。",
                    "第二段：运维组同步核对日志留存周期。",
                    "第三段：星桥网关切流前必须通过两百道合成题对照核验。",
                    "第四段：核验准确率达到百分之九十五后方可切流。",
                ])
                recipient = self._enable_and_backfill(mid)
                bm = self.wb.business_memory
                pid = self.owner["project_id"]
                key = f"{pid}:{mid}"

                # Step 1: direct_extract hits chunk-recoverable error -> re-queues with force_chapter=True.
                model_step1 = _StubLearningModel([err])
                rt = WorkbenchRuntime(self.wb, model=model_step1)
                self.wb.runtime = rt
                rt.next_learning_check = time.monotonic() + 60
                rt.wake_event.clear()

                with patch.object(self.wb, "_notify_work", wraps=self.wb._notify_work) as notify_spy, \
                     patch.object(rt, "_recipient_for", return_value=recipient):
                    work0 = bm.claim(self.agent, recipient)
                    self.assertEqual(work0["phase"], "direct_extract")
                    advanced = rt._run_learning(self.agent, work0, model_step1)

                self.assertTrue(advanced)
                notify_spy.assert_called_with("learning")
                self.assertEqual(rt.next_learning_check, 0)
                self.assertTrue(rt.wake_event.is_set())

                with self.store.transaction() as db:
                    job = bm._read(db, "wb_business_memory_job", key)
                    self.assertEqual(job["status"], "queued")
                    self.assertIsNone(job["error"])
                    self.assertNotIn("collection_failure", job)
                    self.assertTrue(job["direct_fallback_attempted"])
                    self.assertTrue(job["force_chapter"])

                    # Verify fast path vs slow path parity under force_chapter (even with large manual revision).
                    meeting = self.store._get(db, "wb_meeting", mid)
                    archive = {
                        "version": "v1",
                        "revisions_version": "r1",
                        "summary_hints": [],
                        "verification_hints": [],
                        "manual_revisions": [{"anchor": "a1", "revision": 1, "text": "人工修订补充说明。" * 80}],
                    }
                    jf = dict(job, archive_version="v1")
                    wf = bm._claim_direct(db, pid, key, jf, meeting, time.time(), archive)
                    js = dict(job, archive_version="v1")
                    with patch.object(bm, "_can_use_seq_meta_order", return_value=False):
                        ws = bm._claim_direct(db, pid, key, js, meeting, time.time(), archive)
                    self.assertEqual(wf["phase"], "chapter_extract")
                    self.assertGreaterEqual(wf["chapter_total"], 2)
                    self.assertEqual(jf["chapter_ranges"], js["chapter_ranges"])
                    self.assertEqual(wf["segments"], ws["segments"])
                    self.store._put(db, "wb_business_memory_job", key, job)

                # Step 2: drain remaining chapter_extract (>=2 chunks) + chapter_reduce to completion.
                def reply_fn(prompt):
                    primary_segs = [s for s in prompt["segments"] if not s.get("context") and "id" in s]
                    target = next((s for s in primary_segs if "两百道合成题" in s["text"]), None)
                    if target:
                        return {
                            "entries": [
                                {
                                    "kind": "verification",
                                    "subject": "星桥网关",
                                    "key": "切流前对照核验",
                                    "text": "星桥网关切流前必须通过两百道合成题对照核验。",
                                    "evidence_ids": [target["id"]],
                                }
                            ]
                        }
                    return {"entries": []}

                model_rest = _StubLearningModel([reply_fn, reply_fn, reply_fn, reply_fn])
                self._drain_runtime(model_rest)
                phases = [c["memory_phase"] for c in model_rest.calls]
                self.assertGreaterEqual(phases.count("collect"), 2)
                self.assertEqual(phases[-1], "review")

                with self.store.transaction() as db:
                    finished_job = bm._read(db, "wb_business_memory_job", key)
                self.assertEqual(finished_job["status"], "done")
                self.assertEqual(finished_job["review_diagnostics"]["mode"], "chapter_map_reduce")
                self.assertGreaterEqual(finished_job["review_diagnostics"]["chapters"], 2)
                self.assertNotIn("direct_fallback_attempted", finished_job)
                self.assertNotIn("force_chapter", finished_job)

                published = [
                    e for e in bm.settings(self.owner, recipient)["entries"]
                    if any(src["meeting_id"] == mid for src in e["sources"])
                ]
                self.assertEqual(len(published), 1)
                self.assertIn("两百道合成题", published[0]["text"])

    def test_v31_non_recoverable_or_single_segment_errors_never_auto_fallback(self):
        cases = [
            ("http_429", 2, [ModelHTTPError(429)], 1, "request_failed"),
            ("http_500", 2, [ModelHTTPError(500)], 1, "request_failed"),
            ("outcome_unknown", 2, [OutcomeUnknown()], 1, "outcome_unknown"),
            ("bare_timeout_error", 2, [TimeoutError("ambiguous client timeout")], 1, "request_failed"),
            ("invalid_output", 2, [{"bad": 1}, {"bad": 2}], 2, "invalid_output"),
            ("live_error_409", 2, [LiveError("权限已变更", 409)], 1, "request_failed"),
            ("single_segment_504", 1, [ModelHTTPError(504)], 1, "request_failed"),
        ]
        for label, seg_count, responses, expected_calls, expected_error in cases:
            with self.subTest(case=label):
                utterances = [f"第{i}段：星桥网关灰度核对规则样本{i}。" for i in range(1, seg_count + 1)]
                mid = self._make_ended_meeting(utterances)
                recipient = self._enable_and_backfill(mid)
                model = _StubLearningModel(responses)
                self._drain_runtime(model)

                self.assertEqual(len(model.calls), expected_calls)
                key = f"{self.owner['project_id']}:{mid}"
                with self.store.transaction() as db:
                    job = self.wb.business_memory._read(db, "wb_business_memory_job", key)
                self.assertEqual(job["status"], "failed")
                self.assertEqual(job["error"], expected_error)
                self.assertFalse(job.get("force_chapter"))
                self.assertIsNone(self.wb.business_memory.claim(self.agent, recipient))

        # Real TextModel._call_once wrapping requests.ReadTimeout -> OutcomeUnknown -> NEVER auto-fallbacks.
        mid_rt = self._make_ended_meeting([
            "第一段：星桥网关超时边界测试样本一。",
            "第二段：星桥网关超时边界测试样本二。",
        ])
        rec_rt = self._enable_and_backfill(mid_rt)
        real_model = TextModel(
            ModelBudget(self.root / "rt_timeout.sqlite3", limit="unlimited"),
            ModelService(name="stub-v31", base_url="http://127.0.0.1:9999", api_key="k"),
        )
        self.addCleanup(real_model.close)
        send_calls = []

        def raise_read_timeout(*_args, **_kwargs):
            send_calls.append(1)
            raise requests.ReadTimeout("post-send read timed out")

        with patch("requests.Session.send", side_effect=raise_read_timeout), \
             patch("requests.Session.post", side_effect=raise_read_timeout):
            self._drain_runtime(real_model)

        self.assertEqual(len(send_calls), 1)
        key_rt = f"{self.owner['project_id']}:{mid_rt}"
        with self.store.transaction() as db:
            job_rt = self.wb.business_memory._read(db, "wb_business_memory_job", key_rt)
        self.assertEqual((job_rt["status"], job_rt["error"]), ("failed", "outcome_unknown"))
        self.assertFalse(job_rt.get("force_chapter"))
        self.assertIsNone(self.wb.business_memory.claim(self.agent, rec_rt))

        # Defense-in-depth: manually injecting force_chapter=True on a 1-segment job fails cleanly without looping.
        mid_one = self._make_ended_meeting(["单段会议：星桥网关仅有一段转写。"])
        rec = self._enable_and_backfill(mid_one)
        key_one = f"{self.owner['project_id']}:{mid_one}"
        with self.store.transaction() as db:
            j_one = self.wb.business_memory._read(db, "wb_business_memory_job", key_one)
            j_one["force_chapter"] = True
            j_one["direct_fallback_attempted"] = True
            self.store._put(db, "wb_business_memory_job", key_one, j_one)
        self.assertIsNone(self.wb.business_memory.claim(self.agent, rec))
        with self.store.transaction() as db:
            j_after = self.wb.business_memory._read(db, "wb_business_memory_job", key_one)
        self.assertEqual((j_after["status"], j_after["error"]), ("failed", "request_failed"))

    def test_v31_fallback_chapter_extract_504_terminates_cleanly_without_infinite_loop(self):
        mid = self._make_ended_meeting([
            "第一段：星桥网关灰度切换规则一。",
            "第二段：星桥网关灰度切换规则二。",
            "第三段：星桥网关灰度切换规则三。",
        ])
        recipient = self._enable_and_backfill(mid)
        model = _StubLearningModel([ModelHTTPError(504), ModelHTTPError(504)])
        self._drain_runtime(model)

        self.assertEqual([c["memory_phase"] for c in model.calls], ["review", "collect"])
        key = f"{self.owner['project_id']}:{mid}"
        with self.store.transaction() as db:
            job = self.wb.business_memory._read(db, "wb_business_memory_job", key)
        self.assertEqual(job["status"], "failed")
        self.assertEqual(job["error"], "request_failed")
        self.assertEqual(job["collection_failure"]["phase"], "chapter_extract")
        self.assertIsNone(self.wb.business_memory.claim(self.agent, recipient))

    def test_v31_learning_paused_respected_during_fallback_requeue_and_resumable(self):
        mid = self._make_ended_meeting([
            "第一段：北辰平台首批仅在隔离沙箱开启审计。",
            "第二段：北辰平台正式放量前须核对零越权日志。",
        ])
        recipient = self._enable_and_backfill(mid)
        bm = self.wb.business_memory
        key = f"{self.owner['project_id']}:{mid}"

        work0 = bm.claim(self.agent, recipient)
        self.assertEqual(work0["phase"], "direct_extract")

        def pause_then_504(_content):
            bm.control_learning(self.owner, recipient, "pause")
            raise ModelHTTPError(504)

        model_first = _StubLearningModel([pause_then_504])
        rt = WorkbenchRuntime(self.wb, model=model_first)
        self.wb.runtime = rt
        with patch.object(rt, "_recipient_for", return_value=recipient):
            advanced = rt._run_learning(self.agent, work0, model_first)
        self.assertFalse(advanced)

        with self.store.transaction() as db:
            paused_job = bm._read(db, "wb_business_memory_job", key)
        self.assertEqual(paused_job["status"], "paused")
        self.assertTrue(paused_job["paused_by_user"])
        self.assertTrue(paused_job["direct_fallback_attempted"])
        self.assertTrue(paused_job["force_chapter"])
        self.assertIsNone(paused_job["error"])
        self.assertIsNone(bm.claim(self.agent, recipient))

        # Resume -> claims chapter_extract x 2 + chapter_reduce and completes.
        bm.control_learning(self.owner, recipient, "resume")

        def chapter_reply(prompt):
            primary_segs = [s for s in prompt["segments"] if not s.get("context") and "id" in s]
            hit = next((s for s in primary_segs if "零越权日志" in s["text"]), None)
            if hit:
                return {
                    "entries": [
                        {
                            "kind": "verification",
                            "subject": "北辰平台",
                            "key": "放量前审计核验",
                            "text": "北辰平台正式放量前须核对零越权日志。",
                            "evidence_ids": [hit["id"]],
                        }
                    ]
                }
            return {"entries": []}

        model_resume = _StubLearningModel([chapter_reply, chapter_reply, chapter_reply])
        self._drain_runtime(model_resume)
        self.assertEqual([c["memory_phase"] for c in model_resume.calls], ["collect", "collect", "review"])
        with self.store.transaction() as db:
            done_job = bm._read(db, "wb_business_memory_job", key)
        self.assertEqual(done_job["status"], "done")

    def test_v31_n_minus_1_build91_retry_routes_18k_direct_and_reslices_22k_persisted_chapter_ranges(self):
        # Ensure provider model is marked configured so meeting_learning issues retry_token.
        self.wb.provider_settings.commit(
            Services(
                revision=2,
                model=ModelService(name="stub-v31", base_url="http://127.0.0.1:9999", api_key="synth-k"),
                search=SearchService(),
            )
        )
        self.wb.meeting_ask.sync_recipient()
        bm = self.wb.business_memory
        pid = self.owner["project_id"]

        # 1) Build-91 failed 18.7k-char direct_extract job -> retry_meeting_learning routes into <=12k chapters.
        utt_18k = [
            f"第{i:04d}段：星桥网关历史任务升级兼容校验，确认双活切换阈值与灰度回滚窗口。"
            for i in range(1, 495)
        ]
        utt_18k[-1] = "第0494段：星桥网关双活切换窗口最终拍板定为凌晨两点至四点。"
        self.assertGreater(sum(len(u) for u in utt_18k), 18000)
        self.assertLess(sum(len(u) for u in utt_18k), 22000)
        mid_18k = self._make_ended_meeting(utt_18k)
        self._enable_and_backfill(mid_18k)
        key_18k = f"{pid}:{mid_18k}"
        with self.store.transaction() as db:
            j18 = bm._read(db, "wb_business_memory_job", key_18k)
            # Simulate build-91 failure on direct_extract (when 18.7k <= old 28k).
            bm._record_quality_failure(db, key_18k, j18, "request_failed", phase="direct_extract")

        scope_18k = bm.meeting_learning(self.owner, mid_18k)
        self.assertEqual(scope_18k["state"], "failed")
        bm.retry_meeting_learning(self.owner, mid_18k, scope_18k["retry_token"])

        def reply_18k(prompt):
            segs = [s for s in prompt["segments"] if not s.get("context") and "id" in s]
            hit = next((s for s in segs if "凌晨两点至四点" in s["text"]), None)
            if hit:
                return {
                    "entries": [
                        {
                            "kind": "rule",
                            "subject": "星桥网关",
                            "key": "双活切换窗口",
                            "text": "星桥网关双活切换窗口最终拍板定为凌晨两点至四点。",
                            "evidence_ids": [hit["id"]],
                        }
                    ]
                }
            return {"entries": []}

        m18 = _StubLearningModel([reply_18k, reply_18k, reply_18k])
        self._drain_runtime(m18)
        self.assertEqual([c["memory_phase"] for c in m18.calls], ["collect", "collect", "review"])
        for call in m18.calls:
            if call["memory_phase"] == "collect":
                primary_chars = sum(len(s["text"]) for s in call["content"]["segments"] if not s.get("context"))
                self.assertLessEqual(primary_chars, CHAPTER_CHARS)
        with self.store.transaction() as db:
            self.assertEqual(bm._read(db, "wb_business_memory_job", key_18k)["status"], "done")

        # 2) Build-91 failed >28k-char chapter_extract jobs with persisted 22k chapter_ranges
        #    at BOTH chapter_index == 0 AND chapter_index == 1 (preserving completed chapter_drafts).
        #    900 segments * 50 chars = 45,000 chars; build 91 sliced as [[0, 440], [440, 880], [880, 900]].
        utt_45k = [
            f"第{i:04d}段：北辰网关跨章节持久化恢复压测记录，持续核对多活流量隔离策略、熔断门限配置与灰度验证标准。"
            for i in range(1, 901)
        ]
        utt_45k[10] = "第0011段：北辰网关第一章规则明确首批仅向沙箱租户开放。"
        utt_45k[890] = "第0891段：北辰网关尾章规则明确全量放量前必须核对熔断日志。"
        build91_ranges = [[0, 440], [440, 880], [880, 900]]

        for start_chapter_idx in (0, 1):
            with self.subTest(chapter_index=start_chapter_idx):
                mid_big = self._make_ended_meeting(utt_45k)
                self._enable_and_backfill(mid_big)
                key_big = f"{pid}:{mid_big}"
                with self.store.transaction() as db:
                    seg11_id = bm._ordered_segments(db, mid_big)[10]["segment_id"]
                existing_drafts = (
                    [
                        {
                            "draft": {
                                "kind": "rule",
                                "subject": "北辰网关",
                                "key": "首批开放范围",
                                "text": "北辰网关首批仅向沙箱租户开放。",
                                "aliases": [],
                                "scope": "",
                                "effective_on": None,
                                "confidence": "explicit",
                                "change": "new",
                                "details": [],
                            },
                            "segment_ids": [seg11_id],
                        }
                    ]
                    if start_chapter_idx == 1
                    else []
                )
                with self.store.transaction() as db:
                    j_big = bm._read(db, "wb_business_memory_job", key_big)
                    j_big["chapter_ranges"] = [list(r) for r in build91_ranges]
                    j_big["chapter_index"] = start_chapter_idx
                    j_big["chapter_drafts"] = list(existing_drafts)
                    j_big["processed"] = 440 if start_chapter_idx == 1 else 0
                    bm._record_quality_failure(db, key_big, j_big, "interrupted", phase="chapter_extract")

                scope_big = bm.meeting_learning(self.owner, mid_big)
                self.assertEqual(scope_big["state"], "outcome_unknown")
                bm.retry_meeting_learning(self.owner, mid_big, scope_big["retry_token"])

                # Parity check on re-slicing between wb_segment_meta fast path and _ordered_segments slow path.
                with self.store.transaction() as db:
                    meeting_big = self.store._get(db, "wb_meeting", mid_big)
                    queued_snapshot = dict(bm._read(db, "wb_business_memory_job", key_big))
                    queued_snapshot["chapter_ranges"] = [list(r) for r in queued_snapshot["chapter_ranges"]]
                    queued_snapshot["chapter_drafts"] = list(queued_snapshot["chapter_drafts"])

                    jf = {
                        **queued_snapshot,
                        "chapter_ranges": [list(r) for r in queued_snapshot["chapter_ranges"]],
                        "chapter_drafts": list(queued_snapshot["chapter_drafts"]),
                    }
                    wf = bm._claim_direct(db, pid, key_big, jf, meeting_big, time.time(), None)

                    js = {
                        **queued_snapshot,
                        "chapter_ranges": [list(r) for r in queued_snapshot["chapter_ranges"]],
                        "chapter_drafts": list(queued_snapshot["chapter_drafts"]),
                    }
                    with patch.object(bm, "_can_use_seq_meta_order", return_value=False):
                        ws = bm._claim_direct(db, pid, key_big, js, meeting_big, time.time(), None)

                    self.assertEqual(wf["phase"], "chapter_extract")
                    self.assertEqual(wf["chapter_index"], start_chapter_idx)
                    self.assertEqual(jf["chapter_ranges"], js["chapter_ranges"])
                    self.assertEqual(wf["segments"], ws["segments"])
                    self.assertEqual(wf["before"], ws["before"])
                    self.assertEqual(wf["after"], ws["after"])
                    if start_chapter_idx == 1:
                        # Completed chapter 0 range [0, 440] and draft MUST be preserved intact.
                        self.assertEqual(jf["chapter_ranges"][0], [0, 440])
                        self.assertEqual(jf["chapter_drafts"], existing_drafts)
                    # Every uncompleted tail chapter must now be <= CHAPTER_CHARS (12,000).
                    for rng_s, rng_e in jf["chapter_ranges"][start_chapter_idx:]:
                        chunk_chars = sum(len(u) for u in utt_45k[rng_s:rng_e])
                        self.assertLessEqual(chunk_chars, CHAPTER_CHARS)

                    # Restore clean queued state before full runtime drain.
                    self.store._put(db, "wb_business_memory_job", key_big, queued_snapshot)

                def reply_big(prompt):
                    segs = [s for s in prompt["segments"] if not s.get("context") and "id" in s]
                    entries_out = []
                    h1 = next((s for s in segs if "首批仅向沙箱租户开放" in s["text"]), None)
                    h2 = next((s for s in segs if "全量放量前必须核对熔断日志" in s["text"]), None)
                    if h1:
                        entries_out.append({
                            "kind": "rule",
                            "subject": "北辰网关",
                            "key": "首批开放范围",
                            "text": "北辰网关首批仅向沙箱租户开放。",
                            "evidence_ids": [h1["id"]],
                        })
                    if h2:
                        entries_out.append({
                            "kind": "verification",
                            "subject": "北辰网关",
                            "key": "放量前熔断日志核验",
                            "text": "北辰网关全量放量前必须核对熔断日志。",
                            "evidence_ids": [h2["id"]],
                        })
                    return {"entries": entries_out}

                m_big = _StubLearningModel([reply_big] * 8)
                self._drain_runtime(m_big)
                for call in m_big.calls:
                    if call["memory_phase"] == "collect":
                        p_chars = sum(len(s["text"]) for s in call["content"]["segments"] if not s.get("context"))
                        self.assertLessEqual(p_chars, CHAPTER_CHARS)
                self.assertEqual(m_big.calls[-1]["memory_phase"], "review")

                published_big = [
                    e for e in bm.settings(self.owner, self._recipient_id())["entries"]
                    if any(src["meeting_id"] == mid_big for src in e["sources"])
                ]
                published_keys = {e["key"] for e in published_big}
                self.assertEqual(published_keys, {"首批开放范围", "放量前熔断日志核验"})


class V33aResearchDraftEvidenceStatusTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.quote_text = "云帆推理网关官方文档：企业版默认支持按租户隔离并发配额与熔断阈值配置。"
        self.sources = [
            {
                "id": "source-1",
                "title": "云帆推理网关产品文档",
                "url": "https://docs.example.com/yunfan/quota",
                "text": self.quote_text,
                "read_status": "read",
            }
        ]
        self.meeting = {"id": "m-v33a", "title": "合成技术选型会", "state": "active", "input_kind": "live"}
        self.question = {"title": "云帆推理网关是否支持按租户配置并发配额", "evidence_need": "public", "public_query": "云帆推理网关 租户并发配额"}

    def _new_model(self, name="m.sqlite3"):
        return TextModel(
            ModelBudget(self.root / name, limit="unlimited"),
            ModelService(provider="deepseek", api_key="synthetic-key"),
        )

    def test_v33a_answer_system_field_order_and_streaming_preview_preserved(self):
        self.assertIn(
            "brief:{short_answer,key_points:[{text,kind,claim_indices}],caveat,follow_up_questions:[字符串]},evidence_status,answer,claims:",
            ANSWER_SYSTEM,
        )
        self.assertIn("先输出brief及其中的short_answer，再输出其余字段，以便会中逐步预览", ANSWER_SYSTEM)
        partial_stream = '{"brief":{"short_answer":"企业版默认支持按租户隔离并发配额。","key_points":[]},"evidence_status":"supported","answer":"正在输出'
        self.assertEqual(short_answer_preview(partial_stream), "企业版默认支持按租户隔离并发配额。")

    def test_v33a_missing_evidence_status_triggers_retry_with_reminder_and_keeps_model_supported(self):
        model = self._new_model("retry_supported.sqlite3")
        prompts = []

        def fake_call(_sys, content, **_kw):
            prompts.append(content)
            qid = content["quote_options"][0]["id"]
            payload = {
                "brief": {
                    "short_answer": "企业版默认支持按租户隔离并发配额与熔断阈值。",
                    "key_points": [{"text": "支持租户并发配额隔离。", "kind": "fact", "claim_indices": [1]}],
                    "caveat": "",
                },
                "answer": "根据官方文档，企业版默认支持按租户配置并发配额与熔断阈值。",
                "claims": [{"text": "企业版支持按租户隔离并发配额。", "source_id": "source-1", "quote_id": qid}],
                "uncertainty": [],
            }
            if len(prompts) == 2:
                payload["evidence_status"] = "supported"
            return payload

        model.call = fake_call
        result = model.answer(self.meeting, self.question, self.sources)
        self.assertEqual(len(prompts), 2)
        self.assertIn(
            {"field": "evidence_status", "code": "missing"},
            prompts[1]["validation_feedback"],
        )
        self.assertIn("evidence_status", prompts[1]["correction_instruction"])
        self.assertIn("supported/mixed/insufficient/model_explanation", prompts[1]["correction_instruction"])
        self.assertEqual(result["evidence_status"], "supported")
        self.assertEqual(result["claims"][0]["quote"], self.quote_text)

    def test_v33a_missing_evidence_status_on_both_attempts_rescues_mixed_or_insufficient(self):
        # 1) Valid claims + missing evidence_status on both attempt 0 and attempt 1 -> "mixed"
        model_mixed = self._new_model("rescue_mixed.sqlite3")
        calls_mixed = []

        def fake_mixed(_sys, content, **_kw):
            calls_mixed.append(len(calls_mixed))
            qid = content["quote_options"][0]["id"]
            return {
                "brief": {
                    "short_answer": "企业版支持按租户配置并发配额。",
                    "key_points": [{"text": "官方文档说明支持租户并发配额。", "kind": "fact", "claim_indices": [1]}],
                    "caveat": "仅限企业版。",
                },
                "answer": "完整分析：企业版支持按租户隔离并发配额与熔断阈值配置。",
                "claims": [{"text": "支持按租户隔离并发配额。", "source_id": "source-1", "quote_id": qid}],
                "uncertainty": [],
                "extra_unwanted_field": "stripped_on_retry",
            }

        model_mixed.call = fake_mixed
        res_mixed = model_mixed.answer(self.meeting, self.question, self.sources)
        self.assertEqual(len(calls_mixed), 2)
        self.assertEqual(res_mixed["evidence_status"], "mixed")
        self.assertEqual(len(res_mixed["claims"]), 1)

        # 2) Empty claims + missing/blank evidence_status on both attempts -> "insufficient"
        model_empty = self._new_model("rescue_empty.sqlite3")
        calls_empty = []

        def fake_empty(_sys, _content, **_kw):
            calls_empty.append(len(calls_empty))
            return {
                "brief": {
                    "short_answer": "当前公开资料未说明社区版是否支持该配额策略。",
                    "key_points": [{"text": "未检索到社区版配额说明。", "kind": "explanation", "claim_indices": []}],
                    "caveat": "需核对具体部署版本。",
                },
                "answer": "现有检索结果未包含社区版租户配额说明，暂时无法定论。",
                "claims": [],
                "uncertainty": ["缺少社区版规格文档"],
                **({"evidence_status": ""} if len(calls_empty) == 2 else {}),
            }

        model_empty.call = fake_empty
        res_empty = model_empty.answer(self.meeting, self.question, self.sources)
        self.assertEqual(len(calls_empty), 2)
        self.assertEqual(res_empty["evidence_status"], "insufficient")
        self.assertEqual(res_empty["claims"], [])

        # 3) All-pruned invalid claims + missing evidence_status on both attempts -> prunes claims & downgrades to "insufficient"
        model_pruned = self._new_model("rescue_pruned.sqlite3")
        calls_pruned = []

        def fake_pruned(_sys, _content, **_kw):
            calls_pruned.append(len(calls_pruned))
            return {
                "brief": {
                    "short_answer": "仅检索到概述信息，缺少可核验原句。",
                    "key_points": [{"text": "待核对原文片段。", "kind": "fact", "claim_indices": [1]}],
                    "caveat": "请人工核对来源链接。",
                },
                "answer": "检索摘要提及租户隔离，但未命中可逐字核验的段落编号。",
                "claims": [{"text": "无法匹配的片段。", "source_id": "source-1", "quote_id": "nonexistent-q99"}],
                "uncertainty": [],
            }

        model_pruned.call = fake_pruned
        res_pruned = model_pruned.answer(self.meeting, self.question, self.sources)
        self.assertEqual(len(calls_pruned), 2)
        self.assertEqual(res_pruned["evidence_status"], "insufficient")
        self.assertEqual(res_pruned["claims"], [])
        self.assertEqual(res_pruned["brief"]["key_points"][0]["kind"], "explanation")
        self.assertEqual(res_pruned["brief"]["key_points"][0]["claim_indices"], [])

    def test_v33a_invalid_non_empty_enum_bogus_still_fails_validation(self):
        model = self._new_model("reject_bogus.sqlite3")
        attempts = []

        def fake_bogus(_sys, content, **_kw):
            attempts.append(len(attempts))
            qid = content["quote_options"][0]["id"]
            payload = {
                "brief": {
                    "short_answer": "企业版支持租户配额。",
                    "key_points": [{"text": "支持配额。", "kind": "fact", "claim_indices": [1]}],
                    "caveat": "",
                },
                "answer": "完整说明。",
                "claims": [{"text": "支持配额。", "source_id": "source-1", "quote_id": qid}],
                "uncertainty": [],
            }
            if len(attempts) == 2:
                payload["evidence_status"] = "bogus"
            return payload

        model.call = fake_bogus
        with self.assertRaises(OutputValidationError) as ctx:
            model.answer(self.meeting, self.question, self.sources)
        self.assertEqual(len(attempts), 2)
        self.assertTrue(any(issue["field"] == "evidence_status" for issue in ctx.exception.issues))


class V33bDefinitionPublisherGateTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        app = create_search_app(
            root / "state.db",
            {
                "TESTING": True,
                "WORKBENCH_ROOT": root / "out",
                "WORKBENCH_CAPABILITIES": {"model_enabled": True, "search_enabled": True, "debounce_seconds": 0},
            },
        )
        self.wb = app.extensions["workbench"]
        users = self.wb.store.seed(fixture=True)["members"]
        self.owner, self.agent = [self.wb.store.authenticate(m["token"]) for m in (users[0], users[-1])]

    def test_v33b_definition_without_known_publisher_returns_none_and_synthesizes_end_to_end(self):
        self.assertIn("无明确权威标准组织/官方产品文档发布方的定义题，一律不输出original_target", COORDINATOR_SYSTEM)

        for q_general in (
            {
                "title": "工业台账中“合成字段”的定义与覆盖范围是什么",
                "public_query": "工业数据台账 合成字段 定义 范围",
                "original_target": {"kind": "definition", "identifier": "合成字段", "issuer": ""},
            },
            {
                "title": "跨系统集成对“合成主数据边界”的官方定义是什么",
                "public_query": "主数据管理 合成主数据边界 定义",
            },
            {
                "title": "合成业务实体口径定义包含哪些要素",
                "public_query": "业务实体口径 定义 要素",
                "original_target": {"kind": "definition", "identifier": "合成业务实体口径", "issuer": "行业协会"},
            },
        ):
            self.assertIsNone(target_for(q_general), f"expected None for non-DEFINITION_DOCS question: {q_general}")

        # End-to-end Coordinator -> Researcher -> wb.finish -> disk artifact verification (non-zero bytes, no short-circuit).
        mid = self.wb.create(self.owner, NewMeeting(title="合成数据口径研讨", data_scope="synthetic"))["id"]
        self.wb.utterance(self.owner, mid, Utterance(segment_id="s1", text="查一下行业里对“合成字段”的定义范围到底包含哪些？"))
        w_coord = self.wb.coordinator_work(self.agent)
        refs = [{"segment_id": s["id"], "revision": s["revision"]} for s in w_coord["segments"]]
        self.wb.commit_decisions(
            self.agent,
            w_coord,
            Decisions.model_validate(
                {
                    "actions": [
                        {
                            "kind": "create_question",
                            "title": "行业中“合成字段”的定义范围包含哪些内容",
                            "evidence_need": "public",
                            "external_fact": "数据工程中合成字段的定义与典型覆盖范围",
                            "public_query": "数据工程 合成字段 定义 范围",
                            "grounding_quote": "查一下行业里对“合成字段”的定义范围到底包含哪些？",
                            "source_refs": refs,
                            "original_target": {"kind": "definition", "identifier": "合成字段", "issuer": ""},
                        }
                    ]
                }
            ),
        )
        work = self.wb.claim(self.agent)
        quote = "合成字段通常指由基础采集字段经确定性规则派生、聚合或脱敏映射生成的逻辑字段。"
        items = [
            {
                "title": "企业数据工程字段分类技术白皮书",
                "url": "https://docs.example.org/data-engineering/derived-fields",
                "content": (
                    "企业数据工程字段分类与元数据血缘治理指南：在跨部门数据仓库与统一指标台账建设过程中，"
                    "需要对原始采集字段与加工生成字段进行明确分层登记。\n"
                    f"{quote}\n"
                    "在企业统一元数据目录中应完整标注派生血缘、计算周期与口径变更审批记录。"
                ),
                "date": "2026-06-01",
            }
        ]
        search = Mock(search=Mock(return_value=items))
        model = Mock(
            answer=Mock(
                return_value={
                    "answer": "行业实践中合成字段涵盖规则派生、聚合计算与脱敏映射三类逻辑字段。",
                    "evidence_status": "supported",
                    "claims": [{"source_id": "source-1", "text": "合成字段由基础字段经规则派生或聚合生成。", "quote": quote}],
                    "brief": {
                        "short_answer": "合成字段指由基础采集字段经规则派生、聚合或脱敏映射生成的逻辑字段。",
                        "key_points": [{"text": "涵盖派生、聚合与脱敏映射字段。", "kind": "fact", "claim_indices": [1]}],
                        "caveat": "",
                    },
                }
            )
        )
        result = Researcher(search, model).run(work["meeting"], work["question"], lambda v: self.wb.stage(self.agent, work, v))
        saved = self.wb.finish(self.agent, work, result)
        artifact = self.wb.artifact(self.owner, saved["artifact_id"])

        model.answer.assert_called_once()
        self.assertEqual(saved["state"], "completed")
        self.assertEqual(saved["result"]["evidence_status"], "supported")
        self.assertNotIn("original_evidence", saved["result"])
        self.assertGreater(len(artifact["content"].encode("utf-8")), 0)
        self.assertIn(quote, artifact["content"])

    def test_v33b_known_publishers_explicit_and_inferred_still_verify_against_definition_docs(self):
        # 1) Explicit original_target with W3C publisher
        q_w3c_explicit = {
            "title": "请查 W3C Web Annotation 的定义范围",
            "public_query": "W3C Web Annotation definition",
            "original_target": {"kind": "definition", "identifier": "Web Annotation", "issuer": "W3C"},
        }
        t_w3c = target_for(q_w3c_explicit)
        self.assertIsNotNone(t_w3c)
        self.assertEqual((t_w3c["kind"], t_w3c["identifier"], t_w3c["issuer"]), ("definition", "Web Annotation", "W3C"))

        # 2) Title-inferred IETF/RFC, Kubernetes, DeepSeek definitions
        for q_known, expected_id in (
            ({"title": "IETF 对 HTTP语义缓存 的正式定义是什么", "public_query": "IETF RFC HTTP cache definition"}, "HTTP语义缓存"),
            ({"title": "Kubernetes 对 StatefulSet 的官方定义是什么", "public_query": "Kubernetes StatefulSet official definition"}, "StatefulSet"),
            ({"title": "DeepSeek 对 思维链输出字段 的官方定义是什么", "public_query": "DeepSeek reasoning_content 定义"}, "思维链输出字段"),
        ):
            target = target_for(q_known)
            self.assertIsNotNone(target, f"expected definition target for: {q_known}")
            self.assertEqual(target["kind"], "definition")
            self.assertEqual(target["identifier"], expected_id)

        # 3) End-to-end strict DEFINITION_DOCS verification: official w3.org passes, secondary domain fails.
        w3c_quote = "Web Annotation is a structured association between a body of information and a target resource."
        official_res = {
            "answer": "W3C 定义了 Web Annotation 的结构化关联模型。",
            "evidence_status": "supported",
            "sources": [
                {
                    "id": "s1",
                    "title": "Web Annotation Data Model",
                    "url": "https://www.w3.org/TR/annotation-model/",
                    "text": f"1. Introduction\n{w3c_quote}",
                    "read_status": "read",
                }
            ],
            "claims": [{"source_id": "s1", "text": "结构化关联定义。", "quote": w3c_quote}],
            "uncertainty": [],
            "brief": {
                "short_answer": "W3C 将 Web Annotation 定义为信息主体与目标资源之间的结构化关联。",
                "key_points": [{"text": "信息与资源的结构化关联。", "kind": "fact", "claim_indices": [1]}],
                "caveat": "",
            },
        }
        verified = with_original_evidence(q_w3c_explicit, official_res)
        self.assertEqual(verified["original_evidence"]["state"], "verified")
        self.assertEqual(verified["original_evidence"]["publisher"], "W3C")
        self.assertEqual(verified["evidence_status"], "supported")

        secondary_res = {
            **official_res,
            "sources": [{**official_res["sources"][0], "url": "https://blog.example.com/w3c-annotation-reprint"}],
        }
        rejected = with_original_evidence(q_w3c_explicit, secondary_res)
        self.assertEqual(rejected["original_evidence"]["state"], "secondary_only")
        self.assertEqual(rejected["evidence_status"], "insufficient")
        self.assertEqual(rejected["claims"], [])


if __name__ == "__main__":
    unittest.main()
