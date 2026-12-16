"""Offline consent regressions. Fictional inputs with real-scope policy, never a live provider."""
import os
import sqlite3
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

import requests

from live.store import LiveError
from live.workbench_contracts import NewQuestion, Utterance
from live.workbench_runtime import OutcomeUnknown, WorkbenchRuntime
from live_api import create_app
from tests import test_provider_settings as fixtures


class MeetingModelConsent(unittest.TestCase):
    draft = fixtures.ProviderSettingsTest.draft
    save = fixtures.ProviderSettingsTest.save

    def setUp(self):
        fixtures.ProviderSettingsTest.setUp(self)
        self.runtime = WorkbenchRuntime.configured(self.wb)
        self.addCleanup(self.runtime.close)
        self.wb.capabilities.update(debounce_seconds=0, live_asr_refinement=True)
        transport = patch("requests.Session.send", side_effect=AssertionError("No external transport"))
        self.send = transport.start()
        self.addCleanup(transport.stop)
        self.original = self.recipient()
        self.mid = self.create(self.original).get_json()["id"]
        self.wb.utterance(self.owner, self.mid, Utterance(text="合成讨论：请说明验收标准。"))

    def recipient(self):
        return self.client.get("/live/v2/home", headers=self.headers).get_json()["capabilities"]["model_consent"]["recipient_id"]

    def create(self, token):
        value = {"title": "合成验证", "data_scope": "real", "permissions": {
            "model": True, "model_recipient": token, "search": True, "auto_search": True}}
        return self.client.post("/live/v2/meetings", headers=self.headers, json=value)

    def grant(self, token, *, search=True):
        value = {"model": True, "model_recipient": token, "search": search, "auto_search": search}
        return self.client.post(f"/live/v2/meetings/{self.mid}/permissions", headers=self.headers, json=value)

    def snapshot(self):
        return self.wb.snapshot(self.owner, self.mid)["meeting"]

    def change(self, **fields):
        draft = self.draft()
        draft["model"].update(fields or {"api_key": "alternate-fixture-key"})
        if "base_url" in fields:
            draft["search"].update(use_model_key=False, api_key="search-fixture")
        self.assertEqual(self.save(draft).status_code, 200)

    def summary(self):
        self.wb.control(self.owner, self.mid, "end")
        return self.wb.summary_work(self.agent)

    @staticmethod
    def completion():
        return fixtures.completion({"overview": "合成验收", "topics": [{"text": "合成记录", "evidence_ids": [1]}]})

    def test_old_dialog_and_missing_token_cannot_approve_new_address_or_account(self):
        self.change(provider="openai_compatible", base_url="https://gateway.invalid/tenant-b", api_key="new-fixture")
        second = self.recipient()
        self.assertNotEqual(self.original, second)
        self.assertEqual(self.create(self.original).status_code, 409)
        self.assertEqual(self.grant(self.original).status_code, 409)
        self.assertEqual(self.grant(None).status_code, 409)
        self.assertTrue(self.snapshot()["permissions"]["model_recipient_changed"])
        self.assertIsNone(self.wb.refiner_work(self.agent))
        self.assertIsNone(self.wb.coordinator_work(self.agent))
        self.assertEqual(self.grant(second).status_code, 200)
        self.change()
        self.assertNotEqual(self.recipient(), second)
        self.assertFalse(self.snapshot()["permissions"]["model"])
        self.send.assert_not_called()

    def test_recipient_rotation_survives_restart_and_return_to_original(self):
        self.change()
        self.change(api_key="model-fixture-secret")
        token = self.recipient()
        self.assertNotEqual(token, self.original)
        app = create_app(self.root / "workbench.sqlite3", {"TESTING": True,
            "WORKBENCH_SETTINGS_PATH": self.path, "WORKBENCH_ROOT": self.root / "meetings"})
        other = app.extensions["workbench"]
        self.assertEqual(other.capabilities["model_consent"]["recipient_id"], token)
        self.assertFalse(other.snapshot(self.owner, self.mid)["meeting"]["permissions"]["model"])
        self.assertIsNone(other.coordinator_work(self.agent))
        self.send.assert_not_called()

    def test_no_implicit_grant_for_legacy_or_missing_consent(self):
        local = self.client.post("/live/v2/meetings", headers=self.headers, json={"title": "纯本地"}).get_json()
        self.assertFalse(local["permissions"]["model"])
        with self.store.transaction() as db:
            m = self.wb._meeting(db, self.owner, self.mid, True)
            m["permissions"].pop("model_recipient")
            self.wb._save(db, m)
        self.assertTrue(self.snapshot()["permissions"]["model_recipient_changed"])
        self.assertIsNone(self.summary())
        with self.assertRaises(LiveError):
            self.wb.retry_summary(self.owner, self.mid)
        self.assertIn("合成讨论", self.wb.meeting_file(self.owner, self.mid, "transcript")["content"])
        self.send.assert_not_called()

    def test_runtime_stamp_and_attempt_events_are_local_minimal_and_distinct(self):
        self.send.side_effect = lambda *_a, **_k: self.completion()
        stamp = {"VERA_RUNTIME_CFBundleShortVersionString": "0.2.3",
                 "VERA_RUNTIME_CFBundleVersion": "0", "VERA_RUNTIME_ZSJHSourceRevision": "a" * 40}
        with patch.dict(os.environ, stamp):
            self.runtime._summarize(self.agent, self.summary())
        first = self.snapshot()["summary"]
        self.assertTrue(first["attempt"]["accepted"])
        self.assertEqual(first["attempt"]["file_state"], "verified_saved")
        self.assertEqual(first["attempt"]["dispatch"], "dispatched")
        self.assertEqual(first["attempt"]["request_no"], self.send.call_count)
        self.assertEqual(self.send.call_count, 2)
        with patch.dict(os.environ, {key: "unverified" for key in stamp}):
            self.wb.retry_summary(self.owner, self.mid, regenerate=True)
            work = self.wb.summary_work(self.agent)
            self.wb.finish_summary(self.agent, work, error="context_invalid")
        self.assertEqual(self.send.call_count, 2)
        self.assertIsNone(self.wb.summary_work(self.agent))
        events = [event["payload"] for event in self.wb.snapshot(self.owner, self.mid)["activity"]
                  if event["type"] == "summary.attempt"]
        self.assertEqual([event["stage"] for event in events if event["stage"] != "request"],
                         ["queued", "started", "completed", "queued", "started", "failed"])
        self.assertEqual(events[0]["runtime"], {"version": "0.2.3", "build": "0", "source": "a" * 40})
        self.assertEqual(events[-1]["runtime"], dict.fromkeys(("version", "build", "source"), "unknown"))
        self.assertEqual(events[-1]["visible_generation"], first["generation"])
        self.assertGreater(events[-1]["generation"], first["generation"])
        self.assertEqual(events[0]["trigger"], "automatic")
        self.assertEqual(events[-1]["trigger"], "manual")
        self.assertEqual(events[-1]["dispatch"], "not_dispatched")
        self.assertFalse(events[-1]["accepted"])
        for sensitive in ("合成", "request_id", self.original, self.owner["id"], self.mid, "http", "token"):
            self.assertNotIn(sensitive, str(events))

    def test_harmless_changes_keep_same_client_authority_and_saved_result(self):
        work, client = self.summary(), self.runtime.model
        self.change(timeout_seconds=245)
        self.assertEqual(self.recipient(), self.original)
        self.assertEqual(self.grant(self.original).status_code, 200)
        self.assertEqual(self.grant(self.original, search=False).status_code, 200)
        self.send.side_effect = lambda *_a, **_k: self.completion()
        self.runtime._summarize(self.agent, work, client)
        self.assertEqual(self.send.call_count, 2)
        saved = self.snapshot()["summary"]["result"]
        self.assertEqual(saved["overview"], "合成验收")
        self.wb.retry_summary(self.owner, self.mid, regenerate=True)
        self.change()
        self.assertIsNone(self.wb.summary_work(self.agent))
        self.assertEqual(self.snapshot()["summary"]["result"], saved)
        self.assertIn("合成记录", self.wb.meeting_file(self.owner, self.mid, "summary")["content"])

    def test_switch_after_encoding_releases_budget_then_only_fresh_work_can_send(self):
        work, client = self.summary(), self.runtime.model
        reached, resume = threading.Event(), threading.Event()
        prepare = requests.Session.prepare_request

        def wait_after_encoding(session, request):
            prepared = prepare(session, request)
            reached.set()
            resume.wait(5)
            return prepared

        with patch.object(requests.Session, "prepare_request", wait_after_encoding), ThreadPoolExecutor(1) as pool:
            active = pool.submit(self.runtime._summarize, self.agent, work, client)
            try:
                self.assertTrue(reached.wait(3))
                self.change(provider="openai_compatible", base_url="https://gateway.invalid/tenant-b", api_key="new-fixture")
            finally:
                resume.set()
            active.result(timeout=4)
        self.send.assert_not_called()
        with sqlite3.connect(client.budget.path) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM requests").fetchone()[0], 0)
        self.assertIsNone(self.wb.summary_work(self.agent))
        self.assertIn("已停止", self.wb.meeting_file(self.owner, self.mid, "summary")["content"])
        self.assertEqual(self.grant(self.recipient()).status_code, 200)
        self.assertIsNone(self.wb.summary_work(self.agent))
        self.wb.retry_summary(self.owner, self.mid)
        fresh = self.wb.summary_work(self.agent)
        self.runtime._summarize(self.agent, work, client)
        self.send.assert_not_called()
        self.send.side_effect = lambda *_a, **_k: self.completion()
        self.runtime._summarize(self.agent, fresh)
        self.assertEqual(self.send.call_count, 2)
        for args, _ in self.send.call_args_list:
            self.assertEqual(args[0].url, "https://gateway.invalid/tenant-b/chat/completions")
        self.assertEqual(self.snapshot()["summary"]["state"], "completed")

    def test_between_map_and_review_no_second_request_or_late_success(self):
        work = self.summary()
        def after_send(*_a, **_k):
            self.change()
            return self.completion()
        self.send.side_effect = after_send
        self.runtime._summarize(self.agent, work)
        self.assertEqual(self.send.call_count, 1)
        self.assertEqual(self.snapshot()["summary"]["state"], "permission_revoked")
        self.assertFalse(self.snapshot()["summary"].get("result"))

    def test_denied_refiner_does_not_consume_cursor(self):
        work, client = self.wb.refiner_work(self.agent), self.runtime.model
        self.assertIsNotNone(work)
        self.change()
        self.runtime._refine_transcript(self.agent, work, client)
        self.assertEqual(self.snapshot().get("refiner_cursor", 0), 0)
        self.send.assert_not_called()

    def test_queued_detection_and_research_are_not_transferred_to_fresh_permission(self):
        self.wb.question(self.owner, self.mid, NewQuestion(title="公开标准", public_query="public standard"))
        research = self.wb.claim(self.agent)
        self.assertIsNotNone(research)
        detect = self.wb.coordinator_work(self.agent)
        self.assertIsNotNone(detect)
        model, engine = self.runtime.model, self.runtime.researcher
        self.change()
        for field in ("model_delta", "generated_public_query", "verified_brief"):
            with self.subTest(field=field), self.assertRaises(LiveError):
                self.wb.progress(self.agent, research, field, {"draft": "过期", "query": "旧词"})
        self.assertEqual(self.grant(self.recipient()).status_code, 200)
        self.runtime._coordinate(self.agent, detect, model)
        self.runtime._research(self.agent, research, engine)
        self.assertIsNone(self.wb.claim(self.agent))
        self.send.assert_not_called()

    def test_revocation_removes_pending_summary_without_replay(self):
        self.wb.control(self.owner, self.mid, "end")
        self.assertEqual(self.client.post(f"/live/v2/meetings/{self.mid}/permissions",
                                        headers=self.headers, json={"model": False}).status_code, 200)
        self.assertIsNone(self.wb.summary_work(self.agent))
        self.assertIn("已停止", self.wb.meeting_file(self.owner, self.mid, "summary")["content"])
        self.send.assert_not_called()

    def deny_at_handoff(self, run, *, search=False):
        before = requests.Session.prepare_request
        prepared = []
        def switch(session, request):
            ready = before(session, request)
            prepared.append(ready.url)
            self.change()
            return ready
        with patch.object(requests.Session, "prepare_request", switch):
            run()
        self.assertTrue(prepared)
        self.assertEqual("/tools/search" in prepared[0], search)
        self.assertNotEqual(self.recipient(), self.original)
        self.send.assert_not_called()

    def test_refiner_rechecks_after_encoding(self):
        work = self.wb.refiner_work(self.agent)
        self.deny_at_handoff(lambda: self.runtime._refine_transcript(self.agent, work))
        self.assertEqual(self.snapshot().get("refiner_cursor", 0), 0)

    def test_detection_rechecks_after_encoding(self):
        self.wb.capabilities["detection_triage"] = False
        work = self.wb.coordinator_work(self.agent)
        self.deny_at_handoff(lambda: self.runtime._coordinate(self.agent, work))
        self.assertEqual(self.snapshot()["coordinator_cursor"], 0)

    def test_recovery_lease_cannot_cross_recipient(self):
        work = self.wb.coordinator_work(self.agent)
        with self.store.transaction() as db:
            m = self.wb._meeting(db, self.owner, self.mid, True)
            self.wb._save_detection_task(db, m, work, "scan", work["segments"])
            self.wb._save(db, m)
        recovery = self.wb.detection_recovery_work(self.agent)
        self.deny_at_handoff(lambda: self.runtime._coordinate(self.agent, recovery))
        self.assertIsNone(self.wb.detection_recovery_work(self.agent))

    def test_search_rechecks_after_encoding(self):
        self.wb.question(self.owner, self.mid, NewQuestion(title="公开标准", public_query="workflow",
                                                         web_search_requested=True))
        work = self.wb.claim(self.agent)
        self.deny_at_handoff(lambda: self.runtime._research(self.agent, work), search=True)
        self.assertEqual(self.wb.snapshot(self.owner, self.mid)["questions"][0]["state"], "paused")

    def test_internal_reply_rechecks_after_encoding(self):
        with self.store.transaction() as db:
            m = self.wb._meeting(db, self.owner, self.mid, True)
            segment = self.wb._final_utterances(db, m)[0]
            self.wb._new_question(db, m, "本场约定的验收口径是什么？",
                                  [{"segment_id": segment["id"], "revision": 1}], evidence_need="internal")
            self.wb._save(db, m)
        work = self.wb.claim(self.agent)
        self.deny_at_handoff(lambda: self.runtime._research(self.agent, work))

    def test_each_research_method_preserves_its_dispatch_guard(self):
        model = self.runtime.model
        meeting = self.snapshot()
        question = {"title": "公开资料", "grounding_quote": "原文", "public_query": "public"}
        formal = {"title": "查找国标 GB/T 1234-2020 的条款原文"}
        cases = ((model.quick_answer, question, []), (model.answer, formal, []),
                 (model.explain, question), (model.choose_search, question), (model.generate_public_query, question))
        for method, *args in cases:
            with self.subTest(method=method.__name__):
                def deny():
                    raise LiveError("本场授权已更替", 409)
                with self.assertRaisesRegex(LiveError, "本场授权已更替"):
                    method(meeting, *args, progress=lambda *_: None, before_dispatch=deny)
        self.send.assert_not_called()

    def test_stale_overview_cannot_replace_draft(self):
        work = self.summary()
        point = {"text": "合成纪要正文", "source_refs": [{"segment_id": work["segments"][0]["id"], "revision": 1}]}
        self.wb.finish_summary(self.agent, work, {"topics": [point]})
        old = self.wb.meeting_file(self.owner, self.mid, "summary")["content"]
        self.wb.retry_summary(self.owner, self.mid)
        retry = self.wb.summary_work(self.agent)
        self.assertIn("overview_draft", retry)
        self.deny_at_handoff(lambda: self.runtime._summarize(self.agent, retry))
        self.assertEqual(self.wb.meeting_file(self.owner, self.mid, "summary")["content"], old)
        self.assertEqual(self.snapshot()["summary"]["result"]["topics"][0]["text"], "合成纪要正文")

    def test_disconnect_retry_does_not_follow_changed_settings(self):
        work = self.summary()
        self.runtime.SUMMARY_NETWORK_RETRY_DELAY = 0
        def disconnect(*_a, **_k):
            self.change()
            raise OutcomeUnknown(diagnostic={"transport_phase": "connecting", "code": "connect_timeout"})
        self.send.side_effect = disconnect
        self.runtime._summarize(self.agent, work)
        self.assertEqual(self.send.call_count, 1)
        self.assertEqual(self.snapshot()["summary"]["state"], "permission_revoked")

    def test_invalid_model_reply_does_not_start_repair_on_changed_settings(self):
        work = self.summary()
        def invalid(*_a, **_k):
            self.change()
            return fixtures.completion({"topics": []})
        self.send.side_effect = invalid
        self.runtime._summarize(self.agent, work)
        self.assertEqual(self.send.call_count, 1)
        self.assertEqual(self.snapshot()["summary"]["state"], "permission_revoked")

    def test_no_late_summary_result_after_final_request(self):
        work = self.summary()
        def response(*_a, **_k):
            if self.send.call_count == 2:
                self.change()
            return self.completion()
        self.send.side_effect = response
        self.runtime._summarize(self.agent, work)
        self.assertEqual(self.send.call_count, 2)
        self.assertEqual(self.snapshot()["summary"]["state"], "permission_revoked")
        self.assertNotIn("合成记录", self.wb.meeting_file(self.owner, self.mid, "summary")["content"])

    def test_legacy_automatic_memory_needs_binding_but_explicit_grant_is_separate(self):
        m = self.snapshot()
        m["state"] = "ended"
        config = {"recipient_id": self.original}
        source = {"automatic": True, "recipient_id": self.original, "permission": m["permissions"]["updated_at"]}
        memory = self.wb.business_memory
        self.assertTrue(memory._source_allowed(source, config, m))
        m["permissions"].pop("model_recipient")
        self.assertFalse(memory._source_allowed(source, config, m))
        self.assertTrue(memory._source_allowed({**source, "automatic": False}, config, m))
        self.assertTrue(memory._source_allowed(source, {**config, "learn_completed": True}, m))
        with self.store.read_transaction() as db:
            self.assertFalse(memory._current_model_allowed(db, m))

    def test_triage_is_fenced_immediately_before_dispatch(self):
        detection = self.wb.coordinator_work(self.agent)
        detection["segments"][0]["text"] = "今天刚刚到场。"
        self.wb.capabilities["detection_triage"] = True
        with patch.object(self.runtime.model, "triage_detection", wraps=self.runtime.model.triage_detection) as triage:
            self.deny_at_handoff(lambda: self.runtime._coordinate(self.agent, detection))
            triage.assert_called_once()
