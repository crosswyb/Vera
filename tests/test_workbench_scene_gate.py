"""Track 1 scene_gate, listen-mode 3-layer isolation, override fencing and candidate internal guard tests."""

import tempfile
import time
import unittest
from pathlib import Path

from live.claim_audit import (
    LISTEN_DELEGATION_ONLY_INSTRUCTION,
    is_explicit_delegation_text,
    slice_listen_delegation_segments,
)
from live.detection import DetectionBatch, quote_options
from live.workbench_contracts import (
    AudioImport,
    AudioImportFinish,
    Decisions,
    NewMeeting,
    QuestionDecision,
    SceneGateDecision,
    SourceRef,
    Utterance,
)
from live.workbench_runtime import TextModel, WorkbenchRuntime
from tests.workbench_search_fixture import create_app


class SceneGateAndInternalGuardTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.app = create_app(root / "state.sqlite3", {
            "TESTING": True,
            "WORKBENCH_ROOT": root / "meetings",
            "WORKBENCH_CAPABILITIES": {
                "model_enabled": True,
                "search_enabled": True,
                "debounce_seconds": 0,
                "scene_gate_enabled": True,
                "claim_audit_enabled": True,
            },
        })
        self.wb = self.app.extensions["workbench"]
        self.wb.meeting_ask.sync_recipient()
        seed = self.wb.store.seed(fixture=True)
        self.owner, self.member, _, self.agent = [self.wb.store.authenticate(m["token"]) for m in seed["members"]]
        self.owner_token = seed["members"][0]["token"]
        self.member_token = seed["members"][1]["token"]
        self.client = self.app.test_client()

    def _hdr(self, token):
        return {"Authorization": f"Bearer {token}"}

    def test_explicit_delegation_filter_and_minimal_slice(self):
        cases = [
            ("Vera 帮我查一下生成式人工智能安全国家标准的编号和实施日期", True),
            ("帮我核实一下这个公开规范的最新版本发布时间", True),
            ("小李你把示例表和接口文档发到群里吧", False),
            ("上次老板让我查过这个框架的开源协议", False),
            ("欢迎收听晨光播客，今天请嘉宾聊聊十年前的创业故事", False),
        ]
        for text, expected in cases:
            with self.subTest(text=text):
                self.assertEqual(is_explicit_delegation_text(text), expected)

        segs = [{"id": f"seg-{i}", "event_seq": i, "is_new": True, "text": f"嘉宾闲聊段落{i}"} for i in range(1, 15)]
        segs[8]["text"] = "Vera 帮我核实一下该国家标准的正式实施日期"
        sliced = slice_listen_delegation_segments(segs, cursor=0)
        self.assertEqual([s["id"] for s in sliced], ["seg-7", "seg-8", "seg-9", "seg-10", "seg-11"])

    def test_scene_gate_batching_timeout_quote_id_validation_and_override_fence(self):
        m = self.wb.create(self.owner, NewMeeting(title="合成播客静默测试", data_scope="real"))
        mid = m["id"]
        # <6 short segments (<350 chars) and <15s old -> waits to coalesce initial scene_gate batch
        seg_ids = []
        for i in range(1, 4):
            self.wb.utterance(self.owner, mid, Utterance(segment_id=f"seg-{i}", text=f"欢迎收听晨光人物访谈节目第{i}段。"))
            seg_ids.append(f"manual:{self.owner['id']}:seg-{i}")
        self.assertIsNone(self.wb.coordinator_work(self.agent))

        # Backdate first segment by 20s -> 15s timeout fallback immediately releases scene_gate batch!
        with self.wb.store.transaction() as db:
            seg1 = self.wb.store._get(db, "wb_segment", f"{mid}:{seg_ids[0]}")
            seg1["received_at"] = time.time() - 20.0
            seg1["first_received_at"] = seg1["received_at"]
            self.wb.store._put(db, "wb_segment", f"{mid}:{seg_ids[0]}", seg1)
        work = self.wb.coordinator_work(self.agent)
        self.assertIsNotNone(work)
        self.assertTrue(work["needs_scene_gate"])

        # Valid quote_id -> commits listen mode
        opts = quote_options(work["segments"], work["meeting"]["coordinator_cursor"])
        gate = self.wb.commit_scene_gate(self.agent, work, "listen", opts[0])
        self.assertEqual(gate["mode"], "listen")
        self.assertEqual(gate["quote_id"], opts[0]["id"])
        self.wb.commit_decisions(self.agent, work, Decisions(actions=[]))

        # Non-owner snapshot redacts scene_gate internals to mode only
        member_snap = self.wb.snapshot(self.member, mid)
        self.assertEqual(member_snap["meeting"]["scene_gate"], {"mode": "listen"})
        self.assertEqual(
            self.client.post(f"/live/v2/meetings/{mid}/scene-gate/override", json={}, headers=self._hdr(self.member_token)).status_code,
            403,
        )

        # Listen mode Layer 1: pure podcast segment skips LLM completely and advances cursor!
        self.wb.utterance(self.owner, mid, Utterance(segment_id="seg-4", text="主持人问嘉宾当年做开源项目的感受。"))
        self.assertIsNone(self.wb.coordinator_work(self.agent))
        with self.wb.store.read_transaction() as db:
            m_now = self.wb.store._get(db, "wb_meeting", mid)
            self.assertEqual(m_now["coordinator_cursor"], m_now["semantic_seq"])

        # Listen mode Layer 3: candidate action is unconditionally blocked on write side!
        self.wb.utterance(self.owner, mid, Utterance(segment_id="seg-5", text="Vera 帮我核实一下该国家标准的正式编号。"))
        seg5_id = f"manual:{self.owner['id']}:seg-5"
        del_work = self.wb.coordinator_work(self.agent)
        self.assertIsNotNone(del_work)
        self.assertTrue(del_work["listen_delegation_only"])
        candidate_action = QuestionDecision(
            kind="candidate",
            title="节目嘉宾背景事实",
            source_refs=[SourceRef(segment_id=seg5_id, revision=1)],
            evidence_need="public",
            public_query="嘉宾背景 公开资料",
            grounding_quote="Vera 帮我核实一下该国家标准的正式编号。",
        )
        explicit_action = QuestionDecision(
            kind="create_question",
            title="核实该国家标准的正式编号",
            source_refs=[SourceRef(segment_id=seg5_id, revision=1)],
            evidence_need="public",
            public_query="国家标准 正式编号",
            grounding_quote="Vera 帮我核实一下该国家标准的正式编号。",
        )
        self.wb.commit_detection(
            self.agent,
            del_work,
            DetectionBatch(actions=[candidate_action, explicit_action], raw_count=2, saturated=False),
        )
        snap = self.wb.snapshot(self.owner, mid)
        self.assertEqual([q["title"] for q in snap["questions"]], ["核实该国家标准的正式编号"])

        # Override increments generation (fencing stale in-flight work) and rewinds cursor <=40 segs
        before_gen = snap["meeting"]["generation"]
        ov = self.client.post(f"/live/v2/meetings/{mid}/scene-gate/override", json={}, headers=self._hdr(self.owner_token))
        self.assertEqual(ov.status_code, 200)
        self.assertEqual(ov.get_json()["mode"], "user_override_work")
        after_snap = self.wb.snapshot(self.owner, mid)
        self.assertEqual(after_snap["meeting"]["generation"], before_gen + 1)
        self.assertEqual(after_snap["meeting"]["coordinator_cursor"], 0)
        self.assertEqual(after_snap["meeting"]["coordinator_state"], "pending")

        # Ended meeting override keeps research_paused=True and does not wake coordinator
        self.wb.control(self.owner, mid, "end")
        ov_end = self.client.post(f"/live/v2/meetings/{mid}/scene-gate/override", json={}, headers=self._hdr(self.owner_token))
        self.assertEqual(ov_end.status_code, 200)
        ended_snap = self.wb.snapshot(self.owner, mid)
        self.assertTrue(ended_snap["meeting"]["research_paused"])
        self.assertEqual(ended_snap["meeting"]["coordinator_state"], "idle")

    def test_write_side_blocks_candidate_internal_without_continuation_no_progress_or_dirty_action(self):
        m = self.wb.create(self.owner, NewMeeting(title="合成工作会内部拦截测试", data_scope="real"))
        mid = m["id"]
        seg_ids = []
        for i in range(1, 7):
            self.wb.utterance(self.owner, mid, Utterance(
                segment_id=f"seg-{i}",
                text=f"工作评审第{i}段：内部交付台账与测试排期需要项目组核对。",
            ))
            seg_ids.append(f"manual:{self.owner['id']}:seg-{i}")
        work = self.wb.coordinator_work(self.agent)
        self.assertIsNotNone(work)
        self.wb.commit_scene_gate(self.agent, work, "work", None)

        # Saturated batch of 4 internal candidates: all blocked -> must NOT trigger continuation_no_progress
        # and must NOT dirty-write wb_detection_action!
        work["action_limit"] = 4
        blocked_candidates = [
            QuestionDecision(
                kind="candidate",
                title=f"内部台账核对项{i}",
                source_refs=[SourceRef(segment_id=seg_ids[i - 1], revision=1)],
                evidence_need="internal",
                grounding_quote=f"工作评审第{i}段：内部交付台账与测试排期需要项目组核对。",
            )
            for i in range(1, 5)
        ]
        self.wb.commit_detection(
            self.agent,
            work,
            DetectionBatch(actions=blocked_candidates, raw_count=4, saturated=True),
        )
        with self.wb.store.read_transaction() as db:
            m_now = self.wb.store._get(db, "wb_meeting", mid)
            qs = self.wb._items(db, "wb_question", mid)
            det_actions = self.wb._items(db, "wb_detection_action", mid)
        self.assertIsNone(m_now.get("coordinator_error"))
        self.assertEqual(len(qs), 0)
        self.assertEqual(len(det_actions), 0)

        # Explicit create_question with internal evidence_need IS still allowed!
        self.wb.utterance(self.owner, mid, Utterance(segment_id="seg-7", text="请帮我核对内部测试台账版本号。"))
        seg7_id = f"manual:{self.owner['id']}:seg-7"
        work2 = self.wb.coordinator_work(self.agent)
        explicit_internal = QuestionDecision(
            kind="create_question",
            title="核对内部测试台账版本号",
            source_refs=[SourceRef(segment_id=seg7_id, revision=1)],
            evidence_need="internal",
            grounding_quote="请帮我核对内部测试台账版本号。",
        )
        self.wb.commit_decisions(self.agent, work2, Decisions(actions=[explicit_internal]))
        snap = self.wb.snapshot(self.owner, mid)
        self.assertEqual([q["title"] for q in snap["questions"]], ["核对内部测试台账版本号"])

    def test_runtime_coordinate_scene_gate_work_fail_open_and_listen_recovery_instruction(self):
        class _StubCoordModel(TextModel):
            def __init__(self, config, *, fail_gate=False):
                super().__init__(None, config)
                self.fail_gate = fail_gate
                self.gate_calls = 0
                self.triage_calls = 0
                self.decision_calls = []
                self.raw_systems = []

            def scene_gate(self, work, *, before_request=None, before_dispatch=None):
                self.gate_calls += 1
                if self.fail_gate:
                    raise RuntimeError("simulated gate timeout")
                return SceneGateDecision(mode="work", quote_id=None), quote_options(
                    work["segments"], work["meeting"]["coordinator_cursor"]
                )

            def triage_detection(self, work, *, before_request=None):
                self.triage_calls += 1
                return type("T", (), {"has_signal": True})()

            def decisions(self, work, *, before_request=None, before_dispatch=None):
                self.decision_calls.append([s["id"] for s in work["segments"]])
                first = work["segments"][0]
                return DetectionBatch(
                    actions=[
                        QuestionDecision(
                            kind="create_question",
                            title="核实星桥一期接口延迟实测指标",
                            source_refs=[SourceRef(segment_id=first["id"], revision=1)],
                            evidence_need="public",
                            public_query="星桥 接口延迟 标准",
                            grounding_quote=first["text"],
                        )
                    ],
                    raw_count=1,
                    saturated=False,
                )

        # Bind a loopback ModelService so _check_meeting_client recipient matches the meeting grant
        from live.provider_settings import ModelService
        configured_model = ModelService(
            provider="openai_compatible",
            base_url="http://127.0.0.1:9999/v1",
            name="synth-coord-model",
            api_key="sk-synth-test",
        )
        self.wb.provider_settings.current = self.wb.provider_settings.current.model_copy(
            update={"model": configured_model}
        )
        self.wb.capabilities.update(self.wb.provider_settings.current.capabilities())
        self.wb.capabilities.update({"model_enabled": True, "scene_gate_enabled": True})
        self.wb.meeting_ask.sync_recipient()

        # 1. Both gate=work and gate exception (fail-open) must scan the SAME batch (segs 1..6) without dropping 1..5
        for fail_gate in (False, True):
            with self.subTest(fail_gate=fail_gate):
                m = self.wb.create(self.owner, NewMeeting(title=f"合成首检同批测试-{fail_gate}", data_scope="real"))
                mid = m["id"]
                distinct_texts = [
                    "星桥网关一期并发延迟对外口径是否低于十毫秒需要压测报告。",
                    "云海对象存储三副本切换演练记录目前还没有归档到交付目录。",
                    "华东节点本次采购的国产算力卡显存带宽参数请研发再核对一下。",
                    "老版本客户端鉴权协议升级字段兼容清单本周五前发给测试组。",
                    "投标文件引用的个人信息安全规范现行版本号请法务复核确认。",
                    "一期终验回款节点与高可用故障切换报告必须先闭环再发客户。",
                ]
                for i, text in enumerate(distinct_texts, start=1):
                    self.wb.utterance(self.owner, mid, Utterance(segment_id=f"s-{i}", text=text))
                work = self.wb.coordinator_work(self.agent)
                self.assertIsNotNone(work)
                self.assertTrue(work["needs_scene_gate"])
                model = _StubCoordModel(configured_model, fail_gate=fail_gate)
                runtime = WorkbenchRuntime(self.wb, model=model)
                try:
                    runtime._coordinate(self.agent, work, model=model)
                    self.assertEqual(model.gate_calls, 1)
                    self.assertEqual(len(model.decision_calls), 1)
                    # Starts right at s-1 (never skips pre-gate segments 1..5); realtime batch size caps at 4
                    self.assertTrue(model.decision_calls[0][0].endswith(":s-1"))
                    self.assertEqual(len(model.decision_calls[0]), 4)
                    snap = self.wb.snapshot(self.owner, mid)
                    self.assertEqual(snap["meeting"]["scene_gate"]["mode"], "work")
                    self.assertEqual([q["title"] for q in snap["questions"]], ["核实星桥一期接口延迟实测指标"])
                    # Remaining segments s-5..s-6 are queued for the next batch without re-running scene_gate
                    work_next = self.wb.coordinator_work(self.agent)
                    self.assertIsNotNone(work_next)
                    self.assertFalse(work_next["needs_scene_gate"])
                    self.assertTrue(any(s["id"].endswith(":s-5") and s["event_seq"] > work_next["meeting"]["coordinator_cursor"] for s in work_next["segments"]))
                finally:
                    runtime.close()

        # 2. P1-2 regression: detection_recovery work on a listen meeting must still inject LISTEN_DELEGATION_ONLY_INSTRUCTION
        captured_systems = []

        class _CaptureRecoveryModel(TextModel):
            def __init__(self):
                pass

            def call(self, system, content, **_kwargs):
                captured_systems.append(system)
                return {"actions": []}

        recovery_model = _CaptureRecoveryModel()
        recovery_work = {
            "meeting": {
                "id": "m-listen-rec",
                "coordinator_cursor": 0,
                "scene_gate": {"mode": "listen", "quote_id": "q1"},
            },
            "cursor": 2,
            "lane": "background",
            "segments": [
                {"id": "seg-1", "revision": 1, "event_seq": 1, "source": "system", "text": "主持人访谈嘉宾经历。", "is_new": True},
            ],
            "questions": [],
            "detection_task": {"id": "dt-1", "kind": "scan"},
        }
        recovery_model.decisions(recovery_work)
        self.assertEqual(len(captured_systems), 1)
        self.assertIn(LISTEN_DELEGATION_ONLY_INSTRUCTION, captured_systems[0])

    def test_scene_gate_importing_batching_thresholds_and_eof(self):
        m = self.wb.create(self.owner, NewMeeting(title="合成音频导入分流攒批", data_scope="real", input_kind="audio_file"))
        mid = m["id"]
        self.wb.begin_import(
            self.agent,
            mid,
            AudioImport(import_id="imp-1", file_name="synth.wav", duration_ms=600000, bytes=1024000, provider="apple_local"),
        )
        # 6 segments while importing (<24 segs, <4000 chars) -> even after >3s coalesce age, scene_gate holds batch!
        seg_body = "导入发言常规业务进度同步与交付状态核对说明内容，包含接口验收口径、上线排期与资源核验要点。" * 3
        for i in range(1, 7):
            self.wb.utterance(self.owner, mid, Utterance(segment_id=f"imp-s{i}", text=f"第{i}句：{seg_body}"))
        with self.wb.store.transaction() as db:
            for row in self.wb._items(db, "wb_segment", mid):
                row["received_at"] = time.time() - 10
                self.wb.store._put(db, "wb_segment", row["id"], row)
        self.assertIsNone(self.wb.coordinator_work(self.agent, lane="background"))

        # Reach 24 segments while importing (total ~3000-3600 chars, <4000) -> triggers scene_gate via 24-segment threshold!
        for i in range(7, 25):
            self.wb.utterance(self.owner, mid, Utterance(segment_id=f"imp-s{i}", text=f"第{i}句：{seg_body}"))
        work_24 = self.wb.coordinator_work(self.agent, lane="background")
        self.assertIsNotNone(work_24)
        self.assertTrue(work_24["needs_scene_gate"])

        # Separate import with <24 segments but >=4000 chars -> triggers scene_gate batch via char threshold!
        m_chars = self.wb.create(self.owner, NewMeeting(title="合成音频导入字符阈值分流", data_scope="real", input_kind="audio_file"))
        mid_chars = m_chars["id"]
        self.wb.begin_import(
            self.agent,
            mid_chars,
            AudioImport(import_id="imp-chars", file_name="chars.wav", duration_ms=600000, bytes=1024000, provider="apple_local"),
        )
        for i in range(1, 6):
            self.wb.utterance(self.owner, mid_chars, Utterance(segment_id=f"ch-s{i}", text=f"长段导入第{i}句：" + "业务架构评审说明内容" * 85))
        work_chars = self.wb.coordinator_work(self.agent, lane="background")
        self.assertIsNotNone(work_chars)
        self.assertTrue(work_chars["needs_scene_gate"])

        # Separate short import (<24 segs, <4000 chars) triggers immediately once import finishes (EOF)
        m2 = self.wb.create(self.owner, NewMeeting(title="合成音频导入EOF分流", data_scope="real", input_kind="audio_file"))
        mid2 = m2["id"]
        self.wb.begin_import(
            self.agent,
            mid2,
            AudioImport(import_id="imp-2", file_name="short.wav", duration_ms=30000, bytes=51200, provider="apple_local"),
        )
        for i in range(1, 4):
            self.wb.utterance(self.owner, mid2, Utterance(segment_id=f"eof-s{i}", text=f"短录音第{i}句。"))
        self.assertIsNone(self.wb.coordinator_work(self.agent, lane="background"))
        self.wb.finish_import(self.agent, mid2, AudioImportFinish(import_id="imp-2", state="completed"))
        work_eof = self.wb.coordinator_work(self.agent, lane="background")
        self.assertIsNotNone(work_eof)
        self.assertTrue(work_eof["needs_scene_gate"])


if __name__ == "__main__":
    unittest.main()
