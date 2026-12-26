"""Use synthetic speech and a loopback receiver to verify the real send path."""

import os
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from live.workbench_contracts import NewMeeting, Utterance
from tests.loopback_http import LoopbackThreadingHTTPServer
from live.workbench_runtime import WorkbenchRuntime, learning_spans
from live_api import create_app
from tests.test_workbench_ask_session import CaptureModel


HISTORY_QUOTE = "梧桐项目的验收口径，最终按同批次原始检测记录的有效样本数核对。"
HISTORY = HISTORY_QUOTE + "历史原话标志。"
RULE = "验收指标须核对同批次的有效样本数。"
CLAIM = "我们在说梧桐项目的验收口径。已经跑了二百条，应该达标了吧？"
FUTURE = "本批最终确认二百条只是预跑数据。会末决定标志。"


class BusinessMemoryRuntimeTest(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.provider = LoopbackThreadingHTTPServer(("127.0.0.1", 0), CaptureModel)
        self.provider.calls, self.provider.on_call = [], self.reply
        threading.Thread(target=self.provider.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()
        self.addCleanup(self.provider.server_close)
        self.addCleanup(self.provider.shutdown)
        self.enterContext(patch.dict(os.environ, {
            "ZSJH_LIVE_MODEL_PROVIDER": "openai_compatible", "ZSJH_LIVE_MODEL_NAME": "memory-fixture",
            "ZSJH_LIVE_MODEL_ENDPOINT": f"http://127.0.0.1:{self.provider.server_port}",
            "ZSJH_LIVE_MODEL_API_KEY": "", "ZSJH_WB_MODEL_APPROVED": "true", "ZSJH_WB_SEARCH_APPROVED": "false",
            "ZSJH_WB_MODEL_REQUEST_LIMIT": "unlimited", "ZSJH_LIVE_MODEL_USAGE_DB": str(root / "model.sqlite"),
            "VERA_EXPERIMENTAL_MEMORY_VERIFICATION": "1",
        }))
        self.start_runtime(root)

    def start_runtime(self, root):
        app = create_app(root / "state.sqlite", {"TESTING": True, "WORKBENCH_ROOT": root / "meetings",
            "WORKBENCH_SETTINGS_PATH": root / "providers.json",
            "WORKBENCH_CAPABILITIES": {"debounce_seconds": 0, "memory_learning_quality_trial": False}})
        self.wb = app.extensions["workbench"]
        self.store = self.wb.store
        self.store.seed(fixture=True)
        self.owner = self.store.authenticate("fixture-owner-0")
        self.runtime = WorkbenchRuntime.configured(self.wb)
        self.agent = self.runtime.principals()[0]
        self.addCleanup(self.runtime.close)
        with self.wb.provider_settings.lock:
            self.recipient = self.runtime._recipient_for(self.runtime.model)

    @staticmethod
    def reply(prompt):
        if "meeting_date" in prompt:
            return {"entries": [{"kind": "rule", "subject": "梧桐项目", "key": "验收口径", "text": RULE,
                "confidence": "explicit", "change": "new", "evidence_ids": [1]}]}
        if "recent_segments" in prompt:
            if not prompt.get("relevant_memory"):
                return {"actions": []}
            ref = prompt["grounding_options"][-1]
            return {"actions": [{"kind": "create_question", "title": "模型改写加上私有历史词",
                "evidence_need": "internal", "grounding_quote_id": ref["id"],
                "source_refs": [{key: ref[key] for key in ("segment_id", "revision")}]}]}
        if "historical_context" in prompt:
            return {"missing_record": "test", "evidence_ids": []}
        return {"status": "missing", "short_answer": "尚不能确认本批是否达标。", "gap": "请核对本批次原始检测记录。"}

    def meeting(self, title):
        return self.wb.create(self.owner, NewMeeting(title=title, data_scope="synthetic"))["id"]

    def learning_work(self, *, history, transcripts=(HISTORY,)):
        early = self.meeting("合成早会")
        for transcript in transcripts:
            self.wb.utterance(self.owner, early, Utterance(text=transcript))
        with self.store.transaction() as db:
            meeting = self.store._get(db, "wb_meeting", early)
            meeting.update(state="ended", created_at=time.time() - 2 * 86400, ended_at=time.time() - 86400)
            self.wb._save(db, meeting)
        memory = self.wb.business_memory
        memory.configure(self.owner, self.recipient, True, realtime=True, history=history)
        memory.backfill(self.owner, self.recipient, [early])
        work = memory.claim(self.agent, self.recipient)
        self.assertIsNotNone(work)
        return early, work

    def learn(self, *, history):
        early, work = self.learning_work(history=history)
        self.runtime._learn(self.agent, work, self.runtime.model)
        self.assertEqual(self.wb.business_memory.settings(self.owner, self.recipient)["entries"][0]["text"], RULE)
        return early

    def test_learning_keeps_sibling_with_real_quote_when_other_entry_has_bad_evidence(self):
        def model(prompt):
            valid, = self.reply(prompt)["entries"]
            bad = {**valid, "evidence_ids": [999_999], "text": "合成的未显示记录"}
            invalid_field = {**valid, "合成的未显示字段": "合成的未显示记录"}
            return {"entries": [bad, invalid_field, {**valid, "evidence_ids": [2]}]}

        self.provider.on_call = model
        opening = "啊" * 499 + "。"
        mid, work = self.learning_work(history=False, transcripts=(opening + HISTORY_QUOTE,))
        with self.assertLogs("live.workbench_runtime", level="WARNING") as logs:
            self.runtime._learn(self.agent, work, self.runtime.model)
        self.assertEqual(len(self.provider.calls), 1)
        self.assertEqual(self.provider.calls[0]["segments"][1], {"id": 2, "text": HISTORY_QUOTE})
        self.assertIn("entries.0.evidence_ids", logs.output[0])
        self.assertNotIn("合成的未显示记录", logs.output[0])
        self.assertNotIn("合成的未显示字段", logs.output[0])
        self.assertNotIn(HISTORY_QUOTE, logs.output[0])
        with self.store.transaction() as db:
            job = self.store._get(db, "wb_business_memory_job", self.owner["project_id"] + ":" + mid)
            entry, = self.store._all(db, "wb_business_memory_entry")
        self.assertEqual(job["status"], "done")
        group, = entry["groups"]
        quote, = group["quotes"]
        self.assertEqual((quote["offset"], quote["length"]), (len(opening), len(HISTORY_QUOTE)))

    def test_learning_all_invalid_replies_fail_after_one_value_free_correction(self):
        def model(prompt):
            candidate, = self.reply(prompt)["entries"]
            return {"entries": [{**candidate, "evidence_ids": [999_999], "text": "合成的未显示记录"}]}

        self.provider.on_call = model
        mid, work = self.learning_work(history=False)
        with self.assertLogs("live.workbench_runtime", level="WARNING") as logs:
            self.runtime._learn(self.agent, work, self.runtime.model)
        first, correction = self.provider.calls
        self.assertEqual(first["segments"], correction["segments"])
        self.assertEqual(correction["validation_feedback"],
                         [{"field": "entries.0.evidence_ids", "code": "quote_id_not_found"}])
        self.assertNotIn("previous_response", correction)
        self.assertNotIn("合成的未显示记录", str(correction))
        self.assertNotIn("合成的未显示记录", logs.output[0])
        with self.store.transaction() as db:
            job = self.store._get(db, "wb_business_memory_job", self.owner["project_id"] + ":" + mid)
            self.assertEqual(self.store._all(db, "wb_business_memory_entry"), [])
        self.assertEqual((job["status"], job["error"], job["processed"]), ("failed", "invalid_output", 0))

    def test_learning_only_numbers_eligible_quotes_and_resolves_selected_repeated_span(self):
        short_context = "是的？！"
        middle = "啊" * 489 + "。"
        _, work = self.learning_work(history=False, transcripts=(short_context, HISTORY_QUOTE + middle + HISTORY_QUOTE))

        def model(prompt):
            candidate, = self.reply(prompt)["entries"]
            return {"entries": [{**candidate, "evidence_ids": [3]}]}

        self.provider.on_call = model
        self.runtime._learn(self.agent, work, self.runtime.model)
        payload, = self.provider.calls
        self.assertEqual(payload["segments"], [
            {"text": short_context}, {"id": 1, "text": HISTORY_QUOTE}, {"id": 2, "text": middle},
            {"id": 3, "text": HISTORY_QUOTE},
        ])
        with self.store.transaction() as db:
            entry, = self.store._all(db, "wb_business_memory_entry")
        group, = entry["groups"]
        quote, = group["quotes"]
        self.assertEqual(quote["offset"], len(HISTORY_QUOTE + middle))
        self.assertEqual(quote["length"], len(HISTORY_QUOTE))

    def test_learning_keeps_subject_and_rule_in_the_same_evidence_span(self):
        utterance = "接下来说梧桐项目的验收口径。最终须核对同批次原始检测记录的有效样本数。"
        _, work = self.learning_work(history=False, transcripts=(utterance,))
        self.runtime._learn(self.agent, work, self.runtime.model)
        payload, = self.provider.calls
        self.assertEqual(payload["segments"], [{"id": 1, "text": utterance}])
        with self.store.transaction() as db:
            entry, = self.store._all(db, "wb_business_memory_entry")
        group, = entry["groups"]
        self.assertTrue(group["explicit"])
        self.assertTrue(group["grounded"])

    def test_learning_keeps_scoped_takeaways_and_discards_vague_or_unsupported_claims(self):
        subject = "星桥网关试点"
        opening = "现在确认星桥网关试点的回退条件和验收要求。"
        rule = "灰度期间，错误率高于 2% 时回退；只持续一分钟就先观察。"
        evidence = "验收时清点有效样本数，依据是同批次的原始检测记录。"
        handoff = "开通这件事以我方为主。"
        meaningful = {"kind": "rule", "subject": subject, "key": "回退条件",
            "text": "星桥网关试点在灰度期间，错误率高于 2% 时回退；只持续一分钟就先观察。",
            "scope": "灰度期间", "confidence": "explicit", "change": "new", "evidence_ids": [1, 2]}
        verification = {**meaningful, "kind": "verification", "key": "验收依据",
            "text": "星桥网关试点验收时，按同批次的原始检测记录清点有效样本数。",
            "scope": "", "evidence_ids": [1, 3]}
        vague = {**meaningful, "key": "开通主导方", "text": "星桥网关试点开通事项以我方为主。",
            "scope": "", "evidence_ids": [1, 4]}
        invented = {**meaningful, "key": "错误率要求",
            "text": "星桥网关试点在灰度期间，错误率高于 8% 时回退。"}
        self.provider.on_call = lambda prompt: {"entries": [vague, meaningful, verification, invented]}
        _, work = self.learning_work(history=False, transcripts=(opening, rule, evidence, handoff))
        self.runtime._learn(self.agent, work, self.runtime.model)
        result = self.wb.business_memory.settings(self.owner, self.recipient)
        self.assertEqual({item["text"] for item in result["entries"]}, {meaningful["text"], verification["text"]})
        self.assertTrue(all(item["status"] == "ready" and len(item["sources"]) == 2 for item in result["entries"]))

    def test_learning_can_cite_the_confirmation_across_a_batch_boundary(self):
        subject = "确认梧桐项目的查证要求。"
        first_rule = "最终按同批次原始检测记录的有效样本数核对。"
        with patch("live.business_memory._MAX_BATCH_SEGMENTS", 1):
            mid, work = self.learning_work(history=False, transcripts=(subject, first_rule))
            self.provider.on_call = lambda prompt: {"entries": [{
                **self.reply(prompt)["entries"][0], "evidence_ids": [1, 2],
            }]}
            self.runtime._learn(self.agent, work, self.runtime.model)
        result = self.wb.business_memory.settings(self.owner, self.recipient)
        entry, = result["entries"]
        self.assertEqual((entry["text"], entry["status"], len(entry["sources"])), (RULE, "ready", 2))
        job = next(job for job in result["sources"] if job["meeting_id"] == mid)
        self.assertEqual((job["status"], job["processed"], job["total"]), ("queued", 1, 2))

    def test_learning_does_not_attach_an_uncited_projects_decision_to_its_neighbor(self):
        other = "槐树项目也需要讨论验收口径，细节下次再定。"
        candidate = self.reply({"meeting_date": "2026-01-01"})["entries"][0]
        self.provider.on_call = lambda prompt: {"entries": [
            {**candidate, "subject": "槐树项目"}, candidate,
        ]}
        _, work = self.learning_work(history=False, transcripts=(HISTORY_QUOTE, other))
        self.runtime._learn(self.agent, work, self.runtime.model)
        with self.store.transaction() as db:
            entries = self.store._all(db, "wb_business_memory_entry")
        self.assertEqual([entry["subject"] for entry in entries], ["梧桐项目"])
        self.assertEqual(len(self.provider.calls), 1)

    def test_learning_unmatched_subject_finishes_without_retry_or_memory(self):
        _, work = self.learning_work(history=False, transcripts=("本次综合演示只涉及梧桐项目。", "DSH2 采用双人核对。"))
        candidate = {"kind": "rule", "subject": "DSH", "key": "核对", "text": "DSH 采用双人核对。",
                     "confidence": "explicit", "change": "new", "evidence_ids": [2]}
        self.provider.on_call = lambda prompt: {"entries": [candidate]}
        self.runtime._learn(self.agent, work, self.runtime.model)
        with self.store.transaction() as db:
            job, = self.store._all(db, "wb_business_memory_job")
            self.assertEqual(self.store._all(db, "wb_business_memory_entry"), [])
        self.assertEqual((job["status"], job["processed"], len(self.provider.calls)), ("done", 2, 1))

    def test_learning_does_not_borrow_the_device_type_from_a_different_deployment(self):
        demo = "松岭沙箱本次演示采用执行侧一台虚拟机、展示侧一台虚拟机。"
        production = "确认本次演示照这个安排。生产部署还是执行侧三台加展示侧一台。"
        base = {"kind": "rule", "subject": "松岭沙箱", "confidence": "explicit", "evidence_ids": [1, 2]}
        specific = {**base, "key": "演示部署", "text": demo, "scope": "本次演示", "change": "exception"}
        valid = {**base, "key": "生产部署", "text": "松岭沙箱生产部署采用执行侧三台、展示侧一台。", "change": "new"}
        invented = {**valid, "text": "松岭沙箱生产部署采用执行侧三台虚拟机、展示侧一台虚拟机。"}
        self.provider.on_call = lambda prompt: {"entries": [invented, specific, valid]}
        _, work = self.learning_work(history=False, transcripts=(demo, production))
        self.runtime._learn(self.agent, work, self.runtime.model)
        result = self.wb.business_memory.settings(self.owner, self.recipient)
        self.assertEqual({item["text"] for item in result["overview"]["paragraphs"]}, {demo, valid["text"]})

    def test_learning_spans_preserve_all_text_once_within_quote_limit(self):
        paired = "接下来说梧桐项目的验收口径。最终须核对同批次原始检测记录的有效样本数。"
        text = "。" * 700 + "啊" * 499 + "。" + paired + "句尾。"
        spans = [text[start:end] for start, end in learning_spans(text)]
        self.assertTrue(all(0 < len(span) <= 500 for span in spans))
        self.assertEqual("".join(spans), text)
        self.assertTrue(any(paired in span for span in spans))

    def test_learning_rechecks_source_permission_before_correcting_invalid_reply(self):
        mid, work = self.learning_work(history=False)

        def revoke(prompt):
            self.wb.business_memory.exclude(self.owner, mid, True)
            candidate, = self.reply(prompt)["entries"]
            return {"entries": [{**candidate, "evidence_ids": [999_999]}]}

        self.provider.on_call = revoke
        self.runtime._learn(self.agent, work, self.runtime.model)
        self.assertEqual(len(self.provider.calls), 1)
        with self.store.transaction() as db:
            self.assertEqual(self.store._all(db, "wb_business_memory_entry"), [])

    def verification(self):
        mid = self.meeting("合成晚会")
        self.wb.utterance(self.owner, mid, Utterance(text=CLAIM))
        snapshot = self.wb.snapshot(self.owner, mid)
        segment = snapshot["segments"][0]
        with self.store.transaction() as db:
            meeting = self.store._get(db, "wb_meeting", mid)
            self.wb._new_question(db, meeting, "梧桐项目验收口径，本批是否达标？", [{
                "segment_id": segment["id"], "revision": segment["revision"]}], evidence_need="internal")
            self.wb._save(db, meeting)
        work = self.wb.claim(self.agent)
        self.assertIsNotNone(work)
        self.assertTrue(work["question"]["discussion_context"])
        return mid, work

    def test_verification_uses_only_authorized_excerpts_and_discards_revoked_reply(self):
        early = self.learn(history=False)
        mid, work = self.verification()

        def revoke(prompt):
            if "historical_context" in prompt:
                self.wb.business_memory.exclude(self.owner, early, True)
            return self.reply(prompt)

        self.provider.on_call = revoke
        self.runtime._research(self.agent, work, self.runtime.researcher)
        first, fallback = self.provider.calls[-2:]
        self.assertEqual(first["historical_context"]["entries"][0]["text"], RULE)
        self.assertNotIn("authorized_earlier_excerpts", first["historical_context"])
        self.assertNotIn("historical_context", fallback)
        self.assertNotIn(HISTORY_QUOTE, str(first))
        question = self.wb.snapshot(self.owner, mid)["questions"][0]
        self.assertEqual(question["result"]["answer"], "尚不能确认本批是否达标。")
        self.assertNotIn("memory_used", question)

    def test_deleting_history_removes_memory_details_without_storing_history_in_verification(self):
        early = self.learn(history=True)
        mid, work = self.verification()
        self.runtime._research(self.agent, work, self.runtime.researcher)
        self.assertEqual(self.provider.calls[-1]["historical_context"]["authorized_earlier_excerpts"], [HISTORY])
        question = self.wb.snapshot(self.owner, mid)["questions"][0]
        self.assertTrue(question["memory_used"])
        self.assertIn("原始检测记录", question["result"]["answer"])
        self.assertEqual(question["result"]["evidence_status"], "insufficient")

        self.wb.delete_meeting(self.owner, early, early)
        after = self.wb.snapshot(self.owner, mid)
        self.assertFalse(after["questions"][0]["memory_used"])
        with self.store.transaction() as db:
            doc = self.store._get(db, "wb_document", question["artifact_id"])
        self.assertNotIn(HISTORY_QUOTE, str(after))
        self.assertNotIn(HISTORY_QUOTE, str(doc))
        self.assertNotIn(RULE, doc["content"])

    def test_detection_switch_uses_one_request_and_no_future_utterance_or_historical_words_in_title(self):
        self.learn(history=True)
        self.wb.business_memory.edit(self.owner, {"kind": "verification", "subject": "梧桐项目",
            "key": "验收口径", "scope": "梧桐项目", "text": "核对批次记录后再定。", "pinned": True})
        mid = self.meeting("合成晚会的逐批回放")
        self.wb.utterance(self.owner, mid, Utterance(text=CLAIM))
        work = self.wb.coordinator_work(self.agent, lane="realtime")
        self.assertIsNotNone(work)
        with patch.dict(os.environ, {"VERA_EXPERIMENTAL_MEMORY_DETECTION": "1"}):
            self.runtime._coordinate(self.agent, work, self.runtime.model)
        calls = [value for value in self.provider.calls if "recent_segments" in value]
        self.assertEqual(len(calls), 1)
        self.assertIn("relevant_memory", calls[0])
        self.assertNotIn(HISTORY_QUOTE, str(calls[0]))
        self.assertNotIn(FUTURE, str(calls[0]))
        questions = self.wb.snapshot(self.owner, mid)["questions"]
        self.assertEqual(len(questions), 1)
        self.assertIn(questions[0]["title"].removeprefix("核对："), CLAIM)
        self.assertEqual(questions[0]["public_query"], "")
        self.wb.utterance(self.owner, mid, Utterance(text=FUTURE))
        with patch.dict(os.environ, {"VERA_EXPERIMENTAL_MEMORY_DETECTION": "0"}):
            self.runtime._coordinate(self.agent, self.wb.coordinator_work(self.agent, lane="realtime"), self.runtime.model)
        self.assertNotIn("relevant_memory", self.provider.calls[-1])
        self.assertIn(FUTURE, str(self.provider.calls[-1]))

    def test_replay_compares_detection_and_verification_in_three_independent_workspaces(self):
        def model(prompt):
            if "recent_segments" not in prompt:
                return self.reply(prompt)
            if FUTURE in str(prompt):
                return {"actions": []}
            grounded = prompt["grounding_options"][-1]
            return {"actions": [{"kind": "create_question", "title": "梧桐项目验收口径，本批是否达标？",
                "evidence_need": "internal", "grounding_quote_id": grounded["id"],
                "source_refs": [{key: grounded[key] for key in ("segment_id", "revision")}]}]}

        self.provider.on_call = model
        for condition in ("A", "B", "C"):
            with self.subTest(condition=condition):
                root = Path(self.enterContext(tempfile.TemporaryDirectory()))
                self.start_runtime(root)
                self.learn(history=True)
                self.wb.business_memory.edit(self.owner, {"kind": "verification", "subject": "梧桐项目",
                    "key": "验收口径", "scope": "梧桐项目", "text": "核对批次记录后再定。", "pinned": True})
                if condition == "A":
                    self.wb.business_memory.configure(self.owner, self.recipient, True, realtime=False, history=False)
                self.provider.calls.clear()
                mid = self.meeting("逐批输入的晚会")
                with patch.dict(os.environ, {"VERA_EXPERIMENTAL_MEMORY_DETECTION": "1" if condition == "C" else "0"}):
                    self.wb.utterance(self.owner, mid, Utterance(text=CLAIM))
                    first = self.wb.coordinator_work(self.agent, lane="realtime")
                    self.runtime._coordinate(self.agent, first, self.runtime.model)
                    work = self.wb.claim(self.agent)
                    self.assertIsNotNone(work)
                    self.runtime._research(self.agent, work, self.runtime.researcher)
                    first_detect, verify = self.provider.calls
                    self.assertNotIn(FUTURE, str(self.provider.calls))
                    self.assertNotIn(HISTORY_QUOTE, str(first_detect))
                    self.assertEqual("relevant_memory" in first_detect, condition == "C")
                    self.assertEqual("historical_context" in verify, condition != "A")
                    if condition != "A":
                        self.assertEqual(verify["historical_context"]["authorized_earlier_excerpts"], [HISTORY])
                    question, = self.wb.snapshot(self.owner, mid)["questions"]
                    self.assertEqual(question["result"]["evidence_status"], "insufficient")
                    self.wb.utterance(self.owner, mid, Utterance(text=FUTURE))
                    next_work = self.wb.coordinator_work(self.agent, lane="realtime")
                    self.runtime._coordinate(self.agent, next_work, self.runtime.model)
                detections = [payload for payload in self.provider.calls if "recent_segments" in payload]
                self.assertEqual(len(detections), 2)
                self.assertIn(FUTURE, str(detections[1]))
