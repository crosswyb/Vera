"""Regression tests for v0.2.3 (build 72) real-meeting evaluation fixes (V-27..V-30)."""

import tempfile
import time
import unittest
from pathlib import Path

from unittest.mock import Mock

from live.detection import parse_detection, quote_options
from live.meeting_archive import render_transcript
from live.original_evidence import target_for, with_original_evidence
from live.source_reader import DemoResearcher, Researcher
from live.transcript_refiner import COMMON_TECH_HOTWORDS, collect_speech_hotwords
from live.workbench import Workbench
from live.workbench_contracts import (
    AudioEvent,
    AudioImport,
    EditQuestion,
    NewMeeting,
    NewQuestion,
    RecordingStart,
    Utterance,
)
from live.workbench_runtime import COORDINATOR_SYSTEM, SUMMARY_REVIEW_SYSTEM
from tests.workbench_search_fixture import create_app


class Build72EvalFixesTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.app = create_app(
            self.root / "state.sqlite3",
            {
                "TESTING": True,
                "WORKBENCH_ROOT": self.root / "meetings",
                "WORKBENCH_SETTINGS_PATH": self.root / "providers.json",
                "WORKBENCH_SPEECH_TOKEN": "native-speech-token",
                "WORKBENCH_CAPABILITIES": {
                    "audio_enabled": True,
                    "model_enabled": True,
                    "search_enabled": True,
                    "debounce_seconds": 0,
                },
            },
        )
        self.store = self.app.extensions["live_store"]
        seed = self.store.seed(fixture=True)
        self.owner, self.member, _, self.agent = [
            self.store.authenticate(m["token"]) for m in seed["members"]
        ]
        self.wb = self.app.extensions["workbench"]
        self.client = self.app.test_client()
        self.owner_headers = {"Authorization": "Bearer fixture-owner-0"}
        self.agent_headers = {
            "Authorization": "Bearer " + seed["members"][-1]["token"],
            "X-ZSJH-Speech-Token": "native-speech-token",
        }

    def test_v30_model_switch_prevents_deadlocked_memory_jobs_and_surfaces_reauth_candidates(self):
        # 0. Configure initial text model A so model.configured is True.
        init_settings = self.client.get("/live/v2/settings", headers=self.owner_headers).get_json()
        init_save = self.client.put(
            "/live/v2/settings",
            headers=self.owner_headers,
            json={
                "revision": init_settings["revision"],
                "keep_original_caf": False,
                "model": {
                    "provider": "deepseek",
                    "base_url": "https://api.deepseek.com",
                    "name": "deepseek-flash",
                    "api_key": "synthetic-key-a",
                    "enabled": True,
                },
                "search": {
                    "provider": "deepseek",
                    "base_url": "https://api.deepseek.com",
                    "enabled": True,
                    "use_model_key": True,
                },
            },
        )
        self.assertEqual(init_save.status_code, 200)

        # 1. Enable business memory with learn_future=True under initial model recipient A.
        bm_init = self.client.get("/live/v2/settings/business-memory", headers=self.owner_headers).get_json()
        rec_a = bm_init["recipient"]["recipient_id"]
        enable_res = self.client.put(
            "/live/v2/settings/business-memory",
            headers=self.owner_headers,
            json={
                "recipient_id": rec_a,
                "enabled": True,
                "learn_future": True,
                "allow_archive_sources": True,
            },
        )
        self.assertEqual(enable_res.status_code, 200)
        self.assertTrue(enable_res.get_json()["recipient_match"])

        # 2. Switch active text model in AI settings -> active recipient changes to B.
        cur_settings = self.client.get("/live/v2/settings", headers=self.owner_headers).get_json()
        save_res = self.client.put(
            "/live/v2/settings",
            headers=self.owner_headers,
            json={
                "revision": cur_settings["revision"],
                "keep_original_caf": False,
                "model": {
                    "provider": "deepseek",
                    "base_url": "https://api.deepseek.com",
                    "name": "deepseek-v4-pro",
                    "api_key": "synthetic-key-b",
                    "enabled": True,
                },
                "search": {
                    "provider": "deepseek",
                    "base_url": "https://api.deepseek.com",
                    "enabled": True,
                    "use_model_key": True,
                },
            },
        )
        self.assertEqual(save_res.status_code, 200)

        # 3. Create and end a real meeting after model switch: schedule() must NOT enqueue a deadlocked job under rec_a.
        meeting = self.wb.create(self.owner, NewMeeting(title="换模型后新例会", data_scope="real"))
        mid = meeting["id"]
        self.wb.utterance(self.owner, mid, Utterance(segment_id="s1", text="梧桐项目统一采用新网关标准。"))
        self.wb.control(self.owner, mid, "end")

        with self.store.transaction() as db:
            deadlocked_job = self.wb.business_memory._read(
                db, "wb_business_memory_job", f"{self.owner['project_id']}:{mid}"
            )
        self.assertIsNone(deadlocked_job)

        # 4. Also simulate an older meeting that was already left in queued under rec_a before the upgrade.
        legacy = self.wb.create(self.owner, NewMeeting(title="升级前遗留排队会议", data_scope="real"))
        legacy_mid = legacy["id"]
        self.wb.utterance(self.owner, legacy_mid, Utterance(segment_id="s1", text="青松专项首批交付在十二月底完成。"))
        self.wb.control(self.owner, legacy_mid, "end")
        with self.store.transaction() as db:
            self.store._put(
                db,
                "wb_business_memory_job",
                f"{self.owner['project_id']}:{legacy_mid}",
                {
                    "meeting_id": legacy_mid,
                    "project_id": self.owner["project_id"],
                    "recipient_id": rec_a,
                    "epoch": "old-epoch",
                    "grant_id": "old-grant",
                    "learning_revision": 10,
                    "review_pipeline": 10,
                    "status": "queued",
                    "processed": 0,
                    "total": 1,
                    "cursor": 0,
                    "created_at": time.time(),
                    "after": time.time(),
                },
            )

        # 5. Inspect business memory snapshot under recipient B: recipient_match is False and both meetings appear in reauth_candidate_ids.
        bm_mismatch = self.client.get("/live/v2/settings/business-memory", headers=self.owner_headers).get_json()
        rec_b = bm_mismatch["recipient"]["recipient_id"]
        self.assertNotEqual(rec_a, rec_b)
        self.assertTrue(bm_mismatch["enabled"])
        self.assertFalse(bm_mismatch["recipient_match"])
        self.assertIn(mid, bm_mismatch["reauth_candidate_ids"])
        self.assertIn(legacy_mid, bm_mismatch["reauth_candidate_ids"])

        # 6. Re-authorize under recipient B + backfill reauth_candidate_ids -> stale rec_a job cancelled and new rec_b jobs queued & claimable.
        reauth_res = self.client.put(
            "/live/v2/settings/business-memory",
            headers=self.owner_headers,
            json={
                "recipient_id": rec_b,
                "enabled": True,
                "learn_future": True,
                "allow_archive_sources": True,
            },
        )
        self.assertEqual(reauth_res.status_code, 200)
        reauth_json = reauth_res.get_json()
        self.assertTrue(reauth_json["recipient_match"])
        self.assertNotIn("reauth_candidate_ids", reauth_json)

        backfill_res = self.client.post(
            "/live/v2/settings/business-memory/backfill",
            headers=self.owner_headers,
            json={
                "recipient_id": rec_b,
                "meeting_ids": bm_mismatch["reauth_candidate_ids"],
            },
        )
        self.assertEqual(backfill_res.status_code, 200)
        # Ensure no seeded fixture meeting remains active before claiming learning work.
        with self.store.transaction() as db:
            active_ids = [
                row[0]
                for row in db.execute(
                    "SELECT id FROM records WHERE kind='wb_meeting' AND json_extract(data,'$.state')='active'"
                ).fetchall()
            ]
        for active_id in active_ids:
            self.wb.control(self.owner, active_id, "end")
        claimed = self.wb.business_memory.claim(self.agent, rec_b)
        self.assertIsNotNone(claimed)
        self.assertIn(claimed["meeting_id"], {mid, legacy_mid})

    def test_v27_hotwords_strip_default_audio_filename_uuid_noise_and_include_graph_db_terms(self):
        for term in ("Neo4j", "Cypher", "BGE", "PGVector", "PostgreSQL", "Milvus", "GraphRAG", "LangGraph"):
            self.assertIn(term, COMMON_TECH_HOTWORDS)

        noisy_meeting = self.wb.create(
            self.owner,
            NewMeeting(
                title="01-原始音频-microphone-D05A1714-1894-4203-B0A8-2D31C5BF4955",
                input_kind="audio_file",
                data_scope="real",
            ),
        )
        imp = self.wb.begin_import(
            self.agent,
            noisy_meeting["id"],
            AudioImport(
                import_id="imp-uuid-1",
                file_name="01-原始音频-microphone-D05A1714-1894-4203-B0A8-2D31C5BF4955.caf",
                duration_ms=60000,
                bytes=102400,
                provider="qwen_local",
            ),
        )
        hotwords = imp["audio_import"]["hotwords"]
        for forbidden in ("原始音频", "microphone", "D05A1714", "B0A8-2D31C5BF4955", "2D31C5BF4955"):
            self.assertNotIn(forbidden, hotwords)
        self.assertIn("Neo4j", hotwords)
        self.assertIn("BGE", hotwords)
        self.assertLessEqual(len(hotwords), 40)
        self.assertLessEqual(len("、".join(hotwords).encode("utf-8")), 400)

        # Truncated directory-style UUID prefix must also be stripped while real domain/model names remain.
        mixed_meeting = self.wb.create(
            self.owner,
            NewMeeting(
                title="01-原始音频-microphone-D05A1714-1894-4203-B0-fc134457 梧桐平台 BGE-M3 A100",
                data_scope="real",
            ),
        )
        with self.store.read_transaction() as db:
            mixed_hw = collect_speech_hotwords(self.wb, db, mixed_meeting)
        self.assertIn("梧桐平台", mixed_hw)
        self.assertIn("BGE-M3", mixed_hw)
        self.assertIn("A100", mixed_hw)
        self.assertNotIn("原始音频", mixed_hw)
        self.assertNotIn("fc134457", mixed_hw)
        self.assertNotIn("D05A1714-1894-4203-B0-fc134457", mixed_hw)

    def test_v28_archive_file_skips_identical_v3_while_preserving_manual_disk_edits(self):
        m = self.wb.create(self.owner, NewMeeting(title="防重复归档测试", data_scope="real"))
        mid = m["id"]
        # Epoch stops once -> writes v1 transcript
        self.wb.start_recording(self.agent, mid, RecordingStart(recording_id="e1", sources=["system"]))
        self.wb.audio(
            self.agent,
            mid,
            AudioEvent(
                meeting_id=mid,
                capture_epoch="e1",
                stream_id="system-e1",
                seq=1,
                type="transcript.final",
                source="system",
                occurred_at="2026-12-10T01:00:00Z",
                segment_id="s1",
                revision=1,
                audio_start_ms=0,
                audio_end_ms=2000,
                text="第一版草稿。",
            ),
        )
        self.wb.archive_meeting(mid)
        # Segment refined -> writes -v2.md
        self.wb.audio(
            self.agent,
            mid,
            AudioEvent(
                meeting_id=mid,
                capture_epoch="e1",
                stream_id="system-e1",
                seq=2,
                type="transcript.final",
                source="system",
                occurred_at="2026-12-10T01:00:02Z",
                segment_id="s1",
                revision=2,
                audio_start_ms=0,
                audio_end_ms=2000,
                text="第二版精转定稿。",
                provider="qwen_local",
            ),
        )
        self.wb.audio(
            self.agent,
            mid,
            AudioEvent(
                meeting_id=mid,
                capture_epoch="e1",
                stream_id="system-e1",
                seq=3,
                type="audio.recording",
                source="system",
                occurred_at="2026-12-10T01:00:03Z",
                state="saved",
                audio_end_ms=2000,
            ),
        )
        self.wb.audio(
            self.agent,
            mid,
            AudioEvent(
                meeting_id=mid,
                capture_epoch="e1",
                stream_id="system-e1",
                seq=4,
                type="audio.status",
                source="system",
                occurred_at="2026-12-10T01:00:03Z",
                state="stopped",
            ),
        )
        snap_before_end = self.wb.snapshot(self.owner, mid)["meeting"]
        self.assertTrue(snap_before_end["base_files"]["transcript"]["path"].endswith("02-全量转录-v2.md"))

        # Ending the meeting with no further transcript change MUST NOT write an identical -v3.md!
        ended = self.wb.control(self.owner, mid, "end")
        self.assertTrue(ended["base_files"]["transcript"]["path"].endswith("02-全量转录-v2.md"))
        meeting_dir = self.wb.writer.path(ended["directory"])
        self.assertFalse((meeting_dir / "02-全量转录-v3.md").exists())

        # If a user manually edits -v2.md on disk, a subsequent archive MUST preserve it and write -v3.md.
        v2_path = meeting_dir / "02-全量转录-v2.md"
        v2_path.write_text("人工批注版转录", encoding="utf-8")
        with self.store.transaction() as db:
            stored = self.store._get(db, "wb_meeting", mid)
            stored["summary"] = {}
            self.wb._save(db, stored)
        rearchived = self.wb.archive_meeting(mid)
        self.assertEqual(v2_path.read_text(encoding="utf-8"), "人工批注版转录")
        self.assertTrue(rearchived["base_files"]["transcript"]["path"].endswith("02-全量转录-v3.md"))

    def test_v28_render_transcript_accumulates_multi_epoch_clock_without_double_counting_dual_tracks(self):
        meeting = {
            "id": "wb-multi-epoch",
            "title": "跨段续录时钟验证",
            "recordings": [
                {"id": "ep1:system", "epoch": "ep1", "source": "system", "state": "saved", "duration_ms": 1841005},
                {"id": "ep1:microphone", "epoch": "ep1", "source": "microphone", "state": "saved", "duration_ms": 1840900},
                {"id": "ep2:system", "epoch": "ep2", "source": "system", "state": "saved", "duration_ms": 461921},
            ],
        }
        segments = [
            {
                "id": "ep1:system:s1",
                "revision": 1,
                "capture_epoch": "ep1",
                "source": "system",
                "provider": "qwen_local",
                "audio_start_ms": 1835000,
                "audio_end_ms": 1840000,
                "occurred_at": "2026-12-10T10:13:12Z",
                "text": "暂停前最后一句。",
            },
            {
                "id": "ep2:system:s1",
                "revision": 1,
                "capture_epoch": "ep2",
                "source": "system",
                "provider": "qwen_local",
                "audio_start_ms": 320,
                "audio_end_ms": 5400,
                "occurred_at": "2026-12-10T10:13:25Z",
                "text": "恢复采集后第一句。",
            },
        ]
        rendered = render_transcript(meeting, segments)
        self.assertIn("## S0001 · 00:30:35 · 电脑声音", rendered)
        # 1,841,005ms + 320ms = 1,841,325ms -> 00:30:41 (not 00:00:00 and not double-counted 01:01:21)
        self.assertIn("## S0002 · 00:30:41 · 电脑声音", rendered)
        self.assertNotIn("## S0002 · 00:00:00", rendered)

    def test_v28_revised_question_uses_updated_title_in_new_version_filename_preserving_v1(self):
        syn = self.wb.create(self.owner, NewMeeting(title="合成改题文件验证", data_scope="synthetic"))
        mid = syn["id"]
        self.wb.demo(self.owner, mid)
        q = self.wb.question(self.owner, mid, NewQuestion(title="AUFG组件中存储的切片内容是什么"))
        w1 = self.wb.claim(self.agent)
        r1 = DemoResearcher().run(w1["meeting"], w1["question"], lambda _s: None)
        self.wb.finish(self.agent, w1, r1)
        doc_v1 = self.wb.snapshot(self.owner, mid)["documents"][0]
        self.assertIn("AUFG组件中存储的切片内容是什么", doc_v1["path"])
        v1_disk_path = self.wb.writer.path(doc_v1["path"])
        self.assertTrue(v1_disk_path.is_file())

        # Revise title to Neo4j -> v2 document uses updated title while v1 stays preserved on disk & in history.
        self.wb.edit(
            self.owner,
            q["id"],
            EditQuestion(expected_version=1, title="Neo4j组件中存储的切片内容是什么"),
        )
        w2 = self.wb.claim(self.agent)
        r2 = DemoResearcher().run(w2["meeting"], w2["question"], lambda _s: None)
        self.wb.finish(self.agent, w2, r2)
        doc_v2 = self.wb.snapshot(self.owner, mid)["documents"][0]
        self.assertIn("Neo4j组件中存储的切片内容是什么", doc_v2["path"])
        self.assertTrue(doc_v2["path"].endswith("-v2-g2.md"))
        self.assertTrue(self.wb.writer.path(doc_v2["path"]).is_file())
        self.assertTrue(v1_disk_path.is_file())
        self.assertEqual(doc_v2["history"][0]["path"], doc_v1["path"])

    def test_v29_rolling_defined_terms_filters_trivial_self_referential_repetition(self):
        meeting = {"rolling_state": {}}
        work = {
            "meeting": {"coordinator_cursor": 0},
            "segments": [
                {"id": "s1", "event_seq": 1, "text": "满负荷指的是工厂的满负荷。"},
                {"id": "s2", "event_seq": 2, "text": "切片是指这个切片。"},
                {"id": "s3", "event_seq": 3, "text": "SLI是指服务等级指标。"},
                {"id": "s4", "event_seq": 4, "text": "满负荷定义为日加工量达到额定上限的连续运行状态。"},
            ],
        }
        Workbench._update_rolling_state(meeting, work, [])
        terms = meeting["rolling_state"]["defined_terms"]
        self.assertNotIn("切片", terms)
        self.assertEqual(terms.get("SLI"), "服务等级指标")
        self.assertEqual(terms.get("满负荷"), "日加工量达到额定上限的连续运行状态")
        self.assertIn("严禁将孤立ASR同音错词直接作为确定专名写入纪要", SUMMARY_REVIEW_SYSTEM)

    def test_v18_methodology_definition_not_short_circuited_while_formal_definition_verified(self):
        # 1. Methodological "如何定义 / 定义与管理" questions must NOT trigger formal definition short-circuit,
        #    even when "官方" appears in a noun like "官方口径" or original_target was loosely tagged.
        for q_method in (
            {
                "title": "数据治理中“官方口径”应如何定义与管理",
                "public_query": "数据治理 指标官方口径 定义与管理 方法",
            },
            {
                "title": "数据治理中“官方口径”应如何定义与管理",
                "public_query": "数据治理 指标官方口径 定义与管理 方法",
                "original_target": {"kind": "definition", "identifier": "官方口径"},
            },
            {
                "title": "企业数据指标的规范口径应该怎么定义",
                "public_query": "企业数据指标 规范口径 定义流程",
            },
        ):
            self.assertIsNone(target_for(q_method), f"unexpected target for: {q_method}")

        # Verify end-to-end Researcher synthesizes all readable web sources instead of 2s short-circuiting.
        from live.workbench_contracts import Decisions

        syn = self.wb.create(self.owner, NewMeeting(title="数据治理方法论验证", data_scope="synthetic"))
        mid = syn["id"]
        self.wb.utterance(
            self.owner,
            mid,
            Utterance(segment_id="s1", text="咱们数据治理里“官方口径”到底应该如何定义与管理？"),
        )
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
                            "title": "数据治理中“官方口径”应如何定义与管理",
                            "evidence_need": "mixed",
                            "external_fact": "业界数据治理中指标官方口径的定义流程与归口管理机制",
                            "public_query": "数据治理 指标官方口径 定义与管理 方法",
                            "grounding_quote": "咱们数据治理里“官方口径”到底应该如何定义与管理？",
                            "source_refs": refs,
                        }
                    ]
                }
            ),
        )
        work = self.wb.claim(self.agent)
        quote = "指标统一口径需明确业务归口部门、计算逻辑、更新周期与版本变更审批流程。"
        items = [
            {
                "title": "企业数据治理指标体系实践指南",
                "url": "https://example.org/data-governance/metrics-guide",
                "content": (
                    "数据指标治理实践手册：在大型组织的数据资产建设中，防止同名异义与异名同义是核心治理环节。\n"
                    f"{quote}\n"
                    "所有经业务委员会认定的主指标均须通过统一主数据与指标目录对外发布，确保跨部门报表核算一致。"
                ),
                "date": "2026-01-15",
            }
        ]
        search = Mock(search=Mock(return_value=items))
        model = Mock(
            answer=Mock(
                return_value={
                    "answer": "数据治理中统一指标口径需由归口部门界定计算规则并纳入变更审批。",
                    "evidence_status": "supported",
                    "claims": [{"source_id": "source-1", "text": "需明确归口部门与计算逻辑。", "quote": quote}],
                    "brief": {
                        "short_answer": "通过明确业务归口部门、计算逻辑与版本审批机制来定义和管理指标口径。",
                        "key_points": [{"text": "明确归口与审批。", "kind": "fact", "claim_indices": [1]}],
                        "caveat": "需结合组织架构落地。",
                    },
                }
            )
        )
        res = Researcher(search, model).run(work["meeting"], work["question"], lambda _s: None)
        pub = with_original_evidence(work["question"], res)
        model.answer.assert_called_once()
        self.assertEqual(pub["evidence_status"], "mixed")
        self.assertNotIn("original_evidence", pub)
        self.assertNotIn("尚不能确认所问原文", pub["brief"]["short_answer"])

        # 2. Genuine authoritative publisher definition lookups MUST still trigger kind="definition".
        q_w3c = {
            "title": "W3C 对 Web Annotation 的官方定义是什么？",
            "public_query": "W3C Web Annotation 定义",
        }
        w3c_target = target_for(q_w3c)
        self.assertIsNotNone(w3c_target)
        self.assertEqual(w3c_target["kind"], "definition")
        self.assertEqual(w3c_target["identifier"], "Web Annotation")

    def test_v21_coordinator_prompt_and_detection_align_in_context_garbled_acronyms_and_block_cross_domain_homophones(self):
        # 1. Prompt guardrails preserve unknown-model non-hallucination while enforcing in-context ASR alignment
        #    and cross-domain isolated homophone suppression.
        self.assertIn("脱离全会行业语境的单句孤立ASR同音错词", COORDINATOR_SYSTEM)
        self.assertIn("严禁按该跨界错词盲目建题或发起偏离主题的公网检索", COORDINATOR_SYSTEM)
        self.assertIn("必须结合上下文还原显式已出现的ASR错听缩写或专名", COORDINATOR_SYSTEM)
        self.assertIn("如不得把Soul/Sol改写为Sonnet", COORDINATOR_SYSTEM)

        # 2. Verify parse_detection + commit_decisions cleanly accept an aligned entity title/query
        #    referencing both the preceding accurate segment (S0234 Neo4j) and new garbled segment (S0235 AUFG).
        m = self.wb.create(
            self.owner,
            NewMeeting(
                title="图数据库架构例会",
                data_scope="real",
                permissions={"model": True, "search": True, "auto_search": True},
            ),
        )
        mid = m["id"]
        self.wb.utterance(
            self.owner,
            mid,
            Utterance(segment_id="s234", text="现在咱们总共用了 BGE、Neo4j、PG 这三个组件。"),
        )
        w_first = self.wb.coordinator_work(self.agent)
        from live.workbench_contracts import Decisions

        self.wb.commit_decisions(self.agent, w_first, Decisions(actions=[]))

        self.wb.utterance(
            self.owner,
            mid,
            Utterance(segment_id="s235", text="那 AUFG 这里边存的是这些切片的什么？"),
        )
        w_second = self.wb.coordinator_work(self.agent)
        opts = quote_options(w_second["segments"], w_second["meeting"]["coordinator_cursor"])
        self.assertEqual(len(opts), 1)
        seg_by_suffix = {s["id"].rsplit(":", 1)[-1]: s for s in w_second["segments"]}
        raw = {
            "actions": [
                {
                    "kind": "create_question",
                    "title": "Neo4j组件中存储的切片内容是什么",
                    "evidence_need": "public",
                    "external_fact": "Neo4j在GraphRAG架构中如何存储文本切片及关联属性",
                    "public_query": "Neo4j GraphRAG 文本切片 Chunk 存储结构",
                    "grounding_quote_id": opts[0]["id"],
                    "source_refs": [
                        {"segment_id": seg_by_suffix["s234"]["id"], "revision": seg_by_suffix["s234"]["revision"]},
                        {"segment_id": seg_by_suffix["s235"]["id"], "revision": seg_by_suffix["s235"]["revision"]},
                    ],
                }
            ]
        }
        batch = parse_detection(raw, w_second, opts)
        self.assertEqual(batch.failures, [])
        self.assertEqual(len(batch.actions), 1)
        self.wb.commit_decisions(self.agent, w_second, Decisions(actions=batch.actions))
        saved_q = self.wb.snapshot(self.owner, mid)["questions"][0]
        self.assertEqual(saved_q["title"], "Neo4j组件中存储的切片内容是什么")
        self.assertEqual(saved_q["public_query"], "Neo4j GraphRAG 文本切片 Chunk 存储结构")


if __name__ == "__main__":
    unittest.main()
