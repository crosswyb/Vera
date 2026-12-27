"""Offline consent regressions. Fictional inputs with real-scope policy, never a live provider."""
import json
import os
import sqlite3
import ssl
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import Mock, patch

import requests

from live.source_reader import Researcher
from live.store import LiveError
from live.workbench_contracts import EditQuestion, NewMeeting, NewQuestion, Utterance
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

    def search_recipient(self):
        caps = self.client.get("/live/v2/home", headers=self.headers).get_json()["capabilities"]
        return caps["search_consent"]["recipient_id"]

    def create(self, token):
        value = {"title": "合成验证", "data_scope": "real", "permissions": {
            "model": True, "model_recipient": token, "search": True, "auto_search": True,
            "search_recipient": self.search_recipient()}}
        return self.client.post("/live/v2/meetings", headers=self.headers, json=value)

    def grant(self, token, *, search=True):
        value = {"model": True, "model_recipient": token, "search": search, "auto_search": search,
                 **({"search_recipient": self.search_recipient()} if search else {})}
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

    def test_search_consent_is_explicit_and_independent_of_the_model(self):
        permissions = {"model": True, "model_recipient": self.original, "search": True, "auto_search": True}
        kind = f"/live/v2/meetings/{self.mid}/permissions"
        first = self.search_recipient()
        self.assertEqual(self.client.post(kind, headers=self.headers, json=permissions).status_code, 409)
        draft = self.draft()
        draft["search"].update(provider="tavily", base_url="https://public-search.invalid/team", use_model_key=False,
                               api_key="new-synthetic-search")
        self.assertEqual(self.save(draft).status_code, 200)
        second = self.search_recipient()
        self.assertNotEqual(second, first)
        self.assertEqual(self.recipient(), self.original)
        projected = self.snapshot()["permissions"]
        self.assertTrue(projected["model"])
        self.assertTrue(projected["search_recipient_changed"])
        self.assertFalse(projected["search"])
        self.assertEqual(self.client.post(kind, headers=self.headers, json={
            **permissions, "search_recipient": first}).status_code, 409)
        self.assertEqual(self.wb.blocked_reason(self.snapshot(), {"evidence_need": "public", "public_query": "fixture"}),
                         "本会议尚未批准外部搜索的当前接收方，请重新确认")
        self.assertEqual(self.grant(self.original).status_code, 200)
        self.assertTrue(self.snapshot()["permissions"]["search"])
        self.assertTrue(self.wb.meeting_search_allowed(None, self.snapshot()))
        self.send.assert_not_called()

    def test_claimed_search_has_only_the_current_meeting_grant(self):
        self.wb.question(self.owner, self.mid, NewQuestion(title="合成公开查证",
            public_query="public fixture", web_search_requested=True))
        valid = self.wb.claim(self.agent)
        self.wb.validate_search_request(self.agent, valid)
        changed = {**valid, "question": {**valid["question"], "public_query": "different fixture"}}
        with self.assertRaises(LiveError):
            self.wb.validate_search_request(self.agent, changed)
        changed = {**valid, "question": {**valid["question"], "public_query_origin": "model"}}
        with self.assertRaises(LiveError):
            self.wb.validate_search_request(self.agent, changed)
        self.assertEqual(self.client.post(f"/live/v2/meetings/{self.mid}/permissions", headers=self.headers,
            json={"model": True, "model_recipient": self.original, "search": False}).status_code, 200)
        self.assertTrue(self.snapshot()["permissions"]["model"])
        self.assertEqual(self.grant(self.original).status_code, 200)
        with self.assertRaises(LiveError):
            self.wb.validate_search_request(self.agent, valid)
        self.send.assert_not_called()

    def test_edited_question_uses_automatic_query_under_live_dispatch_checks(self):
        q = self.wb.question(self.owner, self.mid, NewQuestion(title="合成公开资料", public_query="公开资料"))
        self.wb.edit(self.owner, q["id"], EditQuestion(expected_version=q["version"], title="查证最新公开标准"))
        work = self.wb.claim(self.agent)
        self.assertTrue(work["question"]["auto_query_pending"])
        search = Mock(spec=["search"])
        search.search.return_value = [{"url": "https://example.org/fixture", "title": "合成公开来源",
                                       "content": "合成的公开资料正文，请核对原文及版本。" * 8}]
        self.send.side_effect = lambda request, **_: self.public_answer(request)
        with patch.object(self.runtime.model, "generate_public_query", return_value=Mock(public_query="ISO 9001")):
            self.runtime._research(self.agent, work, Researcher(search, self.runtime.model))
        search.search.assert_called_once_with("ISO 9001")
        updated = self.wb.snapshot(self.owner, self.mid)["questions"][0]
        self.assertEqual((updated["state"], updated["public_query_origin"]), ("completed", "model"))
        self.assertNotIn("auto_query_pending", updated)

    def test_search_setting_keeps_scope_for_same_target_but_not_disable_then_enable(self):
        first = self.search_recipient()
        initial_grant = self.snapshot()["permissions"]["search_grant_id"]
        draft = self.draft()
        draft["search"]["base_url"] = "https://api.deepseek.com/v1"
        self.assertEqual(self.save(draft).status_code, 200)
        self.assertEqual(self.search_recipient(), first)
        self.assertEqual(self.grant(self.original).status_code, 200)
        self.assertEqual(self.snapshot()["permissions"]["search_grant_id"], initial_grant)
        for enabled in (False, True):
            draft = self.draft()
            draft["search"]["enabled"] = enabled
            self.assertEqual(self.save(draft).status_code, 200)
        self.assertNotEqual(self.search_recipient(), first)
        self.assertFalse(self.snapshot()["permissions"]["search"])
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

    def live_memory(self):
        self.wb.capabilities.update(memory_live_enrichment=True, detection_triage=False)
        self.wb.business_memory.configure(self.owner, self.original, True, realtime=True)
        return self.wb.business_memory.edit(self.owner, {"kind": "term", "subject": "合成讨论",
            "key": "验收标准", "scope": "合成讨论", "text": "历史词甲仅作为上下文。", "pinned": True})

    def public_memory_work(self):
        entry = self.live_memory()
        segment = self.wb.snapshot(self.owner, self.mid)["segments"][0]
        self.wb.question(self.owner, self.mid, NewQuestion(title="合成讨论的验收标准有何公开依据？",
            source_refs=[{"segment_id": segment["id"], "revision": segment["revision"]}],
            public_query="public standard", web_search_requested=True))
        search = Mock(spec=["search"])
        search.search.return_value = [{"url": "https://example.org/fixture", "title": "合成公开来源",
                                      "content": "这是仅供测试的公开资料正文，请核对原文及版本。" * 8}]
        return entry, search, Researcher(search, self.runtime.model), self.wb.claim(self.agent)

    @staticmethod
    def public_answer(request):
        prompt = json.loads(json.loads(request.body)["messages"][1]["content"])
        quote = prompt["quote_options"][0]
        return fixtures.completion({"answer": "请核对公开原文。", "brief": {
            "short_answer": "请核对公开原文。", "key_points": [{"kind": "fact", "text": "核对原文。",
            "claim_indices": [1]}], "caveat": "仅验证公开材料。"}, "evidence_status": "supported",
            "claims": [{"text": "核对原文。", "source_id": quote["source_id"], "quote_id": quote["id"]}]})

    def test_default_live_research_delivers_memory_only_to_synthesis_and_records_local_basis(self):
        entry, search, engine, work = self.public_memory_work()
        self.send.side_effect = lambda request, **_: self.public_answer(request)
        self.runtime._research(self.agent, work, engine)
        search.search.assert_called_once_with("public standard")
        self.assertEqual(self.send.call_count, 1)
        payload = json.loads(json.loads(self.send.call_args.args[0].body)["messages"][1]["content"])
        self.assertEqual(payload["authorized_memory_hints"][0]["text"], entry["text"])
        with self.store.read_transaction() as db:
            q = self.store._get(db, "wb_question", work["question"]["id"])
            self.assertEqual((q["state"], q["answer_context"]), ("completed", "memory"))
            self.assertEqual(q["memory_used"]["entries"], [{"id": entry["id"], "version": entry["version"]}])
            self.assertIn("不能作为纯公开资料转发", self.store._get(db, "wb_document", q["artifact_id"])["content"])
            self.assertFalse(self.wb.feishu_sync._shareable(db, work["meeting"], q))

    def _stop_during_handshake(self, change):
        _, search, engine, work = self.public_memory_work()
        def do_handshake(request, **kwargs):
            if self.send.call_count == 1:
                change()
            raise requests.exceptions.SSLError(ssl.SSLEOFError(8, "synthetic"))
        self.send.side_effect = do_handshake
        self.runtime._research(self.agent, work, engine)
        self.assertEqual(self.send.call_count, 1)
        search.search.assert_called_once_with("public standard")
        self.assertFalse(self.wb.snapshot(self.owner, self.mid)["documents"])

    def test_reconnect_needs_same_model_recipient(self):
        self._stop_during_handshake(self.change)

    def test_reconnect_revalidates_meeting_authorization(self):
        def revoke():
            response = self.client.post(f"/live/v2/meetings/{self.mid}/permissions", headers=self.headers,
                                        json={"model": False, "search": False})
            self.assertEqual(response.status_code, 200)
        self._stop_during_handshake(revoke)
        self.assertFalse(self.snapshot()["permissions"]["model"])

    def test_queued_synthetic_detection_cannot_use_retired_client(self):
        mid = self.wb.create(self.owner, NewMeeting(title="合成设备", data_scope="synthetic"))["id"]
        self.wb.utterance(self.owner, mid, Utterance(text="查一下公开标准。"))
        self.wb.control(self.owner, self.mid, "pause_research")
        work = self.wb.coordinator_work(self.agent)
        self.assertEqual(mid, work["meeting"]["id"])
        pinned = self.runtime.model
        self.change()
        self.runtime._coordinate(self.agent, work, pinned)
        self.send.assert_not_called()

    def test_live_memory_revoke_at_prepared_handoff_stops_model_and_does_not_replay(self):
        _, search, engine, work = self.public_memory_work()
        original = requests.Session.prepare_request
        def revoke(session, request):
            prepared = original(session, request)
            self.wb.business_memory.configure(self.owner, self.original, True, realtime=False)
            return prepared
        with patch.object(requests.Session, "prepare_request", revoke):
            self.runtime._research(self.agent, work, engine)
        self.send.assert_not_called()
        search.search.assert_called_once_with("public standard")
        q = self.wb.snapshot(self.owner, self.mid)["questions"][0]
        self.assertEqual(q["state"], "failed")
        self.assertFalse(q["result"])
        self.assertIsNone(self.wb.claim(self.agent))

    def test_live_memory_revoked_during_answer_is_not_published_or_replayed(self):
        _, search, engine, work = self.public_memory_work()
        def revoke(request, **_):
            self.wb.business_memory.configure(self.owner, self.original, True, realtime=False)
            return self.public_answer(request)
        self.send.side_effect = revoke
        self.runtime._research(self.agent, work, engine)
        self.assertEqual(self.send.call_count, 1)  # The handoff was real, not undone.
        q = self.wb.snapshot(self.owner, self.mid)["questions"][0]
        self.assertEqual((q["state"], q["result"], q["artifact_id"]), ("failed", None, None))
        self.assertFalse(q["progress"].get("verified_brief") or q["progress"]["model"].get("draft"))
        search.search.assert_called_once_with("public standard")

    def test_selected_live_memory_is_not_handed_to_a_changed_model_recipient(self):
        _, search, engine, work = self.public_memory_work()
        self.deny_at_handoff(lambda: self.runtime._research(self.agent, work, engine))
        search.search.assert_called_once_with("public standard")
        q = self.wb.snapshot(self.owner, self.mid)["questions"][0]
        self.assertEqual(q["state"], "paused")
        self.assertFalse(q["result"])

    def test_changed_memory_blocks_correction_call_without_repeating_public_search(self):
        entry, search, engine, work = self.public_memory_work()
        def invalid_answer(request, **_):
            self.wb.business_memory.edit(self.owner, {"kind": "term", "subject": "合成讨论",
                "key": "验收标准", "scope": "合成讨论", "text": "更新后的合成词。", "pinned": True}, entry["id"])
            return fixtures.completion({"answer": "invalid synthetic output"})
        self.send.side_effect = invalid_answer
        self.runtime._research(self.agent, work, engine)
        self.assertEqual(self.send.call_count, 1)
        search.search.assert_called_once_with("public standard")
        self.assertIsNone(self.wb.snapshot(self.owner, self.mid)["questions"][0]["result"])

    def test_memory_free_research_still_returns_a_usual_public_answer(self):
        _, search, engine, work = self.public_memory_work()
        self.wb.business_memory.configure(self.owner, self.original, True, realtime=False)
        self.send.side_effect = lambda request, **_: self.public_answer(request)
        self.runtime._research(self.agent, work, engine)
        self.assertEqual(self.send.call_count, 1)
        self.assertNotIn("authorized_memory_hints", self.send.call_args.args[0].body.decode())
        q = self.wb.snapshot(self.owner, self.mid)["questions"][0]
        self.assertEqual((q["state"], q["answer_context"]), ("completed", "no_memory"))
        self.assertNotIn("memory_used", q)

    def test_text_refinement_does_not_reuse_the_speech_services_private_vocabulary(self):
        self.live_memory()
        with self.settings.lock:
            active = self.settings.current
            speech = active.speech.model_copy(update={"custom_hotwords": ("仅供识别甲",)})
            self.settings.current = active.model_copy(update={"speech": speech})
        self.wb.business_memory.edit(self.owner, {"kind": "term", "subject": "业务词乙",
            "key": "业务名词", "text": "合成业务专名。", "pinned": True})
        from live.transcript_refiner import collect_speech_hotwords
        with self.store.read_transaction() as db:
            meeting = self.wb._meeting(db, self.owner, self.mid)
            local = collect_speech_hotwords(self.wb, db, meeting)
            self.assertIn("仅供识别甲", local)
            self.assertIn("业务词乙", local)
            self.assertEqual(self.wb._collect_hotwords(db, meeting), ["仅供识别甲"])
        work = self.wb.refiner_work(self.agent)
        self.send.side_effect = lambda *_a, **_k: fixtures.completion({"edits": []})
        self.runtime._refine_transcript(self.agent, work)
        self.assertEqual(self.send.call_count, 1)
        prompt = json.loads(json.loads(self.send.call_args.args[0].body)["messages"][1]["content"])
        self.assertIn("DeepSeek", prompt["glossary"])
        self.assertNotIn("仅供识别甲", str(prompt))
        self.assertNotIn("业务词乙", str(prompt))

    def test_default_detection_rebuilds_without_old_memory_when_only_memory_is_revoked(self):
        self.live_memory()
        seen = []
        def reply(request, **_):
            prompt = json.loads(json.loads(request.body)["messages"][1]["content"])
            seen.append(prompt)
            if "relevant_memory" in prompt:
                self.wb.business_memory.configure(self.owner, self.original, True, realtime=False)
                ref = prompt["grounding_options"][-1]
                return fixtures.completion({"actions": [{"kind": "create_question", "title": "不采用",
                    "evidence_need": "internal", "grounding_quote_id": ref["id"],
                    "source_refs": [{key: ref[key] for key in ("segment_id", "revision")}]}]})
            return fixtures.completion({"actions": []})
        self.send.side_effect = reply
        self.runtime._coordinate(self.agent, self.wb.coordinator_work(self.agent, lane="realtime"))
        self.assertEqual(["relevant_memory" in prompt for prompt in seen], [False, True])
        self.assertNotIn("历史词甲", str(seen[0]))
        self.assertFalse(self.wb.snapshot(self.owner, self.mid)["questions"])

    def test_default_detection_only_commits_current_words_and_marks_origin(self):
        entry = self.live_memory()
        def reply(request, **_):
            prompt = json.loads(json.loads(request.body)["messages"][1]["content"])
            if "relevant_memory" not in prompt:
                return fixtures.completion({"actions": []})
            ref = prompt["grounding_options"][-1]
            return fixtures.completion({"actions": [{"kind": "create_question", "title": "模型提议的历史词甲",
                "evidence_need": "internal", "grounding_quote_id": ref["id"],
                "source_refs": [{key: ref[key] for key in ("segment_id", "revision")}]}]})
        self.send.side_effect = reply
        work = self.wb.coordinator_work(self.agent, lane="realtime")
        self.runtime._coordinate(self.agent, work)
        q, = self.wb.snapshot(self.owner, self.mid)["questions"]
        self.assertEqual(q["detection_context"], "memory")
        with self.store.read_transaction() as db:
            action, = self.store._all(db, "wb_detection_action")
        self.assertEqual(action["memory_inputs"], [{"id": entry["id"], "version": entry["version"]}])
        self.assertNotIn(entry["text"], str(action))
        self.assertNotIn("历史词甲", q["title"])
        self.assertFalse(q["public_query"])

    def assert_mixed_realtime_batch(self, revoke):
        entry = self.live_memory()
        self.wb.utterance(self.owner, self.mid, Utterance(text="请找 ISO 9001 的公开文件原文。"))
        seen = []
        def reply(request, **_):
            content = json.loads(json.loads(request.body)["messages"][1]["content"])
            has_memory = "relevant_memory" in content
            seen.append(has_memory)
            memory_ref, public_ref = content["grounding_options"]
            def action(ref, **fields):
                return {"kind": "create_question", "grounding_quote_id": ref["id"],
                        "source_refs": [{key: ref[key] for key in ("segment_id", "revision")}], **fields}
            public = action(public_ref, title="ISO 9001 公开原文", public_query="ISO 9001 official publication",
                            evidence_need="public", external_fact="ISO 9001 的公开原文")
            if has_memory:
                if revoke:
                    self.wb.business_memory.configure(self.owner, self.original, True, realtime=False)
                return fixtures.completion({"actions": [
                    action(memory_ref, title="业务历史词甲", evidence_need="internal"),
                    action(public_ref, title="不替换公开题", evidence_need="internal"),
                ]})
            return fixtures.completion({"actions": [public]})
        self.send.side_effect = reply
        self.runtime._coordinate(self.agent, self.wb.coordinator_work(self.agent, lane="realtime"))
        self.assertEqual(seen, [False, True])
        qs = self.wb.snapshot(self.owner, self.mid)["questions"]
        expected = [("meeting", "public", "ISO 9001 official publication")]
        if not revoke:
            expected.append(("memory", "internal", ""))
        self.assertCountEqual([(q["detection_context"], q["evidence_need"], q["public_query"]) for q in qs], expected)
        with self.store.read_transaction() as db:
            inputs = [a["memory_inputs"] for a in self.store._all(db, "wb_detection_action") if "memory_inputs" in a]
        self.assertEqual(inputs, [] if revoke else [[{"id": entry["id"], "version": entry["version"]}]])

    def test_mixed_realtime_batch_keeps_baseline_public_card_independent(self):
        self.assert_mixed_realtime_batch(revoke=False)

    def test_mixed_realtime_batch_keeps_baseline_public_card_after_memory_revocation(self):
        self.assert_mixed_realtime_batch(revoke=True)

    def test_public_synthesis_does_not_match_unrelated_neighboring_memory(self):
        self.live_memory()
        self.wb.utterance(self.owner, self.mid, Utterance(text="请找 ISO 9001 的公开原文。"))
        segment = self.wb.snapshot(self.owner, self.mid)["segments"][-1]
        self.wb.question(self.owner, self.mid, NewQuestion(title="ISO 9001 公开原文",
            source_refs=[{"segment_id": segment["id"], "revision": segment["revision"]}],
            public_query="ISO 9001 public document", web_search_requested=True))
        search = Mock(spec=["search"])
        search.search.return_value = [{"url": "https://example.org/fixture", "title": "合成来源",
                                       "content": "这是仅供测试的公开资料正文，请核对原文及版本。" * 8}]
        self.send.side_effect = lambda request, **_: self.public_answer(request)
        work = self.wb.claim(self.agent)
        self.assertIn("合成讨论", work["question"]["discussion_context"][0]["text"])
        self.runtime._research(self.agent, work, Researcher(search, self.runtime.model))
        self.assertEqual(self.send.call_count, 1)
        self.assertNotIn("authorized_memory_hints", self.send.call_args.args[0].body.decode())
        self.assertEqual(self.wb.snapshot(self.owner, self.mid)["questions"][0]["answer_context"], "no_memory")

    def seed_summary_reference(self, title, **fields):
        segment = self.wb.snapshot(self.owner, self.mid)["segments"][0]
        ref = {"segment_id": segment["id"], "revision": segment["revision"]}
        q = self.wb.question(self.owner, self.mid, NewQuestion(title=title, source_refs=[ref],
                                                           public_query="synthetic reference"))
        with self.store.transaction() as db:
            q.update(state="completed", evidence_need="public", answer_context="no_memory",
                result={"evidence_status": "supported", "brief": {"short_answer": title + "摘要"}}, **fields)
            self.store._put(db, "wb_question", q["id"], q)
        return q

    def test_summary_payload_excludes_unmarked_and_memory_inputs_at_every_stage(self):
        self.seed_summary_reference("合成清洁参考")
        self.seed_summary_reference("合成旧参考", detection_context=None)
        self.seed_summary_reference("合成助记参考", detection_context="memory")
        tainted = self.seed_summary_reference("合成助记答案")
        with self.store.transaction() as db:
            tainted["answer_context"] = "memory"
            self.store._put(db, "wb_question", tainted["id"], tainted)
        with self.settings.lock:
            active = self.settings.current
            self.settings.current = active.model_copy(update={
                "speech": active.speech.model_copy(update={"custom_hotwords": ("仅语音私词",)})})
        self.wb.memory_preferences.create(self.owner, {"kind": "alias", "key": "验收标准", "value": "另一场私名"})
        self.send.side_effect = lambda *_a, **_k: self.completion()
        self.runtime._summarize(self.agent, self.summary())
        self.assertEqual(self.snapshot()["summary"]["state"], "completed")
        self.assertEqual(self.send.call_count, 2)
        for call in self.send.call_args_list:
            payload = json.loads(json.loads(call.args[0].body)["messages"][1]["content"])
            self.assertIn("合成清洁参考", str(payload))
            self.assertIn("验收标准", str(payload))  # The authorized original text is retained.
            for private in ("合成旧参考", "合成助记参考", "合成助记答案", "仅语音私词", "另一场私名"):
                self.assertNotIn(private, str(payload))

    def test_summary_reference_revoked_after_commit_does_not_send_queued_stale_hints(self):
        q = self.seed_summary_reference("合成允许参考")
        work = self.summary()
        original = requests.Session.prepare_request
        def revoke(session, request):
            prepared = original(session, request)
            with self.store.transaction() as db:
                self.store._put(db, "wb_question", q["id"], {**q, "basis_stale": True})
            return prepared
        with patch.object(requests.Session, "prepare_request", revoke):
            self.runtime._summarize(self.agent, work)
        self.send.assert_not_called()
        self.assertFalse(self.snapshot()["summary"].get("result"))

    def test_summary_discards_draft_if_its_reference_changes_after_last_handoff(self):
        q = self.seed_summary_reference("合成两段参考")
        def reply(*_args, **_kwargs):
            if self.send.call_count == 2:
                with self.store.transaction() as db:
                    self.store._put(db, "wb_question", q["id"], {**q, "detection_context": "memory"})
            return self.completion()
        self.send.side_effect = reply
        self.runtime._summarize(self.agent, self.summary())
        summary = self.snapshot()["summary"]
        self.assertEqual(self.send.call_count, 2)
        self.assertEqual((summary["state"], summary["error"]), ("failed", "context_changed"))
        self.assertFalse(summary.get("result"))
        self.assertEqual(summary["attempt"]["dispatch"], "dispatched")
        self.assertFalse(summary["attempt"]["accepted"])

    def test_summary_existing_draft_text_is_never_resent_for_overview(self):
        work = self.summary()
        point = {"text": "旧正式纪要仅本机保存", "source_refs": [
            {"segment_id": work["segments"][0]["id"], "revision": 1}]}
        self.wb.finish_summary(self.agent, work, {"topics": [point]})
        self.wb.retry_summary(self.owner, self.mid)
        self.send.side_effect = lambda *_a, **_k: fixtures.completion({"overview": "本场讨论验收标准。"})
        self.runtime._summarize(self.agent, self.wb.summary_work(self.agent))
        self.assertEqual(self.send.call_count, 1)
        payload = json.loads(json.loads(self.send.call_args.args[0].body)["messages"][1]["content"])
        self.assertIn("验收标准", str(payload["source_quotes"]))
        self.assertNotIn("旧正式纪要", str(payload))
        self.assertEqual(self.snapshot()["summary"]["result"]["topics"][0]["text"], point["text"])

    def test_legacy_generated_question_stays_local_until_owner_edits_scope(self):
        self.wb.capabilities.update(detection_triage=False)
        q = self.wb.question(self.owner, self.mid, NewQuestion(title="合成旧提案标志",
            public_query="old fixture", web_search_requested=True))
        with self.store.transaction() as db:
            q.pop("detection_context")
            q["origin"] = "coordinator"
            self.store._put(db, "wb_question", q["id"], q)
            m = self.wb._meeting(db, self.owner, self.mid, True)
            m["rolling_state"] = {"active_topic": q["title"]}
            self.wb._save(db, m)
        self.assertIsNone(self.wb.claim(self.agent))
        self.send.side_effect = lambda *_a, **_k: fixtures.completion({"actions": []})
        self.runtime._coordinate(self.agent, self.wb.coordinator_work(self.agent))
        prompt = json.loads(json.loads(self.send.call_args.args[0].body)["messages"][1]["content"])
        self.assertNotIn(q["title"], str(prompt))
        self.assertTrue(prompt["recent_segments"])
        self.assertEqual(self.wb.snapshot(self.owner, self.mid)["questions"][0]["title"], q["title"])
        self.wb.edit(self.owner, q["id"], EditQuestion(title="人工核对后的新问题", public_query="new fixture",
            expected_version=1, web_search_requested=True))
        work = self.wb.claim(self.agent)
        self.assertEqual(work["question"]["title"], "人工核对后的新问题")
        self.assertEqual(work["question"]["detection_context"], "reviewed_legacy")

    def test_unmarked_legacy_correction_requires_a_fresh_question_not_a_replay(self):
        work = self.wb.coordinator_work(self.agent)
        with self.store.transaction() as db:
            m = self.wb._meeting(db, self.owner, self.mid, True)
            self.wb._save_detection_task(db, m, work, "correction", work["segments"],
                                        proposal={"title": "未标来源的合成提案"})
            task, = self.store._all(db, "wb_detection_task")
            task.pop("bounded_context")
            self.store._put(db, "wb_detection_task", task["id"], task)
            self.wb._save(db, m)
        self.assertIsNone(self.wb.detection_recovery_work(self.agent))
        with self.store.read_transaction() as db:
            saved = self.store._get(db, "wb_detection_task", task["id"])
            self.assertEqual((saved["state"], saved["attempts"]), ("needs_review", 0))
            self.assertEqual(saved["proposal"], task["proposal"])
        with self.assertRaisesRegex(LiveError, "查看原话后手动提问"):
            self.wb.retry_detection_task(self.owner, self.mid, task["id"])
        self.send.assert_not_called()

    def test_older_unchanged_manual_question_can_be_researched_but_not_certified_for_delivery(self):
        q = self.wb.question(self.owner, self.mid, NewQuestion(title="人工合成问题",
            public_query="explicit fixture", web_search_requested=True))
        with self.store.transaction() as db:
            q.pop("detection_context")
            self.store._put(db, "wb_question", q["id"], q)
        work = self.wb.claim(self.agent)
        self.assertEqual(work["question"]["public_query"], "explicit fixture")
        self.assertNotIn("detection_context", work["question"])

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

    def test_summary_review_unknown_does_not_replay_completed_map(self):
        # Normal map finishes; no terminal receipt for the review. The worker
        # must leave the attempt stopped rather than submitting the map again.
        self.send.side_effect = [self.completion(), requests.exceptions.ReadTimeout()]
        work = self.summary()
        self.runtime._summarize(self.agent, work)
        self.assertEqual(self.send.call_count, 2)
        payloads = [json.loads(c.args[0].body) for c in self.send.call_args_list]
        self.assertIn("segments", json.loads(payloads[0]["messages"][-1]["content"]))
        self.assertIn("chunk_notes", json.loads(payloads[1]["messages"][-1]["content"]))
        summary = self.snapshot()["summary"]
        self.assertEqual(summary["state"], "outcome_unknown")
        self.assertEqual(summary["attempt"]["dispatch"], "unknown")
        self.assertEqual(summary["attempt"]["request_no"], 2)
        self.assertFalse(summary["attempt"]["accepted"])
        self.assertIsNone(self.wb.summary_work(self.agent))

    def test_disconnect_does_not_follow_changed_settings(self):
        work = self.summary()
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
