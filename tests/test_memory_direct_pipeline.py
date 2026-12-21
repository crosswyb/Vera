"""Tests for the direct full-meeting and chapter Map-Reduce memory pipeline (REVIEW_PIPELINE=10)."""

import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from live.memory_learning_quality import QUALITY_REVISION, REVIEW_PIPELINE
from live.provider_settings import ModelService, ProviderSettings, SearchService, Services
from live.store import LiveStore
from live.workbench import Workbench
from live.workbench_contracts import AudioEvent, NewMeeting
from live.workbench_runtime import OutcomeUnknown, TextModel, WorkbenchRuntime
from live_api import create_app


class StubDirectModel(TextModel):
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []
        self.config = ModelService(name="stub-direct", base_url="http://127.0.0.1:9999")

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


class MemoryDirectPipelineTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.store = LiveStore(self.root / "wb.sqlite3")
        seed = self.store.seed(title="Direct Memory Test")
        self.owner = next(m for m in seed["members"] if m["role"] == "owner")
        self.agent = next(m for m in seed["members"] if m["role"] == "agent")
        self.wb = Workbench(
            self.store,
            self.root / "meetings",
            {"model_enabled": True, "memory_learning_quality_trial": True},
        )
        settings = ProviderSettings(self.root / "providers.json")
        settings.commit(Services(
            revision=1,
            model=ModelService(name="stub-direct", base_url="http://127.0.0.1:9999"),
            search=SearchService(),
        ))
        self.wb.provider_settings = settings
        self.wb.meeting_ask = self._attach_ask(settings)
        self.wb.meeting_ask.sync_recipient()

    def _attach_ask(self, settings):
        from live.meeting_ask import MeetingAsk
        return MeetingAsk(self.wb, settings)

    def tearDown(self):
        self.tmp.cleanup()

    def _make_ended_meeting(self, utterances):
        meeting = self.wb.create(self.owner, NewMeeting(title="测试会议"))
        mid = meeting["id"]
        for idx, text in enumerate(utterances, 1):
            self.wb.audio(self.agent, mid, AudioEvent(
                meeting_id=mid, capture_epoch="e1", stream_id="system-e1", seq=idx,
                type="transcript.final", source="system", occurred_at="2026-12-02T01:00:00Z",
                segment_id=f"s{idx}", revision=1, audio_start_ms=idx * 1000,
                audio_end_ms=idx * 1000 + 800, text=text,
            ))
        self.wb.control(self.owner, mid, "end")
        with self.store.transaction() as db:
            m = self.store._get(db, "wb_meeting", mid)
            if m.get("summary"):
                m["summary"]["state"] = "local_only"
                self.store._put(db, "wb_meeting", mid, m)
        return mid

    def _enable_memory(self, mid):
        with self.store.transaction() as db:
            recipient = self.wb.meeting_ask._recipient(db)["recipient_id"]
        self.wb.business_memory.configure(self.owner, recipient, True)
        self.wb.business_memory.backfill(self.owner, recipient, [mid], allow_archive_sources=True)
        return recipient

    def _run_until_idle(self, model, max_steps=10):
        rt = WorkbenchRuntime(self.wb, model=model)
        self.wb.runtime = rt
        with patch.object(rt, "_recipient_for", return_value=self._recipient_id()):
            for _ in range(max_steps):
                work = self.wb.business_memory.claim(self.agent, self._recipient_id())
                if not work:
                    break
                rt._learn(self.agent, work, model)
        return rt

    def _recipient_id(self):
        with self.store.transaction() as db:
            return self.wb.meeting_ask._recipient(db)["recipient_id"]

    def test_direct_extract_single_call_publishes_cross_segment_decision_and_verification(self):
        mid = self._make_ended_meeting([
            "我们今天先讨论星桥网关的发布范围，初步打算仅对数字组织开放。",
            "另外聊一下测试进度，昨天跑了两轮冒烟。",
            "对了，补充一个前提：星桥网关只有适配测试通过后才允许上线，而且需要支持全量撤回。",
            "至于核验方法，我们定下来用200道真实问题做多模型对照，准确率达到95%才算通过，通过后再切流。",
        ])
        self._enable_memory(mid)
        model = StubDirectModel([{
            "entries": [
                {
                    "kind": "rule",
                    "subject": "星桥网关",
                    "key": "上线范围与前提",
                    "scope": "数字组织试点",
                    "text": "星桥网关仅对数字组织开放，且必须满足适配测试通过后才允许上线，同时支持全量撤回。",
                    "aliases": [],
                    "effective_on": None,
                    "confidence": "explicit",
                    "change": "new",
                    "evidence_ids": [1, 3],
                    "details": [],
                },
                {
                    "kind": "verification",
                    "subject": "星桥网关",
                    "key": "切流前核验方法",
                    "scope": "",
                    "text": "使用200道真实问题进行多模型对照核验，准确率达到95%才算通过，通过后再执行切流。",
                    "aliases": [],
                    "effective_on": None,
                    "confidence": "explicit",
                    "change": "new",
                    "evidence_ids": [4],
                    "details": [],
                },
            ]
        }])
        self._run_until_idle(model)

        self.assertEqual(len(model.calls), 1)
        self.assertEqual(model.calls[0]["memory_phase"], "review")
        view = self.wb.business_memory.settings(self.owner, self._recipient_id())
        self.assertEqual(len(view["entries"]), 2)
        kinds = {e["kind"] for e in view["entries"]}
        self.assertEqual(kinds, {"rule", "verification"})
        # Confirm scope_not_in_quotes did NOT block generalized scope "数字组织试点".
        rule_entry = next(e for e in view["entries"] if e["kind"] == "rule")
        self.assertEqual(rule_entry["scope"], "数字组织试点")
        self.assertEqual(len(rule_entry["sources"]), 2)

    def test_hard_guardrails_isolate_bad_entries_without_failing_good_entries(self):
        mid = self._make_ended_meeting([
            "星桥网关本次采用3万条高质量样本做微调训练。",
            "星桥网关测试账号密码统一设为Admin123456。",
            "上线流程先校验再归档。",
        ])
        self._enable_memory(mid)
        model = StubDirectModel([{
            "entries": [
                # Good entry
                {
                    "kind": "rule", "subject": "星桥网关", "key": "微调样本量",
                    "text": "星桥网关采用3万条高质量样本进行微调训练。",
                    "evidence_ids": [1],
                },
                # Bad numeric tampering (5 instead of 3)
                {
                    "kind": "rule", "subject": "星桥网关", "key": "错误样本量",
                    "text": "星桥网关采用5万条高质量样本进行微调训练。",
                    "evidence_ids": [1],
                },
                # Bad credential leak
                {
                    "kind": "rule", "subject": "星桥网关", "key": "测试密码",
                    "text": "星桥网关测试账号密码统一设为Admin123456。",
                    "evidence_ids": [2],
                },
                # Bad reversed order
                {
                    "kind": "rule", "subject": "星桥网关", "key": "上线顺序",
                    "text": "星桥网关上线流程先归档再校验。",
                    "evidence_ids": [3],
                },
            ]
        }])
        self._run_until_idle(model)

        view = self.wb.business_memory.settings(self.owner, self._recipient_id())
        self.assertEqual(len(view["entries"]), 1)
        self.assertEqual(view["entries"][0]["key"], "微调样本量")
        with self.store.transaction() as db:
            job = self.wb.business_memory._read(db, "wb_business_memory_job", f"{self.owner['project_id']}:{mid}")
        self.assertEqual(job["status"], "done")
        rejected = job["review_diagnostics"]["rejected"]
        self.assertEqual(rejected.get("quantity_mismatch"), 1)
        self.assertEqual(rejected.get("credential_instruction"), 1)
        self.assertEqual(rejected.get("semantic_conflict"), 1)

    def test_long_meeting_uses_chapter_map_reduce(self):
        # Force chapter mode with small patched thresholds.
        mid = self._make_ended_meeting([
            "第一章讨论：星桥网关初期目标打算做1万到3万条样本。",
            "第一章补充：先跑完基线评测再看增量。",
            "第二章讨论：最终拍板星桥网关按3万条顶格执行，不再用1万条方案。",
        ])
        self._enable_memory(mid)
        model = StubDirectModel([
            # Chapter 1 extract
            {"entries": [{"kind": "rule", "subject": "星桥网关", "key": "样本目标",
                          "text": "星桥网关初期目标为1万到3万条样本。", "evidence_ids": [1]}]},
            # Chapter 2 extract (before=[s1, s2], primary=[s3] -> id=3)
            {"entries": [{"kind": "rule", "subject": "星桥网关", "key": "样本目标",
                          "text": "星桥网关最终拍板按3万条顶格执行。", "evidence_ids": [3]}]},
            # Chapter reduce
            {"entries": [{"kind": "rule", "subject": "星桥网关", "key": "样本目标",
                          "text": "星桥网关最终拍板按3万条顶格执行，取代早期1万条方案。", "evidence_ids": [2]}]},
        ])
        with patch("live.business_memory.DIRECT_MEETING_CHARS", 65), \
             patch("live.business_memory.CHAPTER_CHARS", 55):
            self._run_until_idle(model)

        self.assertEqual([c["memory_phase"] for c in model.calls], ["collect", "collect", "review"])
        view = self.wb.business_memory.settings(self.owner, self._recipient_id())
        self.assertEqual(len(view["entries"]), 1)
        self.assertIn("3万条顶格", view["entries"][0]["text"])

    def test_outcome_unknown_marks_failed_and_does_not_auto_retry(self):
        mid = self._make_ended_meeting(["星桥网关决定仅对数字组织开放。"])
        self._enable_memory(mid)
        model = StubDirectModel([OutcomeUnknown()])
        self._run_until_idle(model)

        self.assertEqual(len(model.calls), 1)
        with self.store.transaction() as db:
            job = self.wb.business_memory._read(db, "wb_business_memory_job", f"{self.owner['project_id']}:{mid}")
        self.assertEqual(job["status"], "failed")
        self.assertEqual(job["error"], "outcome_unknown")
        self.assertEqual(job["review_pipeline"], REVIEW_PIPELINE)
        self.assertEqual(job["learning_revision"], QUALITY_REVISION)
        # Next claim does not auto-retry without explicit backfill.
        self.assertIsNone(self.wb.business_memory.claim(self.agent, self._recipient_id()))

    def test_chinese_numerals_and_equivalent_comparators_accepted_while_wrong_rejected(self):
        mid = self._make_ended_meeting([
            "星桥网关试点周期不超过三个月，目标规模达到三万条且浓度超过三十毫克每升时触发复测。",
        ])
        self._enable_memory(mid)
        model = StubDirectModel([{
            "entries": [
                {
                    "kind": "rule",
                    "subject": "星桥网关",
                    "key": "试点周期与阈值",
                    "text": "星桥网关试点周期≤3个月，目标规模3万条，浓度>30毫克每升触发复测。",
                    "aliases": [],
                    "scope": "",
                    "effective_on": None,
                    "confidence": "explicit",
                    "change": "new",
                    "evidence_ids": [1],
                    "details": [],
                },
                {
                    "kind": "rule",
                    "subject": "星桥网关",
                    "key": "错误阈值",
                    "text": "星桥网关试点周期≤6个月，浓度<30毫克每升触发复测。",
                    "aliases": [],
                    "scope": "",
                    "effective_on": None,
                    "confidence": "explicit",
                    "change": "new",
                    "evidence_ids": [1],
                    "details": [],
                },
            ],
        }])
        self._run_until_idle(model)
        view = self.wb.business_memory.settings(self.owner, self._recipient_id())
        self.assertEqual([e["key"] for e in view["entries"]], ["试点周期与阈值"])
        with self.store.transaction() as db:
            job = self.wb.business_memory._read(db, "wb_business_memory_job", f"{self.owner['project_id']}:{mid}")
        self.assertEqual(job["review_diagnostics"]["rejected"], {"quantity_mismatch": 1})

    def test_learn_future_without_learn_completed_skips_old_meetings_but_learns_new_ones(self):
        old_mid = self._make_ended_meeting(["星桥网关旧会议规则：旧规则。"])
        with self.store.transaction() as db:
            old_meeting = self.store._get(db, "wb_meeting", old_mid)
            old_meeting["ended_at"] = time.time() - 300
            self.wb._save(db, old_meeting)

        recipient = self._recipient_id()
        self.wb.business_memory.configure(self.owner, recipient, True, learn_completed=False, learn_future=True)

        # Old ended meeting is NOT automatically queued; its transcript_chars is reported for selection UI.
        view = self.wb.business_memory.settings(self.owner, recipient)
        old_row = next(row for row in view["sources"] if row["meeting_id"] == old_mid)
        self.assertEqual(old_row["status"], "not_started")
        self.assertGreater(old_row["transcript_chars"], 0)
        self.assertIsNone(self.wb.business_memory.claim(self.agent, recipient))

        # A meeting ended AFTER enabling memory IS automatically scheduled when learn_future=True.
        new_mid = self._make_ended_meeting(["星桥网关新会议规则：上线前完成冒烟检查。"])
        with self.store.transaction() as db:
            job = self.wb.business_memory._read(db, "wb_business_memory_job", f"{self.owner['project_id']}:{new_mid}")
        self.assertIsNotNone(job)
        self.assertEqual(job["status"], "queued")
        self.assertEqual(job["meeting_id"], new_mid)

    def test_recipient_switch_resets_learn_future_and_archive_sources_allowed(self):
        mid = self._make_ended_meeting(["星桥网关规则：按双周发布。"])
        rec_a = self._recipient_id()
        rec_b = "b" * 64
        self.wb.business_memory.configure(self.owner, rec_a, True, learn_completed=False,
                                          learn_future=True, allow_archive_sources=True)
        self.wb.business_memory.backfill(self.owner, rec_a, [mid], allow_archive_sources=True)

        view_a = self.wb.business_memory.settings(self.owner, rec_a)
        self.assertTrue(view_a["archive_sources_allowed"])
        # Viewing under a new recipient B must NOT inherit recipient A's archive consent.
        view_b = self.wb.business_memory.settings(self.owner, rec_b)
        self.assertFalse(view_b["archive_sources_allowed"])

        # Enabling for recipient B without learn_future must reset learn_future to False.
        self.wb.business_memory.configure(self.owner, rec_b, True)
        with self.store.transaction() as db:
            cfg = self.wb.business_memory._config(db, self.owner["project_id"])
        self.assertFalse(cfg.get("learn_future"))
        self.assertFalse(cfg.get("allow_archive_sources"))

    def test_enabling_learn_future_later_does_not_retroactively_schedule_gap_meeting(self):
        recipient = self._recipient_id()
        self.wb.business_memory.configure(self.owner, recipient, True, learn_completed=False, learn_future=False)
        gap_mid = self._make_ended_meeting(["星桥网关窗口期会议：未授权自动学习。"])
        with self.store.transaction() as db:
            gap_meeting = self.store._get(db, "wb_meeting", gap_mid)
            gap_meeting["ended_at"] = time.time() - 5
            self.wb._save(db, gap_meeting)

        # Later enable learn_future=True; enabled_since advances so gap_mid is not auto-authorized.
        self.wb.business_memory.configure(self.owner, recipient, True, learn_completed=False, learn_future=True)
        with self.store.transaction() as db:
            gap_meeting = self.store._get(db, "wb_meeting", gap_mid)
            self.wb.business_memory.schedule(db, gap_meeting)
            gap_job = self.wb.business_memory._read(db, "wb_business_memory_job", f"{self.owner['project_id']}:{gap_mid}")
        self.assertIsNone(gap_job)

    def test_chapter_recovery_and_gentle_pause_preserve_completed_chapters(self):
        mid = self._make_ended_meeting([
            "第一章：星桥网关首批只向数字组织开放审批。",
            "第一章补充：先跑完基线评测再看增量效果。",
            "第二章：星桥网关单批压测上限是3万条顶格。",
        ])
        recipient = self._enable_memory(mid)
        with patch("live.business_memory.DIRECT_MEETING_CHARS", 60), \
             patch("live.business_memory.CHAPTER_CHARS", 55):
            # Claim chapter 1, dispatch, and inspect _view phase/chapter fields.
            work1 = self.wb.business_memory.claim(self.agent, recipient)
            self.assertEqual(work1["phase"], "chapter_extract")
            self.wb.business_memory.check_work(self.agent, work1, recipient, dispatch=True)
            view1 = self.wb.business_memory.settings(self.owner, recipient)
            row1 = next(row for row in view1["sources"] if row["meeting_id"] == mid)
            self.assertEqual(row1["learning_phase"], "chapter_extract")
            self.assertEqual(row1["chapter_index"], 1)
            self.assertEqual(row1["chapter_total"], 2)

            # Gentle pause while chapter 1 is in-flight lets chapter 1 finish and stops before chapter 2.
            self.wb.business_memory.control_learning(self.owner, recipient, "pause")
            reviewed1 = {
                "entries": [{
                    "kind": "rule", "subject": "星桥网关", "key": "星桥网关开放范围",
                    "text": "星桥网关首批只向数字组织开放。",
                    "scope": "", "aliases": [], "effective_on": None,
                    "confidence": "explicit", "change": "new",
                    "evidence_ids": [1], "details": [],
                }]
            }
            from live.workbench_runtime import LearningQuote, direct_learning_entries
            ev1 = {1: LearningQuote(id=work1["segments"][0]["id"], quote=work1["segments"][0]["text"], offset=0)}
            parsed1 = direct_learning_entries(reviewed1, ev1)
            self.assertTrue(self.wb.business_memory.finish(self.agent, work1, recipient, reviewed=parsed1))
            paused_view = self.wb.business_memory.settings(self.owner, recipient)
            self.assertTrue(paused_view["learning_paused"])
            self.assertEqual(next(r for r in paused_view["sources"] if r["meeting_id"] == mid)["status"], "paused")
            self.assertIsNone(self.wb.business_memory.claim(self.agent, recipient))

            # Resume -> claims chapter 2 directly, then simulate app shutdown during chapter 2.
            self.wb.business_memory.control_learning(self.owner, recipient, "resume")
            work2 = self.wb.business_memory.claim(self.agent, recipient)
            self.assertEqual(work2["phase"], "chapter_extract")
            self.assertEqual(work2["chapter_index"], 1)
            self.wb.business_memory.check_work(self.agent, work2, recipient, dispatch=True)
            with self.store.transaction() as db:
                self.wb.business_memory.recover(db)
            after_recover = self.wb.business_memory.settings(self.owner, recipient)
            row_recovered = next(r for r in after_recover["sources"] if r["meeting_id"] == mid)
            self.assertEqual(row_recovered["status"], "failed")
            self.assertEqual(row_recovered["error"], "interrupted")
            self.assertEqual(row_recovered["chapter_index"], 2)
            self.assertEqual(row_recovered["chapter_total"], 2)

            # Global resume cannot replay an interrupted dispatch. Confirm the current
            # single-meeting scope, then chapter 2 + reduce run, never chapter 1.
            self.wb.business_memory.control_learning(self.owner, recipient, "resume")
            self.assertIsNone(self.wb.business_memory.claim(self.agent, recipient))
            scope = self.wb.business_memory.meeting_learning(self.owner, mid)
            self.assertEqual(scope["state"], "outcome_unknown")
            self.wb.business_memory.retry_meeting_learning(self.owner, mid, scope["retry_token"])
            model_rest = StubDirectModel([
                {
                    "entries": [{
                        "kind": "rule", "subject": "星桥网关", "key": "星桥网关压测上限",
                        "text": "星桥网关单批压测上限是3万条顶格。",
                        "scope": "", "aliases": [], "effective_on": None,
                        "confidence": "explicit", "change": "new",
                        "evidence_ids": [3], "details": [],
                    }]
                },
                {
                    "entries": [{
                        "kind": "rule", "subject": "星桥网关", "key": "星桥网关压测上限",
                        "text": "星桥网关单批压测上限是3万条顶格。",
                        "scope": "", "aliases": [], "effective_on": None,
                        "confidence": "explicit", "change": "new",
                        "evidence_ids": [2], "details": [],
                    }]
                },
            ])
            self._run_until_idle(model_rest)
            self.assertEqual([c["memory_phase"] for c in model_rest.calls], ["collect", "review"])
            final_view = self.wb.business_memory.settings(self.owner, recipient)
            self.assertEqual(len(final_view["entries"]), 1)
            self.assertIn("3万条顶格", final_view["entries"][0]["text"])

    def test_create_app_enables_v10_by_default_and_exposes_entries_to_ask_recall(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            with patch.dict("os.environ", {"ZSJH_WB_MEMORY_QUALITY_TRIAL": ""}, clear=False):
                os.environ.pop("ZSJH_WB_MEMORY_QUALITY_TRIAL", None)
                app_default = create_app(root / "default.sqlite", {"TESTING": True, "WORKBENCH_ROOT": root / "m1"})
                self.assertTrue(app_default.config["WORKBENCH_CAPABILITIES"]["memory_learning_quality_trial"])
            with patch.dict("os.environ", {"ZSJH_WB_MEMORY_QUALITY_TRIAL": "0"}, clear=False):
                app_off = create_app(root / "off.sqlite", {"TESTING": True, "WORKBENCH_ROOT": root / "m2"})
                self.assertFalse(app_off.config["WORKBENCH_CAPABILITIES"]["memory_learning_quality_trial"])

        # Published v10 entry (even with quality_only=True) is immediately visible to ask_recall under default app.
        mid = self._make_ended_meeting([
            "星桥网关正式切流前，核验标准为按同批次灰度日志核对异常率是否低于百分之一。",
        ])
        self._enable_memory(mid)
        model = StubDirectModel([{
            "entries": [{
                "kind": "verification",
                "subject": "星桥网关",
                "key": "切流异常率核验",
                "text": "星桥网关正式切流前，核验标准为按同批次灰度日志核对异常率是否低于百分之一。",
                "aliases": ["切流闸门"],
                "scope": "正式切流前",
                "evidence_ids": [1],
            }]
        }])
        self._run_until_idle(model)
        recipient = self._recipient_id()
        with self.store.transaction() as db:
            recalled = self.wb.business_memory.ask_recall(
                db, self.owner["project_id"], recipient, None, lambda m: m == mid, "星桥网关切流前怎么验收？"
            )
        self.assertIn(mid, recalled["anchors"])
        self.assertEqual(len(recalled["anchors"][mid]), 1)

    def test_legacy_rev3_job_upgrades_to_v10_on_recover_and_claim(self):
        mid = self._make_ended_meeting(["星桥网关旧任务恢复后必须切到直出管线。"])
        self._enable_memory(mid)
        recipient = self._recipient_id()
        key = f"{self.owner['project_id']}:{mid}"
        with self.store.transaction() as db:
            job = self.wb.business_memory._read(db, "wb_business_memory_job", key)
            job.pop("review_pipeline", None)
            job.update(learning_revision=3, status="running", dispatched=False, lease="stale-lease")
            self.store._put(db, "wb_business_memory_job", key, job)
            self.wb.business_memory.recover(db)
            upgraded = self.wb.business_memory._read(db, "wb_business_memory_job", key)
        self.assertEqual((upgraded["status"], upgraded["learning_revision"], upgraded["review_pipeline"]),
                         ("queued", QUALITY_REVISION, REVIEW_PIPELINE))
        claimed = self.wb.business_memory.claim(self.agent, recipient)
        self.assertEqual(claimed["phase"], "direct_extract")

    def test_long_meeting_passes_summary_hints_to_all_chapters(self):
        mid = self._make_ended_meeting([
            "第一章：星桥网关初期打算做1万条。",
            "第一章补充：先跑完基线再看后续。",
            "第二章：最终拍板星桥网关做3万条。",
        ])
        archive = {
            "version": "v-hints",
            "revisions_version": "r0",
            "summary_hints": [{"text": "星桥网关样本目标拍板为3万条"}],
            "manual_revisions": [],
            "verification_hints": [],
        }
        model = StubDirectModel([
            {"entries": [{"kind": "rule", "subject": "星桥网关", "key": "样本目标",
                          "text": "星桥网关初期目标为1万条。", "evidence_ids": [1]}]},
            {"entries": [{"kind": "rule", "subject": "星桥网关", "key": "样本目标",
                          "text": "星桥网关最终拍板做3万条。", "evidence_ids": [3]}]},
            {"entries": [{"kind": "rule", "subject": "星桥网关", "key": "样本目标",
                          "text": "星桥网关最终拍板做3万条。", "evidence_ids": [2]}]},
        ])
        with patch.object(self.wb, "memory_learning_sources", return_value=archive), \
             patch("live.business_memory.DIRECT_MEETING_CHARS", 45), \
             patch("live.business_memory.CHAPTER_CHARS", 35):
            self._enable_memory(mid)
            self._run_until_idle(model)
        collect_calls = [c for c in model.calls if c["memory_phase"] == "collect"]
        self.assertGreaterEqual(len(collect_calls), 2)
        for call in collect_calls:
            self.assertEqual(call["content"]["summary_hints"], ["星桥网关样本目标拍板为3万条"])

    def test_done_meeting_skips_relearn_on_ai_summary_only_update_but_relearns_on_manual_revision(self):
        mid = self._make_ended_meeting(["星桥网关默认使用同批灰度复核。"])
        archive = {
            "version": "v1",
            "revisions_version": "rev0",
            "summary_hints": [],
            "manual_revisions": [],
            "verification_hints": [],
        }
        model = StubDirectModel([{
            "entries": [{"kind": "rule", "subject": "星桥网关", "key": "灰度复核",
                          "text": "星桥网关默认使用同批灰度复核。", "evidence_ids": [1]}],
        }])
        key = f"{self.owner['project_id']}:{mid}"
        with patch.object(self.wb, "memory_learning_sources", return_value=archive):
            self._enable_memory(mid)
            self._run_until_idle(model)
            with self.store.transaction() as db:
                self.assertEqual(self.wb.business_memory._read(db, "wb_business_memory_job", key)["status"], "done")
            # AI summary arrives late without manual revisions -> must NOT re-queue done job.
            archive.update(version="v2-ai-summary", summary_hints=[{"text": "AI 纪要要点"}])
            with self.store.transaction() as db:
                self.wb.business_memory.refresh_learning_sources(db, self.wb._meeting(db, self.owner, mid))
                self.assertEqual(self.wb.business_memory._read(db, "wb_business_memory_job", key)["status"], "done")
            # Manual summary revision arrives -> MUST immediately re-queue for learning.
            archive.update(
                version="v3-manual-rev",
                revisions_version="rev1",
                manual_revisions=[{"anchor": "a1", "revision": 1, "text": "星桥网关改为双人复核。", "created_at": 1.0}],
            )
            with self.store.transaction() as db:
                self.wb.business_memory.refresh_learning_sources(db, self.wb._meeting(db, self.owner, mid))
                self.assertEqual(self.wb.business_memory._read(db, "wb_business_memory_job", key)["status"], "queued")

    def test_fresh_ended_meeting_is_claimed_ahead_of_historical_backfill_queue(self):
        old_mids = [
            self._make_ended_meeting([f"旧会议{i}：星桥网关历史规则{i}按双人核对执行。"])
            for i in range(3)
        ]
        # Enable learn_completed so _scan_history_page backfills the 3 older ended meetings.
        recipient = self._recipient_id()
        self.wb.business_memory.configure(self.owner, recipient, True)
        with self.store.transaction() as db:
            cfg = self.wb.business_memory._config(db, self.owner["project_id"])
            cfg.update(learn_completed=True, learn_future=True, scan_after="")
            self.wb.business_memory.store._put(db, "wb_business_memory_settings", self.owner["project_id"], cfg)
            self.wb.business_memory._scan_history_page(db, self.owner["project_id"], cfg)
            # Age backfill jobs and make them immediately claimable.
            for idx, mid in enumerate(old_mids):
                k = f"{self.owner['project_id']}:{mid}"
                job = self.wb.business_memory._read(db, "wb_business_memory_job", k)
                self.assertTrue(job.get("backfill"))
                job.update(created_at=1000.0 + idx, after=0.0)
                self.wb.business_memory.store._put(db, "wb_business_memory_job", k, job)

        # Now a brand-new live meeting ends after the historical backfill was queued.
        fresh_mid = self._make_ended_meeting(["星桥网关新会决定：灰度发布前必须核对接口契约。"])
        fresh_key = f"{self.owner['project_id']}:{fresh_mid}"
        with self.store.transaction() as db:
            job = self.wb.business_memory._read(db, "wb_business_memory_job", fresh_key)
            self.assertFalse(job.get("backfill"))
            job.update(created_at=2000.0, after=0.0)
            self.wb.business_memory.store._put(db, "wb_business_memory_job", fresh_key, job)

        claimed_first = self.wb.business_memory.claim(self.agent, recipient)
        self.assertIsNotNone(claimed_first)
        self.assertEqual(claimed_first["meeting_id"], fresh_mid)

    def test_direct_mode_rejects_overgeneralized_scope_tentative_hypothesis_and_ephemeral_todo(self):
        mid = self._make_ended_meeting([
            "本轮委托方要求星桥微调语料用更大参数底座生成。",
            "假设自动化脚本回放效果等同真实坐席使用。",
            "北辰代理本周内给出桌面操控试用结论。",
            "林工培训核验标准：需同时检查能否听懂、能否外讲并邮件反馈。",
        ])
        self._enable_memory(mid)
        model = StubDirectModel([{
            "entries": [
                # 1) Drops "本轮" and elevates to universal "必须" without scope -> rejected
                {
                    "kind": "rule", "subject": "星桥微调", "key": "语料底座",
                    "text": "星桥微调语料必须使用更大参数底座生成。",
                    "scope": "", "confidence": "explicit", "evidence_ids": [1],
                },
                # 2) Unverified hypothesis marked explicit -> rejected
                {
                    "kind": "rule", "subject": "自动化脚本回放", "key": "测试等效性",
                    "text": "自动化脚本回放效果等同真实坐席使用。",
                    "scope": "", "confidence": "explicit", "evidence_ids": [2],
                },
                # 3) Relative-deadline one-off todo -> rejected
                {
                    "kind": "rule", "subject": "北辰代理", "key": "试用排期",
                    "text": "北辰代理本周内给出桌面操控试用结论。",
                    "scope": "", "confidence": "explicit", "evidence_ids": [3],
                },
                # 4) Legitimate scoped verification standard -> accepted
                {
                    "kind": "verification", "subject": "林工培训", "key": "培训核验标准",
                    "text": "林工培训核验需同时检查能否听懂、能否外讲并邮件反馈。",
                    "scope": "", "confidence": "explicit", "evidence_ids": [4],
                },
            ]
        }])
        self._run_until_idle(model)
        view = self.wb.business_memory.settings(self.owner, self._recipient_id())
        self.assertEqual([e["key"] for e in view["entries"]], ["培训核验标准"])
        with self.store.transaction() as db:
            job = self.wb.business_memory._read(db, "wb_business_memory_job", f"{self.owner['project_id']}:{mid}")
        rejected = job["review_diagnostics"]["rejected"]
        self.assertEqual(rejected.get("semantic_conflict"), 2)
        self.assertEqual(rejected.get("ephemeral_todo"), 1)


if __name__ == "__main__":
    unittest.main()
