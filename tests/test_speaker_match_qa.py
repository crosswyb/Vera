"""Real Flask/SQLite + macOS AAC receipts for authorization, not accuracy.

The native response is a fixture stand-in in this Python suite; the separate
native QA host must actually produce any candidate from the approved audio.
"""
from array import array
from functools import lru_cache
import hashlib
import math
import os
from pathlib import Path
import subprocess
import tempfile
import time
import unittest
import wave
from unittest.mock import patch

from live.speaker_attribution import register_speaker_attribution
from live.speaker_match_qa import register_speaker_match_qa
from tests import test_speaker_attribution as attribution
from tests import test_speaker_profiles as profiles


@lru_cache(maxsize=8)
def _synthetic_caf_bytes(frequency: int, frames: int = 4 * 48_000) -> bytes:
    with tempfile.TemporaryDirectory() as scratch:
        root = Path(scratch)
        original = root / "digital-fixture.wav"
        encoded = root / "digital-fixture.caf"
        with wave.open(str(original), "wb") as wav:
            wav.setparams((1, 2, 48_000, 0, "NONE", ""))
            wav.writeframes(array("h", (int(8000 * math.sin(2 * math.pi * frequency * i / 48_000)
                                            * (0.7 + 0.2 * math.sin(i / 3710)))
                                       for i in range(frames))).tobytes())
        subprocess.run(["/usr/bin/afconvert", "-f", "caff", "-d", "LEF32", original, encoded], check=True)
        return encoded.read_bytes()


@lru_cache(maxsize=8)
def _synthetic_verified_m4a(frequency: int, frames: int = 4 * 48_000) -> tuple[bytes, object]:
    from live.workbench_audio_codec import encode_caf

    caf_bytes = _synthetic_caf_bytes(frequency, frames)
    with tempfile.TemporaryDirectory() as scratch:
        root = Path(scratch)
        src = root / "digital-fixture.caf"
        dst = root / "digital-fixture.m4a"
        src.write_bytes(caf_bytes)
        verified = encode_caf(src, dst)
        return dst.read_bytes(), verified


def register_for_test(app, wb, body):
    register_speaker_attribution(app, wb, body)
    if hasattr(wb, "speaker_profiles") and "speaker_match_qa" not in app.extensions:
        register_speaker_match_qa(app, wb.speaker_profiles, body, app.config["WORKBENCH_SPEAKER_VAULT_TEST_TOKEN"])


