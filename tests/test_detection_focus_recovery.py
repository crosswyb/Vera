"""Synthetic live detection with a single optional check of missed utterances."""

import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import requests

from live.detection import quote_options
from live.failure_diagnostics import RequestOutcomeUnknown
from live.model_budget import ModelBudget, ModelBudgetExhausted
from live.model_transport import ModelHTTPError
from live.output_validation import OutputValidationError
from live.provider_settings import ModelService
from live.store import LiveError
from live.workbench_contracts import NewMeeting, QuestionAction, Utterance
from live.workbench_runtime import TextModel, WorkbenchRuntime
from live_api import create_app
from tests.test_provider_settings import completion


def live_work(*texts):
    return {
        "meeting": {"id": "m", "coordinator_cursor": 0, "scene_gate": {"mode": "work"}},
        "segments": [{"id": f"s{i}", "revision": 1, "event_seq": i, "text": text}
                     for i, text in enumerate(texts, 1)],
        "questions": [], "cursor": len(texts), "lane": "realtime", "allow_detection_followup": True,
    }


def public_action(option, title="合成设备的额定功率"):
    return {
        "kind": "candidate", "title": title, "evidence_need": "public", "external_fact": title,
        "grounding_quote_id": option["id"],
        "source_refs": [{"segment_id": option["segment_id"], "revision": option["revision"]}],
    }


