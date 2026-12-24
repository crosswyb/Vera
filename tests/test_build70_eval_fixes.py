"""Regression tests covering all V-01..V-06 evaluation fixes for Vera build 70."""

import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from live.detection import parse_detection, quote_options
from live.meeting_archive import overview_needs_review
from live.model_budget import ModelBudget
from live.provider_settings import ModelService
from live.source_reader import (
    Researcher,
    _canonical_source_key,
    authority_score,
    build_search_queries,
    is_internal_team_evaluation,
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
from live.workbench_runtime import COORDINATOR_SYSTEM, SUMMARY_REVIEW_SYSTEM, SUMMARY_SYSTEM, TextModel
from tests.workbench_search_fixture import create_app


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

            # On-device cold start hotwords still include title entities + common tech hotwords,
            # while cloud vocabulary sync strictly sends only explicit speech.custom_hotwords.
            from live.transcript_refiner import collect_speech_hotwords
            with wb.store.transaction() as db:
                meeting = wb._meeting(db, owner, mid)
                local_hotwords = collect_speech_hotwords(wb, db, meeting)
                cloud_hotwords = wb._collect_hotwords(db, meeting)
                glossary = extract_glossary_terms(wb, db, meeting)
            self.assertIn("京博石化大模型评审", local_hotwords)
            self.assertIn("Claude", local_hotwords)
            self.assertIn("CPT", local_hotwords)
            self.assertEqual(cloud_hotwords, [])
            self.assertIn("DeepSeek", glossary)

    def test_v07_quote_id_conflict_and_missing_claim_recovery(self):
        src_text_1 = "阿里云百炼文档说明：CPT预训练语料需先经过严格去重、质量过滤与格式清洗。"
        src_text_2 = "DeepSeek官方API文档说明：当前仅开放标准对话接口，私有部署版本需独立配置参数。"
        sources = [
            {"id": "source-1", "title": "Alibaba Cloud CPT", "url": "https://help.aliyun.com/zh/cpt", "text": src_text_1, "read_status": "read"},
            {"id": "source-2", "title": "DeepSeek Docs", "url": "https://api-docs.deepseek.com/zh", "text": src_text_2, "read_status": "read"},
        ]

        # 1) quote_id_conflict: valid quote_id + matching source_id + truncated/noisy copied quote resolves in 1 pass
        with tempfile.TemporaryDirectory() as tmp:
            model = TextModel(ModelBudget(Path(tmp) / "m1.sqlite3", limit="unlimited"), ModelService(provider="deepseek", api_key="k"))
            calls = []

            def fake_call_conflict(_sys, content, **_kw):
                calls.append(len(calls))
                return {
                    "brief": {
                        "short_answer": "CPT语料需经过去重与过滤。",
                        "key_points": [{"text": "严格筛选提升质量。", "kind": "fact", "claim_indices": [1]}],
                        "caveat": "需关注领域配比。",
                    },
                    "answer": "完整分析：CPT语料清洗策略。",
                    "claims": [{
                        "text": "需经过去重与过滤。",
                        "source_id": "source-1",
                        "quote_id": content["quote_options"][0]["id"],
                        "quote": src_text_1[:20],
                    }],
                    "uncertainty": [],
                    "evidence_status": "supported",
                }

            model.call = fake_call_conflict
            res = model.answer({"id": "m1", "title": "测试", "state": "active", "input_kind": "live"}, {"title": "CPT标准"}, sources)
            self.assertEqual(len(calls), 1)
            self.assertEqual(res["claims"][0]["quote"], src_text_1)

        # 2) retry extra_forbidden + unrecoverable claim pruned with key_points/analysis reindexing
        with tempfile.TemporaryDirectory() as tmp:
            model = TextModel(ModelBudget(Path(tmp) / "m2.sqlite3", limit="unlimited"), ModelService(provider="deepseek", api_key="k"))
            attempts = []

            def fake_call_prune(_sys, content, **_kw):
                attempts.append(len(attempts))
                qid_good = content["quote_options"][1]["id"]
                return {
                    "brief": {
                        "short_answer": "私有部署参数差异可能导致输出不同。",
                        "key_points": [
                            {"text": "坏引文支撑点。", "kind": "fact", "claim_indices": [1]},
                            {"text": "官方参数差异。", "kind": "source_claim", "claim_indices": [2]},
                        ],
                        "caveat": "注意采样温度。",
                    },
                    "answer": "完整分析。",
                    "analysis": [{"layout": "points", "items": [{"text": "核对参数配置", "claim_indices": [1, 2]}]}],
                    "claims": [
                        {"text": "坏主张", "source_id": "source-1", "quote_id": "bad-quote-99"},
                        {"text": "好主张", "source_id": "source-2", "quote_id": qid_good},
                    ],
                    **({"unknown_field": {"bogus": 1}} if len(attempts) == 1 else {}),
                    "uncertainty": [],
                    "evidence_status": "supported",
                }

            model.call = fake_call_prune
            res = model.answer({"id": "m1", "title": "测试", "state": "active", "input_kind": "live"}, {"title": "自部署差异"}, sources)
            self.assertEqual(len(attempts), 2)
            self.assertEqual(len(res["claims"]), 1)
            self.assertEqual(res["claims"][0]["quote"], src_text_2)
            self.assertEqual(res["brief"]["key_points"][0]["kind"], "explanation")
            self.assertEqual(res["brief"]["key_points"][0]["claim_indices"], [])
            self.assertEqual(res["brief"]["key_points"][1]["claim_indices"], [1])
            self.assertEqual(res["analysis"][0]["items"][0]["claim_indices"], [1])

        # 2b) retry still has extra_forbidden in attempt 2 -> _strip_extra_fields cleans it and preserves claim
        with tempfile.TemporaryDirectory() as tmp:
            model = TextModel(ModelBudget(Path(tmp) / "m2b.sqlite3", limit="unlimited"), ModelService(provider="deepseek", api_key="k"))
            model.call = lambda _sys, content, **_kw: {
                "brief": {"short_answer": "保留参数差异说明。", "key_points": [{"text": "官方参数差异。", "kind": "source_claim", "claim_indices": [1]}], "caveat": "注意采样温度。"},
                "answer": "完整分析。",
                "claims": [{"text": "好主张", "source_id": "source-2", "quote_id": content["quote_options"][1]["id"]}],
                "unknown_field": {"bogus": 1},
                "uncertainty": [],
                "evidence_status": "supported",
            }
            res = model.answer({"id": "m1", "title": "测试", "state": "active", "input_kind": "live"}, {"title": "extra字段剥离"}, sources)
            self.assertEqual(len(res["claims"]), 1)
            self.assertEqual(res["claims"][0]["quote"], src_text_2)

        # 3) zero valid claims on retry must still fail strictly rather than silently passing
        from live.output_validation import OutputValidationError
        with tempfile.TemporaryDirectory() as tmp:
            model = TextModel(ModelBudget(Path(tmp) / "m3.sqlite3", limit="unlimited"), ModelService(provider="deepseek", api_key="k"))
            model.call = lambda _sys, _content, **_kw: {
                "brief": {"short_answer": "无有效依据。", "key_points": [{"text": "无效点", "kind": "fact", "claim_indices": [1]}], "caveat": "边界"},
                "answer": "分析。",
                "claims": [{"text": "坏主张", "source_id": "source-1", "quote_id": "bad-quote-id"}],
                "uncertainty": [],
                "evidence_status": "supported",
            }
            with self.assertRaises(OutputValidationError):
                model.answer({"id": "m1", "title": "测试", "state": "active", "input_kind": "live"}, {"title": "严格底线"}, sources)

    def test_v08_unnamed_standard_converges_to_candidate_standard(self):
        from live.original_evidence import infer_candidate_standard, target_for, with_original_evidence

        q_unnamed = {
            "title": "群里所发国标对评测框架的具体要求及方向",
            "public_query": "工业大模型 评测框架 国标",
            "evidence_need": "public",
            "original_target": {"kind": "standard", "identifier": "", "section": "", "issuer": ""},
        }
        target = target_for(q_unnamed)
        self.assertEqual((target["kind"], target["identifier"], target["section"]), ("standard", "", ""))

        gb_content = "GB/T 45288.2-2025 人工智能 大模型 第2部分：评测框架与指标体系规定了安全、准确度、鲁棒性与任务适配等多维度工业场景评测方向及分级分类评估要求。"
        gb_url = "https://openstd.samr.gov.cn/bzgk/gb/newGbInfo?hcno=test"
        other_url = "https://www.std.sacinfo.org.cn/info/45288"
        sources = read_sources([
            {"url": gb_url, "title": "GB/T 45288.2-2025 国家标准信息", "content": gb_content},
            {"url": other_url, "title": "GB/T 45288.2-2025 标准概要", "content": gb_content},
        ])
        inferred_id, matched = infer_candidate_standard(target, sources)
        self.assertEqual(inferred_id, "GB/T 45288.2-2025")
        self.assertEqual(len(matched), 2)

        # Ambiguous multiple official standards still block recovery conservatively
        ambiguous_sources = read_sources([
            {"url": gb_url, "title": "GB/T 45288.2-2025 标准A", "content": gb_content},
            {"url": "https://std.samr.gov.cn/gb/other", "title": "GB/T 41867-2022 标准B", "content": "GB/T 41867-2022 人工智能 术语与定义标准规范工业应用场景相关基础概念与评测方法要求说明文本。" * 2},
        ])
        self.assertEqual(infer_candidate_standard(target, ambiguous_sources), (None, []))

        # Specific clause request without identifier stays strict
        q_clause = {"title": "群里所发国标第3.2条具体要求原文是什么", "public_query": "国标 3.2 原文"}
        self.assertEqual(infer_candidate_standard(target_for(q_clause), sources), (None, []))

        # End-to-end Researcher + with_original_evidence preserves content with candidate_standard notice
        search = Mock()
        search.search.return_value = [
            {"url": gb_url, "title": "GB/T 45288.2-2025 国家标准信息", "content": gb_content},
        ]
        model = Mock(answer=Mock(return_value={
            "answer": "GB/T 45288.2-2025 规定了评测框架与指标体系方向。",
            "evidence_status": "supported",
            "claims": [{"source_id": "source-1", "text": "标准规定了评测框架与指标方向。", "quote": gb_content}],
            "brief": {
                "short_answer": "检索命中 GB/T 45288.2-2025，要求围绕评测框架与指标体系开展评测（待核对编号）。",
                "key_points": [{"text": "规定评测框架与指标体系。", "kind": "fact", "claim_indices": [1]}],
                "caveat": "公开来源。",
            },
            "uncertainty": [],
        }))
        raw_res = Researcher(search, model).run({"data_scope": "real"}, q_unnamed, lambda _: None)
        model.answer.assert_called_once()
        pub_res = with_original_evidence(q_unnamed, raw_res)
        self.assertEqual(pub_res["evidence_status"], "mixed")
        self.assertEqual(pub_res["original_evidence"]["state"], "candidate_standard")
        self.assertEqual(pub_res["original_evidence"]["identifier"], "GB/T 45288.2-2025")
        self.assertIn("GB/T 45288.2-2025", pub_res["brief"]["short_answer"])
        self.assertTrue(pub_res["claims"])

        # Full wb.finish() pipeline must validate_result without extra_forbidden and publish Markdown
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            wb = create_app(root / "state.sqlite3", {
                "TESTING": True,
                "WORKBENCH_ROOT": root / "meetings",
                "WORKBENCH_CAPABILITIES": {"model_enabled": True, "search_enabled": True, "debounce_seconds": 0},
            }).extensions["workbench"]
            members = wb.store.seed(fixture=True)["members"]
            owner, agent = [wb.store.authenticate(m["token"]) for m in (members[0], members[-1])]
            mid = wb.create(owner, NewMeeting(title="候选国标落盘验证", data_scope="real", permissions=MeetingPermissions(model=True, search=True, auto_search=True)))["id"]
            wb.utterance(owner, mid, Utterance(segment_id="gb1", text="群里所发国标对评测框架有什么要求？"))
            coord = wb.coordinator_work(agent)
            wb.commit_decisions(agent, coord, Decisions.model_validate({"actions": [{
                "kind": "create_question",
                "title": q_unnamed["title"],
                "public_query": q_unnamed["public_query"],
                "evidence_need": "public",
                "source_refs": [{"segment_id": s["id"], "revision": s["revision"]} for s in coord["segments"]],
                "grounding_quote": coord["segments"][0]["text"],
                "original_target": {"kind": "standard", "identifier": "", "section": "", "issuer": ""},
            }]}))
            work = wb.claim(agent)
            saved = wb.finish(agent, work, raw_res)
            self.assertEqual(saved["state"], "completed")
            self.assertEqual(saved["result"]["original_evidence"]["state"], "candidate_standard")
            doc = wb.artifact(owner, saved["artifact_id"])["content"]
            self.assertIn("已定位候选标准（待核对编号）", doc)
            self.assertIn("GB/T 45288.2-2025", doc)

    def test_v09_arxiv_mirror_dedup_and_low_authority_filter(self):
        q = {"title": "PDF 结构化解析学术前沿方案", "public_query": "PDF parsing layout benchmark"}
        paper_text = "PDF parsing layout recognition structured tables benchmark paper method." * 4
        search = Mock()
        search.search.return_value = [
            {"url": "https://arxiv.org/abs/2401.12345v2", "title": "PDF-WuKong arXiv", "content": paper_text},
            {"url": "https://ar5iv.labs.arxiv.org/html/2401.12345", "title": "PDF-WuKong ar5iv", "content": paper_text + " html mirror"},
            {"url": "https://bytez.com/docs/arxiv/2401.12345/paper", "title": "PDF-WuKong bytez", "content": paper_text + " bytez mirror"},
            {"url": "https://huggingface.co/papers/layout-model", "title": "Layout Model HF", "content": "PDF parsing layout benchmark model weights on Hugging Face." * 3},
            {"url": "https://github.com/opendatalab/MinerU", "title": "MinerU GitHub", "content": "PDF parsing structured markdown extraction tool benchmark." * 3},
            {"url": "https://blog.csdn.net/user/article/123", "title": "CSDN PDF", "content": "PDF parsing CSDN blog summary." * 3},
        ]
        model = Mock(answer=Mock(return_value={
            "answer": "PDF 解析方案对比。",
            "evidence_status": "supported",
            "claims": [{"source_id": "source-1", "text": "论文方案。", "quote": paper_text}],
            "brief": {
                "short_answer": "业界主要采用 PDF-WuKong 与 MinerU 等结构化方案。",
                "key_points": [{"text": "学术与开源方案。", "kind": "fact", "claim_indices": [1]}],
                "caveat": "视文档复杂度选择。",
            },
            "uncertainty": [],
        }))
        res = Researcher(search, model).run({"data_scope": "real"}, q, lambda _: None)
        urls = [s["url"] for s in res["sources"]]
        arxiv_mirrors = [u for u in urls if "2401.12345" in u]
        self.assertEqual(arxiv_mirrors, ["https://arxiv.org/abs/2401.12345v2"])
        self.assertFalse(any("csdn.net" in u for u in urls))

    def test_v02_summary_prompts_preserve_comparisons_and_ordering(self):
        for prompt in (SUMMARY_SYSTEM, SUMMARY_REVIEW_SYSTEM):
            self.assertIn("自部署与官网", prompt)
            self.assertIn("CPT/SFT", prompt)
            self.assertIn("前置顺序", prompt)
        self.assertIn("禁止同篇混写", SUMMARY_REVIEW_SYSTEM)

    def test_v10_summary_draft_evidence_ids_limit_and_normalization(self):
        from live.workbench_contracts import MeetingSummaryDraft, SummaryDraftPoint
        from live.workbench_runtime import TextModel, _normalize_summary_draft
        from live.output_validation import OutputValidationError
        from live.model_budget import ModelBudget
        from live.provider_settings import ModelService

        # 1) SummaryDraftPoint allows up to 12 evidence_ids; _normalize_summary_draft dedups & caps to 12
        point = SummaryDraftPoint(text="合并议题", evidence_ids=list(range(1, 13)))
        self.assertEqual(len(point.evidence_ids), 12)

        raw = {
            "overview": "会议概述",
            "topics": [
                {"text": f"议题{i}", "evidence_ids": [1, 2, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12, 13, 14]}
                for i in range(18)
            ],
            "decisions": [{"text": f"决定{i}", "evidence_ids": [1, 1]} for i in range(17)],
            "actions": [{"text": f"行动{i}", "evidence_ids": [2]} for i in range(22)],
            "open_questions": [{"text": f"待定{i}", "evidence_ids": [3]} for i in range(17)],
        }
        normalized = _normalize_summary_draft(raw)
        draft = MeetingSummaryDraft.model_validate(normalized)
        self.assertEqual(len(draft.topics), 16)
        self.assertEqual(len(draft.decisions), 16)
        self.assertEqual(len(draft.actions), 20)
        self.assertEqual(len(draft.open_questions), 16)
        self.assertEqual(draft.topics[0].evidence_ids, list(range(1, 13)))
        self.assertEqual(draft.decisions[0].evidence_ids, [1])

        # Invalid evidence_id or empty evidence_ids must still fail strict validation
        invalid_out_of_range = {
            "overview": "概述",
            "topics": [{"text": "非法引用", "evidence_ids": [0, 999]}],
        }
        with self.assertRaises(Exception):
            MeetingSummaryDraft.model_validate(_normalize_summary_draft(invalid_out_of_range))

        # 2) TextModel._structured succeeds on first call when MeetingSummaryDraft has 10-14 evidence_ids
        with tempfile.TemporaryDirectory() as tmp:
            model = TextModel(ModelBudget(Path(tmp) / "m_sum.sqlite3", limit="unlimited"), ModelService(provider="deepseek", api_key="k"))
            calls = []

            def fake_call(system, content, **_kw):
                calls.append(system)
                return {
                    "overview": "讨论了大模型选型、评测框架与 MCP 对外服务方案。",
                    "topics": [{"text": "综合议题15", "evidence_ids": list(range(1, 15))}],
                    "decisions": [],
                    "actions": [],
                    "open_questions": [],
                }

            model.call = fake_call
            res = model._structured("总结", {"meeting_title": "测试"}, MeetingSummaryDraft)
            self.assertEqual(len(calls), 1)
            self.assertEqual(res.topics[0].evidence_ids, list(range(1, 13)))

        # Real out-of-range id still triggers 1 correction then raises OutputValidationError
        with tempfile.TemporaryDirectory() as tmp:
            model = TextModel(ModelBudget(Path(tmp) / "m_sum_bad.sqlite3", limit="unlimited"), ModelService(provider="deepseek", api_key="k"))
            corrections = []
            model.call = lambda _s, _c, **_kw: {
                "overview": "概述",
                "topics": [{"text": "越界引用", "evidence_ids": [999]}],
                "decisions": [],
                "actions": [],
                "open_questions": [],
            }

            def validate_ids(d):
                if any(ref not in {1, 2} for t in d.topics for ref in t.evidence_ids):
                    raise OutputValidationError([{"field": "topics.0.evidence_ids", "code": "source_ref_not_in_transcript"}])
                return d

            with self.assertRaises(OutputValidationError):
                model._structured("总结", {"meeting_title": "测试"}, MeetingSummaryDraft, validate_ids,
                                  on_correction=lambda: corrections.append(1))
            self.assertEqual(len(corrections), 1)

    def test_v11_private_query_allows_generic_api_key_term_blocks_real_credentials(self):
        from live.source_reader import restrict_public_query
        from live.workbench import wait_for_public_query

        # Generic technical discussion must be allowed
        for safe_q in (
            "MCP 协议 大模型 调用 外部服务 服务端 实现 配置 URL API Key",
            "OpenAI compatible server authentication API Key bearer header best practices",
            "FastAPI password hashing argon2",
        ):
            self.assertFalse(restrict_public_query(safe_q), f"should allow: {safe_q}")

        # Actual credentials / assignments / sensitive internal terms must remain blocked
        for unsafe_q in (
            "api_key=sk-fixture-1234567890abcdef",
            "API Key: fixture-prod-token-998877",
            "password=fixtureSecretPass123",
            "Bearer fixtureHeader.abcdef1234",
            "sk-fixture-proj-abcdef1234567890",
            "AIzaSy-fixture-1234567890abcdef",
            "公司内部密钥 管理规范",
            "user@example.com 13800138000",
        ):
            self.assertTrue(restrict_public_query(unsafe_q), f"should block: {unsafe_q}")

        # End-to-end wait_for_public_query check for Q15
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            wb = create_app(root / "wb.sqlite3", {
                "TESTING": True,
                "WORKBENCH_ROOT": root / "docs",
                "WORKBENCH_CAPABILITIES": {"model_enabled": True, "search_enabled": True, "debounce_seconds": 0},
            }).extensions["workbench"]
            members = wb.store.seed(fixture=True)["members"]
            owner = wb.store.authenticate(members[0]["token"])
            m = wb.create(owner, NewMeeting(title="MCP 评审", data_scope="real"))
            q = {"title": "平台通过MCP向外提供能力供大模型调用的通用方式与要求",
                 "public_query": "MCP 协议 大模型 调用 外部服务 服务端 实现 配置 URL API Key",
                 "public_query_origin": "model",
                 "evidence_need": "public",
                 "state": "queued"}
            wait_for_public_query(m, q)
            self.assertEqual(q["state"], "queued")

    def test_v12_automatic_asr_refinement_supersedes_insufficient_entity_mismatch_once(self):
        from live.workbench import _asr_entity_changed

        self.assertTrue(_asr_entity_changed("GM5.4模型规格", "GLM5.4模型规格", {"title": "GM5.4模型规格", "public_query": "GM5.4 Gemini 5.4"}))
        self.assertFalse(_asr_entity_changed("就是说那个问题", "就是说这个问题", {"title": "测试", "public_query": "test"}))

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            wb = create_app(root / "wb.sqlite3", {
                "TESTING": True,
                "WORKBENCH_ROOT": root / "docs",
                "WORKBENCH_CAPABILITIES": {"model_enabled": True, "search_enabled": True, "debounce_seconds": 0, "live_asr_refinement": True},
            }).extensions["workbench"]
            members = wb.store.seed(fixture=True)["members"]
            owner, agent = [wb.store.authenticate(m["token"]) for m in (members[0], members[-1])]
            m = wb.create(owner, NewMeeting(
                title="实体纠偏复查", data_scope="real",
                permissions=MeetingPermissions(model=True, search=True, auto_search=True),
            ))
            mid = m["id"]
            ev_text = "我们看一下 GM5.4 模型的参数和发布时间。"
            wb.utterance(owner, mid, Utterance(segment_id="seg-gm", text=ev_text))
            coord = wb.coordinator_work(agent, lane="realtime")
            seg = coord["segments"][-1]
            wb.commit_decisions(agent, coord, Decisions.model_validate({"actions": [{
                "kind": "create_question",
                "title": "GM5.4 模型规格与发布时间",
                "public_query": "GM5.4 模型规格 发布时间",
                "evidence_need": "public",
                "external_fact": "GM5.4 模型参数与发布时间",
                "source_refs": [{"segment_id": seg["id"], "revision": seg["revision"]}],
                "grounding_quote": ev_text,
            }]}))
            work = wb.claim(agent)
            q_saved = wb.finish(agent, work, {
                "answer": "未查到名为 GM5.4 的模型。",
                "claims": [],
                "brief": {
                    "short_answer": "未检索到 GM5.4 模型信息。",
                    "key_points": [{"text": "缺少实名证据。", "kind": "explanation", "claim_indices": []}],
                    "caveat": "需核对模型名称。",
                },
                "uncertainty": ["未命中官网实名信息"],
                "evidence_status": "insufficient",
                "sources": [],
            })
            self.assertEqual(q_saved["state"], "insufficient")
            gen_before = wb.snapshot(owner, mid)["meeting"]["generation"]

            # Automatic refiner fixes GM5.4 -> GLM5.4
            ref_work = wb.refiner_work(agent)
            self.assertIsNotNone(ref_work)
            seg_ref = next(s for s in ref_work["segments"] if s["id"] == seg["id"])
            changed = wb.apply_transcript_refinements(
                agent, ref_work,
                [TranscriptRefinementEdit(
                    segment_id=seg_ref["id"], revision=seg_ref["revision"],
                    corrected_text="我们看一下 GLM5.4 模型的参数和发布时间。", reason="entity",
                )],
            )
            self.assertEqual(changed, [seg["id"]])
            snap = wb.snapshot(owner, mid)
            # Meeting generation must NOT bump on automatic refinement
            self.assertEqual(snap["meeting"]["generation"], gen_before)
            q_after = next(q for q in snap["questions"] if q["id"] == q_saved["id"])
            self.assertEqual(q_after["state"], "superseded")
            self.assertTrue(q_after["basis_stale"])
            self.assertTrue(q_after["auto_reconsidered_after_asr"])
            # Coordinator should immediately see pending work to re-detect the corrected question
            re_coord = wb.coordinator_work(agent, lane="realtime")
            self.assertIsNotNone(re_coord)
            wb.commit_decisions(agent, re_coord, Decisions(actions=[]))

            # Completed supported question must NOT be superseded even if ASR refines text
            ev2_text = "Qwen3 模型开源协议是什么？"
            wb.utterance(owner, mid, Utterance(segment_id="seg-qwen", text=ev2_text))
            coord2 = wb.coordinator_work(agent, lane="realtime")
            self.assertIsNotNone(coord2)
            seg2 = coord2["segments"][-1]
            wb.commit_decisions(agent, coord2, Decisions.model_validate({"actions": [{
                "kind": "create_question",
                "title": "Qwen3 开源协议",
                "public_query": "Qwen3 license Apache 2.0",
                "evidence_need": "public",
                "external_fact": "Qwen3 开源协议",
                "source_refs": [{"segment_id": seg2["id"], "revision": seg2["revision"]}],
                "grounding_quote": ev2_text,
            }]}))
            work2 = wb.claim(agent)
            q2_saved = wb.finish(agent, work2, {
                "answer": "采用 Apache 2.0 协议。",
                "claims": [{"source_id": "source-1", "text": "Apache 2.0", "quote": "Qwen3 models are licensed under Apache 2.0 license terms."}],
                "brief": {
                    "short_answer": "Qwen3 采用 Apache 2.0 开源协议。",
                    "key_points": [{"text": "官方开源协议说明。", "kind": "fact", "claim_indices": [1]}],
                    "caveat": "注意特定版本差异。",
                },
                "uncertainty": [],
                "evidence_status": "supported",
                "sources": [{
                    "id": "source-1", "url": "https://qwen.ai/blog", "title": "Qwen3",
                    "text": "Qwen3 models are licensed under Apache 2.0 license terms.",
                    "read_status": "read", "read_method": "tavily",
                }],
            })
            # Direct call to _refresh_transcript_dependents should NOT supersede supported question
            with wb.store.transaction() as db:
                m_row = wb._meeting(db, owner, mid)
                seg_row = wb.store._get(db, "wb_segment", mid + ":" + seg2["id"])
                wb._replace_utterance(db, m_row, seg_row, "asr-refiner", text="Qwen3-235B 模型开源协议是什么？")
                wb._refresh_transcript_dependents(db, m_row, [seg_row], reconsider=True, automatic=True)
                wb._save(db, m_row)
            q2_after = next(q for q in wb.snapshot(owner, mid)["questions"] if q["id"] == q2_saved["id"])
            self.assertEqual(q2_after["state"], "completed")

    def test_v09_canonical_source_key_dedups_multilang_region_mobile_mirrors(self):
        from live.source_reader import _canonical_source_key

        self.assertEqual(
            _canonical_source_key({"url": "https://api-docs.deepseek.com/zh-cn/news/news260424.md"}),
            _canonical_source_key({"url": "https://api-docs.deepseek.com/news/news260424/"}),
        )
        self.assertEqual(
            _canonical_source_key({"url": "https://orcarouter.ai/zh-CN/models/qwen4"}),
            _canonical_source_key({"url": "https://orcarouter.ai/zh-TW/models/qwen4"}),
        )
        self.assertEqual(
            _canonical_source_key({"url": "https://docs.aws.eu/bedrock/latest/userguide/models.html"}),
            _canonical_source_key({"url": "https://docs.aws.amazon.com/bedrock/latest/userguide/models/"}),
        )
        self.assertEqual(
            _canonical_source_key({"url": "https://www.jscxyp.cn/article/100"}),
            _canonical_source_key({"url": "https://m.jscxyp.cn/article/100/"}),
        )

        # End-to-end Researcher.run keeps 1 slot per mirror group and admits remaining unique sources
        q = {"title": "DeepSeek 官网接口差异", "public_query": "DeepSeek API create-response"}
        ds_text = "DeepSeek API create-response parameters and streaming docs details." * 3
        search = Mock()
        search.search.return_value = [
            {"url": "https://api-docs.deepseek.com/zh-cn/api/create-response/", "title": "DS 中文", "content": ds_text},
            {"url": "https://api-docs.deepseek.com/api/create-response/", "title": "DS EN", "content": ds_text + " english"},
            {"url": "https://docs.aws.eu/bedrock/models.html", "title": "AWS EU", "content": "DeepSeek API Bedrock EU model card " + ds_text},
            {"url": "https://docs.aws.amazon.com/bedrock/models/", "title": "AWS US", "content": "DeepSeek API Bedrock US model card " + ds_text},
            {"url": "https://github.com/deepseek-ai/DeepSeek-V3", "title": "DeepSeek GitHub", "content": "DeepSeek repository official docs " + ds_text},
        ]
        model = Mock(answer=Mock(return_value={
            "answer": "DeepSeek API 差异分析。",
            "evidence_status": "supported",
            "claims": [{"source_id": "source-1", "text": "官网文档说明。", "quote": ds_text}],
            "brief": {
                "short_answer": "官网支持 create-response 与标准对话接口差异。",
                "key_points": [{"text": "官方接口。", "kind": "fact", "claim_indices": [1]}],
                "caveat": "注意版本兼容。",
            },
            "uncertainty": [],
        }))
        res = Researcher(search, model).run({"data_scope": "real"}, q, lambda _: None)
        urls = [s["url"] for s in res["sources"]]
        self.assertEqual(len([u for u in urls if "create-response" in u]), 1)
        self.assertEqual(len([u for u in urls if "bedrock" in u]), 1)
        self.assertTrue(any("github.com" in u for u in urls))

    def test_summary_streaming_and_unknown_result_requires_new_owner_attempt(self):
        from live.workbench_runtime import OutcomeUnknown, WorkbenchRuntime

        class _FakeResponse:
            status_code = 200
            headers = {"Content-Type": "text/event-stream"}

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def iter_content(self, chunk_size=None):
                return iter([b'data: {"choices":[{"index":0,"delta":{"content":"{\\"ok\\":true}"},"finish_reason":"stop"}]}\n\n', b"data: [DONE]\n\n"])

        captured_payloads = []
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            model = TextModel(
                ModelBudget(root / "budget.sqlite3", limit=20),
                ModelService(provider="openai_compatible", base_url="https://api.example.com/v1", api_key="sk-fixture-1234", name="deepseek-chat"),
            )
            fake_session = Mock()
            fake_session.post.side_effect = lambda url, headers=None, json=None, **kw: (captured_payloads.append(json), _FakeResponse())[1]
            with patch.object(model.sessions, "acquire") as acquire:
                acquire.return_value.__enter__.return_value = fake_session
                result = model.call(SUMMARY_SYSTEM, {"meeting_title": "周会"})
            self.assertEqual(result, {"ok": True})
            self.assertTrue(captured_payloads[0]["stream"])
            model.close()

            app = create_app(root / "state.sqlite3", {
                "TESTING": True,
                "WORKBENCH_ROOT": root / "meetings",
                "WORKBENCH_CAPABILITIES": {"model_enabled": True, "search_enabled": False, "debounce_seconds": 0},
            })
            wb = app.extensions["workbench"]
            members = wb.store.seed(fixture=True)["members"]
            owner, agent = [wb.store.authenticate(m["token"]) for m in (members[0], members[-1])]
            # The synthetic service has the same recipient as the authorized meeting.
            wb.provider_settings.current = wb.provider_settings.current.model_copy(update={"model": model.config})
            wb.meeting_ask.sync_recipient()
            mid = wb.create(owner, NewMeeting(
                title="V13 测试", data_scope="real", permissions=MeetingPermissions(model=True)
            ))["id"]
            wb.utterance(owner, mid, Utterance(text="我们决定先完成本机验证，下周发布。"))
            wb.control(owner, mid, "end")
            work = wb.summary_work(agent)
            seg_ref = {"segment_id": work["segments"][0]["id"], "revision": work["segments"][0]["revision"]}
            summary_ok = {
                "overview": "会议明确先完成本机验证再发布。",
                "topics": [{"text": "验证与发布节奏。", "source_refs": [seg_ref]}],
                "decisions": [{"text": "先完成本机验证。", "source_refs": [seg_ref]}],
                "actions": [],
                "open_questions": [],
            }
            disconnect = OutcomeUnknown(diagnostic={"code": "connection_error", "transport_phase": "waiting_response", "http_status": None})
            stub_model = Mock(spec=TextModel, config=model.config)
            stub_model.summarize.side_effect = [disconnect, summary_ok]
            runtime = WorkbenchRuntime(wb, model=stub_model)
            try:
                runtime._summarize(agent, work, model=stub_model)
                self.assertEqual(stub_model.summarize.call_count, 1)
                unknown = wb.snapshot(owner, mid)["meeting"]["summary"]
                self.assertEqual(unknown["state"], "outcome_unknown")
                self.assertIsNone(wb.summary_work(agent))

                wb.retry_summary(owner, mid)
                retry = wb.summary_work(agent)
                self.assertGreater(retry["meeting"]["summary"]["generation"], unknown["generation"])
                self.assertEqual(retry["meeting"]["summary"]["attempt"]["trigger"], "manual")
                runtime._summarize(agent, retry, model=stub_model)
            finally:
                runtime.close()
            self.assertEqual(stub_model.summarize.call_count, 2)
            self.assertEqual(wb.snapshot(owner, mid)["meeting"]["summary"]["state"], "completed")

            # Do not auto-retry when HTTP response already started (receiving phase or http_status present)
            wb2_mid = wb.create(owner, NewMeeting(
                title="V13 不重试", data_scope="real", permissions=MeetingPermissions(model=True)
            ))["id"]
            wb.utterance(owner, wb2_mid, Utterance(text="先核对方案再定时间。"))
            wb.control(owner, wb2_mid, "end")
            work2 = wb.summary_work(agent)
            receiving_err = OutcomeUnknown(diagnostic={"code": "connection_interrupted", "transport_phase": "receiving", "http_status": 200})
            stub_model2 = Mock(spec=TextModel, config=model.config)
            stub_model2.summarize.side_effect = receiving_err
            runtime2 = WorkbenchRuntime(wb, model=stub_model2)
            try:
                runtime2._summarize(agent, work2, model=stub_model2)
            finally:
                runtime2.close()
            self.assertEqual(stub_model2.summarize.call_count, 1)
            self.assertEqual(wb.snapshot(owner, wb2_mid)["meeting"]["summary"]["state"], "outcome_unknown")

    def test_v06_rolling_defined_terms_blocks_colloquial_chinese_phrases(self):
        from live.workbench import Workbench

        meeting = {"rolling_state": {}}
        work = {
            "meeting": {"coordinator_cursor": 0},
            "segments": [
                {"id": "s1", "event_seq": 1, "text": "不是不是我我的意思是说这些东西限制的只是平台能力。"},
                {"id": "s2", "event_seq": 2, "text": "块怎么改这个模块怎么不可能这个事意思是你自己研究出来。"},
                {"id": "s3", "event_seq": 3, "text": "AICC是指人工智能能力中心。"},
                {"id": "s4", "event_seq": 4, "text": "高价值问题定义为需要跨文档核对的问题。"},
                {"id": "s5", "event_seq": 5, "text": "RAGFlow简称RF。"},
            ],
        }
        Workbench._update_rolling_state(meeting, work, [])
        terms = meeting["rolling_state"].get("defined_terms", {})
        self.assertNotIn("不是不是我我的", terms)
        self.assertNotIn("块怎么改这个模块怎么不可能这个事", terms)
        self.assertEqual(terms.get("AICC"), "人工智能能力中心")
        self.assertEqual(terms.get("高价值问题"), "需要跨文档核对的问题")
        self.assertEqual(terms.get("RF"), "RAGFlow")

    def test_v14_short_answer_sentence_trim_internal_mixed_downgrade_and_gb_candidate_fallback(self):
        from live.original_evidence import infer_candidate_standard
        from live.workbench_runtime import _trim_short_answer

        # _trim_short_answer cuts cleanly at sentence boundaries without dangling clauses
        long_text = "百炼 Evolution 提供观测与评测闭环，覆盖轨迹分析、多模态打分与 Prompt 优化。" * 3 + "需要先确认你们指的是该产品，还是通用业界体系。"
        trimmed = _trim_short_answer(long_text, limit=180)
        self.assertLessEqual(len(trimmed), 180)
        self.assertTrue(trimmed.endswith("。") or trimmed.endswith("…"))
        self.assertFalse(trimmed.endswith("需要先"))

        # Internal material check marked mixed with empty public_query downgrades to internal (no needs_query deadlock)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            app = create_app(root / "state.sqlite3", {
                "TESTING": True,
                "WORKBENCH_ROOT": root / "meetings",
                "WORKBENCH_CAPABILITIES": {"model_enabled": True, "search_enabled": True, "debounce_seconds": 0},
            })
            wb = app.extensions["workbench"]
            members = wb.store.seed(fixture=True)["members"]
            owner, agent = [wb.store.authenticate(m["token"]) for m in (members[0], members[-1])]
            mid = wb.create(owner, NewMeeting(
                title="V14 内部核对", data_scope="real",
                permissions=MeetingPermissions(model=True, search=True, auto_search=True),
            ))["id"]
            wb.utterance(owner, mid, Utterance(text="请核对本公司内部平台目前的部署进度与内部台账核对情况。"))
            work = wb.coordinator_work(agent)
            seg = work["segments"][-1]
            wb.commit_decisions(agent, work, Decisions(actions=[{
                "kind": "create_question",
                "title": "本公司内部平台目前部署进度核对",
                "evidence_need": "mixed",
                "public_query": "",
                "source_refs": [{"segment_id": seg["id"], "revision": seg["revision"]}],
                "grounding_quote": seg["text"],
            }]))
            q = wb.snapshot(owner, mid)["questions"][0]
            self.assertEqual(q["evidence_need"], "internal")
            self.assertNotEqual(q["state"], "needs_query")

        # infer_candidate_standard recovers unique dated GB standard from third-party standard info sites
        target = {"kind": "standard", "identifier": "", "section": "", "issuer": ""}
        sources = [{
            "url": "https://www.gb-gbt.com/PDF/Chinese.aspx/GBT45288.2-2025",
            "title": "GB/T 45288.2-2025 人工智能 大模型 评测指标与要求",
            "text": "国家标准 GB/T 45288.2-2025 规定了大模型输出格式与评测指标。",
            "read_status": "read",
        }]
        candidate_id, matched = infer_candidate_standard(target, sources)
        self.assertEqual(candidate_id, "GB/T 45288.2-2025")
        self.assertEqual(len(matched), 1)

    def test_v09_canonical_source_key_dedups_aliyun_pc_mobile_and_hyphen_slug_variants(self):
        from live.source_reader import _canonical_source_key

        self.assertEqual(
            _canonical_source_key({"url": "https://help.aliyun.com/zh/model-studio/agentcore-overview"}),
            _canonical_source_key({"url": "https://www.alibabacloud.com/help/en/model-studio/agentcore-overview"}),
        )
        self.assertEqual(
            _canonical_source_key({"url": "https://server.it168.com/a2026/0510/123456.shtml"}),
            _canonical_source_key({"url": "https://m.it168.com/a2026/0510/123456.shtml"}),
        )
        self.assertEqual(
            _canonical_source_key({"url": "https://orcarouter.ai/blog/qwen4-35b-a3b-vs-qwen-4-27b"}),
            _canonical_source_key({"url": "https://orcarouter.ai/blog/qwen-4-35b-a3b-vs-qwen4-27b"}),
        )

    def test_v15_summary_verified_entity_references_and_synthesizing_debounce(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            app = create_app(root / "state.sqlite3", {
                "TESTING": True,
                "WORKBENCH_ROOT": root / "meetings",
                "WORKBENCH_CAPABILITIES": {"model_enabled": True, "search_enabled": True, "debounce_seconds": 0},
            })
            wb = app.extensions["workbench"]
            members = wb.store.seed(fixture=True)["members"]
            owner, agent = [wb.store.authenticate(m["token"]) for m in (members[0], members[-1])]
            mid = wb.create(owner, NewMeeting(
                title="V15 实名联动与合成防抖", data_scope="real",
                permissions=MeetingPermissions(model=True, search=True, auto_search=True),
            ))["id"]
            wb.utterance(owner, mid, Utterance(text="看看 GM5.4 在榜单中排名第二的情况。"))
            wb.utterance(owner, mid, Utterance(text="另外那个未知型号先不用管。"))
            wb.utterance(owner, mid, Utterance(text="候选新模型再看下 GPT6.2 Sol。"))
            c_work = wb.coordinator_work(agent, lane="realtime")
            s0, s1, s2 = c_work["segments"][-3], c_work["segments"][-2], c_work["segments"][-1]
            wb.commit_decisions(agent, c_work, Decisions(actions=[
                {
                    "kind": "create_question",
                    "title": "GM5.4（听感存疑）能力核实",
                    "evidence_need": "public",
                    "public_query": "GLM 5.4 model docs",
                    "source_refs": [{"segment_id": s0["id"], "revision": s0["revision"]}],
                    "grounding_quote": s0["text"],
                },
                {
                    "kind": "create_question",
                    "title": "未知型号确认",
                    "evidence_need": "public",
                    "public_query": "unknown model check",
                    "source_refs": [{"segment_id": s1["id"], "revision": s1["revision"]}],
                    "grounding_quote": s1["text"],
                },
                {
                    "kind": "create_question",
                    "title": "GPT6.2 Sol 能力对比",
                    "evidence_need": "public",
                    "public_query": "GPT-6.2 Sol benchmark",
                    "source_refs": [{"segment_id": s2["id"], "revision": s2["revision"]}],
                    "grounding_quote": s2["text"],
                },
            ]))

            # Finish Q1 as supported (corrected to GLM-5.4) and Q2 as insufficient; claim Q3 into synthesizing
            w1 = wb.claim(agent)
            wb.finish(agent, w1, {
                "answer": "对应模型实名为 GLM-5.4。",
                "claims": [{"source_id": "source-1", "text": "智谱 GLM-5.4 文档。", "quote": "GLM-5.4 technical release notes and benchmarks."}],
                "brief": {
                    "short_answer": "语音中的 GM5.4 对应智谱 GLM-5.4。",
                    "key_points": [{"text": "官网确认 GLM-5.4。", "kind": "fact", "claim_indices": [1]}],
                    "caveat": "注意版本号。",
                },
                "uncertainty": [],
                "evidence_status": "supported",
                "sources": [{
                    "id": "source-1", "url": "https://docs.example.com/glm54", "title": "GLM-5.4",
                    "text": "GLM-5.4 technical release notes and benchmarks.",
                    "read_status": "read", "read_method": "tavily",
                }],
            })
            w2 = wb.claim(agent)
            wb.finish(agent, w2, {
                "answer": "暂无足够资料。",
                "claims": [],
                "brief": {
                    "short_answer": "暂未找到该未知型号资料。",
                    "key_points": [{"text": "缺少来源。", "kind": "explanation", "claim_indices": []}],
                    "caveat": "暂无依据。",
                },
                "uncertainty": ["无可用来源"],
                "evidence_status": "insufficient",
                "sources": [],
            })

            w3 = wb.claim(agent)
            wb.stage(agent, w3, "synthesizing")
            q3_before = next(q for q in wb.snapshot(owner, mid)["questions"] if q["id"] == w3["question"]["id"])
            gen_before = q3_before["generation"]

            # Same entity while synthesizing -> do NOT interrupt or bump generation
            wb.utterance(owner, mid, Utterance(text="GPT6.2 Sol 还要看可用性。"))
            c_work2 = wb.coordinator_work(agent, lane="realtime")
            s3 = c_work2["segments"][-1]
            wb.commit_decisions(agent, c_work2, Decisions(actions=[{
                "kind": "revise_question",
                "question_id": q3_before["id"],
                "expected_version": q3_before["version"],
                "scope_changed": True,
                "title": "GPT6.2 Sol 能力与可用性对比",
                "evidence_need": "public",
                "public_query": "GPT-6.2 Sol benchmark availability",
                "source_refs": [{"segment_id": s3["id"], "revision": s3["revision"]}],
                "grounding_quote": s3["text"],
            }]))
            q3_same = next(q for q in wb.snapshot(owner, mid)["questions"] if q["id"] == q3_before["id"])
            self.assertEqual(q3_same["state"], "running")
            self.assertEqual(q3_same["generation"], gen_before)

            # Introducing a new entity (Grok 4.7) while synthesizing -> SHOULD requeue and bump generation
            wb.utterance(owner, mid, Utterance(text="再加入 Grok 4.7 一起对比。"))
            c_work3 = wb.coordinator_work(agent, lane="realtime")
            s4 = c_work3["segments"][-1]
            wb.commit_decisions(agent, c_work3, Decisions(actions=[{
                "kind": "revise_question",
                "question_id": q3_same["id"],
                "expected_version": q3_same["version"],
                "scope_changed": True,
                "title": "GPT6.2 Sol 与 Grok 4.7 能力对比",
                "evidence_need": "public",
                "public_query": "GPT-6.2 Sol Grok 4.7 benchmark",
                "source_refs": [{"segment_id": s4["id"], "revision": s4["revision"]}],
                "grounding_quote": s4["text"],
            }]))
            q3_new = next(q for q in wb.snapshot(owner, mid)["questions"] if q["id"] == q3_before["id"])
            self.assertEqual(q3_new["state"], "queued")
            self.assertEqual(q3_new["generation"], gen_before + 1)

            # End meeting and verify summary_work + TextModel.summarize include supported entity reference only
            wb.control(owner, mid, "end")
            sum_work = wb.summary_work(agent)
            self.assertEqual(len(sum_work["verified_references"]), 1)
            self.assertIn("GLM-5.4", sum_work["verified_references"][0]["verified_brief"])

            model = TextModel(ModelBudget(root / "budget.sqlite3", limit=20), ModelService(
                provider="openai_compatible", base_url="https://api.example.com/v1", api_key="sk-fixture-1234", name="deepseek-chat"
            ))
            captured_contents = []

            def fake_structured(system, content, contract, validate=None, **kw):
                captured_contents.append(content)
                if contract.__name__ == "MeetingSummaryDraft":
                    draft = {
                        "overview": "讨论了 GLM-5.4 与模型能力对比安排，其余事项待后续确认。",
                        "topics": [{"text": "确认语音中的 GM5.4 实名为 GLM-5.4。", "evidence_ids": [1]}],
                        "decisions": [],
                        "actions": [],
                        "open_questions": [],
                    }
                    class _Dummy:
                        def model_dump(self_inner):
                            return draft
                    return validate(_Dummy()) if validate else draft
                return {"overview": "讨论了 GLM-5.4。"}

            with patch.object(model, "_structured", side_effect=fake_structured):
                model.summarize(sum_work)
            model.close()
            self.assertTrue(captured_contents)
            self.assertIn("verified_entity_references", captured_contents[0])
            self.assertIn("GLM-5.4", captured_contents[0]["verified_entity_references"][0]["verified_brief"])

    def test_v09_aws_double_slash_and_underscore_locale_dedup(self):
        aws_double = {"url": "https://docs.aws.eu//bedrock/latest/userguide/model-card-xai-grok-4-7.html"}
        aws_ja = {"url": "https://docs.aws.eu/ja_jp/bedrock/latest/userguide/model-card-xai-grok-4-7.html"}
        aws_zh = {"url": "https://docs.aws.amazon.com/zh_cn/bedrock/latest/userguide/model-card-xai-grok-4-7.html"}
        self.assertEqual(_canonical_source_key(aws_double), _canonical_source_key(aws_ja))
        self.assertEqual(_canonical_source_key(aws_double), _canonical_source_key(aws_zh))
        self.assertEqual(
            _canonical_source_key(aws_double),
            "url:docs.aws.amazon.com/bedrock/latest/userguide/model-card-xai-grok4-7",
        )
        # Do not strip technical path prefixes such as /ai/ or /go/.
        self.assertEqual(_canonical_source_key({"url": "https://example.com/ai/docs"}), "url:example.com/ai/docs")
        self.assertEqual(_canonical_source_key({"url": "https://example.com/go/sdk"}), "url:example.com/go/sdk")
        # Preserve document-identifying query parameters while stripping tracking/locale parameters.
        self.assertNotEqual(
            _canonical_source_key({"url": "https://example.com/document?id=1"}),
            _canonical_source_key({"url": "https://example.com/document?id=2"}),
        )
        self.assertEqual(
            _canonical_source_key({"url": "https://example.com/document?id=1&utm_source=feed&fbclid=xyz&hl=zh"}),
            _canonical_source_key({"url": "https://example.com/document?id=1"}),
        )

    def test_v16_recent_duplicate_merge_and_internal_eval_downgrade(self):
        self.assertTrue(is_internal_team_evaluation({
            "title": "张商相关问题答案中除本团队外GPT排名第一的评测来源与其余排名",
            "grounding_quote": "除我们本团队之外，排名第一的是 GPT。",
        }))
        self.assertFalse(is_internal_team_evaluation({
            "title": "LMSYS Arena 公开榜单上 GPT 与 GLM 排名对比",
            "grounding_quote": "公开榜单上排名如何？",
        }))

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            app = create_app(root / "state.sqlite3", {
                "TESTING": True,
                "WORKBENCH_ROOT": root / "meetings",
                "WORKBENCH_CAPABILITIES": {"model_enabled": True, "search_enabled": True, "debounce_seconds": 0},
            })
            wb = app.extensions["workbench"]
            members = wb.store.seed(fixture=True)["members"]
            owner, agent = [wb.store.authenticate(m["token"]) for m in (members[0], members[-1])]
            mid = wb.create(owner, NewMeeting(
                title="R6 Dedup Test", data_scope="real",
                permissions=MeetingPermissions(model=True, search=True, auto_search=True),
            ))["id"]

            # 1) Broad overlapping questions within 60s (Q01/Q02 pattern) merge into 1 card.
            wb.utterance(owner, mid, Utterance(text="后训练缺乏客户真实数据怎么建评测体系和评分标准？"))
            wb.utterance(owner, mid, Utterance(text="缺乏真实数据时如何判断后训练模型好坏及目标标准？"))
            w1 = wb.coordinator_work(agent, lane="realtime")
            s1, s2 = w1["segments"][-2], w1["segments"][-1]
            wb.commit_decisions(agent, w1, Decisions(actions=[
                {
                    "kind": "create_question",
                    "title": "后训练模型在缺乏客户真实数据时如何准备训练数据与建评测体系",
                    "evidence_need": "public",
                    "public_query": "post-training evaluation without real customer data",
                    "source_refs": [{"segment_id": s1["id"], "revision": s1["revision"]}],
                    "grounding_quote": s1["text"],
                },
                {
                    "kind": "create_question",
                    "title": "缺乏真实数据时如何判断后训练模型好坏及目标标准",
                    "evidence_need": "public",
                    "public_query": "LLM post-training evaluation criteria without real data",
                    "source_refs": [{"segment_id": s2["id"], "revision": s2["revision"]}],
                    "grounding_quote": s2["text"],
                },
            ]))

            # 2) ASR spelling fix split within 60s (GM5.4 -> GLM 5.4) merges, while distinct models stay split.
            wb.utterance(owner, mid, Utterance(text="听说有个新模型 GM5.4 排第二。"))
            wb.utterance(owner, mid, Utterance(text="不对，是 GLM 5.4，另外还有 Grok 4.7 和 DeepSeek 4.1 Pro。"))
            w2 = wb.coordinator_work(agent, lane="realtime")
            s3, s4 = w2["segments"][-2], w2["segments"][-1]
            wb.commit_decisions(agent, w2, Decisions(actions=[
                {
                    "kind": "create_question",
                    "title": "GM5.4作为新模型候选的发布状态与评测排名",
                    "evidence_need": "public",
                    "public_query": "GLM 5.4 release benchmark ranking",
                    "source_refs": [{"segment_id": s3["id"], "revision": s3["revision"]}],
                    "grounding_quote": s3["text"],
                },
                {
                    "kind": "create_question",
                    "title": "GLM 5.4作为新模型候选的发布状态与能力",
                    "evidence_need": "public",
                    "public_query": "GLM 5.4 release capability",
                    "source_refs": [{"segment_id": s4["id"], "revision": s4["revision"]}],
                    "grounding_quote": s4["text"],
                },
                {
                    "kind": "create_question",
                    "title": "Grok 4.7作为新模型补充选项的真实情况",
                    "evidence_need": "public",
                    "public_query": "xAI Grok 4.7 model card",
                    "source_refs": [{"segment_id": s4["id"], "revision": s4["revision"]}],
                    "grounding_quote": s4["text"],
                },
                {
                    "kind": "create_question",
                    "title": "DeepSeek 4.1 Pro作为新模型候选的真实发布情况与能力",
                    "evidence_need": "public",
                    "public_query": "DeepSeek 4.1 Pro release capability",
                    "source_refs": [{"segment_id": s4["id"], "revision": s4["revision"]}],
                    "grounding_quote": s4["text"],
                },
            ]))

            # 3) Internal team evaluation ranking mislabeled as mixed gets downgraded to internal without query.
            wb.utterance(owner, mid, Utterance(text="张昌测的那套题里除本团队外谁排第一？"))
            w3 = wb.coordinator_work(agent, lane="realtime")
            s5 = w3["segments"][-1]
            wb.commit_decisions(agent, w3, Decisions(actions=[
                {
                    "kind": "create_question",
                    "title": "张商相关问题答案中除本团队外GPT排名第一的评测来源与其余排名",
                    "evidence_need": "mixed",
                    "public_query": "GPT ranking evaluation source benchmark",
                    "source_refs": [{"segment_id": s5["id"], "revision": s5["revision"]}],
                    "grounding_quote": s5["text"],
                },
            ]))

            questions = wb.snapshot(owner, mid)["questions"]
            titles = [q["title"] for q in questions]
            self.assertEqual(len(questions), 5, f"unexpected question count: {titles}")
            internal_q = next(q for q in questions if "除本团队外" in q["title"])
            self.assertEqual(internal_q["evidence_need"], "internal")
            self.assertEqual(internal_q["public_query"], "")

    def test_v15_summary_prompt_enforces_single_homophone_spelling(self):
        for prompt in (SUMMARY_SYSTEM, SUMMARY_REVIEW_SYSTEM):
            self.assertIn("统一为单一写法", prompt)
            self.assertIn("同音变体", prompt)

    def test_v17_coordinator_prompt_preserves_external_model_recall_and_cross_turn_anchor_guidance(self):
        self.assertIn("只要发言人点名了外部模型、产品或选型候选", COORDINATOR_SYSTEM)
        self.assertIn("只要existing_questions尚未覆盖该具体模型，仍应分别建题", COORDINATOR_SYSTEM)
        self.assertIn("source_refs必须至少包含一个本批is_new=true的新发言ID及版本", COORDINATOR_SYSTEM)
        self.assertNotIn("禁止短时间内另起重复新卡", COORDINATOR_SYSTEM)
        self.assertNotIn("某同事测的题集里除本团队外谁排第一", COORDINATOR_SYSTEM)

    def test_v17_parse_detection_anchors_real_cross_turn_proposal_while_keeping_correction_strict(self):
        old_seg_a = {"id": "s-117", "revision": 19, "event_seq": 10, "is_new": False,
                     "text": "有几个选择吧，GPT6.2 的 Soar 和 Gemini 的 Nai。"}
        old_seg_b = {"id": "s-118", "revision": 15, "event_seq": 11, "is_new": False,
                     "text": "如果必须再加，可以考虑 Grok 的 4.7。"}
        new_seg_c = {"id": "s-119", "revision": 23, "event_seq": 12, "is_new": True,
                     "text": "如果咱争的话，可能就这几个选择，以国外模型为主。"}
        segments = [old_seg_a, old_seg_b, new_seg_c]
        options = quote_options(segments, 11)
        self.assertEqual(len(options), 1)
        new_qid = options[0]["id"]

        proposal = {
            "kind": "candidate",
            "title": "GPT6.2 Soar、Gemini Nai、Grok 4.7 能力对比",
            "evidence_need": "public",
            "external_fact": "GPT6.2 Soar、Gemini Nai、Grok 4.7 实际能力与可用性",
            "public_query": "GPT6.2 Soar Gemini Nai Grok 4.7 大模型 能力对比",
            "source_refs": [
                {"segment_id": "s-117", "revision": 19},
                {"segment_id": "s-118", "revision": 15},
            ],
            "grounding_quote_id": new_qid,
        }

        real_work = {
            "cursor": 12,
            "meeting": {"coordinator_cursor": 11, "data_scope": "real"},
            "segments": segments,
            "questions": [],
        }
        parsed_real = parse_detection({"actions": [proposal]}, real_work, options)
        self.assertFalse(parsed_real.failures)
        self.assertEqual(len(parsed_real.actions), 1)
        self.assertEqual(
            [(r.segment_id, r.revision) for r in parsed_real.actions[0].source_refs],
            [("s-117", 19), ("s-118", 15), ("s-119", 23)],
        )

        # Strict guards: synthetic mode, correction tasks, and invalid quote_id still reject with source_not_in_new_segment
        synth_work = {
            **real_work,
            "meeting": {"coordinator_cursor": 11, "data_scope": "synthetic"},
        }
        parsed_synth = parse_detection({"actions": [proposal]}, synth_work, options)
        self.assertEqual(parsed_synth.failures[0]["issues"][0]["code"], "source_not_in_new_segment")

        corr_work = {
            **real_work,
            "detection_task": {"kind": "correction", "proposal": proposal},
        }
        parsed_corr = parse_detection({"actions": [proposal]}, corr_work, options)
        self.assertEqual(parsed_corr.failures[0]["issues"][0]["code"], "source_not_in_new_segment")

        bad_qid_proposal = {**proposal, "grounding_quote_id": "qdeadbe"}
        parsed_bad = parse_detection({"actions": [bad_qid_proposal]}, real_work, options)
        self.assertEqual(parsed_bad.failures[0]["issues"][0]["code"], "source_not_in_new_segment")

    def test_v17_unnamed_standard_adds_gbt_query_and_falls_back_to_related_standard_without_short_circuit(self):
        from live.original_evidence import related_standard_sources, target_for, with_original_evidence

        q_unnamed = {
            "title": "群里所发国标中关于大模型评测框架的核心要求与方向是什么",
            "public_query": "大模型 评测框架 国家标准 要求 方向",
            "evidence_need": "public",
            "original_target": {"kind": "standard", "identifier": "", "section": "", "issuer": ""},
        }
        target = target_for(q_unnamed)
        queries = build_search_queries(q_unnamed, target, q_unnamed["public_query"])
        self.assertEqual(queries[0], "大模型 评测框架 国家标准 要求 方向")
        self.assertIn("大模型 评测框架 国家标准 要求 方向 GB/T", queries)

        # Already contains GB/T or targets a named clause -> no duplicate GB/T suffix
        q_has_gb = {**q_unnamed, "public_query": "大模型 评测框架 GB/T 国家标准"}
        has_gb_queries = build_search_queries(q_has_gb, target_for(q_has_gb), q_has_gb["public_query"])
        self.assertEqual(has_gb_queries[0], "大模型 评测框架 GB/T 国家标准")
        self.assertFalse(any(q.endswith("GB/T") for q in has_gb_queries))
        q_clause = {"title": "群里所发国标第3.2条具体要求原文是什么", "public_query": "国标 3.2 原文"}
        clause_queries = build_search_queries(q_clause, target_for(q_clause), q_clause["public_query"])
        self.assertEqual(clause_queries, ["国标 3.2 原文"])

        # Sources talk about AI large-model evaluation national standard work without an explicit GB/T ID
        std_quote_1 = "中国信通院人工智能标委会围绕大模型评测框架提出准确性、安全性与工程可用性评估方向。"
        std_quote_2 = "国家标准研制计划明确大模型评测体系覆盖通用能力测试、行业适配验证与风险合规审查。"
        raw_items = [
            {"url": "https://miittc1.caict.ac.cn/news/std-framework", "title": "大模型评测框架标准化动态", "content": std_quote_1 + " 更多标准化推进细节说明与具体评测指标规范介绍文本。".ljust(50, "。")},
            {"url": "https://www.spc.org.cn/info/ai-standard", "title": "人工智能国家标准评测体系建设方向", "content": std_quote_2 + " 标准编写组相关要求与产业落地验证方案说明文本。".ljust(50, "。")},
            {"url": "https://example.org/blog/eval", "title": "大模型国标评测方向梳理", "content": "国家标准草案聚焦评测指标体系与可信安全核验，具体编号待正式发布确认。" + "行业评测生态建设补充说明。".ljust(50, "。")},
        ]
        self.assertEqual(len(related_standard_sources(target, read_sources(raw_items))), 3)
        self.assertEqual(related_standard_sources(target_for(q_clause), read_sources(raw_items)), [])

        search = Mock()
        search.search.return_value = raw_items
        model = Mock(answer=Mock(return_value={
            "answer": "公开标准动态显示大模型评测框架主要关注准确性、安全性与行业适配（编号未确认）。",
            "evidence_status": "supported",
            "claims": [{"source_id": "source-1", "text": "标委会提出准确性、安全性等评测方向。", "quote": std_quote_1}],
            "brief": {
                "short_answer": "公开标准资料聚焦准确性、安全性与工程可用性方向，具体国标编号待核对原文件。",
                "key_points": [{"text": "关注准确性、安全性与可用性。", "kind": "fact", "claim_indices": [1]}],
                "caveat": "公开资料。",
            },
            "uncertainty": [],
        }))
        raw_res = Researcher(search, model).run({"data_scope": "real"}, q_unnamed, lambda _: None)
        model.answer.assert_called_once()
        self.assertEqual(raw_res["evidence_status"], "mixed")
        self.assertIn("编号未确认", model.answer.call_args.args[1]["candidate_standard_hint"])
        pub_res = with_original_evidence(q_unnamed, raw_res)
        self.assertEqual(pub_res["original_evidence"]["state"], "related_standard")
        self.assertEqual(pub_res["original_evidence"]["label"], "参考公开标准动态（编号未确认）")
        self.assertTrue(pub_res["claims"])

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            wb = create_app(root / "state.sqlite3", {
                "TESTING": True,
                "WORKBENCH_ROOT": root / "meetings",
                "WORKBENCH_CAPABILITIES": {"model_enabled": True, "search_enabled": True, "debounce_seconds": 0},
            }).extensions["workbench"]
            members = wb.store.seed(fixture=True)["members"]
            owner, agent = [wb.store.authenticate(m["token"]) for m in (members[0], members[-1])]
            mid = wb.create(owner, NewMeeting(
                title="未编号国标兜底验证", data_scope="real",
                permissions=MeetingPermissions(model=True, search=True, auto_search=True),
            ))["id"]
            wb.utterance(owner, mid, Utterance(segment_id="gb-unnamed", text="群里所发国标中关于大模型评测框架的核心方向有哪些？"))
            coord = wb.coordinator_work(agent)
            wb.commit_decisions(agent, coord, Decisions.model_validate({"actions": [{
                "kind": "create_question",
                "title": q_unnamed["title"],
                "public_query": q_unnamed["public_query"],
                "evidence_need": "public",
                "source_refs": [{"segment_id": s["id"], "revision": s["revision"]} for s in coord["segments"]],
                "grounding_quote": coord["segments"][0]["text"],
                "original_target": {"kind": "standard", "identifier": "", "section": "", "issuer": ""},
            }]}))
            work = wb.claim(agent)
            saved = wb.finish(agent, work, raw_res)
            self.assertEqual(saved["state"], "completed")
            self.assertEqual(saved["result"]["original_evidence"]["state"], "related_standard")
            doc = wb.artifact(owner, saved["artifact_id"])["content"]
            self.assertIn("参考公开标准动态（编号未确认）", doc)
            self.assertNotIn("本次搜索未返回可核验的网页正文", doc)

        # Clause-level request without standard identifier still stays strictly unverified
        clause_res = with_original_evidence(q_clause, raw_res)
        self.assertEqual(clause_res["original_evidence"]["state"], "unverified")
        self.assertEqual(clause_res["evidence_status"], "insufficient")
        self.assertEqual(clause_res["claims"], [])


if __name__ == "__main__":
    unittest.main()
