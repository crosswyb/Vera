"""The example picker is a real user input surface, unlike the scripted playback."""
import unittest
from unittest.mock import patch

from live.meeting_ask import HistoryGrant
from live.source_reader import _public_search_query
from live.store import LiveError
from live.workbench_contracts import Decisions, NewQuestion, Utterance
from live.workbench_runtime import WorkbenchRuntime
from tests import test_provider_settings as providers


class ExampleMeetingConsent(unittest.TestCase):
    draft = providers.ProviderSettingsTest.draft
    save = providers.ProviderSettingsTest.save

    def setUp(self):
        providers.ProviderSettingsTest.setUp(self)
        blocked = patch("requests.Session.send", side_effect=AssertionError("Unexpected external request"))
        self.transport = blocked.start()
        self.addCleanup(blocked.stop)
        self.runtime = WorkbenchRuntime.configured(self.wb)
        self.addCleanup(self.runtime.close)
        self.wb.capabilities.update(debounce_seconds=0)
        self.root_api = "/live/v2/meetings"
        self.grant = self.current_grant()

    def current_grant(self):
        caps = self.client.get("/live/v2/home", headers=self.headers).get_json()["capabilities"]
        return {"model": True, "model_recipient": caps["model_consent"]["recipient_id"],
                "search": True, "auto_search": True, "search_recipient": caps["search_consent"]["recipient_id"]}

    def create(self, permissions=None, status=201):
        body = {"title": "样例中的手工输入", "data_scope": "synthetic"}
        if permissions is not None:
            body["permissions"] = permissions
        response = self.client.post(self.root_api, headers=self.headers, json=body)
        self.assertEqual(response.status_code, status)
        if status == 201:
            self.mid = response.json["id"]
            self.url = self.root_api + "/" + self.mid
            return response.json

    def post(self, action, value):
        return self.client.post(self.url + "/" + action, headers=self.headers, json=value)

    def snap(self):
        return self.wb.snapshot(self.owner, self.mid)

    def test_live_manual_input_is_local_without_explicit_recipients(self):
        for permission in (None, {}):
            meeting = self.create(permission)
            self.assertFalse(meeting["permissions"]["model"])
            self.assertFalse(meeting["permissions"]["search"])
            self.wb.utterance(self.owner, self.mid, Utterance(text="合成讨论：核对标准定义。"))
            self.assertIsNone(self.wb.coordinator_work(self.agent))
            self.assertFalse(self.wb.meeting_ask._meeting_allowed(meeting, self.grant["model_recipient"]))
            self.wb.control(self.owner, self.mid, "end")
            self.assertIsNone(self.wb.summary_work(self.agent))
            self.assertEqual(self.post("permissions", self.grant).status_code, 200)
            self.assertTrue(self.wb.meeting_model_allowed(None, self.snap()["meeting"]))
            self.assertEqual(self.post("permissions", {}).status_code, 200)
        self.create({"model": True, "search": True, "auto_search": True}, 409)
        self.create({**self.grant, "search_recipient": None}, 409)
        self.create({**self.grant, "model_recipient": "c" * 64}, 409)
        self.transport.assert_not_called()

    def test_old_example_with_prechecked_model_must_be_authorized_again(self):
        self.create(self.grant)
        with self.store.transaction() as db:
            m = self.store._get(db, "wb_meeting", self.mid)
            previous = m["permissions"]
            m["permissions"] = {k: previous[k] for k in (
                "model", "model_recipient", "search", "auto_search", "actor_id", "updated_at")}
            self.wb._save(db, m)
        old = self.snap()["meeting"]
        self.assertTrue(old["permissions"]["model_recipient_changed"])
        self.assertTrue(old["permissions"]["search_recipient_changed"])
        self.assertFalse(self.wb.meeting_ask._meeting_allowed(m, self.grant["model_recipient"]))
        self.assertFalse(self.wb.meeting_model_allowed(None, m))
        self.assertFalse(self.wb.meeting_search_allowed(None, m))
        self.assertEqual(self.post("permissions", self.grant).status_code, 200)
        current = self.snap()["meeting"]
        self.assertTrue(self.wb.meeting_model_allowed(None, current))
        self.assertTrue(self.wb.meeting_search_allowed(None, current))
        self.assertFalse(self.wb.meeting_model_allowed(None, current, m))

    def test_revoke_regrant_and_switch_fence_claimed_work(self):
        first = self.create(self.grant)
        self.wb.utterance(self.owner, self.mid, Utterance(text="合成标准核对。"))
        work = self.wb.coordinator_work(self.agent)
        self.assertTrue(self.wb.validate_coordinator_request(self.agent, work))
        self.assertTrue(self.wb.meeting_search_allowed(None, first, first))
        self.assertEqual(self.post("permissions", {}).status_code, 200)
        self.assertEqual(self.post("permissions", self.grant).status_code, 200)
        latest = self.snap()["meeting"]
        self.assertFalse(self.wb.meeting_model_allowed(None, latest, first))
        self.assertFalse(self.wb.meeting_search_allowed(None, latest, first))
        with self.assertRaises(LiveError):
            self.wb.validate_coordinator_request(self.agent, work)
        self.wb.question(self.owner, self.mid, NewQuestion(title="核对标准", public_query="SI units"))
        research = self.wb.claim(self.agent)
        self.wb.validate_search_request(self.agent, research)
        changed = self.draft()
        changed["model"]["api_key"] = "changed-example-fixture"
        self.assertEqual(self.save(changed).status_code, 200)
        self.assertTrue(self.snap()["meeting"]["permissions"]["model_recipient_changed"])
        with self.assertRaises(LiveError):
            self.wb.progress(self.agent, research, "model_dispatch_check", {})
        with self.assertRaises(LiveError):
            self.wb.validate_search_request(self.agent, research)
        self.assertEqual(self.post("permissions", self.grant).status_code, 409)
        self.assertEqual(self.post("permissions", self.current_grant()).status_code, 200)
        self.transport.assert_not_called()

    def test_no_model_query_or_title_fallback_when_auto_search_off(self):
        meeting = self.create({**self.grant, "auto_search": False})
        self.wb.utterance(self.owner, self.mid, Utterance(text="需要核对标准", segment_id="subject"))
        work = self.wb.coordinator_work(self.agent)
        segment, = work["segments"]
        self.wb.commit_decisions(self.agent, work, Decisions.model_validate({"actions": [{
            "kind": "create_question", "evidence_need": "public", "title": "内部议程",
            "public_query": "unapproved", "source_refs": [
                {"segment_id": segment["id"], "revision": segment["revision"]}]}]}))
        question, = self.snap()["questions"]
        self.assertFalse(question["public_query"])
        self.assertEqual(question["state"], "needs_query")
        self.assertIsNone(self.wb.claim(self.agent))
        self.assertFalse(_public_search_query(meeting, question, None))
        self.assertFalse(_public_search_query(meeting, {**question, "public_query": "unapproved",
                                                       "public_query_origin": "model"}, None))
        self.assertEqual(_public_search_query(meeting, {**question, "public_query": "SI units",
                                                       "public_query_origin": "owner"}, None), "SI units")
        self.transport.assert_not_called()

    def test_demo_invalidates_even_a_preexisting_history_grant(self):
        self.create({})
        ask = self.wb.meeting_ask
        grant = HistoryGrant(allowed=True, recipient_id=self.grant["model_recipient"])
        ask.set_history_grant(self.owner, self.mid, grant)
        with self.store.read_transaction() as db:
            self.assertTrue(ask._grant(db, self.owner, self.mid, grant.recipient_id)[1])
        self.assertEqual(self.post("demo", {}).status_code, 200)
        for ended in (False, True):
            if ended:
                self.wb.control(self.owner, self.mid, "end")
            with self.store.read_transaction() as db:
                self.assertFalse(ask._grant(db, self.owner, self.mid, grant.recipient_id)[1])
            with self.assertRaises(LiveError):
                ask.set_history_grant(self.owner, self.mid, grant)
        self.assertFalse(ask.set_history_grant(self.owner, self.mid, grant.model_copy(update={"allowed": False}))["allowed"])
        self.transport.assert_not_called()

    def test_demo_cannot_be_rewritten_after_ending(self):
        self.create({})
        self.assertEqual(self.post("demo", {}).status_code, 200)
        self.wb.control(self.owner, self.mid, "end")
        sid = self.snap()["segments"][0]["segment_id"]
        url = self.url + "/transcript/" + sid
        source = self.client.get(url, headers=self.headers)
        self.assertEqual(source.status_code, 200, source.json)
        before = source.json
        result = self.client.put(url, headers=self.headers,
                                 json={"expected_revision": before["revision"], "text": "新增的手工内容"})
        self.assertEqual(result.status_code, 409)
        self.assertFalse(before["can_correct"])
        self.assertEqual(self.client.get(url, headers=self.headers).json, before)
        self.transport.assert_not_called()

    def test_demo_stays_scripted_and_local(self):
        self.create(self.grant)
        self.assertEqual(self.post("demo", {}).status_code, 409)
        self.assertEqual(self.post("permissions", {}).status_code, 200)
        self.assertEqual(self.post("demo", {}).status_code, 200)
        self.assertEqual(self.post("permissions", self.grant).status_code, 409)
        self.assertEqual(self.post("utterances", {"text": "额外输入"}).status_code, 409)
        self.assertEqual(self.post("questions", {"title": "额外问题"}).status_code, 409)
        self.runtime._coordinate(self.agent, self.wb.coordinator_work(self.agent))
        self.runtime._research(self.agent, self.wb.claim(self.agent))
        example = self.snap()
        question, = example["questions"]
        self.assertEqual(question["state"], "completed")
        edit = self.client.patch("/live/v2/questions/" + question["id"], headers=self.headers,
                                 json={"title": "改题", "expected_version": question["version"]})
        self.assertEqual(edit.status_code, 409)
        self.assertFalse(self.wb.meeting_ask._meeting_allowed(example["meeting"], self.grant["model_recipient"]))
        self.wb.control(self.owner, self.mid, "end")
        self.assertIsNone(self.wb.summary_work(self.agent))
        self.assertIsNone(self.wb.claim_audit_work(self.agent))
        self.transport.assert_not_called()