class DetectionFocusTest(unittest.TestCase):
    def setUp(self):
        self.model = TextModel.__new__(TextModel)

    def detect(self, work, *responses):
        self.model.call = Mock(side_effect=responses)
        return self.model.decisions(work, before_request=Mock(), before_dispatch=Mock())

    def test_direct_request_and_undecided_spec_bypass_triage_and_get_one_literal_check(self):
        for texts in [
            ("帮我搜一下这款设备的说明书。",),
            ("请再核实厂商在技术规范中的口径。",),
            ("官网技术规格里的额定功率到底是不是 50 瓦。",),
            ("官方参数的上限能不能到 32 个。",),
            ("下一项看厂商公布的技术规格。", "额定功率是不是 50 瓦"),
            ("请看厂商说明书。", "额定功率是 50 瓦吗？"),
            ("先读这个行业标准。", "是 30 毫秒吗"),
            ("我们看一下官方给的技术规格。", "是 30ms吗？"),
            ("我们先把议程过一遍。" * 35 + "行业标准规定的上限究竟是多少。",),
        ]:
            with self.subTest(texts=texts):
                work = live_work(*texts)
                self.model.call = Mock(return_value={"has_signal": False})
                self.assertTrue(self.model.triage_detection(work).has_signal)
                self.model.call.assert_not_called()
                focus = quote_options(work["segments"], 0)[-1]
                result = self.detect(work, {"actions": []}, {"actions": [public_action(focus, focus["quote"])]})
                self.assertEqual(self.model.call.call_count, 2)
                self.assertEqual([a.grounding_quote for a in result.actions], [focus["quote"]])

    def test_check_keeps_context_but_cannot_use_it_as_a_new_focus(self):
        work = live_work("请核实另一份公开规范。", "我们讨论的是合成设备。", "官网规格里功率是多少？", "休息五分钟。")
        work["segments"][0]["is_new"] = False
        work["questions"] = [{"id": "q1", "title": "旧问题", "version": 3, "state": "completed"}]
        options = quote_options(work["segments"], 0)
        off_topic = public_action(options[-1])
        result = self.detect(work, {"actions": []}, {"actions": [off_topic, public_action(options[1])]})
        self.assertEqual(self.model.call.call_count, 2)
        first, second = self.model.call.call_args_list
        for key in ("recent_segments", "existing_questions"):
            self.assertEqual(second.args[1][key], first.args[1][key])
        self.assertEqual([a.grounding_quote for a in result.actions], [options[1]["quote"]])
        self.assertFalse(result.failures)
        self.assertFalse(result.saturated)

    def test_only_new_unresolved_requests_in_unassisted_live_work_mode_qualify(self):
        eligible = live_work("请帮我查一下行业标准中的额定功率。")
        old = live_work("请查一下行业标准。", "我们继续。")
        old["segments"][0]["is_new"] = False
        for work in [
            old, live_work("昨天领导让我查一下行业标准。"), live_work("他刚才说“帮我查一下技术规格”。"),
            live_work("帮我查一下我们内部的项目进度。"), live_work("下次开会还是周一吗？"),
            live_work("请你确认一下下周开会的时间。"), live_work("行业标准已经过一遍。", "那下周继续吗？"),
            live_work("设备情况已经讨论过。", "额定功率是 50 瓦吗？"),
            live_work("查一下标准中的额定功率。", "已经确认了，就是 50 瓦，不用再查。"),
            live_work("标准的额定功率是多少？", "就是 50 瓦。"),
            live_work("官网功率的上限是多少？", "50 瓦。"),
            {**eligible, "lane": "background"}, {**eligible, "listen_delegation_only": True},
            {**eligible, "meeting": {**eligible["meeting"], "scene_gate": {"mode": "listen"}}},
            {**eligible, "meeting": {**eligible["meeting"], "input_kind": "audio_file"}},
            {**eligible, "detection_task": {"kind": "scan"}}, {**eligible, "verify_memory": Mock()},
            {**eligible, "memory_context": {"entries": [{"text": "合成历史术语"}]}},
            {**eligible, "allow_detection_followup": False},
        ]:
            with self.subTest(work=work):
                self.detect(work, {"actions": []})
                self.model.call.assert_called_once()

    def test_no_action_or_invalid_baseline_never_gets_an_optional_check(self):
        work = live_work("请核实一下厂商的公开规格。")
        for raw in [{"actions": [{"kind": "no_action"}]}, {"actions": ["bad"]}, {"wrong": []}]:
            with self.subTest(raw=raw):
                result = self.detect(work, raw)
                self.model.call.assert_called_once()
                self.assertTrue(result.raw_count or result.failures)

    def test_optional_output_cannot_cancel_or_use_stale_unrelated_or_excess_actions(self):
        work = live_work("休息五分钟。", "请核实一下厂商的公开规格。")
        work["questions"] = [{"id": "q1", "title": "旧问题", "version": 2, "state": "candidate"}]
        aside, focus = quote_options(work["segments"], 0)
        proposal = public_action(focus)
        for actions in [
            [{**proposal, "question_id": "q1", "expected_version": 2, "kind": "cancel_candidate"}],
            [{**proposal, "question_id": "q1", "expected_version": 1, "kind": "revise_question"}],
            [{**proposal, "source_refs": [{"segment_id": "s2", "revision": 2}]}],
            [{**public_action(aside), "grounding_quote_id": "", "grounding_quote": aside["quote"]}],
            [proposal] * 3,
        ]:
            with self.subTest(actions=actions):
                result = self.detect(work, {"actions": []}, {"actions": actions})
                self.assertEqual(self.model.call.call_count, 2)
                self.assertEqual((result.raw_count, result.actions, result.failures), (0, [], []))

    def test_missing_guard_never_adds_a_request(self):
        work = live_work("请核实一下厂商的公开规格。")
        for hooks in ({"before_request": Mock()}, {"before_dispatch": Mock()}, {}):
            with self.subTest(hooks=hooks):
                self.model.call = Mock(return_value={"actions": []})
                self.model.decisions(work, **hooks)
                self.model.call.assert_called_once()

    def test_check_revalidates_both_handoffs_and_never_swallows_revocation(self):
        work = live_work("请核实一下厂商的公开规格。")
        for gate in ("before_request", "before_dispatch"):
            with self.subTest(gate=gate):
                hooks = {"before_request": Mock(), "before_dispatch": Mock()}
                hooks[gate].side_effect = [None, LiveError("合成授权已变更", 409)]

                def call(_system, _content, **kwargs):
                    kwargs["before_request"]()
                    kwargs["before_dispatch"]()
                    return {"actions": []}

                self.model.call = Mock(side_effect=call)
                with self.assertRaises(LiveError):
                    self.model.decisions(work, **hooks)
                self.assertEqual(hooks[gate].call_count, 2)

        guard = Mock()

        def revoke_in_flight(_system, _content, **kwargs):
            if self.model.call.call_count == 1:
                return {"actions": []}
            guard.side_effect = LiveError("合成输入已变更", 409)
            raise RequestOutcomeUnknown()

        self.model.call = Mock(side_effect=revoke_in_flight)
        with self.assertRaises(LiveError):
            self.model.decisions(work, before_request=guard, before_dispatch=Mock())


class FocusCommitTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.wb = create_app(root / "state.sqlite3", {
            "TESTING": True, "WORKBENCH_ROOT": root / "meetings",
            "WORKBENCH_CAPABILITIES": {"model_enabled": True, "debounce_seconds": 0},
        }).extensions["workbench"]
        members = self.wb.store.seed(fixture=True)["members"]
        self.owner, self.agent = (self.wb.store.authenticate(m["token"]) for m in (members[0], members[-1]))
        budget = ModelBudget(root / "usage.sqlite3", limit="unlimited")
        self.addCleanup(budget.close)
        self.model = TextModel(budget, ModelService(provider="openai_compatible", base_url="https://fixture.invalid/v1",
                                                   name="synthetic", api_key="synthetic"))
        self.runtime = WorkbenchRuntime(self.wb, model=self.model, researcher=Mock())
        self.addCleanup(self.runtime.close)
        self.mid = self.wb.create(self.owner, NewMeeting(title="合成规格讨论", data_scope="synthetic"))["id"]

    def batch(self, text="新版行业标准规定的功率上限到底是不是 50 瓦。"):
        self.wb.utterance(self.owner, self.mid, Utterance(text=text))
        return self.wb.coordinator_work(self.agent, lane="realtime")

    def test_failed_optional_request_advances_the_paid_baseline_without_repair_or_replay(self):
        for failure in [requests.ReadTimeout(), RequestOutcomeUnknown(), ModelHTTPError(502), ModelBudgetExhausted(),
                        OutputValidationError([{"field": "actions", "code": "invalid"}]), {"actions": ["bad"]}]:
            with self.subTest(failure=failure):
                work = self.batch()
                with patch.object(self.model, "call", side_effect=[{"actions": []}, failure]) as call:
                    self.runtime._coordinate(self.agent, work)
                self.assertEqual(call.call_count, 2)
                snapshot = self.wb.snapshot(self.owner, self.mid)
                self.assertEqual(snapshot["meeting"]["coordinator_cursor"], work["cursor"])
                self.assertEqual(snapshot["meeting"]["coordinator_state"], "idle")
                self.assertFalse(snapshot["detection_tasks"])
                self.assertIsNone(self.wb.coordinator_work(self.agent, lane="realtime"))

    def test_bad_baseline_keeps_the_original_recovery_task(self):
        work = self.batch()
        with patch.object(self.model, "call", return_value={"actions": ["bad"]}) as call:
            self.runtime._coordinate(self.agent, work)
        call.assert_called_once()
        self.assertTrue(self.wb.snapshot(self.owner, self.mid)["detection_tasks"])

    def mention_and_new_fact(self):
        first = self.batch()
        original = public_action(quote_options(first["segments"], 0)[0])
        with patch.object(self.model, "call", return_value={"actions": [original]}):
            self.runtime._coordinate(self.agent, first)
        old, = self.wb.snapshot(self.owner, self.mid)["questions"]
        work = self.batch("技术规格里标的额定功率到底是多少？另外请核实一下国标的实施日期。")
        first_focus, second_focus = quote_options(work["segments"], work["meeting"]["coordinator_cursor"])
        mention = {**public_action(first_focus), "kind": "revise_question", "scope_changed": False,
                   "question_id": old["id"], "expected_version": old["version"]}
        new = public_action(second_focus, "合成设备标准实施日期")
        return old, work, mention, new

    def test_one_check_retains_a_mention_and_a_distinct_fact_without_a_recovery_scan(self):
        old, work, mention, new = self.mention_and_new_fact()
        with patch.object(self.model, "call", side_effect=[{"actions": []}, {"actions": [mention, new]}]) as call:
            self.runtime._coordinate(self.agent, work)
        self.assertEqual(call.call_count, 2)
        snapshot = self.wb.snapshot(self.owner, self.mid)
        self.assertFalse(snapshot["detection_tasks"])
        self.assertEqual({q["title"] for q in snapshot["questions"]}, {old["title"], new["title"]})
        prior = next(q for q in snapshot["questions"] if q["id"] == old["id"])
        self.assertEqual(len(prior["source_refs"]), 2)

    def test_rejected_optional_scope_change_never_schedules_a_paid_correction(self):
        old, work, mention, _ = self.mention_and_new_fact()
        wrong = {**mention, "title": "将额定功率改成最大功率"}
        with patch.object(self.model, "call", side_effect=[{"actions": []}, {"actions": [wrong]}]) as call:
            self.runtime._coordinate(self.agent, work)
        self.assertEqual(call.call_count, 2)
        snapshot = self.wb.snapshot(self.owner, self.mid)
        self.assertEqual(snapshot["meeting"]["coordinator_cursor"], work["cursor"])
        self.assertEqual(snapshot["questions"][0]["title"], old["title"])
        self.assertFalse(snapshot["detection_tasks"])
        self.assertIsNone(self.wb.detection_recovery_work(self.agent))
        self.assertNotEqual(snapshot["meeting"]["rolling_state"]["active_topic"], wrong["title"])

        # The same defect on a normal first pass must still be repairable.
        next_work = self.batch()
        anchor = quote_options(next_work["segments"], next_work["meeting"]["coordinator_cursor"])[0]
        wrong.update(public_action(anchor, wrong["title"]), kind="revise_question")
        with patch.object(self.model, "call", return_value={"actions": [wrong]}):
            self.runtime._coordinate(self.agent, next_work)
        repair = self.wb.detection_recovery_work(self.agent)
        self.assertEqual(repair["detection_task"]["kind"], "correction")

    def test_concurrently_cancelled_revision_keeps_the_other_accepted_fact_and_topic(self):
        old, work, mention, new = self.mention_and_new_fact()
        self.wb.action(self.owner, old["id"], QuestionAction(action="cancel", expected_version=old["version"]))
        with patch.object(self.model, "call", side_effect=[{"actions": []}, {"actions": [new, mention]}]):
            self.runtime._coordinate(self.agent, work)
        snapshot = self.wb.snapshot(self.owner, self.mid)
        self.assertEqual({q["title"] for q in snapshot["questions"]}, {old["title"], new["title"]})
        self.assertEqual(next(q for q in snapshot["questions"] if q["id"] == old["id"])["state"], "cancelled")
        self.assertEqual(snapshot["meeting"]["coordinator_cursor"], work["cursor"])
        self.assertEqual(snapshot["meeting"]["rolling_state"]["active_topic"], new["title"])
        self.assertFalse(snapshot["detection_tasks"])

    def test_blocked_optional_candidate_does_not_set_the_active_topic(self):
        self.wb.capabilities["scene_gate_enabled"] = True
        work = self.batch()
        option = quote_options(work["segments"], 0)[0]
        blocked = {**public_action(option, "内部排期"), "evidence_need": "internal"}
        with patch.object(self.model, "call", side_effect=[{"actions": []}, {"actions": [blocked]}]):
            self.runtime._coordinate(self.agent, work)
        snapshot = self.wb.snapshot(self.owner, self.mid)
        self.assertEqual(snapshot["meeting"]["rolling_state"]["active_topic"], option["quote"])
        self.assertFalse(snapshot["questions"])
        self.assertFalse(snapshot["detection_tasks"])

    def test_commit_rechecks_context_revisions_even_when_only_the_focus_is_cited(self):
        self.wb.utterance(self.owner, self.mid, Utterance(segment_id="context", text="讨论合成设备。"))
        work = self.batch()
        option = quote_options(work["segments"], 0)[-1]
        results = []
        for reply in ({"actions": [public_action(option)]}, RequestOutcomeUnknown()):
            with patch.object(self.model, "call", side_effect=[{"actions": []}, reply]):
                results.append(self.model.decisions({**work, "allow_detection_followup": True},
                                                    before_request=Mock(), before_dispatch=Mock()))
        self.wb.utterance(self.owner, self.mid, Utterance(segment_id="context", revision=2, text="讨论另一台设备。"))
        for result in results:
            with self.assertRaises(LiveError) as error:
                self.wb.commit_detection(self.agent, work, result)
            self.assertEqual(error.exception.details.get("code"), "source_revision_stale")
        snapshot = self.wb.snapshot(self.owner, self.mid)
        self.assertEqual(snapshot["meeting"]["coordinator_cursor"], 0)
        self.assertFalse(snapshot["questions"])
        self.assertFalse(snapshot["detection_tasks"])

    def test_unknown_write_error_or_question_from_other_context_aborts_the_whole_commit(self):
        _, work, mention, _ = self.mention_and_new_fact()
        with patch.object(self.model, "call", side_effect=[{"actions": []}, {"actions": [mention]}]):
            result = self.model.decisions({**work, "allow_detection_followup": True},
                                          before_request=Mock(), before_dispatch=Mock())
        for failure in (LiveError("权限已撤回", 403), LiveError("其他上下文", 409, code="question_not_found"),
                        LiveError("不属于可忽略的业务拒绝", 400)):
            with self.subTest(status=failure.status), patch.object(self.wb, "_commit_detection_actions", side_effect=failure):
                with self.assertRaises(LiveError) as caught:
                    self.wb.commit_detection(self.agent, work, result)
                self.assertIs(caught.exception, failure)
                snapshot = self.wb.snapshot(self.owner, self.mid)
                self.assertEqual(snapshot["meeting"]["coordinator_cursor"], work["meeting"]["coordinator_cursor"])
                self.assertFalse(snapshot["detection_tasks"])

    def test_single_transport_check_has_its_own_sanitized_usage_stage(self):
        work = self.batch()
        with patch("requests.Session.send", side_effect=[completion({"actions": []}), requests.ReadTimeout()]) as send:
            self.runtime._coordinate(self.agent, work)
        self.assertEqual(send.call_count, 2)
        with sqlite3.connect(self.model.budget.path) as db:
            rows = [json.loads(row[0]) for row in db.execute("SELECT usage FROM requests ORDER BY id")]
        self.assertEqual([(r["stage"], r["correction"]) for r in rows],
                         [("detection", False), ("detection_followup", False)])
        self.assertNotIn("行业标准", json.dumps(rows, ensure_ascii=False))
        self.assertEqual(self.wb.snapshot(self.owner, self.mid)["meeting"]["coordinator_cursor"], work["cursor"])

    def test_input_revision_at_followup_handoff_blocks_dispatch_and_keeps_cursor(self):
        self.wb.utterance(self.owner, self.mid, Utterance(segment_id="spec", text="请核实一下公开规格的功率上限。"))
        work = self.wb.coordinator_work(self.agent, lane="realtime")
        prepare = requests.Session.prepare_request
        prepared = []

        def revise_after_encoding(session, request):
            result = prepare(session, request)
            prepared.append(result)
            if len(prepared) == 2:
                self.wb.utterance(self.owner, self.mid, Utterance(segment_id="spec", revision=2, text="撤回刚才的请求。"))
            return result

        with patch.object(requests.Session, "prepare_request", revise_after_encoding), \
                patch("requests.Session.send", return_value=completion({"actions": []})) as send:
            self.runtime._coordinate(self.agent, work)
        self.assertEqual(len(prepared), 2)
        send.assert_called_once()
        self.assertEqual(self.wb.snapshot(self.owner, self.mid)["meeting"]["coordinator_cursor"], 0)
        with sqlite3.connect(self.model.budget.path) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM requests").fetchone()[0], 1)

    def test_pause_prevents_new_dispatch_without_invalidating_completed_baseline(self):
        prepare = requests.Session.prepare_request
        for pause_after_encoding in (False, True):
            with self.subTest(pause_after_encoding=pause_after_encoding):
                work = self.batch()
                prepared = []

                def prepare_and_pause(session, request):
                    result = prepare(session, request)
                    prepared.append(result)
                    if pause_after_encoding and len(prepared) == 2:
                        self.wb.control(self.owner, self.mid, "pause_research")
                    return result

                def receive_baseline(*_args, **_kwargs):
                    if not pause_after_encoding:
                        self.wb.control(self.owner, self.mid, "pause_research")
                    return completion({"actions": []})

                with patch.object(requests.Session, "prepare_request", prepare_and_pause), \
                        patch("requests.Session.send", side_effect=receive_baseline) as send:
                    self.runtime._coordinate(self.agent, work)
                self.wb.control(self.owner, self.mid, "resume_research")
                send.assert_called_once()
                self.assertEqual(len(prepared), 2 if pause_after_encoding else 1)
                self.assertEqual(self.wb.snapshot(self.owner, self.mid)["meeting"]["coordinator_cursor"], work["cursor"])
                self.assertIsNone(self.wb.coordinator_work(self.agent, lane="realtime"))
        with sqlite3.connect(self.model.budget.path) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM requests").fetchone()[0], 2)
