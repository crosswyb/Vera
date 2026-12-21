"""Synthetic app+SQLite checks. Uses the real native attribution/report routes."""
from pathlib import Path
import time
import unittest
from unittest.mock import patch

from live.speaker_attribution import register_speaker_attribution
from live.speaker_confirmed_evidence import (
    HISTORY, LINK, PERSON, register_speaker_confirmed_evidence, remove_meeting_confirmed_evidence,
)
from live_api import create_app
from tests import test_speaker_attribution as harness


def _with_evidence(app, wb, body):
    # Register the prospective production integration hook in the real Flask
    # setup rather than mocking permissions, source lookup or labels.
    register_speaker_attribution(app, wb, body)
    speaker = app.extensions.get("speaker_attribution_synthetic")
    if speaker and "speaker_confirmed_evidence_synthetic" not in app.extensions:
        register_speaker_confirmed_evidence(app, speaker, body)


class ConfirmedSpeakerEvidenceTest(unittest.TestCase):
    def setUp(self):
        self.qa = harness.AttributionTest("test_named_reading_opt_in_is_independent_and_respects_confirmed_boundaries")
        self.addCleanup(self.qa.doCleanups)
        with patch("live.workbench_api.register_speaker_attribution", side_effect=_with_evidence):
            self.qa.setUp()
        self.wb = self.qa.wb
        self.evidence = self.qa.app.extensions["speaker_confirmed_evidence_synthetic"]

    def endpoint(self, action, payload, *, mid=None, status=200, headers=None):
        route = f"/live/v2/meetings/{mid or self.qa.mid}/speaker-evidence/{action}"
        return self.qa.call(route, payload, status=status, headers=headers)

    def meeting(self, title, *, enable=True):
        self.qa.mid = self.qa.call("/live/v2/meetings", {"title": title, "data_scope": "synthetic",
                                                       "permissions": {}}, status=201)["id"]
        self.qa.base = "/live/v2/meetings/" + self.qa.mid
        self.qa.route = self.qa.base + "/speaker-attribution/"
        self.qa.internal = "/internal" + self.qa.route
        if enable:
            self.qa.enable()
        return self.qa.mid

    def record_roles(self):
        self.qa.enable()
        self.qa.start()
        lease = self.qa.session()["lease"]
        sentences = ["我月底交方案。", "请李三月底交方案。", "张总说他负责。", "这个我来。", "这句多人重叠。"]
        refs = [self.qa.event(start=i*1000, end=(i+1)*1000, sid="ref"+str(i), seq=i+1, text=sentence)[0]
                for i, sentence in enumerate(sentences)]
        self.qa.window(lease, end=5000,
                       ranges=[{"quality": "speech", "anonymous_group": "g1", "start_ms": 0, "end_ms": 4000},
                               {"quality": "overlap", "start_ms": 4000, "end_ms": 5000}])
        self.qa.apply(self.qa.preview(refs[:3], label="合成张总"), "confirmed-role-001")
        return refs

    def link(self, ref, *, person_id=None, attr=1, previous=0, classification="quote_only", status=200, **fields):
        payload = {"reference": ref, "expected_attribution_version": attr, "expected_link_version": previous, "expected_authorization_version": 1,
                   "classification": classification, "confirmed": True, **fields}
        payload.update({"person_id": person_id} if person_id else {"create_person": True})
        return self.endpoint("link", payload, status=status)

    def permission(self, mid, pid, *, enable=True, version=0, expiry=None, status=200, refs=None):
        if enable and refs is None:
            quotes = self.endpoint("lookup", {"person_id": pid}, mid=mid)["quotes"]
            refs = [{**quote["reference"], **{"expected_" + key: quote[key] for key in (
                "authorization_version", "attribution_version", "link_version")}} for quote in quotes]
        return self.endpoint("history-permission", {"person_id": pid, "enabled": enable, "expected_version": version,
                             "confirmed": True, "expires_at": (expiry or int(time.time())+300) if enable else 0, "refs": refs or []},
                             mid=mid, status=status)

    @staticmethod
    def selection(ref, attr=1, link=1):
        return {**ref, "expected_attribution_version": attr, "expected_link_version": link,
                "expected_authorization_version": 1}

    def test_explicit_attribution_preserves_verbatim_and_distinguishes_mention_delegation_relay(self):
        refs = self.record_roles()
        pid = self.link(refs[0], classification="first_person_commitment")["person_id"]
        self.link(refs[1], person_id=pid, classification="delegation")
        self.link(refs[2], person_id=pid, classification="reported_speech")
        with patch("socket.socket.connect", side_effect=AssertionError("evidence must stay local")) as connect:
            output = self.endpoint("lookup", {"person_id": pid})
            self.assertFalse(connect.called)
        quotes = output["quotes"]
        self.assertEqual([row["quote"] for row in quotes], ["我月底交方案。", "请李三月底交方案。", "张总说他负责。"])
        self.assertEqual([row["classification"] for row in quotes], [
            "first_person_commitment", "delegation", "reported_speech"])
        self.assertTrue(all("due_date" not in row and "assignee" not in row for row in quotes))
        self.assertEqual(self.endpoint("lookup", {"exact_name": "李三"})["state"], "no_evidence")
        self.assertEqual(self.endpoint("lookup", {"person_id": pid, "contains": "张总说"})["quotes"][0]["quote"], "张总说他负责。")
        self.link(refs[3], status=409)  # unconfirmed even with valid single voice
        self.link(refs[4], status=409)  # overlap
        self.endpoint("lookup", {"person_id": pid, "question": "可否转发原文？"}, status=400)

    def test_same_name_is_ambiguous_before_content_filter_and_never_links_by_text(self):
        refs, _, _ = self.qa._archived_named_fixture()
        left = self.link(refs[0])["person_id"]
        right = self.link(refs[2])["person_id"]
        self.assertNotEqual(left, right)
        out = self.endpoint("lookup", {"exact_name": "合成人 <同名>", "contains": "周五"})
        self.assertEqual(out["state"], "choose_person")
        self.assertEqual({row["person_id"] for row in out["choices"]}, {left, right})
        self.assertTrue(all("quote" not in row and "meeting_title" not in row for row in out["choices"]))
        got = self.endpoint("lookup", {"person_id": right})["quotes"]
        self.assertEqual([row["quote"] for row in got], ["我来交。"])

    def test_history_is_explicit_per_person_and_per_version_with_no_hidden_title_or_quote(self):
        refs, _, _ = self.qa._archived_named_fixture()
        historical = self.qa.mid
        left = self.link(refs[0])["person_id"]
        right = self.link(refs[2])["person_id"]
        self.meeting("当前合成会")
        # Existing speaker profile and/or meeting access is not historical permission.
        target = {"exact_name": "合成人 <同名>", "history_meeting_ids": [historical, "unknown-meeting"]}
        unavailable = self.endpoint("lookup", target)
        self.assertEqual(unavailable, {"state": "no_evidence", "message": "未找到可用的已确认发言"})
        self.assertNotIn(historical, str(unavailable))
        self.permission(historical, left)
        self.assertEqual(self.endpoint("lookup", target)["quotes"][0]["person_id"], left)
        self.assertEqual(self.endpoint("lookup", {"person_id": right, "history_meeting_ids": [historical]}), unavailable)
        self.permission(historical, left, enable=False, version=1)
        self.assertEqual(self.endpoint("lookup", target), unavailable)
        self.wb.boot_id += "-simulated-restart"
        self.assertEqual(self.endpoint("lookup", target), unavailable)
        self.permission(historical, left, version=0, status=409)
        self.permission(historical, left, version=2)
        self.assertEqual(self.endpoint("lookup", target)["state"], "confirmed_quotes")
        self.wb.boot_id += "-normal-restart"
        self.assertEqual(self.endpoint("lookup", target)["state"], "confirmed_quotes")

    def test_enrolled_voice_profile_and_ordinary_member_cannot_read_history(self):
        refs, _, _ = self.qa._archived_named_fixture()
        historical = self.qa.mid
        current = self.qa.view(refs[0])
        enrollment = {"entries": [{"meeting_id": historical, "reference": refs[0], "selected": True,
                      "expected_authorization_version": current["authorization_version"],
                      "expected_attribution_version": current["items"][0]["attribution_version"],
                      "consent": {"purposes": ["enroll"], "proof_ref": "local-SyntheticConsent2026",
                                  "expires_at": int(time.time())+300}}]}
        profile_id = self.qa.call("/live/v2/speaker-profiles/enroll", enrollment)["results"][0]["profile_id"]
        person = self.link(refs[0], profile_id=profile_id)["person_id"]
        self.assertNotEqual(person, profile_id)
        self.meeting("合成提问")
        lookup = {"person_id": person, "history_meeting_ids": [historical]}
        self.assertEqual(self.endpoint("lookup", lookup)["state"], "no_evidence")
        self.permission(historical, person)
        for denied in [self.qa.member, self.qa.agent]:
            self.endpoint("lookup", lookup, headers=denied, status=404)
        foreign = {"Authorization": "Bearer " + self.wb.store.seed(synthetic=True)["members"][0]["token"]}
        self.endpoint("lookup", lookup, headers=foreign, status=404)
        path = self.qa.base + "/speaker-evidence/lookup"
        remote = self.qa.client.post(path, json=lookup, headers=self.qa.owner,
                                     environ_overrides={"REMOTE_ADDR": "192.0.2.4"})
        self.assertEqual(remote.status_code, 404)
        response = self.qa.client.post(path, json=lookup, headers=self.qa.owner)
        self.assertEqual(response.headers["Cache-Control"], "no-store")
        self.assertEqual(response.get_json()["state"], "confirmed_quotes")

    def test_current_link_and_minutes_versions_reject_delayed_relabel_text_edit_unlink_and_forget(self):
        refs, _, anonymous = self.qa._archived_named_fixture()
        self.link(refs[0], expected_authorization_version=2, status=409)
        p0 = self.link(refs[0])["person_id"]
        p2 = self.link(refs[2])["person_id"]
        claim = {"include_confirmed_quotes": True, "refs": [self.selection(refs[0]), self.selection(refs[2])]}
        before = self.qa.call(self.qa.base + "/transcript")
        anonymous_bytes = anonymous.read_bytes()
        public_summary_before = self.qa.call(self.qa.base + "/snapshot")["meeting"].get("summary")
        result = self.endpoint("minutes", claim)
        self.assertEqual([row["person_id"] for row in result["quotes"]], [p0, p2])
        self.assertEqual(result["state"], "local_named_quote_appendix")
        self.endpoint("minutes", {**claim, "include_confirmed_quotes": False}, status=400)
        self.qa.apply(self.qa.preview(refs[:1], label="合成人 新称呼"), "rename-label-test-01")
        self.endpoint("minutes", claim, status=409)
        refreshed = self.endpoint("lookup", {"person_id": p0})["quotes"][0]
        self.assertEqual((refreshed["person_id"], refreshed["link_version"], refreshed["display_name"]),
                         (p0, 1, "合成人 新称呼"))
        self.link(refs[0], attr=2, person_id=p0, previous=1)
        self.endpoint("minutes", claim, status=409)  # old refs even when a future association is valid
        self.assertEqual(self.endpoint("minutes", {**claim, "refs": [self.selection(refs[0], 2, 2)]})
                         ["quotes"][0]["display_name"], "合成人 新称呼")
        self.assertEqual(self.qa.call(self.qa.base + "/transcript"), before)
        self.assertEqual(self.qa.call(self.qa.base + "/snapshot")["meeting"].get("summary"), public_summary_before)
        self.assertEqual(self.qa.call(self.qa.base+"/transcript-reading")["filename"], anonymous.name)
        self.assertEqual(anonymous.read_bytes(), anonymous_bytes)
        self.endpoint("unlink", {"segment_id": refs[0]["segment_id"], "expected_link_version": 2, "confirmed": True})
        self.link(refs[0], attr=2, previous=2, person_id=p0, status=409)
        self.assertEqual(self.endpoint("lookup", {"person_id": p0})["state"], "no_evidence")
        # A change in plaintext without a new revision is also rejected.
        with self.wb.store.transaction() as db:
            key = self.qa.mid + ":" + refs[2]["segment_id"]
            raw = self.wb.store._get(db, "wb_segment", key)
            raw["text"] = "被更换的合成文本"
            self.wb.store._put(db, "wb_segment", key, raw)
        self.assertEqual(self.endpoint("lookup", {"person_id": p2})["state"], "no_evidence")
        self.qa.call("/live/v2/speaker-evidence/people/" + p2 + "/forget",
                     {"expected_version": 1, "confirmed": True})
        with self.wb.store.read_transaction() as db:
            tombstone = self.wb.store._get(db, LINK, key)
            self.assertNotIn("person_id", tombstone)
            self.assertEqual(self.wb.store._get(db, PERSON, p2)["state"], "removed")
        self.wb.boot_id += "-restart"
        self.endpoint("minutes", claim, status=409)

    def test_history_does_not_inherit_new_links_or_reopen_after_expiry_and_delete_fence(self):
        refs, _, _ = self.qa._archived_named_fixture()
        earlier = self.qa.mid
        pid = self.link(refs[0])["person_id"]
        expiry = int(time.time()) + 5
        self.permission(earlier, pid, expiry=expiry)
        self.link(refs[1], person_id=pid)
        self.meeting("新合成会")
        lookup = {"person_id": pid, "history_meeting_ids": [earlier]}
        self.assertEqual(len(self.endpoint("lookup", lookup)["quotes"]), 1)
        self.evidence.now = lambda: expiry
        self.assertEqual(self.endpoint("lookup", lookup)["state"], "no_evidence")
        self.permission(earlier, pid, version=1, refs=[self.selection(refs[0], link=2)], status=409)
        self.permission(earlier, pid, version=1, refs=[self.selection(refs[1])])
        self.assertEqual([r["reference"] for r in self.endpoint("lookup", lookup)["quotes"]], [refs[1]])
        with self.wb.store.transaction() as db:
            meeting = self.wb.store._get(db, "wb_meeting", earlier)
            meeting["state"] = "delete_failed"
            self.wb.store._put(db, "wb_meeting", earlier, meeting)
        self.assertEqual(self.endpoint("lookup", lookup)["state"], "no_evidence")
        with self.wb.store.transaction() as db:
            remove_meeting_confirmed_evidence(db, earlier, meeting["project_id"])
            self.assertEqual(db.execute("SELECT COUNT(*) FROM records WHERE kind IN (?, ?)", (LINK, HISTORY))
                             .fetchone()[0], 0)

    def test_same_group_and_same_name_need_current_person_before_grouping_and_reassign_retires(self):
        refs, named_route, anonymous = self.qa._archived_named_fixture()
        plain = anonymous.read_bytes()
        left = self.link(refs[0])["person_id"]
        other = self.link(refs[1])["person_id"]
        self.assertNotEqual(left, other)
        active = self.qa.call(named_route, {"expected_authorization_version": 1})
        path = self.wb.speaker_named_reading.path / active["filename"]
        old = path.read_text()
        self.assertEqual(old.count("合成人 &lt;同名&gt;"), 3)
        self.assertNotIn(left, old)
        self.assertNotIn(other, old)
        self.link(refs[0], person_id=other, previous=1)
        self.assertFalse(path.exists())
        self.assertFalse(self.qa.call(named_route)["ready"])
        self.qa.call(named_route + "/read", {"expected_authorization_version": 1,
                                            "filename": active["filename"]}, status=409)
        new = self.qa.call(named_route, {"expected_authorization_version": 1})
        updated = (path.parent / new["filename"]).read_text()
        self.assertEqual(updated.count("合成人 &lt;同名&gt;"), 2)
        self.assertEqual(updated.count('id="original-'), old.count('id="original-'))
        self.assertEqual(anonymous.read_bytes(), plain)

    def test_long_meeting_keeps_order_and_paging_after_120_consecutive_links(self):
        self.qa.enable()
        self.qa.start()
        lease = self.qa.session()["lease"]
        # IDs run backward relative to the capture, so internal id batches
        # cannot accidentally look like proper user-facing transcript order.
        refs = [self.qa.event(sid=f"long{127-i:03}", seq=i+1, start=i*1000, end=(i+1)*1000,
                              text=f"合成发言{1000+i}，逐字不能省略。")[0] for i in range(127)]
        for part, (start, end) in enumerate(((0, 55000), (55000, 110000), (110000, 127000)), 1):
            self.qa.window(lease, n=part, start=start, end=end)
        self.qa.apply(self.qa.preview(refs[:120], label="跨页的同名"), "long-first-label-001")
        self.qa.apply(self.qa.preview(refs[120:], label="跨页的同名"), "long-next-label-0001")
        self.assertEqual([row["state"] for row in self.qa.view(*refs[119:124])["items"]], ["confirmed"]*5)
        pid = self.link(refs[0])["person_id"]
        for ref in refs[1:125]:
            self.link(ref, person_id=pid)
        second = self.link(refs[125])["person_id"]
        ambiguous = self.endpoint("lookup", {"exact_name": "跨页的同名", "contains": "1000"})
        # Even where only one person's quote contains the term, the other
        # distinct person in the later page must be considered before filter.
        self.assertEqual(ambiguous["state"], "choose_person")
        self.assertEqual({r["person_id"] for r in ambiguous["choices"]}, {pid, second})
        filter_ = {"person_id": pid}
        page = self.endpoint("lookup", filter_)
        self.assertEqual([r["reference"] for r in page["quotes"]], refs[:120])
        self.assertTrue(page["next_cursor"])
        self.assertIn("仅显示本页", page["note"])
        page2_req = {**filter_, "cursor": page["next_cursor"]}
        page2 = self.endpoint("lookup", page2_req)
        self.assertEqual([r["reference"] for r in page2["quotes"]], refs[120:125])
        self.assertIsNone(page2["next_cursor"])
        self.assertEqual(page2["quotes"][-1]["quote"], "合成发言1124，逐字不能省略。")
        self.endpoint("lookup", page2_req, headers=self.qa.member, status=404)
        self.endpoint("lookup", {"person_id": second, "cursor": page["next_cursor"]}, status=409)
        self.endpoint("unlink", {"segment_id": refs[0]["segment_id"], "expected_link_version": 1, "confirmed": True})
        self.endpoint("lookup", page2_req, status=409)
        self.link(refs[126], person_id=pid)
        latest = self.endpoint("lookup", filter_)
        self.assertEqual([r["reference"] for r in latest["quotes"]], refs[1:121])
        self.endpoint("lookup", page2_req, status=409)
        foreign_meeting = self.meeting("不属于这次查询的合成会")
        self.endpoint("lookup", page2_req, mid=foreign_meeting, status=409)
        self.assertEqual(self.endpoint("lookup", filter_)["state"], "no_evidence")

    def test_default_app_does_not_register_speaker_evidence(self):
        state = Path(self.wb.store.path)
        with patch("live.workbench_api.register_speaker_attribution", side_effect=_with_evidence):
            app = create_app(state.parent / "ordinary.sqlite", {"WORKBENCH_SPEAKER_ATTRIBUTION_TEST": True})
        self.addCleanup(app.extensions["workbench"].store.close)
        self.assertNotIn("speaker_confirmed_evidence_synthetic", app.extensions)
        self.assertFalse(any("speaker-evidence" in rule.rule for rule in app.url_map.iter_rules()))
