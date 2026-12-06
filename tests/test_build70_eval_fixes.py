"""Regression tests covering all V-01..V-06 evaluation fixes for Vera build 70."""

import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from live.meeting_archive import overview_needs_review
from live.model_budget import ModelBudget
from live.provider_settings import ModelService
from live.source_reader import (
    authority_score,
    build_search_queries,
    needs_internal_records,
    read_sources,
    select_relevant_quotes,
)
from live.transcript_refiner import (
    TranscriptRefinementEdit,
    extract_glossary_terms,
    is_substantive_refinement,
)
from live.workbench_contracts import Decisions, MeetingPermissions, NewMeeting, ResearchAnswer, Utterance
from live.workbench_runtime import SUMMARY_REVIEW_SYSTEM, SUMMARY_SYSTEM, TextModel
from live_api import create_app


class Build70EvalFixesTest(unittest.TestCase):
    def test_v01_refiner_defers_while_coordinator_running_and_punctuation_is_non_destructive(self):
        self.assertFalse(is_substantive_refinement("我们今天看看模型评测", "我们今天看看模型评测。"))
        self.assertTrue(is_substantive_refinement("我们接入低普西克接口", "我们接入DeepSeek接口"))

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            app = create_app(root / "state.sqlite3", {
                "TESTING": True,
                "WORKBENCH_ROOT": root / "meetings",
                "WORKBENCH_CAPABILITIES": {
                    "model_enabled": True,
                    "search_enabled": True,
                    "debounce_seconds": 0,
                    "live_asr_refinement": True,
                },
            })
            wb = app.extensions["workbench"]
            members = wb.store.seed(fixture=True)["members"]
            owner, agent = [wb.store.authenticate(m["token"]) for m in (members[0], members[-1])]
            mid = wb.create(owner, NewMeeting(
                title="并发隔离测试", data_scope="real", permissions=MeetingPermissions(model=True, search=True, auto_search=True)
            ))["id"]
            wb.utterance(owner, mid, Utterance(segment_id="seg-1", text="我们今天重点讨论一下大模型评测标准怎么建。"))

            # Claim refiner batch before coordinator claims, then simulate coordinator claiming mid-flight.
            ref_work = wb.refiner_work(agent)
            self.assertIsNotNone(ref_work)
            coord_work = wb.coordinator_work(agent, lane="realtime")
            self.assertIsNotNone(coord_work)

            # While coordinator is running, refiner commit must defer without mutating revision or refiner_cursor.
            edits = [TranscriptRefinementEdit(
                segment_id=ref_work["segments"][0]["id"],
                revision=ref_work["segments"][0]["revision"],
                corrected_text="我们今天重点讨论一下大模型评测标准怎么建",
                reason="punctuation",
            )]
            self.assertEqual(wb.apply_transcript_refinements(agent, ref_work, edits), [])
            # Coordinator must validate and commit cleanly with zero 409 conflict!
            wb.validate_coordinator_request(agent, coord_work)
            seg = coord_work["segments"][-1]
            wb.commit_decisions(agent, coord_work, Decisions.model_validate({"actions": [{
                "kind": "create_question",
                "title": "大模型评测标准怎么建",
                "evidence_need": "public",
                "external_fact": "大模型评测标准建设方法",
                "public_query": "LLM evaluation benchmark design",
                "source_refs": [{"segment_id": seg["id"], "revision": seg["revision"]}],
            }]}))

            # Now coordinator is idle; next refiner run applies punctuation fix without bumping summary/meeting generation.
            snap_before = wb.snapshot(owner, mid)
            gen_before = snap_before["meeting"]["generation"]
            sum_gen_before = snap_before["meeting"].get("summary", {}).get("generation", 0)
            ref_work2 = wb.refiner_work(agent)
            self.assertIsNotNone(ref_work2)
            seg_cur = ref_work2["segments"][0]
            changed = wb.apply_transcript_refinements(agent, ref_work2, [TranscriptRefinementEdit(
                segment_id=seg_cur["id"], revision=seg_cur["revision"],
                corrected_text="我们今天重点讨论一下，大模型评测标准怎么建。", reason="punctuation",
            )])
            self.assertEqual(changed, [seg_cur["id"]])
            snap_after = wb.snapshot(owner, mid)
            self.assertEqual(snap_after["meeting"]["generation"], gen_before)
            self.assertEqual(snap_after["meeting"].get("summary", {}).get("generation", 0), sum_gen_before)
            self.assertEqual(snap_after["questions"][0]["state"], "queued")

    def test_v01_refiner_skips_running_research_segments_and_never_freezes_questions(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            app = create_app(root / "state.sqlite3", {
                "TESTING": True,
                "WORKBENCH_ROOT": root / "meetings",
                "WORKBENCH_CAPABILITIES": {
                    "model_enabled": True,
                    "search_enabled": True,
                    "debounce_seconds": 0,
                    "live_asr_refinement": True,
                },
            })
            wb = app.extensions["workbench"]
            members = wb.store.seed(fixture=True)["members"]
            owner, agent = [wb.store.authenticate(m["token"]) for m in (members[0], members[-1])]
            mid = wb.create(owner, NewMeeting(
                title="在途研究防抢占", data_scope="real", permissions=MeetingPermissions(model=True, search=True, auto_search=True)
            ))["id"]
            wb.utterance(owner, mid, Utterance(segment_id="seg-1", text="低普西克 V4 发布情况怎样？"))
            coord_work = wb.coordinator_work(agent, lane="realtime")
            seg = coord_work["segments"][-1]
            wb.commit_decisions(agent, coord_work, Decisions.model_validate({"actions": [{
                "kind": "create_question",
                "title": "DeepSeek V4 发布情况",
                "evidence_need": "public",
                "external_fact": "DeepSeek V4 发布情况",
                "public_query": "DeepSeek V4 release",
                "source_refs": [{"segment_id": seg["id"], "revision": seg["revision"]}],
            }]}))
            # Claim question into running state
            claimed = wb.claim(agent)
            self.assertIsNotNone(claimed)
            # Refiner must skip segments referenced by running research so wb.finish() never hits 409!
            self.assertIsNone(wb.refiner_work(agent))
            wb.finish(agent, claimed, {
                "answer": "已发布测试回答。",
                "claims": [],
                "uncertainty": [],
                "evidence_status": "model_explanation",
                "brief": {
                    "short_answer": "简明结论。",
                    "key_points": [{"text": "说明要点。", "kind": "explanation", "claim_indices": []}],
                    "caveat": "注意边界。",
                },
            })
            # Now question is completed; subsequent Pass-2 refinement syncs source_refs without freezing into needs_review
            ref_work = wb.refiner_work(agent)
            self.assertIsNotNone(ref_work)
            changed = wb.apply_transcript_refinements(agent, ref_work, [TranscriptRefinementEdit(
                segment_id=seg["id"], revision=seg["revision"],
                corrected_text="DeepSeek V4 发布情况怎样？", reason="term",
            )])
            self.assertEqual(changed, [seg["id"]])
            q_after = wb.snapshot(owner, mid)["questions"][0]
            self.assertEqual(q_after["state"], "completed")
            self.assertEqual(q_after["source_refs"][0]["revision"], 2)

    def test_v02_summary_enables_thinking_while_live_stays_disabled_and_overview_window_relaxed(self):
        cfg = ModelService(
            provider="openai_compatible",
            base_url="https://opencode.ai/zen/go/v1",
            name="deepseek-v4.1-flash",
            thinking="disabled",
            detection_mode="fast",
            max_tokens=8192,
        )
        live_detect = cfg.payload("system", {}, detection=True)
        live_route = cfg.payload("system", {}, routing=True)
        collect = cfg.payload("system", {}, memory_phase="collect")
        summary_map = cfg.payload(SUMMARY_SYSTEM, {}, summary=True)
        summary_rev = cfg.payload(SUMMARY_REVIEW_SYSTEM, {}, summary=True)
        review_mem = cfg.payload("mem", {}, memory_phase="review")
        self.assertEqual(live_detect["thinking"], {"type": "disabled"})
        self.assertEqual(live_route["thinking"], {"type": "disabled"})
        self.assertEqual(collect["thinking"], {"type": "disabled"})
        self.assertEqual(summary_map["thinking"], {"type": "disabled"})
        self.assertGreaterEqual(summary_rev["max_tokens"], 8192)
        self.assertEqual(review_mem["thinking"], {"type": "enabled"})

        segments = [{"text": "甲" * 100} for _ in range(3)]
        self.assertTrue(overview_needs_review("", segments))
        self.assertTrue(overview_needs_review("短" * 80, segments))
        self.assertFalse(overview_needs_review("合" * 150, segments))
        self.assertFalse(overview_needs_review("合" * 264, segments))
        self.assertTrue(overview_needs_review("长" * 380, segments))

    def test_v03_triage_context_and_bypass_plus_dense_action_limit_and_debounce(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            wb = create_app(root / "state.sqlite3", {
                "TESTING": True,
                "WORKBENCH_ROOT": root / "meetings",
                "WORKBENCH_CAPABILITIES": {"model_enabled": True, "search_enabled": True},
            }).extensions["workbench"]
            members = wb.store.seed(fixture=True)["members"]
            owner, agent = [wb.store.authenticate(m["token"]) for m in (members[0], members[-1])]
            mid = wb.create(owner, NewMeeting(title="防抖与密度测试", data_scope="synthetic"))["id"]
            wb.utterance(owner, mid, Utterance(segment_id="s1", text="之前讨论过千问模型。"))
            # Under default debounce (0.65s), immediate claim waits; once elapsed, claim proceeds.
            self.assertIsNone(wb.coordinator_work(agent, lane="realtime"))
            with patch("live.workbench.time.time", return_value=1e12):
                work1 = wb.coordinator_work(agent, lane="realtime")
                self.assertIsNotNone(work1)
                self.assertEqual(work1["action_limit"], 4)
                wb.commit_decisions(agent, work1, Decisions(actions=[]))

            # Dense multi-model comparison segment boosts action_limit to 8
            wb.capabilities["debounce_seconds"] = 0
            wb.utterance(owner, mid, Utterance(
                segment_id="s2",
                text="我们对比一下 GPT 6.2、Claude 和 Grok 的差异？还有 Kimi K3.1 与 Step 5 哪个编码更强？国内千问 4 Max 和 DeepSeek 4.1 Pro 最新进度怎样？",
            ))
            work_dense = wb.coordinator_work(agent, lane="realtime")
            self.assertEqual(work_dense["action_limit"], 8)

        # Triage bypass & context inclusion checks
        model = TextModel(ModelBudget(Path(tempfile.mkdtemp()) / "u.sqlite3", limit="unlimited"), ModelService(api_key="k"))
        seen_triage = {}
        model.call = lambda _sys, content, **_kw: (seen_triage.update(content), {"has_signal": False})[1]
        # Question/model token bypasses triage call completely
        res_bypass = model.triage_detection({
            "meeting": {"id": "m1", "coordinator_cursor": 1, "rolling_state": {"active_topic": "模型评测"}},
            "cursor": 2,
            "segments": [
                {"id": "s1", "event_seq": 1, "is_new": False, "text": "前文在讲评测标准"},
                {"id": "s2", "event_seq": 2, "is_new": True, "text": "国标对评测框架有什么要求？"},
            ],
            "questions": [],
        })
        self.assertTrue(res_bypass.has_signal)
        self.assertEqual(seen_triage, {})

        # Short ambiguous utterance includes preceding_context and active_topic in triage call
        res_ctx = model.triage_detection({
            "meeting": {"id": "m1", "coordinator_cursor": 1, "rolling_state": {"active_topic": "评测规范"}},
            "cursor": 2,
            "segments": [
                {"id": "s1", "event_seq": 1, "is_new": False, "text": "那份地方标准刚发过来了"},
                {"id": "s2", "event_seq": 2, "is_new": True, "text": "好的好的我看一下"},
            ],
            "questions": [],
        })
        self.assertFalse(res_ctx.has_signal)
        self.assertEqual(seen_triage["active_topic"], "评测规范")
        self.assertEqual(len(seen_triage["preceding_context"]), 1)

    def test_v04_open_methodology_comparison_not_blocked_as_pure_internal(self):
        q_open = {
            "title": "自动构建本体图谱与人工自建方案有何差异",
            "grounding_quote": "工具自动建本体图谱跟自己建有啥区别",
            "evidence_need": "internal",
            "public_query": "自动构建 本体图谱 人工自建 区别",
        }
        self.assertFalse(needs_internal_records(q_open))

        q_local = {
            "title": "本公司内部平台目前部署进度如何",
            "grounding_quote": "我们自己的系统当前部署进度怎样",
            "evidence_need": "internal",
            "public_query": "",
        }
        self.assertTrue(needs_internal_records(q_local))

    def test_v05_short_acronym_guard_authority_filter_quote_pruning_and_short_answer_limit(self):
        # GM 5.4 / 5.5 must never emit "GM official docs"
        gm_queries = build_search_queries(
            {"title": "GM 5.4 与 5.5 能力差异和发布时间"},
            None,
            "GM 5.4 5.5 区别 大模型 发布时间",
        )
        self.assertFalse(any("GM official docs" in q for q in gm_queries))
        self.assertTrue(any("LLM" in q for q in gm_queries))

        # Authority scoring rejects zero-overlap SEC filings against relevant model sources
        sources = read_sources([
            {"url": "https://investor.gm.com/sec-filings/q3", "title": "General Motors Q3 Financial Report",
             "content": "Automotive earnings per share and North America vehicle deliveries increased this quarter." * 2},
            {"url": "https://csdn.net/article/glm5", "title": "大模型速览", "content": "智谱 GLM-5.4 开源发布解读与部署记录说明。" * 5},
            {"url": "https://huggingface.co/THUDM/GLM-5", "title": "GLM-5 Model Card",
             "content": "GLM 5.4 and 5.5 coding capabilities benchmark and release notes." * 2},
        ])
        q = {"title": "GLM 5.4 5.5 能力差异", "public_query": "GLM 5.4 5.5 benchmark"}
        self.assertLess(authority_score(sources[0], q), 0)
        self.assertGreater(authority_score(sources[2], q), authority_score(sources[1], q))

        # select_relevant_quotes skips 0-score pollution spans in guaranteed per-source slots
        options = [
            {"id": "q1", "source_id": "s-junk", "quote": "North America truck factory manufacturing capital expenditure."},
            {"id": "q2", "source_id": "s-good-1", "quote": "GLM 5.4 coding benchmark shows strong reasoning."},
            {"id": "q3", "source_id": "s-good-2", "quote": "GLM 5.5 release improves latency and tool use."},
        ]
        chosen = select_relevant_quotes(q, options, max_quotes=2, max_chars=500)
        self.assertEqual([o["id"] for o in chosen], ["q2", "q3"])

        # Legacy ResearchAnswer >200 chars remains deserializable
        legacy = ResearchAnswer.model_validate({
            "answer": "完整分析。",
            "claims": [],
            "uncertainty": [],
            "evidence_status": "model_explanation",
            "brief": {
                "short_answer": "长" * 240,
                "key_points": [{"text": "旧要点", "kind": "explanation", "claim_indices": []}],
                "caveat": "旧限制",
            },
        })
        self.assertEqual(len(legacy.brief.short_answer), 240)

        # TextModel.answer rejects >200 chars short_answer on first pass and succeeds on retry
        with tempfile.TemporaryDirectory() as tmp:
            model = TextModel(ModelBudget(Path(tmp) / "m.sqlite3", limit="unlimited"), ModelService(provider="deepseek", api_key="k"))
            calls = []

            def fake_call(_sys, _content, **_kw):
                calls.append(len(calls))
                short = ("这是一段超过两百三十字的论坛口语吐槽" * 16) if len(calls) == 1 else "简明结论：支持并已发布。"
                return {
                    "brief": {
                        "short_answer": short,
                        "key_points": [{"text": "依据要点", "kind": "explanation", "claim_indices": []}],
                        "caveat": "注意版本。",
                    },
                    "answer": "完整技术分析内容。",
                    "claims": [],
                    "uncertainty": [],
                    "evidence_status": "model_explanation",
                }

            model.call = fake_call
            result = model.answer(
                {"id": "m1", "title": "测试", "state": "active", "input_kind": "live"},
                {"title": "测试问题", "evidence_need": "public", "public_query": "test"},
                [{"id": "source-1", "title": "Doc", "url": "https://huggingface.co/a", "text": "test doc " * 10, "read_status": "read"}],
            )
            self.assertEqual(len(calls), 2)
            self.assertLessEqual(len(result["brief"]["short_answer"]), 230)

        # Missing both quote_id and literal quote triggers quote_id_not_found correction retry cleanly
        with tempfile.TemporaryDirectory() as tmp:
            model = TextModel(ModelBudget(Path(tmp) / "m2.sqlite3", limit="unlimited"), ModelService(provider="deepseek", api_key="k"))
            attempts = []

            def fake_call_quote(_sys, content, **_kw):
                attempts.append(len(attempts))
                qid = "" if len(attempts) == 1 else content["quote_options"][0]["id"]
                return {
                    "brief": {
                        "short_answer": "简明结论。",
                        "key_points": [{"text": "要点", "kind": "fact", "claim_indices": [1]}],
                        "caveat": "注意边界。",
                    },
                    "answer": "完整分析。",
                    "claims": [{"text": "主张", "source_id": "source-1", "quote_id": qid}],
                    "uncertainty": [],
                    "evidence_status": "supported",
                }

            model.call = fake_call_quote
            res = model.answer(
                {"id": "m1", "title": "测试", "state": "active", "input_kind": "live"},
                {"title": "测试问题", "evidence_need": "public", "public_query": "test"},
                [{"id": "source-1", "title": "Doc", "url": "https://huggingface.co/a", "text": "test doc " * 15, "read_status": "read"}],
            )
            self.assertEqual(len(attempts), 2)
            self.assertEqual(res["claims"][0]["quote"], ("test doc " * 15).strip())

    def test_v06_rolling_state_filters_filler_and_cold_start_hotwords_populated(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            app = create_app(root / "state.sqlite3", {
                "TESTING": True,
                "WORKBENCH_ROOT": root / "meetings",
                "WORKBENCH_CAPABILITIES": {"model_enabled": True, "debounce_seconds": 0},
            })
            wb = app.extensions["workbench"]
            members = wb.store.seed(fixture=True)["members"]
            owner, agent = [wb.store.authenticate(m["token"]) for m in (members[0], members[-1])]
            mid = wb.create(owner, NewMeeting(title="京博石化大模型评审", data_scope="real", permissions=MeetingPermissions(model=True)))["id"]

            # Colloquial "就是" / "一是" / "问题" must not pollute defined_terms, while explicit definitions do.
            wb.utterance(owner, mid, Utterance(segment_id="s1", text="一是那个问题就是我们需要验证。AICC指的是人工智能能力中心。"))
            work = wb.coordinator_work(agent)
            wb.commit_decisions(agent, work, Decisions(actions=[]))
            terms = wb.snapshot(owner, mid)["meeting"]["rolling_state"]["defined_terms"]
            self.assertNotIn("一是", terms)
            self.assertNotIn("问题", terms)
            self.assertNotIn("验证", terms)
            self.assertEqual(terms.get("AICC"), "人工智能能力中心")

            # Cold start hotwords must still include title entities + common tech hotwords even when memory is empty
            with wb.store.transaction() as db:
                meeting = wb._meeting(db, owner, mid)
                hotwords = wb._collect_hotwords(db, meeting)
                glossary = extract_glossary_terms(wb, db, meeting)
            self.assertIn("京博石化大模型评审", hotwords)
            self.assertIn("Claude", hotwords)
            self.assertIn("CPT", hotwords)
            self.assertIn("DeepSeek", glossary)


if __name__ == "__main__":
    unittest.main()
