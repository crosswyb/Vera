"""Isolated capture, consent and delivery regressions. No microphone or real recordings."""
import unittest

from tests import test_speaker_local as fixtures


class SpeakerCaptureContractTest(unittest.TestCase):
    def setUp(self):
        self.fx = fixtures.SpeakerLocalTest()
        self.fx.setUp()
        self.addCleanup(self.fx.tearDown)
        self.client = self.fx.client
        self.native = {**self.fx._native_headers(), "X-ZSJH-Speech-Token": self.fx.local_token}
        self.owner = self.fx._owner_headers()
        self.fx._enable_feature()
        self.mid = self.client.post("/live/v2/meetings", headers=self.owner, json={
            "title": "隔离的实时采音测试", "data_scope": "real", "input_kind": "live"
        }).get_json()["id"]
        self.base = f"/live/v2/meetings/{self.mid}"
        self.host = "/internal" + self.base
        self.local = self.base + "/speaker-local"

    def register(self, *, ready=True, authorized=True, epoch="ep1"):
        return self.client.post(self.host + "/recordings",
            headers=self.native if authorized else self.fx._native_headers(),
            json={"recording_id": epoch, "sources": ["microphone"], "speaker_ready": ready,
                  "settings_revision": self.fx.wb.provider_settings.current.revision})

    def final(self, rev=1, start=0, end=3200):
        res = self.client.post(self.host + "/audio-events", headers=self.native, json={
            "meeting_id": self.mid, "capture_epoch": "ep1", "stream_id": "mic",
            "seq": rev, "revision": rev, "type": "transcript.final", "source": "microphone",
            "segment_id": "s1", "occurred_at": "2026-12-22T08:00:00Z",
            "audio_start_ms": start, "audio_end_ms": end, "text": f"合成样本第{rev}版"
        })
        self.assertEqual(res.status_code, 200, res.get_json())
        return res.get_json()

    def close_track(self):
        rec = self.fx._record(self.mid, "wb_meeting")["recordings"][0]
        self.fx.wb.writer.path(rec["path"]).write_bytes(b"isolated synthetic samples")
        res = self.client.post(self.host + "/audio-events", headers=self.native, json={
            "meeting_id": self.mid, "capture_epoch": "ep1", "stream_id": "mic", "seq": 30,
            "type": "audio.recording", "source": "microphone", "state": "saved",
            "frames_received": 64000, "audio_end_ms": 4000, "occurred_at": "2026-12-22T08:00:05Z"
        })
        self.assertEqual(res.status_code, 200, res.get_json())
        self.finish()

    def finish(self):
        res = self.client.post(self.base + "/capture/finish", headers=self.native,
                               json={"capture_epoch": "ep1", "saved": True})
        self.assertEqual(res.get_json()["state"], "complete")

    def consent(self, enabled):
        res = self.client.post(self.local + "/consent", headers=self.owner, json={"enabled": enabled})
        self.assertEqual(res.status_code, 200, res.get_json())
        return res.get_json()

    def test_interim_replacing_final_must_refresh_speaker_view(self):
        session = self.register().get_json()["speaker_live"]["live_session_id"]
        sid = self.final()["canonical_segment_id"]
        self.assertTrue(self.fx._classify(self.mid, session, sid))
        before = self.client.get(self.local, headers=self.owner)
        self.assertEqual(len(before.get_json()["segments"]), 1)
        event = {
            "meeting_id": self.mid, "capture_epoch": "ep1", "stream_id": "mic",
            "seq": 2, "revision": 2, "type": "transcript.interim", "source": "microphone",
            "segment_id": "s1", "occurred_at": "2026-12-22T08:00:03Z",
            "audio_start_ms": 0, "audio_end_ms": 3350, "text": "合成的重新切分结果",
        }
        for _ in range(2):
            response = self.client.post(self.host + "/audio-events", headers=self.native, json=event)
            self.assertEqual(response.status_code, 200, response.get_json())
            self.assertEqual(response.get_json()["current_type"], "transcript.interim")
        cached = self.client.get(self.local, headers={**self.owner, "If-None-Match": before.headers["ETag"]})
        self.assertEqual(cached.status_code, 200)
        self.assertEqual(cached.get_json()["segments"], {})
        self.assertNotEqual(cached.headers["ETag"], before.headers["ETag"])
        self.assertEqual(cached.get_json()["segments"], self.client.get(self.local, headers=self.owner).get_json()["segments"])
        self.assertTrue(self.final(rev=3, end=3500)["needs_acoustic_classification"])

    def test_registration_grants_once_and_config_read_cannot_allocate(self):
        self.assertEqual(self.register(authorized=False).status_code, 403)
        info = self.register().get_json()["speaker_live"]
        self.assertTrue(info["enabled"])
        cfg = "/internal" + self.local + "/live-config?capture_epoch=ep1"
        snapshot = self.client.get(cfg, headers=self.native).get_json()
        self.assertEqual(snapshot["live_session_id"], info["live_session_id"])
        self.consent(False)
        self.consent(True)
        self.assertFalse(self.client.get(cfg, headers=self.native).get_json()["enabled"])
        new = self.client.get(cfg + "&allocate_session=1", headers=self.native).get_json()
        self.assertNotEqual(new["live_session_id"], info["live_session_id"])

    def test_missing_models_or_disabled_meeting_never_arms(self):
        self.assertFalse(self.register(ready=False).get_json()["speaker_live"]["enabled"])
        self.assertFalse(self.fx._record(self.mid).get("active_live_session"))
        self.assertFalse(self.final()["needs_acoustic_classification"])
        self.assertFalse(self.final()["needs_acoustic_classification"])
        self.close_track()
        self.consent(False)
        self.assertFalse(self.register(epoch="ep2").get_json()["speaker_live"]["enabled"])

    def test_resume_waits_for_authorized_frames_and_old_stop_cannot_kill_new_session(self):
        old = self.register().get_json()["speaker_live"]["live_session_id"]
        sid = self.final()["canonical_segment_id"]
        self.consent(False)
        self.consent(True)
        cfg = "/internal" + self.local + "/live-config?allocate_session=1&capture_epoch=ep1"
        resumed = self.client.get(cfg, headers=self.native).get_json()["live_session_id"]
        self.assertFalse(self.fx._classify(self.mid, resumed, sid))
        def boundary(session, **extra):
            return self.client.post("/internal" + self.local + "/live-boundary", headers=self.native,
                                    json=dict(live_session_id=session, capture_epoch="ep1", **extra))
        self.assertFalse(boundary(old).get_json()["accepted"])
        self.assertTrue(boundary(resumed, authorized_start_frames={"microphone": 16_000}).get_json()["accepted"])
        self.assertEqual(boundary(resumed, authorized_start_frames={"microphone": 0}).status_code, 409)
        self.assertFalse(self.fx._classify(self.mid, resumed, sid))
        self.assertFalse(self.final()["needs_acoustic_classification"])
        self.final(2, 1000)
        self.assertTrue(self.fx._classify(self.mid, resumed, sid))
        self.assertTrue(boundary(resumed).get_json()["accepted"])
        self.assertFalse(self.fx._classify(self.mid, resumed, sid))

    def test_ack_replay_text_revision_aba_and_absolute_finish_deadline(self):
        session = self.register().get_json()["speaker_live"]["live_session_id"]
        sid = self.final()["canonical_segment_id"]
        self.assertTrue(self.final()["needs_acoustic_classification"])
        self.assertFalse(self.final(2)["needs_acoustic_classification"])
        self.assertFalse(self.final()["needs_acoustic_classification"])
        self.assertTrue(self.fx._classify(self.mid, session, sid, revision=1))
        self.assertFalse(self.final(2)["needs_acoustic_classification"])
        self.assertTrue(self.final(3, 100)["needs_acoustic_classification"])
        self.assertTrue(self.final(4)["needs_acoustic_classification"])
        self.assertFalse(self.fx._classify(self.mid, session, sid, revision=1))
        self.assertTrue(self.final(4)["needs_acoustic_classification"])
        self.close_track()
        self.fx.clock += 0.35
        self.finish()
        self.assertTrue(self.fx._classify(self.mid, session, sid, revision=4))
        self.fx.clock += 2.2
        self.assertFalse(self.fx._classify(self.mid, session, sid, revision=4))
        self.assertFalse(self.final(4)["needs_acoustic_classification"])

    def test_interrupted_track_needs_one_explicit_history_grant(self):
        self.register()
        self.final()
        self.consent(False)
        self.close_track()
        analyze = lambda **body: self.client.post(self.local + "/analyze", headers=self.owner, json=body)
        self.assertEqual(analyze().status_code, 409)
        opened = self.consent(True)
        self.assertTrue(opened["history_consent_required"])
        self.assertEqual(analyze().status_code, 409)
        self.assertEqual(analyze(include_history=True).status_code, 409)
        self.consent(False)
        fresh = self.consent(True)
        self.assertEqual(analyze(include_history=True, expected_consent_token=opened["consent_token"]).status_code, 409)
        job = analyze(include_history=True, expected_consent_token=fresh["consent_token"]).get_json()["analysis"]
        url = "/internal/live/v2/speaker-local/analyze/" + job["job_id"]
        claim = self.client.post(url + "/claim", headers=self.native, json={}).get_json()
        self.assertTrue(claim["tracks"])
        self.client.post(url + "/complete", headers=self.native,
                         json={"ok": False, "claim_token": claim["claim_token"]})
        self.assertEqual(analyze().status_code, 409)
        self.assertEqual(analyze(include_history=True, expected_consent_token=fresh["consent_token"]).status_code, 409)

    def test_drain_cannot_overwrite_completed_offline_overlap(self):
        live = self.register().get_json()["speaker_live"]["live_session_id"]
        sid = self.final()["canonical_segment_id"]
        self.close_track()
        job = self.client.post(self.local + "/analyze", headers=self.owner, json={}).get_json()["analysis"]
        url = "/internal/live/v2/speaker-local/analyze/" + job["job_id"]
        claim = self.client.post(url + "/claim", headers=self.native, json={}).get_json()
        response = self.client.post(url + "/complete", headers=self.native, json={
            "ok": True, "claim_token": claim["claim_token"],
            "segments": [dict(segment_id=sid, source="microphone", epoch="ep1", quality="overlap")],
        })
        self.assertEqual(response.status_code, 200)
        before = self.fx._record(self.mid)["segments"][sid]
        self.assertFalse(self.fx._speaker_view(self.mid)["segments"][sid]["can_enroll"])
        self.fx.clock += 0.75
        self.assertFalse(self.fx._classify(self.mid, live, sid, quality="speech", group="g1"))
        self.assertEqual(self.fx._record(self.mid)["segments"][sid], before)
        self.assertFalse(self.fx._speaker_view(self.mid)["segments"][sid]["can_enroll"])

    def test_late_offline_result_cannot_drop_newer_live_overlap_or_history(self):
        live = self.register().get_json()["speaker_live"]["live_session_id"]
        sid = self.final()["canonical_segment_id"]
        self.close_track()
        self.fx._label(self.mid, "name_segment", segment=sid, display_name="合成甲")
        job = self.client.post(self.local + "/analyze", headers=self.owner, json={}).get_json()["analysis"]
        url = "/internal/live/v2/speaker-local/analyze/" + job["job_id"]
        claim = self.client.post(url + "/claim", headers=self.native, json={}).get_json()
        self.fx._change_segment(self.mid, sid, audio_start_ms=100, revision=2, acoustic_revision=2)
        self.fx._change_segment(self.mid, sid, audio_start_ms=0, revision=3, acoustic_revision=3)
        self.assertTrue(self.fx._classify(self.mid, live, sid, quality="overlap", group=None))
        complete = self.client.post(url + "/complete", headers=self.native, json={
            "ok": True, "claim_token": claim["claim_token"],
            "segments": [dict(segment_id=sid, source="microphone", epoch="ep1", quality="speech", group="g1")]
        })
        self.assertEqual(complete.status_code, 409)
        view = self.fx._speaker_view(self.mid)
        self.assertFalse(view["segments"][sid]["can_enroll"])
        self.assertTrue(view["can_undo"])
        self.assertEqual(view["analysis"]["state"], "failed")

    def test_continuous_grant_invalidates_queued_job_after_window_change(self):
        self.register()
        sid = self.final()["canonical_segment_id"]
        self.close_track()
        self.assertFalse(self.fx._speaker_view(self.mid)["history_consent_required"])
        job = self.client.post(self.local + "/analyze", headers=self.owner, json={}).get_json()["analysis"]
        self.fx._change_segment(self.mid, sid, audio_start_ms=100)
        claim = self.client.post("/internal/live/v2/speaker-local/analyze/" + job["job_id"] + "/claim",
                                 headers=self.native, json={})
        self.assertEqual(claim.status_code, 409)
        self.assertEqual(self.fx._speaker_view(self.mid)["analysis"]["state"], "failed")