@unittest.skipUnless(Path("/usr/bin/afconvert").is_file(), "requires macOS Core Audio fixture tools")
class ArchivedSpeakerMatchQATest(unittest.TestCase):
    def setUp(self):
        self.profile = profiles.SpeakerProfilesTest("test_real_archive_track_receipt_binds_selected_segment_and_is_host_only")
        self.addCleanup(self.profile.doCleanups)
        create = attribution.create_app
        with patch("live.workbench_api.register_speaker_attribution", side_effect=register_for_test), \
             patch.object(attribution, "create_app",
                          side_effect=lambda path, cfg: create(path, {**cfg, "WORKBENCH_SPEAKER_MATCH_QA_TEST": True})):
            self.profile.setUp()
        self.qa = self.profile.qa
        self.wb = self.qa.wb
        self.earlier = self.qa.mid
        self.later = self.profile.fresh()
        self.switch(self.earlier)
        self.qa.enable()

    def switch(self, mid):
        self.qa.mid = mid
        self.qa.base = "/live/v2/meetings/" + mid
        self.qa.route = self.qa.base + "/speaker-attribution/"
        self.qa.internal = "/internal" + self.qa.route

    def record(self, *, label=False, frequency=229, check_active=False):
        self.qa.start()
        lease = self.qa.session()["lease"]
        ref, _ = self.qa.event(sid="digital", end=4000, text="虚构文本；不可以用这句文本推断实际声音。")
        self.qa.window(lease, end=4000)
        if label:
            self.qa.apply(self.qa.preview([ref], label="合成甲"), "qa-offline-initial-001")
        with self.wb.store.read_transaction() as db:
            meeting = self.wb.store._get(db, "wb_meeting", self.qa.mid)
            caf = Path(meeting["output_root"]) / meeting["recordings"][0]["path"]
        frames = 4 * 48_000
        caf.write_bytes(_synthetic_caf_bytes(frequency, frames))
        for seq, kind, extra in [(2, "audio.recording", {"state": "saved", "frames_received": frames, "audio_end_ms": 4000}),
                                 (3, "audio.status", {"state": "stopped"})]:
            self.qa.call("/internal"+self.qa.base+"/audio-events",
                         {"meeting_id": self.qa.mid, "capture_epoch": "track", "source": "microphone",
                          "stream_id": "microphone-track", "seq": seq, "type": kind,
                          "occurred_at": "2026-12-21T09:00:00Z", **extra}, headers=self.qa.agent)
        self.qa.call(self.qa.base+"/capture/finish", {"capture_epoch": "track", "saved": True}, headers=self.qa.speech)
        if check_active:
            self.request(ref, status=404)
        self.qa.call(self.qa.base+"/controls", {"action": "end"})
        expected_hash = hashlib.sha256(_synthetic_caf_bytes(frequency, frames)).hexdigest()

        def cached_encode(src, dest):
            src_path, dest_path = Path(src), Path(dest)
            if hashlib.sha256(src_path.read_bytes()).hexdigest() != expected_hash:
                from live.workbench_audio_codec import encode_caf
                return encode_caf(src_path, dest_path)
            m4a_bytes, verified = _synthetic_verified_m4a(frequency, frames)
            fd = os.open(dest_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            try:
                os.write(fd, m4a_bytes)
            finally:
                os.close(fd)
            return verified

        with patch("live.recording_archive.encode_caf", side_effect=cached_encode):
            self.wb.archive_recording(self.qa.mid, "track:microphone")
        with self.wb.store.read_transaction() as db:
            meeting = self.wb.store._get(db, "wb_meeting", self.qa.mid)
            self.assertEqual(meeting["recordings"][0]["verified_track_archive"]["representation"]["kind"],
                             "verified_track_aac_v1")
        return ref

    def prepare(self, *, archived=True, check_active=False):
        source = self.record(label=True)
        targets = self.qa.call(self.qa.base+"/speaker-match/targets")
        self.assertEqual([row["meeting_id"] for row in targets["targets"]], [self.later])
        consent = {"proof_ref": "local-SyntheticArchive2026", "purposes": ["enroll", "match_archived" if archived else "match"],
                   "match_meetings": [self.later], "expires_at": int(time.time()) + 300}
        sample = self.profile.enroll(self.profile.entry(source, selected=True, environment="room", consent=consent))["results"][0]
        self.assertEqual(sample["state"], "waiting_vault")
        self.profile.finish(sample)
        self.switch(self.later)
        query = self.record(frequency=229 if archived else 389, check_active=check_active)
        return sample, query

    def public(self, action, value=None, *, status=200, headers=None):
        return self.qa.call(self.qa.base + "/speaker-match/" + action, value, status=status, headers=headers)

    def request(self, ref, *, version=0, status=200):
        return self.public("request", {"reference": ref, "expected_match_version": version,
                                       "confirm_archived_compare": True}, status=status)

    def host(self, path, body=None, *, status=200, headers=None):
        return self.qa.call("/internal/live/v2/speaker-match/" + path, body, status=status,
                             headers=self.profile.vault_headers if headers is None else headers)

    def proposed(self, ref, profile, *, version=0):
        task = self.request(ref, version=version)
        token = task["task_id"]
        claim = self.host(token + "/claim", {})
        got = self.host(token + "/complete", {"lease": claim["lease"], "state": "suggested", "profile_id": profile})
        return claim, got

    def decision(self, view, action):
        return self.public("decide", {"task_id": view["task_id"], "decision_version": view["decision_version"],
                                     "action": action})

    def test_current_consent_and_native_receipt_do_not_become_a_label_until_explicit_confirmation(self):
        p, ref = self.prepare(check_active=True)
        self.public("request", {"reference": ref, "expected_match_version": 0}, status=400)
        self.assertEqual(self.host("pending"), {"items": []})
        self.assertEqual(self.public("status")["state"], "idle")
        before = self.qa.call(self.qa.base + "/transcript")
        q = self.request(ref)
        self.public("status", headers=self.qa.member, status=404)
        self.host("pending", headers=self.qa.agent, status=404)
        self.assertEqual(self.host("pending"), {"items": [{"task_id": q["task_id"]}]})
        token = q["task_id"]
        claim = self.host(token + "/claim", {})
        self.assertEqual(claim["source"]["meeting_id"], self.later)
        self.assertNotEqual(claim["source"]["meeting_id"], self.earlier)
        self.assertEqual(claim["source"]["source_range"], [0, 4000])
        self.assertEqual(claim["stream_id"], "microphone-track")
        self.assertEqual(claim["templates"][0]["profile_id"], p["profile_id"])
        self.assertEqual(claim["templates"][0]["grant_version"], 1)
        self.assertIn("library_version", claim)
        self.assertNotIn("embedding", str(claim))
        self.assertNotIn("合成甲", str(claim))
        self.assertNotIn(self.earlier, str(claim))
        self.host(token + "/current", {"lease": claim["lease"]})
        self.host(token + "/complete", {"lease": claim["lease"], "state": "suggested", "profile_id": "0"*32}, status=409)
        self.host(token + "/complete", {"lease": claim["lease"], "state": "suggested", "profile_id": p["profile_id"]})
        view = self.public("status")
        self.assertEqual(view["display_name"], "合成甲")
        self.assertNotIn(p["profile_id"], str(view))
        self.assertEqual(self.qa.view(ref)["items"][0]["state"], "anonymous")
        self.assertEqual(self.qa.call(self.qa.base + "/transcript"), before)
        self.public("decide", {"task_id": token, "decision_version": "0"*64, "action": "confirm"}, status=409)
        self.assertEqual(self.decision(view, "confirm"), {"state": "accepted"})
        self.assertEqual(self.qa.view(ref)["items"][0]["state"], "confirmed")
        self.assertNotIn("display_name", self.public("status"))

    def test_rejection_hides_candidate_on_reattempt_and_withdrawal_blocks_queued_complete(self):
        p, ref = self.prepare()
        _, proposed = self.proposed(ref, p["profile_id"])
        self.assertEqual(proposed["state"], "suggested")
        self.assertEqual(self.decision(self.public("status"), "reject"), {"state": "rejected"})
        _, again = self.proposed(ref, p["profile_id"], version=1)
        self.assertEqual(again["state"], "unknown")
        task = self.request(ref, version=2)["task_id"]
        claim = self.host(task+"/claim", {})
        self.assertEqual(self.public("withdraw", {"task_id": task})["state"], "withdrawn")
        self.host(task+"/current", {"lease": claim["lease"]}, status=404)
        self.host(task+"/complete", {"lease": claim["lease"], "state": "suggested",
                                      "profile_id": p["profile_id"]}, status=404)
        self.assertEqual(self.qa.view(ref)["items"][0]["state"], "anonymous")

    def test_old_live_only_a_does_not_authorize_archived_comparison(self):
        p, ref = self.prepare(archived=False)
        task = self.request(ref)["task_id"]
        claim = self.host(task+"/claim", {})
        self.assertEqual(claim["templates"], [])
        self.host(task+"/complete", {"lease": claim["lease"], "state": "suggested",
                                      "profile_id": p["profile_id"]}, status=409)
        self.host(task+"/complete", {"lease": claim["lease"], "state": "unknown"})
        self.assertEqual(self.public("status")["state"], "unknown")
        self.assertEqual(self.qa.view(ref)["items"][0]["state"], "anonymous")

    def test_manual_lock_and_revoked_profile_block_delayed_suggestion(self):
        p, ref = self.prepare()
        task = self.request(ref)["task_id"]
        claim = self.host(task+"/claim", {})
        self.qa.call(self.profile.api + "/" + p["profile_id"] + "/control",
                     {"expected_profile_version": p["profile_version"], "action": "pause"})
        self.host(task+"/complete", {"lease": claim["lease"], "state": "suggested",
                                     "profile_id": p["profile_id"]}, status=409)
        self.qa.apply(self.qa.preview([ref], label="本次手动确认"), "qa-manual-lock-0001")
        self.request(ref, version=1, status=409)
        self.assertEqual(self.qa.view(ref)["items"][0]["display_name"], "本次手动确认")
