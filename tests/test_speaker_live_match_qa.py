"""Real active-meeting Flask/SQLite auth and scope, not acoustic accuracy.

The native outcome is a fixed receipt fixture here. AAC is used ONLY for
independently authorized enrolled A; B never ends/archives before matching.
"""
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import patch

from tests import test_speaker_attribution as attribution
from tests import test_speaker_match_qa as archive
from tests import test_speaker_profiles as profiles


@unittest.skipUnless(Path("/usr/bin/afconvert").is_file(), "local macOS Core Audio for the synthetic gallery")
class LiveSpeakerMatchQAIntegrationTest(unittest.TestCase):
    def setUp(self):
        self.profile = profiles.SpeakerProfilesTest("test_real_archive_track_receipt_binds_selected_segment_and_is_host_only")
        self.addCleanup(self.profile.doCleanups)
        create = attribution.create_app
        with patch.object(attribution, "create_app", side_effect=lambda path, cfg: create(
                 path, {**cfg, "WORKBENCH_SPEAKER_MATCH_QA_TEST": True, "WORKBENCH_SPEAKER_LIVE_MATCH_QA_TEST": True})):
            self.profile.setUp()
        self.qa = self.profile.qa
        self.wb = self.qa.wb
        self.earlier = self.qa.mid
        self.later = self.profile.fresh()
        archive.ArchivedSpeakerMatchQATest.switch(self, self.earlier)
        self.qa.enable()

    def prepare(self, *, purposes="match"):
        ref = archive.ArchivedSpeakerMatchQATest.record(self, label=True)
        self.switch(self.later)
        self.assertEqual(self.permit()["state"], "live_match")
        self.switch(self.earlier)
        self.assertEqual(self.owner("targets")["targets"][0]["meeting_id"], self.later)
        scope = {"proof_ref": "local-SyntheticLiveConsent26", "purposes": ["enroll", purposes],
                 "match_meetings": [self.later], "expires_at": int(time.time())+540}
        sample = self.profile.enroll(self.profile.entry(ref, selected=True, environment="room", consent=scope))["results"][0]
        self.assertEqual(sample["state"], "waiting_vault")
        self.profile.finish(sample)
        self.switch(self.later)
        return sample

    def switch(self, mid):
        archive.ArchivedSpeakerMatchQATest.switch(self, mid)

    def owner(self, action, body=None, *, status=200, headers=None):
        return self.qa.call(self.qa.base+"/speaker-live-match/"+action, body, status=status, headers=headers)

    def host(self, action, body, *, status=200, headers=None):
        return self.qa.call("/internal"+self.qa.base+"/speaker-live-match/"+action, body,
                           headers=self.profile.vault_headers if headers is None else headers, status=status)

    def permit(self, *, status=200):
        return self.owner("permission", {"expected_version": 0, "mode": "live_match", "source": "microphone",
                                         "confirmed_live": True, "expires_at": int(time.time())+300}, status=status)

    def claim(self, *, first=32000, epoch="track", status=200, headers=None):
        return self.host("claim", {**self.qa.scope(epoch=epoch), "first_frame": first, "frame_count": 64000,
                                    "sample_rate": 16000}, status=status, headers=headers)

    def complete(self, claim, ref=None, candidate=None, *, status=200):
        return self.host("complete", {"task_id": claim["task_id"], "lease": claim["lease"],
            "first_frame": claim["first_frame"], "last_frame": claim["last_frame"],
            "reference": ref, "profile_id": candidate, "state": "suggested" if candidate else "unknown"}, status=status)

    def start(self, *, epoch="track"):
        self.qa.start(epoch=epoch)
        return self.qa.session(self.qa.scope(epoch=epoch))["lease"]

    def marked_turn(self, lease, *, start=2000, n=1, sid="live-test-anchor", overlap=False):
        ref, _ = self.qa.event(start=start, end=start+4000, seq=n, sid=sid,
                               text="数字合成时间锚点，不是转写的真人语音。")
        intervals = [{"quality": "overlap" if overlap else "speech", "start_ms": start, "end_ms": start+4000}]
        if not overlap:
            intervals[0]["anonymous_group"] = "g4"
        self.qa.window(lease, n=n, start=start, end=start+4000, ranges=intervals)
        return ref

    def test_same_live_turn_may_get_a_local_suggestion_without_changing_the_transcript(self):
        sample = self.prepare()
        lease = self.start()
        early, _ = self.qa.event(sid="early", start=0, end=1000, seq=1)
        self.qa.window(lease, n=1, start=0, end=1000)
        self.claim(first=0, status=409)
        self.claim(first=16000, status=409)
        self.claim(headers=self.qa.agent, status=404)
        issued = self.claim()
        self.assertEqual(issued["capture_epoch"], "track")
        self.assertEqual(issued["templates"][0]["profile_id"], sample["profile_id"])
        self.assertNotIn(self.earlier, str(issued))
        self.assertNotIn("embedding", str(issued))
        self.host("current", {"task_id": issued["task_id"], "lease": issued["lease"]})
        ref = self.marked_turn(lease, n=2)
        before = self.qa.call(self.qa.base+"/transcript")
        self.complete(issued, early, sample["profile_id"], status=409)
        self.complete(issued, ref, sample["profile_id"])
        view = self.owner("status")
        self.assertEqual(view["reference"], ref)
        self.assertEqual(view["display_name"], "合成甲")
        self.assertNotIn(sample["profile_id"], str(view))
        self.assertEqual(self.qa.view(ref)["items"][0]["state"], "anonymous")
        self.assertEqual(self.qa.call(self.qa.base+"/transcript"), before)
        self.assertEqual(self.owner("decide", {"task_id": view["task_id"], "decision_version": view["decision_version"],
                                               "action": "confirm"}), {"state": "accepted"})
        self.assertEqual(self.qa.view(ref)["items"][0]["state"], "confirmed")
        self.assertEqual(self.qa.view(early)["items"][0]["state"], "anonymous")
        self.assertEqual(self.owner("status"), {"state": "accepted", "use_version": view["use_version"]})
        with patch.object(self.wb.speaker_live_match_qa, "now", return_value=issued["authorization_expires_at"]):
            self.assertEqual(self.owner("status"), {"state": "accepted", "use_version": view["use_version"]})

    def test_expired_review_hides_the_candidate_without_claiming_a_negative_match(self):
        sample = self.prepare()
        lease = self.start()
        issued = self.claim()
        ref = self.marked_turn(lease)
        self.complete(issued, ref, sample["profile_id"])
        view = self.owner("status")
        self.assertEqual(view["state"], "suggested")
        with patch.object(self.wb.speaker_live_match_qa, "now", return_value=issued["authorization_expires_at"]):
            self.assertEqual(self.owner("status"), {"state": "expired", "use_version": view["use_version"]})
        self.assertEqual(self.qa.view(ref)["items"][0]["state"], "anonymous")

    def test_revoked_profile_marks_live_suggestion_stale_instead_of_acoustic_unknown(self):
        sample = self.prepare()
        lease = self.start()
        issued = self.claim()
        ref = self.marked_turn(lease)
        self.complete(issued, ref, sample["profile_id"])
        view = self.owner("status")
        self.assertEqual(view["state"], "suggested")
        self.profile.qa.call("/live/v2/speaker-profiles/samples/" + sample["sample_id"] + "/remove",
                             {"expected_sample_version": sample["sample_version"]})
        self.assertEqual(self.owner("status"), {"state": "stale", "use_version": view["use_version"]})

    def test_live_rejection_survives_later_source_windows_and_revocation_fences_late_completion(self):
        sample = self.prepare()
        lease = self.start()
        first = self.claim()
        current = self.marked_turn(lease)
        self.complete(first, current, sample["profile_id"])
        view = self.owner("status")
        self.owner("decide", {"task_id": view["task_id"], "decision_version": view["decision_version"], "action": "reject"})
        self.claim(first=32000, status=409)
        second = self.claim(first=128000)
        new_ref = self.marked_turn(lease, start=8000, n=2, sid="different-scope-group-window")
        self.assertEqual(self.complete(second, new_ref, sample["profile_id"])["state"], "unknown")
        third = self.claim(first=224000)
        self.owner("permission", {"expected_version": 1, "mode": "off"})
        self.host("current", {"task_id": third["task_id"], "lease": third["lease"]}, status=404)
        self.complete(third, status=404)
        self.assertEqual(self.owner("status")["state"], "off")
        self.assertEqual(self.qa.view(current)["items"][0]["state"], "anonymous")
        self.owner("permission", {"expected_version": 2, "mode": "live_match", "source": "microphone",
                                  "confirmed_live": True, "expires_at": int(time.time())+30}, status=409)

    def test_archive_only_a_meeting_only_b_and_replaced_capture_never_create_fresh_matches(self):
        sample = self.prepare(purposes="match_archived")
        self.start()
        candidate = self.claim()
        self.assertEqual(candidate["templates"], [])
        self.complete(candidate)
        self.qa.call(self.qa.base+"/capture/finish", {"capture_epoch": "track", "saved": True, "no_audio": True},
                     headers=self.qa.speech)
        self.start(epoch="another")
        self.claim(epoch="another", status=404)
        self.host("current", {"task_id": candidate["task_id"], "lease": candidate["lease"]}, status=404)
        self.assertNotIn("display_name", self.owner("status"))
        self.profile.fresh()    # distinct B with only ordinary U3 permissions
        self.start()
        self.assertEqual(self.owner("status")["state"], "off")
        self.claim(status=404)
        self.assertEqual(self.profile.lookup(sample)["state"], "active")

    def test_overlap_and_manual_lock_require_unknown_even_in_a_real_active_authorized_meeting(self):
        sample = self.prepare()
        lease = self.start()
        planned = self.claim()
        overlap = self.marked_turn(lease, overlap=True)
        self.complete(planned, overlap, sample["profile_id"], status=409)
        self.complete(planned)
        second = self.claim(first=128000)
        ref = self.marked_turn(lease, start=8000, n=2, sid="human-locked-ref")
        self.qa.apply(self.qa.preview([ref], label="本场显式手动"), "live-independent-manual-1")
        self.complete(second, ref, sample["profile_id"], status=409)
        self.assertEqual(self.qa.view(ref)["items"][0]["display_name"], "本场显式手动")

    def test_unused_permission_does_not_carry_into_replacement_capture_epoch(self):
        self.switch(self.later)
        self.permit()
        self.start()
        self.qa.call(self.qa.base+"/capture/finish", {"capture_epoch": "track", "saved": True, "no_audio": True},
                     headers=self.qa.speech)
        self.start(epoch="replacement")
        self.claim(epoch="replacement", status=409)
        self.assertEqual(self.owner("status")["state"], "needs_reconsent")
        self.assertNotIn("display_name", self.owner("status"))


class LiveMatchReleaseGateTest(unittest.TestCase):
    def test_release_default_and_vault_only_qa_never_mount_active_speaker_routes(self):
        from live_api import create_app

        with tempfile.TemporaryDirectory() as temp:
            folder = Path(temp).resolve()
            defaults = {"TESTING": True, "WORKBENCH_SPEAKER_ATTRIBUTION_TEST": True,
                        "WORKBENCH_SPEAKER_MATCH_QA_TEST": True,
                        "WORKBENCH_SPEAKER_AUTHORITY_ROOT": folder / "control",
                        "WORKBENCH_SPEAKER_VAULT_TEST_TOKEN": "not-a-real-secret"}
            for name, configuration in (
                        ("vault-only", defaults),
                        ("ordinary", {**defaults, "TESTING": False, "WORKBENCH_SPEAKER_LIVE_MATCH_QA_TEST": True})):
                    app = create_app(folder / name / "db.sqlite3", {
                        **configuration, "WORKBENCH_SPEAKER_BACKUP_ROOT": folder / name})
                    self.assertTrue(all("speaker-live-match" not in rule.rule for rule in app.url_map.iter_rules()))
                    self.assertNotIn("speaker_live_match_qa", app.extensions)
                    app.extensions["workbench"].store.close()
