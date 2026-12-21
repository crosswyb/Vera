"""A38 regressions with real SQLite speaker and audit source readers."""
import unittest
from unittest.mock import patch

from live.claim_audit import CLAIM_AUDIT_RECORD, hydrate_claim_audit_document
from live.speaker_audit_binding import AuditBindingRequest, BINDING, SpeakerAuditBinding, remove_meeting_audit_bindings
from live.store import LiveError
from tests import test_speaker_confirmed_evidence as harness


class SpeakerAuditBindingTest(unittest.TestCase):
    def setUp(self):
        self.links = harness.ConfirmedSpeakerEvidenceTest("test_same_name_is_ambiguous_before_content_filter_and_never_links_by_text")
        self.addCleanup(self.links.doCleanups)
        self.links.setUp()
        self.wb = self.links.wb
        self.qa = self.links.qa
        self.helper = SpeakerAuditBinding(self.links.evidence)
        self.owner = self.wb.store.authenticate(self.qa.owner["Authorization"].removeprefix("Bearer "))
        self.mid = self.qa.mid
        self.refs, _, _ = self.qa._archived_named_fixture()
        self.person = self.links.link(self.refs[0])["person_id"]
        self.other = self.links.link(self.refs[2])["person_id"]
        self.seed()

    def seed(self):
        with self.wb.store.transaction() as db:
            meeting = self.wb.store._get(db, "wb_meeting", self.mid)
            meeting["claim_audit"] = {"state": "completed", "generation": 7, "doc_generation": 7}
            self.wb.store._put(db, "wb_meeting", self.mid, meeting)
            self.doc = {"generation": 7, "items": [
                {"id": "risk-a", "tier": "P0", "route": "internal", "title": "事实需要独立核对",
                 "source_refs": self.refs[:1], "disposition": "open"},
                {"id": "risk-b", "tier": "P1", "route": "clarify", "title": "与人物无关的待核对事项",
                 "source_refs": self.refs[2:3], "disposition": "open"},
            ]}
            self.wb.store._put(db, CLAIM_AUDIT_RECORD, self.mid, self.doc)

    def request(self, ref, **changes):
        return AuditBindingRequest.model_validate({"reference": ref, "expected_generation": 7,
              "expected_authorization_version": 1, "expected_attribution_version": 1,
              "expected_link_version": 1, "expected_binding_version": 0, "confirmed": True, **changes})

    def projection(self, actor=None):
        with self.wb.store.read_transaction() as db:
            meeting = self.wb.store._get(db, "wb_meeting", self.mid)
            doc = self.wb.store._get(db, CLAIM_AUDIT_RECORD, self.mid)
            plain = hydrate_claim_audit_document(self.wb, db, meeting, doc)
            projected = self.helper.overlay(db, actor or self.owner, meeting, doc, plain)
            return plain, projected

    def guard(self, action, item=0):
        with self.wb.store.read_transaction() as db:
            meeting = self.wb.store._get(db, "wb_meeting", self.mid)
            doc = self.wb.store._get(db, CLAIM_AUDIT_RECORD, self.mid)
            return self.helper.guard_action(db, self.owner, meeting, doc, doc["items"][item], action)

    def test_only_existing_card_quote_can_be_linked_and_ordinary_document_is_unchanged(self):
        before, _ = self.projection()
        with self.assertRaises(LiveError):
            self.helper.bind(self.owner, self.mid, "risk-a", self.request(self.refs[2]))
        with self.assertRaises(LiveError):
            self.helper.bind(self.owner, self.mid, "risk-a", self.request(self.refs[0], expected_generation=6))
        self.assertEqual(self.helper.bind(self.owner, self.mid, "risk-a", self.request(self.refs[0])),
                         {"state": "bound_locally", "binding_version": 1})
        plain, projected = self.projection()
        self.assertEqual(plain, before)
        self.assertEqual(projected["items"][1], before["items"][1])
        annotation = projected["items"][0]["local_speaker_evidence"]
        self.assertEqual(annotation, {"state": "confirmed_source", "reference": self.refs[0],
                                      "display_name": "合成人 <同名>", "binding_version": 1})
        self.assertNotIn("person_id", str(projected))
        member = self.wb.store.authenticate(self.qa.member["Authorization"].removeprefix("Bearer "))
        self.assertEqual(self.projection(member)[0], self.projection(member)[1])
        self.guard("ack")
        with self.assertRaises(LiveError):
            self.guard("promote")
        self.guard("promote", item=1)

    def test_rename_only_visible_local_quote_keeps_valid_then_reassignment_requires_fresh_review(self):
        self.helper.bind(self.owner, self.mid, "risk-a", self.request(self.refs[0]))
        self.qa.apply(self.qa.preview(self.refs[:1], label="合成人 新显示名"), "audit-rename-local-0001")
        _, renamed = self.projection()
        self.assertEqual(renamed["items"][0]["local_speaker_evidence"]["display_name"], "合成人 新显示名")
        self.guard("ack")
        self.links.link(self.refs[0], person_id=self.other, attr=2, previous=1)
        _, stale = self.projection()
        self.assertEqual(stale["items"][0]["local_speaker_evidence"],
                         {"state": "needs_review", "binding_version": 1})
        with self.assertRaises(LiveError):
            self.guard("dismiss")
        self.guard("ack", item=1)
        with self.assertRaises(LiveError):
            self.helper.bind(self.owner, self.mid, "risk-a", self.request(self.refs[0]))
        self.helper.bind(self.owner, self.mid, "risk-a", self.request(self.refs[0],
            expected_attribution_version=2, expected_link_version=2, expected_binding_version=1))
        _, refreshed = self.projection()
        self.assertEqual(refreshed["items"][0]["local_speaker_evidence"]["state"], "confirmed_source")

    def test_transcript_change_and_revocation_do_not_touch_unrelated_card_or_leak_previous_name(self):
        self.helper.bind(self.owner, self.mid, "risk-a", self.request(self.refs[0]))
        with self.wb.store.transaction() as db:
            raw_id = self.mid + ":" + self.refs[0]["segment_id"]
            row = self.wb.store._get(db, "wb_segment", raw_id)
            row["revision"] += 1
            self.wb.store._put(db, "wb_segment", raw_id, row)
        _, data = self.projection()
        self.assertEqual(data["items"][0]["local_speaker_evidence"]["state"], "needs_review")
        self.assertNotIn("local_speaker_evidence", data["items"][1])
        self.qa.enable(expected=1, enabled=False)
        _, data = self.projection()
        self.assertNotIn("display_name", data["items"][0]["local_speaker_evidence"])
        with self.wb.store.transaction() as db:
            meeting = self.wb.store._get(db, "wb_meeting", self.mid)
            remove_meeting_audit_bindings(db, self.mid, meeting["project_id"])
            self.assertEqual(self.wb.store._all(db, BINDING), [])

    def test_new_audit_generation_does_not_inherit_private_binding_on_reused_item_id(self):
        self.helper.bind(self.owner, self.mid, "risk-a", self.request(self.refs[0]))
        with self.wb.store.transaction() as db:
            meeting = self.wb.store._get(db, "wb_meeting", self.mid)
            meeting["claim_audit"].update(generation=8, doc_generation=8)
            self.wb.store._put(db, "wb_meeting", self.mid, meeting)
            self.doc["generation"] = 8
            self.wb.store._put(db, CLAIM_AUDIT_RECORD, self.mid, self.doc)
        anonymous, view = self.projection()
        self.assertEqual(view, anonymous)
        self.guard("promote")
        with self.assertRaises(LiveError):
            self.helper.bind(self.owner, self.mid, "risk-a", self.request(self.refs[0]))
        self.assertEqual(self.helper.bind(self.owner, self.mid, "risk-a",
            self.request(self.refs[0], expected_generation=8))["binding_version"], 1)

    def test_real_card_read_rebind_action_and_clipboard_redaction_contract(self):
        base = self.qa.base + "/claim-audit"
        path = base + "/items/risk-a"
        second = base + "/items/risk-b"
        notice = path + "/speaker-binding"
        neutral = self.qa.call(base)
        self.assertNotIn("local_speaker_evidence", neutral["items"][0])
        picked = self.qa.call(notice)["candidates"][0]
        self.assertEqual(picked["reference"], self.refs[0])
        self.qa.call(notice, headers=self.qa.member, status=404)
        self.qa.call(notice, self.request(self.refs[0]).model_dump())
        public = self.qa.call(base)
        self.assertEqual(public["items"][0]["local_speaker_evidence"],
                         {"state":"bound_locally","binding_version":1})
        self.assertNotIn("display_name", str(public))
        self.assertNotIn("person_id", str(public))
        before = public["items"][1]
        self.assertEqual(self.qa.call(notice)["binding"]["display_name"], "合成人 <同名>")
        self.qa.call(path + "/action", {"action":"ack","expected_generation":7}, status=409)
        self.qa.call(path + "/action", {"action":"ack","expected_generation":7,"expected_speaker_binding_version":1})
        self.qa.apply(self.qa.preview(self.refs[:1], label="仅更新显示称呼"), "risk-http-rename-0001")
        self.assertEqual(self.qa.call(notice)["binding"]["display_name"], "仅更新显示称呼")
        self.links.link(self.refs[0], person_id=self.other, attr=2, previous=1)
        local = self.qa.call(notice)
        self.assertEqual(local["binding"], {"state":"needs_review","binding_version":1})
        self.assertNotIn("display_name", local["binding"])
        self.assertEqual(before, self.qa.call(base)["items"][1])
        with patch.object(self.wb, "_new_question", side_effect=AssertionError("no new external risk action")) as new:
            self.qa.call(path + "/promote", {"title":"不应发送","expected_generation":7}, status=409)
            self.qa.call(path + "/action", {"action":"dismiss","expected_generation":7,
                                           "expected_speaker_binding_version":1}, status=409)
            self.assertFalse(new.called)
        self.qa.call(second + "/action", {"action":"ack","expected_generation":7})
        # Closing the feature is not authorization to send a previously bound card.
        with patch.object(self.wb, "speaker_audit_binding", None):
            self.qa.call(path + "/promote", {"title":"不应发送","expected_generation":7}, status=409)
            self.assertEqual(self.qa.call(base)["items"][0]["local_speaker_evidence"]["state"], "needs_review")

    def test_queueing_a_replacement_retires_current_private_binding_even_if_run_fails(self):
        base = self.qa.base + "/claim-audit/items/risk-a"
        self.qa.call(base + "/speaker-binding", self.request(self.refs[0]).model_dump())
        with self.wb.store.transaction() as db:
            meeting = self.wb.store._get(db, "wb_meeting", self.mid)
            self.wb._queue_claim_audit(db, meeting, "fake-new-audit-input", owner=self.owner["id"])
            # Exercise a normal failure path where the old ordinary risk card
            # remains viewable; its entity and raw quote are not removed.
            meeting["claim_audit"]["state"] = "failed"
            self.wb._save(db, meeting)
        self.assertEqual(self.qa.call(base + "/speaker-binding")["binding"],
                         {"state":"needs_review","binding_version":2})
        self.qa.call(base + "/action", {"action":"dismiss","expected_generation":7,
                                        "expected_speaker_binding_version":1}, status=409)
        self.assertNotIn("display_name", str(self.qa.call(self.qa.base + "/claim-audit")))
