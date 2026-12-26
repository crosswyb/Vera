"""Tests for M3 detection precision: compact IDs, rolling state, Top-K dedup, triage, and answered_in_meeting."""

import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from live.detection import parse_detection, quote_options
from live.model_budget import ModelBudget
from live.provider_settings import ModelService
from live.workbench_contracts import Decisions, MeetingPermissions, NewMeeting, Utterance
from live.workbench_runtime import TextModel, WorkbenchRuntime
from tests.workbench_search_fixture import create_app


class M3DetectionPrecisionTest(unittest.TestCase):
    def test_compact_quote_ids_and_legacy_id_compatibility(self):
        segments = [
            {"id": "s1", "revision": 1, "event_seq": 1, "text": "H200显卡交货周期现在是多少周？"},
            {"id": "s2", "revision": 1, "event_seq": 2, "text": "另外Fun-ASR热词表怎么传？"},
        ]
        options = quote_options(segments, cursor=0)
        self.assertEqual(len(options), 2)
        self.assertTrue(all(o["id"].startswith("q") and len(o["id"]) == 7 for o in options))
        self.assertTrue(options[0]["legacy_id"].startswith("u-"))

        work = {"cursor": 2, "meeting": {"coordinator_cursor": 0}, "segments": segments, "questions": []}
        # Accept compact q<hex>, bare "1", and legacy u-... IDs seamlessly
        for qid_input in (options[0]["id"], "1", options[0]["legacy_id"]):
            with self.subTest(qid_input=qid_input):
                batch = parse_detection({
                    "actions": [{
                        "kind": "candidate",
                        "title": "H200 交货周期",
                        "evidence_need": "public",
                        "external_fact": "H200 当前交货周期",
                        "public_query": "NVIDIA H200 lead time",
                        "grounding_quote_id": qid_input,
                        "source_refs": [{"segment_id": "s1", "revision": 1}],
                    }]
                }, work, options)
                self.assertFalse(batch.failures)
                self.assertEqual(batch.actions[0].grounding_quote_id, options[0]["id"])
                self.assertEqual(batch.actions[0].grounding_quote, "H200显卡交货周期现在是多少周？")

    def test_long_meeting_semantic_topk_keeps_early_matching_question_detailed(self):
        seen = {}
        model = TextModel.__new__(TextModel)
        model.call = lambda _sys, content, **_kw: (seen.update(content), {"actions": []})[1]
        questions = [
            {"id": "q-early-hit", "title": "Fun-ASR 实时语音识别计费单价", "version": 1, "state": "completed",
             "public_query": "Fun-ASR pricing", "source_refs": [{"segment_id": "s0", "revision": 1}]},
            *[
                {"id": f"q-pad-{n}", "title": f"无关日常议题 {n}", "version": 1, "state": "completed",
                 "public_query": f"topic {n}", "source_refs": [{"segment_id": f"sp-{n}", "revision": 1}]}
                for n in range(1, 70)
            ],
        ]
        work = {
            "meeting": {"id": "m1", "coordinator_cursor": 100},
            "cursor": 101,
            "segments": [{"id": "s101", "revision": 1, "event_seq": 101, "text": "Fun-ASR现在的计费单价是多少？"}],
            "questions": questions,
        }
        model.decisions(work)
        listed = seen["existing_questions"]
        self.assertEqual([q["id"] for q in listed], [q["id"] for q in questions])
        self.assertEqual(listed[-1]["public_query"], questions[-1]["public_query"])
        self.assertIn("public_query", listed[0])  # Early semantic hit retained full detail!
        self.assertNotIn("public_query", listed[1])  # Unrelated early question stayed compact!

    def test_rolling_state_and_answered_in_meeting_auto_resolution(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            wb = create_app(root / "state.sqlite3", {
                "TESTING": True,
                "WORKBENCH_ROOT": root / "meetings",
                "WORKBENCH_CAPABILITIES": {"model_enabled": True, "search_enabled": True, "debounce_seconds": 0},
            }).extensions["workbench"]
            members = wb.store.seed(fixture=True)["members"]
            owner, agent = [wb.store.authenticate(m["token"]) for m in (members[0], members[-1])]
            mid = wb.create(owner, NewMeeting(title="状态追踪", data_scope="synthetic"))["id"]
            wb.utterance(owner, mid, Utterance(segment_id="s1", text="天枢指的是内部部署的DeepSeek网关。上线窗口期是哪天？"))
            work1 = wb.coordinator_work(agent)
            s1 = work1["segments"][-1]
            d1 = Decisions.model_validate({"actions": [{
                "kind": "candidate",
                "title": "本次系统的上线窗口期是哪天",
                "evidence_need": "public",
                "external_fact": "上线窗口期",
                "public_query": "launch window",
                "source_refs": [{"segment_id": s1["id"], "revision": s1["revision"]}],
            }]})
            wb.commit_decisions(agent, work1, d1)
            snap1 = wb.snapshot(owner, mid)
            self.assertEqual(snap1["meeting"]["rolling_state"]["defined_terms"]["天枢"], "内部部署的DeepSeek网关")
            qid = snap1["questions"][0]["id"]

            # Next turn answers the question in-meeting
            wb.utterance(owner, mid, Utterance(segment_id="s2", text="刚确认日历，上线窗口最终采用12月15日凌晨两点。"))
            work2 = wb.coordinator_work(agent)
            s2 = work2["segments"][-1]
            d2 = Decisions.model_validate({"actions": [{
                "kind": "revise_question",
                "question_id": qid,
                "expected_version": 1,
                "title": "本次系统的上线窗口期是哪天",
                "scope_changed": False,
                "answered_in_meeting": True,
                "evidence_need": "internal",
                "source_refs": [{"segment_id": s2["id"], "revision": s2["revision"]}],
            }]})
            wb.commit_decisions(agent, work2, d2)
            snap2 = wb.snapshot(owner, mid)
            q = snap2["questions"][0]
            self.assertEqual(q["evidence_need"], "internal")
            self.assertEqual(q["public_query"], "")
            self.assertEqual(q["stage"], "核对会中答复")
            self.assertEqual(len(q["source_refs"]), 2)

    def test_triage_gate_skips_chatter_without_calling_decisions(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            wb = create_app(root / "state.sqlite3", {
                "TESTING": True,
                "WORKBENCH_ROOT": root / "meetings",
                "WORKBENCH_CAPABILITIES": {"model_enabled": True, "debounce_seconds": 0, "detection_triage": True},
            }).extensions["workbench"]
            members = wb.store.seed(fixture=True)["members"]
            owner, agent = [wb.store.authenticate(m["token"]) for m in (members[0], members[-1])]
            config = ModelService(provider="deepseek", api_key="synthetic-triage")
            wb.provider_settings.current = wb.provider_settings.current.model_copy(update={"model": config})
            wb.meeting_ask.sync_recipient()
            mid = wb.create(owner, NewMeeting(title="门控验证", data_scope="real", permissions=MeetingPermissions(model=True)))["id"]
            wb.utterance(owner, mid, Utterance(segment_id="s1", text="好的好的，那我们继续看下一页。"))
            work = wb.coordinator_work(agent, lane="realtime")
            model = TextModel(ModelBudget(root / "u.sqlite3", limit="unlimited"), config)
            model.call = Mock(return_value={"has_signal": False, "has_in_meeting_answer": False, "candidate_quote_ids": []})
            model.decisions = Mock(side_effect=AssertionError("decisions should not be called when triage rejects chatter"))
            runtime = WorkbenchRuntime(wb, model=model)
            try:
                with patch.dict(os.environ, {"VERA_EXPERIMENTAL_MEMORY_DETECTION": "0"}):
                    runtime._coordinate(agent, work, model)
                model.call.assert_called_once()
                snap = wb.snapshot(owner, mid)
                self.assertEqual(snap["meeting"]["coordinator_cursor"], work["cursor"])
                self.assertEqual(snap["questions"], [])
            finally:
                runtime.close()
                model.close()


if __name__ == "__main__":
    unittest.main()
