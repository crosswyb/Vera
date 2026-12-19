"""Synthetic regression tests for V4 batch 1-2 replay audit findings.

Covers:
1. Dirty frozen BACKEND_REVISION marking in build_workbench_backend.sh & _backend_revision().
2. ResearchDraft validation & correction resilience:
   - analysis/items fields never downgraded to unknown_field in issues_for()
   - valid claim_indices > 3 bounded safely without failing valid answers
   - AnswerPoint.evidence_links emits specific PydanticCustomError codes and clear correction hints
3. Summary attempt diagnostics record request_phase (extract/review/overview) and is_correction.
4. Per-stage model usage accounting in model-usage.sqlite3 + tightened triage bypass guard.
5. Explicit opt-in owner term correction for current meeting summary without mutating raw
   transcript, audio, or global memory.
"""

import json
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from pydantic import ValidationError

from live.meeting_archive import MAX_SUMMARY_TERM_CORRECTIONS, _backend_revision, _bounded_term_diff_pair
from live.model_budget import ModelBudget
from live.output_validation import OutputValidationError, failure_message, issues_for
from live.provider_settings import ModelService, SettingsUpdate
from live.store import LiveError
from live.workbench_contracts import (
    AnswerPoint,
    Decisions,
    EditQuestion,
    MeetingPermissions,
    NewMeeting,
    NewQuestion,
    QuestionAction,
    ResearchDraft,
    TranscriptCorrection,
    Utterance,
)
from live.workbench_runtime import TextModel, WorkbenchRuntime
from tests.workbench_search_fixture import create_app


SYNTHETIC_SECRET = "sk-synthetic-replay-fix-0001"


class _JsonHttpResponse:
    status_code = 200
    headers = {}

    def __init__(self, body_obj, *, prompt_tokens=100, completion_tokens=40):
        self._payload = json.dumps(body_obj, ensure_ascii=False)
        self._usage = {
            "prompt_tokens": prompt_tokens,
            "completion_tokens": completion_tokens,
            "total_tokens": prompt_tokens + completion_tokens,
        }

    def __enter__(self):
        return self

    def __exit__(self, *_):
        return False

    def iter_content(self, _chunk_size):
        yield json.dumps({
            "choices": [{"message": {"content": self._payload}, "finish_reason": "stop"}],
            "usage": self._usage,
        }).encode("utf-8")


class V4ReplayAuditFixTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.app = create_app(
            self.root / "state.sqlite3",
            {
                "TESTING": True,
                "WORKBENCH_ROOT": self.root / "meetings",
                "WORKBENCH_SETTINGS_PATH": self.root / "provider-settings.json",
                "WORKBENCH_CAPABILITIES": {
                    "audio_enabled": True,
                    "model_enabled": True,
                    "search_enabled": True,
                    "debounce_seconds": 0,
                    "detection_triage": True,
                },
            },
        )
        self.wb = self.app.extensions["workbench"]
        self.settings = self.app.extensions["workbench_settings"]
        self.client = self.app.test_client()
        seeded = self.wb.store.seed(title="合成复测项目", fixture=True)
        self.owner, self.member, _, self.agent = [
            self.wb.store.authenticate(m["token"]) for m in seeded["members"]
        ]
        self.owner_headers = {"Authorization": "Bearer " + seeded["members"][0]["token"]}

    def _configure_model(self):
        current = self.settings.current
        update = SettingsUpdate.model_validate({
            "revision": current.revision,
            "model": {
                "enabled": True,
                "provider": "openai_compatible",
                "base_url": "https://loopback-replay.invalid/v1",
                "name": "synthetic-flash",
                "api_key": SYNTHETIC_SECRET,
            },
            "search": {
                "enabled": False,
                "provider": "tavily",
                "base_url": "https://search-synthetic.invalid",
                "use_model_key": False,
                "api_key": "",
            },
        })
        resp = self.client.put("/live/v2/settings", headers=self.owner_headers, json=update.model_dump())
        self.assertEqual(resp.status_code, 200, resp.json)
        return self.wb.meeting_ask.current_recipient()

    def _meeting_events(self, mid: str, event_type: str | None = None):
        with self.wb.store.read_transaction() as db:
            rows = db.execute("SELECT data FROM events WHERE meeting=? ORDER BY seq ASC", (mid,)).fetchall()
        events = [json.loads(r[0]) for r in rows]
        return [e for e in events if e.get("type") == event_type] if event_type else events

    def test_dirty_frozen_backend_revision_is_preserved_and_malformed_rejected(self):
        bundle = self.root / "bundle"
        bundle.mkdir(mode=0o700)
        dirty_rev = ("d" * 40) + "-dirty"
        (bundle / "BACKEND_REVISION").write_text(dirty_rev + "\n", encoding="utf-8")
        self.assertEqual(_backend_revision(frozen=True, bundle_root=bundle), dirty_rev)

        (bundle / "BACKEND_REVISION").write_text("not-a-valid-sha-dirty\n", encoding="utf-8")
        self.assertEqual(_backend_revision(frozen=True, bundle_root=bundle), "未知")

        script = (Path(__file__).resolve().parents[1] / "tools" / "build_workbench_backend.sh").read_text(encoding="utf-8")
        self.assertIn("status --porcelain", script)
        self.assertIn("-dirty", script)

    def test_research_draft_bounds_valid_claim_indices_and_reports_exact_analysis_field_and_custom_codes(self):
        # 1. Genuine validation error inside analysis.items never becomes unknown_field
        with self.assertRaises(ValidationError) as ctx:
            ResearchDraft.model_validate({
                "brief": {
                    "short_answer": "合成短答。",
                    "key_points": [{"text": "无佐证的事实主张。", "kind": "fact", "claim_indices": []}],
                    "caveat": "仅合成样例。",
                },
                "answer": "完整合成分析。",
                "claims": [],
                "analysis": [{"layout": "points", "items": [
                    {"text": "第一条", "claim_indices": [1]},
                    {"text": "第二条", "claim_indices": [1, 2, 3, 4]},
                ]}],
                "uncertainty": [],
                "evidence_status": "insufficient",
            })
        issues = issues_for(ctx.exception)
        fields = {item["field"] for item in issues}
        codes = {item["code"] for item in issues}
        self.assertIn("analysis.0.items.1.claim_indices", fields)
        self.assertNotIn("unknown_field.0.unknown_field.1.claim_indices", fields)
        self.assertIn("factual_point_requires_claims", codes)
        msg = failure_message({"stage": "synthesizing", "issues": issues, "correction_attempts": 1})
        self.assertIn("完整分析", msg)
        self.assertIn("必须关联有效佐证编号", msg)

        # Duplicate claim indices emit invalid_claim_indices, never bare value_error
        with self.assertRaises(ValidationError) as dup_ctx:
            AnswerPoint.model_validate({"text": "重复佐证", "kind": "fact", "claim_indices": [1, 1]})
        self.assertEqual(issues_for(dup_ctx.exception)[0]["code"], "invalid_claim_indices")

        # 2. TextModel.answer normalizes >3 valid distinct claim_indices on attempt 0 without failing
        sources = [
            {"id": f"source-{i}", "title": f"合成来源{i}", "url": f"https://example.invalid/{i}",
             "read_status": "read", "text": f"合成技术文档第{i}条原始说明内容，用于核验传统识别流程。"}
            for i in range(1, 5)
        ]
        model = TextModel(ModelBudget(self.root / "u1.sqlite3", limit="unlimited"), ModelService(api_key="k"))
        call_count = 0

        def fake_call_four_refs(_system, content, **_kw):
            nonlocal call_count
            call_count += 1
            opts = content["quote_options"]
            return {
                "brief": {
                    "short_answer": "传统识别方案主要分为特征提取、分类器与后处理三类路径。",
                    "key_points": [
                        {"text": "主流路径包含局部特征描述子与轻量级分类器。", "kind": "fact", "claim_indices": [1, 2, 3, 4]},
                    ],
                    "caveat": "具体精度取决于采集环境。",
                },
                "answer": "传统方法在受限算力下可通过手工特征与浅层模型完成识别。",
                "claims": [
                    {"text": f"来源{i}说明了方案第{i}部分。", "source_id": opts[i - 1]["source_id"], "quote_id": opts[i - 1]["id"]}
                    for i in range(1, 5)
                ],
                "analysis": [{
                    "layout": "points",
                    "items": [
                        {"text": "第一步提取特征", "claim_indices": [1, 2]},
                        {"text": "综合四条依据汇总", "claim_indices": [1, 2, 3, 4]},
                    ],
                }],
                "uncertainty": [],
                "evidence_status": "supported",
            }

        model.call = fake_call_four_refs
        try:
            ans = model.answer({"id": "m1", "title": "合成会", "state": "active"},
                               {"title": "传统识别主流实现方式", "public_query": "传统识别 方案"}, sources)
        finally:
            model.close()
        self.assertEqual(call_count, 1)
        self.assertEqual(ans["brief"]["key_points"][0]["claim_indices"], [1, 2, 3])
        self.assertEqual(ans["analysis"][0]["items"][1]["claim_indices"], [1, 2, 3])

        # 3. Missing claims on a fact key_point sends explicit factual_point_requires_claims feedback and recovers on retry
        model2 = TextModel(ModelBudget(self.root / "u2.sqlite3", limit="unlimited"), ModelService(api_key="k"))
        seen_feedback = []

        def fake_call_fact_retry(_system, content, **_kw):
            opts = content["quote_options"]
            if "validation_feedback" not in content:
                return {
                    "brief": {
                        "short_answer": "两款模型在参数与推理优化上存在差异。",
                        "key_points": [
                            {"text": "模型甲定位轻量推理。", "kind": "fact", "claim_indices": [1]},
                            {"text": "模型乙用于长上下文。", "kind": "source_claim", "claim_indices": [2]},
                            {"text": "未找到公开评测基准。", "kind": "fact", "claim_indices": []},
                        ],
                        "caveat": "仅覆盖已读取资料。",
                    },
                    "answer": "已核对两份来源，公开评测数据仍有缺口。",
                    "claims": [
                        {"text": "来源1说明模型甲。", "source_id": opts[0]["source_id"], "quote_id": opts[0]["id"]},
                        {"text": "来源2说明模型乙。", "source_id": opts[1]["source_id"], "quote_id": opts[1]["id"]},
                    ],
                    "uncertainty": ["缺少公开评测基准"],
                    "evidence_status": "mixed",
                }
            seen_feedback.append((content["validation_feedback"], content["correction_instruction"]))
            return {
                "brief": {
                    "short_answer": "两款模型在参数与推理优化上存在差异。",
                    "key_points": [
                        {"text": "模型甲定位轻量推理。", "kind": "fact", "claim_indices": [1]},
                        {"text": "模型乙用于长上下文。", "kind": "source_claim", "claim_indices": [2]},
                        {"text": "未找到公开评测基准。", "kind": "explanation", "claim_indices": []},
                    ],
                    "caveat": "仅覆盖已读取资料。",
                },
                "answer": "已核对两份来源，公开评测数据仍有缺口。",
                "claims": [
                    {"text": "来源1说明模型甲。", "source_id": opts[0]["source_id"], "quote_id": opts[0]["id"]},
                    {"text": "来源2说明模型乙。", "source_id": opts[1]["source_id"], "quote_id": opts[1]["id"]},
                ],
                "uncertainty": ["缺少公开评测基准"],
                "evidence_status": "mixed",
            }

        model2.call = fake_call_fact_retry
        try:
            ans2 = model2.answer({"id": "m1", "title": "合成会", "state": "active"},
                                 {"title": "模型甲与模型乙差异", "public_query": "模型甲 模型乙 差异"}, sources)
        finally:
            model2.close()
        self.assertEqual(len(seen_feedback), 1)
        self.assertEqual(seen_feedback[0][0][0]["code"], "factual_point_requires_claims")
        self.assertIn("fact 或 source_claim 时 claim_indices 不可为空", seen_feedback[0][1])
        self.assertEqual(ans2["brief"]["key_points"][2]["kind"], "explanation")

    def test_summary_attempt_records_phase_and_correction_and_usage_ledger_records_stages(self):
        rec = self._configure_model()
        m = self.wb.create(
            self.owner,
            NewMeeting(
                title="合成阶段统计会",
                data_scope="real",
                permissions=MeetingPermissions(model=True, model_recipient=rec["recipient_id"], search=False),
            ),
            require_recipient=True,
        )
        mid = m["id"]
        self.wb.utterance(self.owner, mid, Utterance(segment_id="s1", text="本次评审决定先在青岚试点运行两周，周五提交验收清单。"))
        self.wb.control(self.owner, mid, "end")
        work = self.wb.summary_work(self.agent)
        self.assertIsNotNone(work)

        budget_path = self.root / "model-usage-stages.sqlite3"
        budget = ModelBudget(budget_path, limit="unlimited")
        model = TextModel(budget, self.settings.current.model)
        runtime = WorkbenchRuntime(self.wb, model=model)

        valid_draft = {
            "overview": "本次合成评审明确了青岚试点运行两周的安排，确定周五提交验收清单，未决项留待试点结束后复核。",
            "topics": [{"text": "讨论青岚试点运行周期与验收安排。", "evidence_ids": [1]}],
            "decisions": [{"text": "先在青岚试点运行两周。", "evidence_ids": [1]}],
            "actions": [{"text": "周五提交验收清单。", "evidence_ids": [1]}],
            "open_questions": [],
        }
        # Request 1 (extract): valid; Request 2 (review): invalid evidence_id=99 -> triggers correction; Request 3 (review correction): valid
        responses = [
            _JsonHttpResponse(valid_draft, prompt_tokens=1200, completion_tokens=300),
            _JsonHttpResponse({**valid_draft, "topics": [{"text": "坏引用", "evidence_ids": [99]}]}, prompt_tokens=900, completion_tokens=280),
            _JsonHttpResponse(valid_draft, prompt_tokens=1300, completion_tokens=310),
        ]
        try:
            with patch("requests.Session.send", side_effect=responses):
                runtime._summarize(self.agent, work, model)
        finally:
            runtime.close()
            model.close()

        attempts = [
            ev["payload"] for ev in self._meeting_events(mid, "summary.attempt")
            if ev["payload"].get("stage") == "request" and ev["payload"].get("dispatch") == "unknown"
        ]
        self.assertEqual(
            [(a["request_no"], a.get("request_phase"), a.get("is_correction")) for a in attempts],
            [
                (1, "extract", False),
                (2, "review", False),
                (3, "review", True),
            ],
        )

        with sqlite3.connect(budget_path) as db:
            rows = [json.loads(r[0]) for r in db.execute("SELECT usage FROM requests ORDER BY id ASC")]
        self.assertEqual(len(rows), 3)
        self.assertEqual([(r["stage"], r["correction"]) for r in rows], [
            ("summary_extract", False),
            ("summary_review", False),
            ("summary_review", True),
        ])
        for row in rows:
            self.assertIsInstance(row["elapsed_ms"], int)
            self.assertGreaterEqual(row["elapsed_ms"], 0)
            self.assertNotIn("青岚", json.dumps(row, ensure_ascii=False))
            self.assertNotIn(SYNTHETIC_SECRET, json.dumps(row, ensure_ascii=False))

    def test_triage_bypass_does_not_skip_triage_on_conversational_question_mark(self):
        budget_path = self.root / "triage-usage.sqlite3"
        budget = ModelBudget(budget_path, limit="unlimited")
        model = TextModel(budget, ModelService(provider="openai_compatible", base_url="https://loopback.invalid/v1", api_key="k"))
        try:
            # Conversational filler with '?' must go to cheap Stage-A triage, NOT bypass to full decisions
            with patch("requests.Session.send", return_value=_JsonHttpResponse(
                {"has_signal": False, "has_in_meeting_answer": False, "candidate_quote_ids": []},
                prompt_tokens=420, completion_tokens=22,
            )) as send:
                res = model.triage_detection({
                    "meeting": {"id": "m1", "coordinator_cursor": 1, "rolling_state": {"active_topic": "周会同步"}},
                    "cursor": 2,
                    "segments": [
                        {"id": "s1", "event_seq": 1, "is_new": False, "text": "这个进度大家看过了。"},
                        {"id": "s2", "event_seq": 2, "is_new": True, "text": "对吧？那下周再碰一下行吗？"},
                    ],
                    "questions": [],
                })
            self.assertFalse(res.has_signal)
            self.assertEqual(send.call_count, 1)

            with sqlite3.connect(budget_path) as db:
                row = json.loads(db.execute("SELECT usage FROM requests ORDER BY id DESC LIMIT 1").fetchone()[0])
            self.assertEqual(row["stage"], "triage")
            self.assertFalse(row["correction"])

            # High-signal research/standard/model utterances still bypass directly without calling triage
            with patch("requests.Session.send", side_effect=AssertionError("high-signal batch should bypass triage")):
                res_std = model.triage_detection({
                    "meeting": {"id": "m1", "coordinator_cursor": 2, "rolling_state": {}},
                    "cursor": 3,
                    "segments": [{"id": "s3", "event_seq": 3, "is_new": True, "text": "国标对评测框架有什么要求？"}],
                    "questions": [],
                })
                res_cmp = model.triage_detection({
                    "meeting": {"id": "m1", "coordinator_cursor": 3, "rolling_state": {}},
                    "cursor": 4,
                    "segments": [{"id": "s4", "event_seq": 4, "is_new": True, "text": "对比一下 Qwen 和 DeepSeek 的差异"}],
                    "questions": [],
                })
            self.assertTrue(res_std.has_signal)
            self.assertTrue(res_cmp.has_signal)
        finally:
            model.close()

    def test_opt_in_owner_term_correction_flows_to_summary_without_mutating_transcript_or_global_memory(self):
        rec = self._configure_model()
        m = self.wb.create(
            self.owner,
            NewMeeting(
                title="合成术语核对会",
                data_scope="real",
                permissions=MeetingPermissions(model=True, model_recipient=rec["recipient_id"], search=False),
            ),
            require_recipient=True,
        )
        mid = m["id"]
        original_utterance = "向量库选型这边，用清蓝的向量库还是我们自建方案？"
        self.wb.utterance(self.owner, mid, Utterance(segment_id="s1", text=original_utterance))
        c_work = self.wb.coordinator_work(self.agent, lane="realtime")
        seg1 = c_work["segments"][-1]
        self.wb.commit_decisions(self.agent, c_work, Decisions(actions=[{
            "kind": "create_question",
            "title": "向量库选型：清蓝向量库与自建方案对比",
            "evidence_need": "mixed",
            "public_query": "向量库 托管 自建 对比",
            "source_refs": [{"segment_id": seg1["id"], "revision": seg1["revision"]}],
            "grounding_quote": original_utterance,
        }]))
        q = self.wb.snapshot(self.owner, mid)["questions"][0]

        # 1. Edit WITHOUT apply_terms_to_summary -> must NOT silently inject into summary
        edited_default = self.wb.edit(self.owner, q["id"], EditQuestion(
            expected_version=q["version"],
            title="向量库选型：青岚向量库与自建方案对比",
            public_query="青岚向量库 自建 对比",
            apply_terms_to_summary=False,
        ))
        self.assertIsNone(edited_default.get("summary_term_correction"))

        # 2. Edit WITH apply_terms_to_summary=True -> stored on question, owner-only in snapshot,
        #    raw transcript & business_memory untouched!
        edited_confirmed = self.wb.edit(self.owner, q["id"], EditQuestion(
            expected_version=edited_default["version"],
            title="向量库选型：青岚向量库与自建方案对比",
            public_query="青岚向量库 自建 对比",
            apply_terms_to_summary=True,
        ))
        corr = edited_confirmed.get("summary_term_correction")
        self.assertIsNotNone(corr)
        self.assertTrue(corr["enabled"])
        self.assertEqual(corr["from_title"], "向量库选型：清蓝向量库与自建方案对比")
        self.assertEqual(corr["confirmed_title"], "向量库选型：青岚向量库与自建方案对比")

        owner_snap = self.wb.snapshot(self.owner, mid)
        member_snap = self.wb.snapshot(self.member, mid)
        self.assertEqual(owner_snap["segments"][0]["text"], original_utterance)
        self.assertTrue(owner_snap["questions"][0]["summary_term_correction"]["enabled"])
        self.assertNotIn("summary_term_correction", member_snap["questions"][0])
        with self.wb.store.read_transaction() as db:
            mem_rows = db.execute("SELECT COUNT(*) FROM records WHERE kind='wb_business_memory_entry'").fetchone()[0]
        self.assertEqual(mem_rows, 0)

        # 3. End meeting -> summary_work carries owner_term_corrections even though question was edited (evidence_need=None)
        self.wb.control(self.owner, mid, "end")
        sum_work = self.wb.summary_work(self.agent)
        self.assertEqual(len(sum_work["owner_term_corrections"]), 1)
        self.assertEqual(sum_work["owner_term_corrections"][0]["original_title"], "向量库选型：清蓝向量库与自建方案对比")
        self.assertEqual(sum_work["owner_term_corrections"][0]["confirmed_title"], "向量库选型：青岚向量库与自建方案对比")

        # 4. TextModel.summarize sends owner_term_corrections in both extract and review calls
        seen_contents = []

        def fake_call(_sys, content, **_kw):
            seen_contents.append(content)
            return {
                "overview": "本次讨论明确需要比较青岚向量库与自建方案的选型边界，具体结论尚待后续验证。",
                "topics": [{"text": "讨论青岚向量库与自建方案的选型对比。", "evidence_ids": [1]}],
                "decisions": [],
                "actions": [],
                "open_questions": [{"text": "青岚向量库与自建方案路线尚未确定。", "evidence_ids": [1]}],
            }

        model = TextModel(None)
        model.call = fake_call
        result = model.summarize(sum_work)
        self.assertEqual(len(seen_contents), 2)
        for payload in seen_contents:
            self.assertEqual(payload["owner_term_corrections"], [{
                "original_title": "向量库选型：清蓝向量库与自建方案对比",
                "confirmed_title": "向量库选型：青岚向量库与自建方案对比",
            }])

        # 5. finish_summary preserves traceable term_corrections on summary record for owner ONLY,
        #    never leaking titles into summary.attempt or non-owner read endpoints (snapshot, home, control).
        self.wb.finish_summary(self.agent, sum_work, result=result)
        ended_snap = self.wb.snapshot(self.owner, mid)
        ended_member_snap = self.wb.snapshot(self.member, mid)
        member_home = self.wb.home(self.member)
        member_home_meeting = next(item for item in member_home["meetings"] if item["id"] == mid)
        member_ctrl = self.wb.control(self.member, mid, "pause_research")
        self.assertEqual(len(ended_snap["meeting"]["summary"]["term_corrections"]), 1)
        self.assertNotIn("term_corrections", ended_member_snap["meeting"]["summary"])
        self.assertNotIn("summary_term_correction", ended_member_snap["questions"][0])
        self.assertNotIn("term_corrections", member_home_meeting["summary"])
        self.assertNotIn("term_corrections", member_ctrl["summary"])
        self.assertEqual(ended_snap["segments"][0]["text"], original_utterance)
        for ev in self._meeting_events(mid, "summary.attempt"):
            self.assertNotIn("青岚向量库", json.dumps(ev, ensure_ascii=False))

        # Reopen after recover(): owner still sees term_corrections, member still cannot
        self.wb.recover()
        self.assertEqual(len(self.wb.snapshot(self.owner, mid)["meeting"]["summary"]["term_corrections"]), 1)
        self.assertNotIn("term_corrections", self.wb.snapshot(self.member, mid)["meeting"]["summary"])

        # Non-owner member cannot enable apply_terms_to_summary
        with self.assertRaises(LiveError) as member_err:
            self.wb.edit(self.member, q["id"], EditQuestion(
                expected_version=edited_confirmed["version"],
                title="向量库选型：成员越权改名",
                public_query="向量库 对比",
                apply_terms_to_summary=True,
            ))
        self.assertEqual(member_err.exception.status, 403)
        self.assertEqual(member_err.exception.details.get("write_status"), "not_applied")

        # 6. Revoking opt-in removes owner_term_corrections; editing source transcript invalidates stale term corrections
        revoked = self.wb.edit(self.owner, q["id"], EditQuestion(
            expected_version=edited_confirmed["version"],
            title="向量库选型：青岚向量库与自建方案对比",
            public_query="青岚向量库 自建 对比",
            apply_terms_to_summary=False,
        ))
        self.assertIsNone(revoked.get("summary_term_correction"))
        self.wb.retry_summary(self.owner, mid, regenerate=True)
        sum_work_revoked = self.wb.summary_work(self.agent)
        self.assertEqual(sum_work_revoked["owner_term_corrections"], [])
        self.wb.finish_summary(self.agent, sum_work_revoked, result=result)
        self.assertNotIn("term_corrections", self.wb.snapshot(self.owner, mid)["meeting"]["summary"])
        self.assertNotIn("term_corrections", self.wb.snapshot(self.member, mid)["meeting"]["summary"])

        # Re-enable, then edit the underlying transcript segment -> term correction must drop as stale
        re_enabled = self.wb.edit(self.owner, q["id"], EditQuestion(
            expected_version=revoked["version"],
            title="向量库选型：青岚向量库与自建方案对比",
            public_query="青岚向量库 自建 对比",
            apply_terms_to_summary=True,
        ))
        self.assertTrue(re_enabled["summary_term_correction"]["enabled"])
        self.wb.correct_transcript(self.owner, mid, seg1["id"], TranscriptCorrection(
            expected_revision=seg1["revision"],
            text="向量库选型这边，用青岚向量库还是我们自建方案？",
        ))
        with self.wb.store.read_transaction() as db:
            m_latest = self.wb.store._get(db, "wb_meeting", mid)
            segs_latest = self.wb._final_utterances(db, m_latest)
            hints = self.wb._summary_card_hints(db, m_latest, segs_latest)
        self.assertEqual(hints["owner_term_corrections"], [])

    def test_mid_generation_term_correction_changes_invalidate_running_summary_across_all_transitions(self):
        rec = self._configure_model()
        m = self.wb.create(
            self.owner,
            NewMeeting(
                title="合成纪要失效核验会",
                data_scope="real",
                permissions=MeetingPermissions(model=True, model_recipient=rec["recipient_id"], search=False),
            ),
            require_recipient=True,
        )
        mid = m["id"]
        u1 = "讨论清蓝引擎与自建方案的部署边界。"
        u2 = "确认白榆三点五模型在本周完成评测。"
        self.wb.utterance(self.owner, mid, Utterance(segment_id="s1", text=u1))
        self.wb.utterance(self.owner, mid, Utterance(segment_id="s2", text=u2))
        c_work = self.wb.coordinator_work(self.agent, lane="realtime")
        seg1, seg2 = c_work["segments"][-2], c_work["segments"][-1]
        self.wb.commit_decisions(self.agent, c_work, Decisions(actions=[
            {
                "kind": "create_question",
                "title": "清蓝引擎与自建方案对比",
                "evidence_need": "mixed",
                "public_query": "向量引擎 对比",
                "source_refs": [{"segment_id": seg1["id"], "revision": seg1["revision"]}],
                "grounding_quote": u1,
            },
            {
                "kind": "create_question",
                "title": "白榆三点五模型评测口径",
                "evidence_need": "mixed",
                "public_query": "模型 评测 口径",
                "source_refs": [{"segment_id": seg2["id"], "revision": seg2["revision"]}],
                "grounding_quote": u2,
            },
        ]))
        q1, q2 = self.wb.snapshot(self.owner, mid)["questions"]
        self.wb.control(self.owner, mid, "end")

        valid_summary = {
            "overview": "本次讨论明确了清蓝引擎与白榆模型评测相关事项，具体方案待后续验证确认。",
            "topics": [{"text": "讨论引擎选型与模型评测。", "source_refs": [{"segment_id": seg1["id"], "revision": seg1["revision"], "quote": u1}]}],
            "decisions": [],
            "actions": [],
            "open_questions": [],
        }

        # Seed an initial completed summary so we can verify stale regeneration preserves prior draft
        initial_work = self.wb.summary_work(self.agent)
        self.assertEqual(initial_work["owner_term_corrections"], [])
        self.wb.finish_summary(self.agent, initial_work, result=valid_summary)
        prior_hash = self.wb.snapshot(self.owner, mid)["meeting"]["summary"]["visible_hash"]

        # Transition 1: 0 -> 1 (enable term correction on q1 while summary is running with [])
        self.wb.retry_summary(self.owner, mid, regenerate=True)
        work_0 = self.wb.summary_work(self.agent)
        self.assertEqual(work_0["owner_term_corrections"], [])
        q1 = self.wb.edit(self.owner, q1["id"], EditQuestion(
            expected_version=q1["version"],
            title="青岚引擎与自建方案对比",
            public_query="青岚引擎 对比",
            apply_terms_to_summary=True,
        ))
        with self.assertRaises(LiveError) as chk_err:
            self.wb.check_summary_work(self.agent, work_0, dispatch="unknown")
        self.assertEqual(chk_err.exception.details.get("code"), "summary_reference_changed")
        self.wb.finish_summary(self.agent, work_0, result=valid_summary)
        snap_after_0_to_1 = self.wb.snapshot(self.owner, mid)
        self.assertEqual(snap_after_0_to_1["meeting"]["summary"]["state"], "failed")
        self.assertEqual(snap_after_0_to_1["meeting"]["summary"]["error"], "context_changed")
        self.assertEqual(snap_after_0_to_1["meeting"]["summary"]["visible_hash"], prior_hash)
        self.assertIsNone(self.wb.summary_work(self.agent))  # Never auto-re-dispatches paid work

        # Transition 2: 1 -> 2 (add a second term correction on q2 while summary is running with [q1])
        self.wb.retry_summary(self.owner, mid, regenerate=True)
        work_1 = self.wb.summary_work(self.agent)
        self.assertEqual(len(work_1["owner_term_corrections"]), 1)
        q2 = self.wb.edit(self.owner, q2["id"], EditQuestion(
            expected_version=q2["version"],
            title="白榆 3.5 模型评测口径",
            public_query="白榆 3.5 评测",
            apply_terms_to_summary=True,
        ))
        with self.assertRaises(LiveError) as chk_err2:
            self.wb.check_summary_work(self.agent, work_1, dispatch="unknown")
        self.assertEqual(chk_err2.exception.details.get("code"), "summary_reference_changed")
        self.wb.finish_summary(self.agent, work_1, result=valid_summary)
        self.assertEqual(self.wb.snapshot(self.owner, mid)["meeting"]["summary"]["error"], "context_changed")

        # Transition 3: 2 -> 2' (replace confirmed title on q2 while summary is running)
        self.wb.retry_summary(self.owner, mid, regenerate=True)
        work_2 = self.wb.summary_work(self.agent)
        self.assertEqual(len(work_2["owner_term_corrections"]), 2)
        q2 = self.wb.edit(self.owner, q2["id"], EditQuestion(
            expected_version=q2["version"],
            title="白榆 3.5 Pro 模型评测口径",
            public_query="白榆 3.5 Pro 评测",
            apply_terms_to_summary=True,
        ))
        with self.assertRaises(LiveError) as chk_err3:
            self.wb.check_summary_work(self.agent, work_2, dispatch="unknown")
        self.assertEqual(chk_err3.exception.details.get("code"), "summary_reference_changed")
        self.wb.finish_summary(self.agent, work_2, result=valid_summary)
        self.assertEqual(self.wb.snapshot(self.owner, mid)["meeting"]["summary"]["error"], "context_changed")

        # Transition 4: 2 -> 1 (revoke q2 while summary is running)
        self.wb.retry_summary(self.owner, mid, regenerate=True)
        work_3 = self.wb.summary_work(self.agent)
        self.assertEqual(len(work_3["owner_term_corrections"]), 2)
        q2 = self.wb.edit(self.owner, q2["id"], EditQuestion(
            expected_version=q2["version"],
            title="白榆 3.5 Pro 模型评测口径",
            public_query="白榆 3.5 Pro 评测",
            apply_terms_to_summary=False,
        ))
        with self.assertRaises(LiveError) as chk_err4:
            self.wb.check_summary_work(self.agent, work_3, dispatch="unknown")
        self.assertEqual(chk_err4.exception.details.get("code"), "summary_reference_changed")
        self.wb.finish_summary(self.agent, work_3, result=valid_summary)
        self.assertEqual(self.wb.snapshot(self.owner, mid)["meeting"]["summary"]["error"], "context_changed")

    def test_manual_question_without_source_refs_rejected_and_12_term_cap_and_long_title_diff_boundaries(self):
        rec = self._configure_model()
        m = self.wb.create(
            self.owner,
            NewMeeting(
                title="合成边界核验会",
                data_scope="real",
                permissions=MeetingPermissions(model=True, model_recipient=rec["recipient_id"], search=False),
            ),
            require_recipient=True,
        )
        mid = m["id"]

        # 1. Manual question with source_refs=[] must reject apply_terms_to_summary=True cleanly
        manual_q = self.wb.question(self.owner, mid, NewQuestion(title="手动问题：清蓝引擎能力边界"))
        self.assertEqual(manual_q["source_refs"], [])
        with self.assertRaises(LiveError) as manual_err:
            self.wb.edit(self.owner, manual_q["id"], EditQuestion(
                expected_version=manual_q["version"],
                title="手动问题：青岚引擎能力边界",
                public_query="青岚引擎",
                apply_terms_to_summary=True,
            ))
        self.assertEqual(manual_err.exception.status, 400)
        self.assertEqual(manual_err.exception.details.get("write_status"), "not_applied")
        unchanged = self.wb.snapshot(self.owner, mid)["questions"][0]
        self.assertEqual(unchanged["version"], 1)
        self.assertIsNone(unchanged.get("summary_term_correction"))

        # 2. Diff-preserving 120-char bound across char 120, 121, 125, and 295/300 boundaries
        for prefix_len in (119, 120, 124, 290):
            prefix = "甲" * prefix_len
            old_t = prefix + "清蓝向量库"
            new_t = prefix + "青岚向量库"
            pair = _bounded_term_diff_pair(old_t, new_t, limit=120)
            self.assertIsNotNone(pair, f"prefix_len={prefix_len}")
            b_from, b_to = pair
            self.assertLessEqual(len(b_from), 120)
            self.assertLessEqual(len(b_to), 120)
            self.assertNotEqual(b_from, b_to)
            self.assertIn("清蓝向量库", b_from)
            self.assertIn("青岚向量库", b_to)

        # End-to-end with 124-char identical prefix on an anchored question + 12-item cap enforcement
        seg_text = "讨论超长标题前缀后的清蓝引擎与自建对比细节。"
        self.wb.utterance(self.owner, mid, Utterance(segment_id="s-long", text=seg_text))
        c_work = self.wb.coordinator_work(self.agent, lane="realtime")
        seg_long = c_work["segments"][-1]

        long_prefix = "乙" * 124
        created_qs = []
        for idx in range(MAX_SUMMARY_TERM_CORRECTIONS + 1):
            q_item = self.wb.question(self.owner, mid, NewQuestion(
                title=(long_prefix + "清蓝引擎") if idx == 0 else f"原术语甲{idx}与标准差异",
                source_refs=[{"segment_id": seg_long["id"], "revision": seg_long["revision"]}],
            ))
            created_qs.append(q_item)

        # First 12 succeed (including the 124-char-prefix question at idx=0)
        for idx in range(MAX_SUMMARY_TERM_CORRECTIONS):
            q_item = created_qs[idx]
            created_qs[idx] = self.wb.edit(self.owner, q_item["id"], EditQuestion(
                expected_version=q_item["version"],
                title=(long_prefix + "青岚引擎") if idx == 0 else f"规范术语乙{idx}与标准差异",
                public_query="术语 对比",
                apply_terms_to_summary=True,
            ))

        # 13th is rejected at write time with 409 not_applied
        q13 = created_qs[MAX_SUMMARY_TERM_CORRECTIONS]
        with self.assertRaises(LiveError) as cap_err:
            self.wb.edit(self.owner, q13["id"], EditQuestion(
                expected_version=q13["version"],
                title="规范术语乙12与标准差异",
                public_query="术语 对比",
                apply_terms_to_summary=True,
            ))
        self.assertEqual(cap_err.exception.status, 409)
        self.assertEqual(cap_err.exception.details.get("write_status"), "not_applied")

        # Verify summary_work preserves the post-120-char diff cleanly
        self.wb.control(self.owner, mid, "end")
        sum_work = self.wb.summary_work(self.agent)
        self.assertEqual(len(sum_work["owner_term_corrections"]), MAX_SUMMARY_TERM_CORRECTIONS)
        long_entry = next(item for item in sum_work["owner_term_corrections"] if item["question_id"] == created_qs[0]["id"])
        self.assertNotEqual(long_entry["original_title"], long_entry["confirmed_title"])
        self.assertLessEqual(len(long_entry["original_title"]), 120)
        self.assertLessEqual(len(long_entry["confirmed_title"]), 120)
        self.assertIn("清蓝引擎", long_entry["original_title"])
        self.assertIn("青岚引擎", long_entry["confirmed_title"])

    def test_cancel_and_retry_cannot_bypass_12_term_cap_or_evict_confirmed_ids(self):
        rec = self._configure_model()
        m = self.wb.create(
            self.owner,
            NewMeeting(
                title="合成取消重试上限核验会",
                data_scope="real",
                permissions=MeetingPermissions(model=True, model_recipient=rec["recipient_id"], search=False),
            ),
            require_recipient=True,
        )
        mid = m["id"]
        self.wb.utterance(self.owner, mid, Utterance(segment_id="s-cap", text="讨论十二项以上专名核对边界。"))
        c_work = self.wb.coordinator_work(self.agent, lane="realtime")
        seg = c_work["segments"][-1]

        qs = []
        for idx in range(MAX_SUMMARY_TERM_CORRECTIONS + 1):
            q_item = self.wb.question(self.owner, mid, NewQuestion(
                title=f"原名丙{idx:02d}技术边界",
                source_refs=[{"segment_id": seg["id"], "revision": seg["revision"]}],
            ))
            qs.append(q_item)

        # Confirm first 12 (qs[0]..qs[11])
        for idx in range(MAX_SUMMARY_TERM_CORRECTIONS):
            qs[idx] = self.wb.edit(self.owner, qs[idx]["id"], EditQuestion(
                expected_version=qs[idx]["version"],
                title=f"规范名丁{idx:02d}技术边界",
                public_query="技术边界",
                apply_terms_to_summary=True,
            ))

        # Cancel qs[0] -> frees slot and clears qs[0]'s term correction immediately
        qs[0] = self.wb.action(self.owner, qs[0]["id"], QuestionAction(
            expected_version=qs[0]["version"],
            action="cancel",
        ))
        self.assertEqual(qs[0]["state"], "cancelled")
        self.assertIsNone(qs[0].get("summary_term_correction"))

        # Confirm 13th (qs[12]) -> succeeds; expected active ID set is strictly qs[1]..qs[12]
        qs[12] = self.wb.edit(self.owner, qs[12]["id"], EditQuestion(
            expected_version=qs[12]["version"],
            title="规范名丁12技术边界",
            public_query="技术边界",
            apply_terms_to_summary=True,
        ))
        expected_ids = {q["id"] for q in qs[1:MAX_SUMMARY_TERM_CORRECTIONS + 1]}

        # Retry cancelled qs[0] -> research resumes, term correction stays cleared, ZERO eviction of qs[1..12]
        qs[0] = self.wb.action(self.owner, qs[0]["id"], QuestionAction(
            expected_version=qs[0]["version"],
            action="retry",
        ))
        self.assertEqual(qs[0]["state"], "queued")
        self.assertIsNone(qs[0].get("summary_term_correction"))

        # Defense-in-depth: even a simulated legacy cancelled record retaining summary_term_correction
        # cannot resurrect past the 12-item cap on retry or evict any active ID.
        qs[0] = self.wb.action(self.owner, qs[0]["id"], QuestionAction(
            expected_version=qs[0]["version"],
            action="cancel",
        ))
        with self.wb.store.transaction() as db:
            legacy_q = self.wb.store._get(db, "wb_question", qs[0]["id"])
            legacy_q["summary_term_correction"] = {
                "enabled": True,
                "from_title": legacy_q["original_title"],
                "confirmed_title": legacy_q["title"],
                "version": legacy_q["version"],
                "confirmed_at": 1.0,
            }
            self.wb.store._put(db, "wb_question", qs[0]["id"], legacy_q)
        qs[0] = self.wb.action(self.owner, qs[0]["id"], QuestionAction(
            expected_version=qs[0]["version"],
            action="retry",
        ))
        self.assertEqual(qs[0]["state"], "queued")
        self.assertIsNone(qs[0].get("summary_term_correction"))

        snap = self.wb.snapshot(self.owner, mid)
        enabled_ids = {
            item["id"] for item in snap["questions"]
            if (item.get("summary_term_correction") or {}).get("enabled") is True
        }
        self.assertEqual(enabled_ids, expected_ids)

        self.wb.control(self.owner, mid, "end")
        sum_work = self.wb.summary_work(self.agent)
        selected_ids = {item["question_id"] for item in sum_work["owner_term_corrections"]}
        self.assertEqual(selected_ids, expected_ids)

    def test_overview_only_retry_preserves_term_corrections_and_requires_full_regenerate_when_terms_change(self):
        rec = self._configure_model()
        m = self.wb.create(
            self.owner,
            NewMeeting(
                title="合成概述重算核验会",
                data_scope="real",
                permissions=MeetingPermissions(model=True, model_recipient=rec["recipient_id"], search=False),
            ),
            require_recipient=True,
        )
        mid = m["id"]
        # >=3 segments and >=240 chars total so requires_expanded_overview(segments) is True
        seg_texts = [
            "开场先对齐本次架构评审范围，重点讨论清蓝向量库与自建检索方案在吞吐性能、延迟抖动、索引重建耗时和高峰期内存占用上的实测差异，参会各方同意先聚焦核心链路指标并补齐基线压测数据。",
            "第二段核对运维成本、权限隔离、审计留痕与数据合规边界，强调试点阶段严禁导入未脱敏生产样本，并确认由架构组与平台组联合输出两周试点评估清单、回滚条件与最终验收口径。",
            "最后明确试点期两周的阶段里程碑、故障演练安排与风险回退预案，要求在两周结束后汇总性能压测、稳定性观测与运维成本对比报告，再召开架构复审会决定长期部署方案。",
        ]
        for idx, text in enumerate(seg_texts, 1):
            self.wb.utterance(self.owner, mid, Utterance(segment_id=f"s-ov-{idx}", text=text))
        c_work = self.wb.coordinator_work(self.agent, lane="realtime")
        seg = c_work["segments"][0]
        long_seg_text = seg["text"]
        q = self.wb.question(self.owner, mid, NewQuestion(
            title="清蓝向量库与自建方案对比",
            source_refs=[{"segment_id": seg["id"], "revision": seg["revision"]}],
        ))
        q = self.wb.edit(self.owner, q["id"], EditQuestion(
            expected_version=q["version"],
            title="青岚向量库与自建方案对比",
            public_query="青岚向量库 自建 对比",
            apply_terms_to_summary=True,
        ))
        self.wb.control(self.owner, mid, "end")

        # Initial summary with intentionally brief overview -> sets overview_needs_review=True & saves term_corrections
        init_work = self.wb.summary_work(self.agent)
        self.assertEqual(len(init_work["owner_term_corrections"]), 1)
        init_result = {
            "overview": "短概述待补全。",
            "topics": [{"text": "讨论青岚向量库与自建方案对比。", "source_refs": [
                {"segment_id": seg["id"], "revision": seg["revision"], "quote": long_seg_text[:80]}
            ]}],
            "decisions": [{"text": "确定试点期两周。", "source_refs": [
                {"segment_id": seg["id"], "revision": seg["revision"], "quote": long_seg_text[:80]}
            ]}],
            "actions": [],
            "open_questions": [],
        }
        self.wb.finish_summary(self.agent, init_work, result=init_result)
        snap1 = self.wb.snapshot(self.owner, mid)
        self.assertTrue(snap1["meeting"]["summary"]["overview_needs_review"])
        self.assertEqual(len(snap1["meeting"]["summary"]["term_corrections"]), 1)

        # 1. Overview-only retry when terms are unchanged: carries owner_term_corrections into overview prompt AND preserves record
        self.wb.retry_summary(self.owner, mid, regenerate=False)
        ov_work = self.wb.summary_work(self.agent)
        self.assertIn("overview_draft", ov_work)
        self.assertEqual(len(ov_work["owner_term_corrections"]), 1)

        seen_overview_contents = []
        full_overview = (
            "本次会议围绕青岚向量库与自建检索方案的选型展开，旨在明确两周试点边界、核心指标与责任分工。"
            "参会人员讨论了吞吐性能、延迟抖动、运维成本与数据合规差异，约定试点阶段不导入未脱敏生产样本，"
            "并由架构组与平台组联合输出试点评估清单与验收口径。后续将整理压测与成本对比报告，长期部署方案留待复审会拍板。"
        )

        def fake_ov_call(_sys, content, **_kw):
            seen_overview_contents.append(content)
            return {"overview": full_overview}

        model = TextModel(None)
        model.call = fake_ov_call
        ov_result = model.summarize(ov_work)
        self.assertEqual(len(seen_overview_contents), 1)
        self.assertEqual(seen_overview_contents[0]["owner_term_corrections"], [{
            "original_title": "清蓝向量库与自建方案对比",
            "confirmed_title": "青岚向量库与自建方案对比",
        }])
        self.wb.finish_summary(self.agent, ov_work, result=ov_result)
        snap2 = self.wb.snapshot(self.owner, mid)
        self.assertFalse(snap2["meeting"]["summary"]["overview_needs_review"])
        self.assertEqual(len(snap2["meeting"]["summary"]["term_corrections"]), 1)
        self.assertEqual(snap2["meeting"]["summary"]["term_corrections"][0]["confirmed_title"], "青岚向量库与自建方案对比")

        # 2. If overview still needs review and owner changes terms between queue and claim, summary_work rejects cleanly
        with self.wb.store.transaction() as db:
            m_rec = self.wb.store._get(db, "wb_meeting", mid)
            m_rec["summary"]["overview_needs_review"] = True
            self.wb.store._put(db, "wb_meeting", mid, m_rec)
        self.wb.retry_summary(self.owner, mid, regenerate=False)
        q = self.wb.edit(self.owner, q["id"], EditQuestion(
            expected_version=q["version"],
            title="白榆向量库与自建方案对比",
            public_query="白榆向量库 自建 对比",
            apply_terms_to_summary=True,
        ))
        self.assertIsNone(self.wb.summary_work(self.agent))
        snap_mid = self.wb.snapshot(self.owner, mid)
        self.assertEqual(snap_mid["meeting"]["summary"]["state"], "failed")
        self.assertEqual(snap_mid["meeting"]["summary"]["error_details"]["code"], "summary_reference_changed")
        # Previous summary's recorded term_corrections stays intact (not overwritten or cleared)
        self.assertEqual(snap_mid["meeting"]["summary"]["term_corrections"][0]["confirmed_title"], "青岚向量库与自建方案对比")

        # 3. Direct regenerate=False retry after terms changed MUST be rejected with 409
        with self.assertRaises(LiveError) as ov_err:
            self.wb.retry_summary(self.owner, mid, regenerate=False)
        self.assertEqual(ov_err.exception.status, 409)
        self.assertIn("完整重新生成", str(ov_err.exception))

        # 4. Full regenerate=True succeeds and picks up the new term
        self.wb.retry_summary(self.owner, mid, regenerate=True)
        full_work = self.wb.summary_work(self.agent)
        self.assertNotIn("overview_draft", full_work)
        self.assertEqual(full_work["owner_term_corrections"][0]["confirmed_title"], "白榆向量库与自建方案对比")

    def test_coordinator_auto_updates_sync_or_clear_summary_term_correction(self):
        rec = self._configure_model()
        m = self.wb.create(
            self.owner,
            NewMeeting(
                title="合成自动更新术语一致性验证会",
                data_scope="real",
                permissions=MeetingPermissions(model=True, model_recipient=rec["recipient_id"], search=False),
            ),
            require_recipient=True,
        )
        mid = m["id"]
        self.wb.utterance(self.owner, mid, Utterance(segment_id="s1", text="讨论清蓝向量库对比、清蓝索引耗时和清蓝存储成本。"))
        w1 = self.wb.coordinator_work(self.agent, lane="realtime")
        s1 = w1["segments"][-1]
        self.wb.commit_decisions(self.agent, w1, Decisions.model_validate({"actions": [
            {
                "kind": "candidate",
                "title": "清蓝向量库与自建方案对比",
                "evidence_need": "public",
                "external_fact": "清蓝向量库方案对比",
                "source_refs": [{"segment_id": s1["id"], "revision": s1["revision"]}],
            },
            {
                "kind": "candidate",
                "title": "清蓝索引重建耗时与内存开销",
                "evidence_need": "internal",
                "source_refs": [{"segment_id": s1["id"], "revision": s1["revision"]}],
            },
            {
                "kind": "candidate",
                "title": "清蓝存储方案对比",
                "evidence_need": "public",
                "external_fact": "清蓝存储方案",
                "source_refs": [{"segment_id": s1["id"], "revision": s1["revision"]}],
            },
        ]}))
        snap0 = self.wb.snapshot(self.owner, mid)
        by_title = {item["title"]: item for item in snap0["questions"]}
        q_ans = by_title["清蓝向量库与自建方案对比"]
        q_rec = by_title["清蓝索引重建耗时与内存开销"]
        q_scope = by_title["清蓝存储方案对比"]

        # Owner confirms term corrections on all 3 questions (all v1 -> v2)
        q_ans = self.wb.edit(self.owner, q_ans["id"], EditQuestion(
            expected_version=q_ans["version"],
            title="青岚向量库与自建方案对比",
            public_query="青岚向量库 对比",
            apply_terms_to_summary=True,
        ))
        q_rec = self.wb.edit(self.owner, q_rec["id"], EditQuestion(
            expected_version=q_rec["version"],
            title="青岚索引重建耗时与内存开销",
            public_query="",
            apply_terms_to_summary=True,
        ))
        q_scope = self.wb.edit(self.owner, q_scope["id"], EditQuestion(
            expected_version=q_scope["version"],
            title="青岚存储方案对比",
            public_query="青岚存储 对比",
            apply_terms_to_summary=True,
        ))
        # Prepare q_rec in completed internal-evidence state so recheck_meeting branch triggers
        with self.wb.store.transaction() as db:
            rec_row = self.wb.store._get(db, "wb_question", q_rec["id"])
            rec_row.update(state="completed", evidence_need="internal")
            self.wb.store._put(db, "wb_question", q_rec["id"], rec_row)

        # New utterance triggers all three coordinator update branches in one turn
        self.wb.utterance(self.owner, mid, Utterance(segment_id="s2", text="刚确认试点改用青岚并补测索引耗时，同时改讨论两地部署成本。"))
        w2 = self.wb.coordinator_work(self.agent, lane="realtime")
        s2 = w2["segments"][-1]
        self.wb.commit_decisions(self.agent, w2, Decisions.model_validate({"actions": [
            {
                "kind": "revise_question",
                "question_id": q_ans["id"],
                "expected_version": q_ans["version"],
                "title": "青岚向量库与自建方案对比",
                "scope_changed": False,
                "answered_in_meeting": True,
                "evidence_need": "internal",
                "source_refs": [{"segment_id": s2["id"], "revision": s2["revision"]}],
            },
            {
                "kind": "revise_question",
                "question_id": q_rec["id"],
                "expected_version": q_rec["version"],
                "title": "青岚索引重建耗时与内存开销",
                "scope_changed": False,
                "recheck_meeting": True,
                "evidence_need": "internal",
                "source_refs": [{"segment_id": s2["id"], "revision": s2["revision"]}],
            },
            {
                "kind": "revise_question",
                "question_id": q_scope["id"],
                "expected_version": q_scope["version"],
                "title": "两地部署成本",
                "scope_changed": True,
                "evidence_need": "public",
                "external_fact": "两地部署成本",
                "source_refs": [{"segment_id": s2["id"], "revision": s2["revision"]}],
            },
        ]}))

        # Scenario 4: basis truncation guard when >12 source_refs drops a previously confirmed ref
        extra_refs = [{"segment_id": s1["id"], "revision": s1["revision"]}, {"segment_id": s2["id"], "revision": s2["revision"]}]
        for idx in range(3, 13):
            self.wb.utterance(self.owner, mid, Utterance(segment_id=f"s{idx}", text=f"第{idx}段补充讨论清蓝容灾参数。"))
        w_extra = self.wb.coordinator_work(self.agent, lane="realtime")
        self.wb.commit_decisions(self.agent, w_extra, Decisions.model_validate({"actions": []}))
        extra_refs = [{"segment_id": seg["id"], "revision": seg["revision"]} for seg in w_extra["segments"][:12]]
        q_trunc = self.wb.question(self.owner, mid, NewQuestion(
            title="清蓝容灾切换时延评估",
            source_refs=extra_refs,
        ))
        q_trunc = self.wb.edit(self.owner, q_trunc["id"], EditQuestion(
            expected_version=q_trunc["version"],
            title="青岚容灾切换时延评估",
            public_query="青岚 容灾",
            apply_terms_to_summary=True,
        ))
        self.wb.utterance(self.owner, mid, Utterance(segment_id="s13", text="第13段确认容灾切换目标控制在五秒内。"))
        w3 = self.wb.coordinator_work(self.agent, lane="realtime")
        s13 = w3["segments"][-1]
        self.wb.commit_decisions(self.agent, w3, Decisions.model_validate({"actions": [{
            "kind": "revise_question",
            "question_id": q_trunc["id"],
            "expected_version": q_trunc["version"],
            "title": "青岚容灾切换时延评估",
            "scope_changed": False,
            "answered_in_meeting": True,
            "evidence_need": "internal",
            "source_refs": [{"segment_id": s13["id"], "revision": s13["revision"]}],
        }]}))

        snap1 = self.wb.snapshot(self.owner, mid)
        by_id = {item["id"]: item for item in snap1["questions"]}

        # 1. answered_in_meeting (same title & confirmed refs preserved): version synced -> 3
        self.assertEqual(by_id[q_ans["id"]]["version"], 3)
        self.assertEqual(by_id[q_ans["id"]]["summary_term_correction"]["enabled"], True)
        self.assertEqual(by_id[q_ans["id"]]["summary_term_correction"]["version"], 3)

        # 2. recheck_meeting (same title & confirmed refs preserved): version synced -> 3
        self.assertEqual(by_id[q_rec["id"]]["version"], 3)
        self.assertEqual(by_id[q_rec["id"]]["summary_term_correction"]["enabled"], True)
        self.assertEqual(by_id[q_rec["id"]]["summary_term_correction"]["version"], 3)

        # 3. scope_changed: old term confirmation cleared (never carried to revised scope)
        self.assertEqual(by_id[q_scope["id"]]["version"], 3)
        self.assertEqual(by_id[q_scope["id"]]["title"], "两地部署成本")
        self.assertIsNone(by_id[q_scope["id"]].get("summary_term_correction"))

        # 4. truncated basis (>12 refs dropped a previously confirmed ref): conservatively cleared
        self.assertEqual(by_id[q_trunc["id"]]["version"], 3)
        self.assertIsNone(by_id[q_trunc["id"]].get("summary_term_correction"))

        # End meeting and verify summary_work receives EXACTLY q_ans and q_rec at v3
        self.wb.control(self.owner, mid, "end")
        sum_work = self.wb.summary_work(self.agent)
        terms_by_id = {item["question_id"]: item for item in sum_work["owner_term_corrections"]}
        self.assertEqual(set(terms_by_id.keys()), {q_ans["id"], q_rec["id"]})
        self.assertEqual(terms_by_id[q_ans["id"]]["version"], 3)
        self.assertEqual(terms_by_id[q_ans["id"]]["confirmed_title"], "青岚向量库与自建方案对比")
        self.assertEqual(terms_by_id[q_rec["id"]]["version"], 3)
        self.assertEqual(terms_by_id[q_rec["id"]]["confirmed_title"], "青岚索引重建耗时与内存开销")


if __name__ == "__main__":
    unittest.main()
