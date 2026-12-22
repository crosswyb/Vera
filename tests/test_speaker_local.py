"""Contract & adversarial tests for production local speaker diarization and voiceprints."""

import json
import secrets
import tempfile
import unittest
from pathlib import Path

from live.store import LiveStore
from live_api import create_app


class SpeakerLocalTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name).resolve()
        self.db_path = self.root / "workbench.sqlite3"
        self.output_root = self.root / "meetings"
        self.output_root.mkdir(mode=0o700)
        seeded = LiveStore(self.db_path).seed(title="本机发言人合成测试", synthetic=True)
        self.owner_token = next(m["token"] for m in seeded["members"] if m["role"] == "owner")
        self.agent_token = next(m["token"] for m in seeded["members"] if m["role"] == "agent")
        self.local_token = secrets.token_urlsafe(32)
        self.app = create_app(
            self.db_path,
            {
                "TESTING": True,
                "WORKBENCH_ROOT": self.output_root,
                "WORKBENCH_SPEAKER_LOCAL_TOKEN": self.local_token,
                "WORKBENCH_CAPABILITIES": {"audio_enabled": True},
            },
        )
        self.client = self.app.test_client()
        self.wb = self.app.extensions["workbench"]

    def tearDown(self):
        LiveStore.close_for_path(self.db_path)
        self.tmp.cleanup()

    def _owner_headers(self):
        return {"Authorization": f"Bearer {self.owner_token}"}

    def _native_headers(self, token=None):
        return {
            "Authorization": f"Bearer {self.agent_token}",
            "X-Vera-Speaker-Local-Token": self.local_token if token is None else token,
        }

    def _create_meeting_with_segments(self, title="合成多发言人会议", input_kind="live", ended=True):
        r = self.client.post(
            "/live/v2/meetings",
            headers=self._owner_headers(),
            json={"title": title, "data_scope": "real", "input_kind": input_kind},
        )
        self.assertEqual(r.status_code, 201, r.get_data(as_text=True))
        mid = r.get_json()["id"]
        with self.wb.store.transaction() as db:
            meeting = self.wb.store._get(db, "wb_meeting", mid)
            rel_dir = meeting["directory"]
            mdir = self.output_root / rel_dir
            mdir.mkdir(parents=True, exist_ok=True)
            audio_rel = f"{rel_dir}/01-原始音频-microphone-ep1.m4a" if input_kind == "live" else f"{rel_dir}/imported.m4a"
            (self.output_root / audio_rel).write_bytes(b"synthetic-audio-placeholder")
            if input_kind == "live":
                meeting["recordings"] = [{
                    "id": "ep1:microphone",
                    "epoch": "ep1",
                    "source": "microphone",
                    "state": "saved",
                    "path": audio_rel,
                    "duration_ms": 20_000,
                }]
            else:
                meeting["recordings"] = [{
                    "id": "imp1:file",
                    "epoch": "imp1",
                    "source": "file",
                    "state": "saved",
                    "path": audio_rel,
                    "duration_ms": 20_000,
                }]
                meeting["audio_import"] = {"import_id": "imp1", "state": "completed", "original_path": audio_rel, "original_state": "saved"}
            if ended:
                meeting["state"] = "ended"
            self.wb.store._put(db, "wb_meeting", mid, meeting)

            source = "microphone" if input_kind == "live" else "file"
            epoch = "ep1" if input_kind == "live" else "imp1"
            segments = [
                ("seg-1", 0, 5000, "今天我们对齐第一季度的接口联调计划。"),
                ("seg-2", 5500, 10500, "前端状态机本周五之前可以完成联调。"),
                ("seg-3", 11000, 16500, "那我这边同步补齐回归测试和文档。"),
                ("seg-4", 17000, 18200, "好的没问题。"),
            ]
            for idx, (sid, start_ms, end_ms, text) in enumerate(segments, start=1):
                self.wb.store._put(db, "wb_segment", f"{mid}:{sid}", {
                    "meeting_id": mid,
                    "segment_id": sid,
                    "type": "transcript.final",
                    "revision": 1,
                    "capture_epoch": epoch,
                    "source": source,
                    "stream_id": f"{source}-{epoch}",
                    "audio_start_ms": start_ms,
                    "audio_end_ms": end_ms,
                    "text": text,
                    "event_seq": idx,
                })
        return mid

    def test_disabled_by_default_and_blocks_without_opt_in(self):
        home = self.client.get("/live/v2/home", headers=self._owner_headers()).get_json()
        self.assertTrue(home["capabilities"]["speaker_local_available"])
        self.assertFalse(home["capabilities"]["speaker_local_enabled"])

        cfg = self.client.get("/live/v2/speaker-local/settings", headers=self._owner_headers()).get_json()
        self.assertFalse(cfg["enabled"])
        self.assertFalse(cfg["auto_enable_new_meetings"])

        mid = self._create_meeting_with_segments()
        # Analysis and enrollment refused while feature is off.
        r1 = self.client.post(f"/live/v2/meetings/{mid}/speaker-local/analyze", headers=self._owner_headers(), json={})
        self.assertEqual(r1.status_code, 409)
        r2 = self.client.post(
            "/live/v2/speaker-local/profiles/enroll",
            headers=self._owner_headers(),
            json={"meeting_id": mid, "segment_id": "seg-1", "display_name": "合成甲", "expiry_days": 180, "consent_confirmed": True},
        )
        self.assertEqual(r2.status_code, 409)
        # Native live-config also reports disabled.
        live_cfg = self.client.get(f"/internal/live/v2/meetings/{mid}/speaker-local/live-config", headers=self._native_headers()).get_json()
        self.assertFalse(live_cfg["enabled"])

    def test_auth_boundaries_reject_wrong_token_or_role(self):
        r_bad_tok = self.client.get("/internal/live/v2/speaker-local/pending", headers=self._native_headers("wrong-token"))
        self.assertEqual(r_bad_tok.status_code, 404)
        r_agent_owner = self.client.get("/live/v2/speaker-local/profiles", headers={"Authorization": f"Bearer {self.agent_token}"})
        self.assertEqual(r_agent_owner.status_code, 404)

    def test_full_end_to_end_analysis_enrollment_suggestion_undo_and_deletion(self):
        # 1. Owner enables local speaker recognition.
        up = self.client.put(
            "/live/v2/speaker-local/settings",
            headers=self._owner_headers(),
            json={"enabled": True, "auto_enable_new_meetings": True, "live_suggestions_enabled": True},
        )
        self.assertEqual(up.status_code, 200)
        self.assertTrue(up.get_json()["enabled"])

        # 2. Meeting A (audio_file): trigger analysis -> native claims & completes -> 2 groups.
        mid_a = self._create_meeting_with_segments(title="合成会议A", input_kind="audio_file", ended=True)
        r_ana = self.client.post(f"/live/v2/meetings/{mid_a}/speaker-local/analyze", headers=self._owner_headers(), json={})
        self.assertEqual(r_ana.status_code, 200)
        job_id = r_ana.get_json()["analysis"]["job_id"]

        pending = self.client.get("/internal/live/v2/speaker-local/pending", headers=self._native_headers()).get_json()
        self.assertEqual(len(pending["analyses"]), 1)
        self.assertEqual(pending["analyses"][0]["job_id"], job_id)

        claim = self.client.post(f"/internal/live/v2/speaker-local/analyze/{job_id}/claim", headers=self._native_headers(), json={}).get_json()
        self.assertEqual(len(claim["tracks"]), 1)
        self.assertEqual(len(claim["tracks"][0]["segments"]), 4)

        comp = self.client.post(
            f"/internal/live/v2/speaker-local/analyze/{job_id}/complete",
            headers=self._native_headers(),
            json={
                "ok": True,
                "segments": [
                    {"segment_id": "seg-1", "source": "file", "quality": "speech", "group": "g1", "voiced_ms": 4200},
                    {"segment_id": "seg-2", "source": "file", "quality": "speech", "group": "g2", "voiced_ms": 4000},
                    {"segment_id": "seg-3", "source": "file", "quality": "speech", "group": "g1", "voiced_ms": 4800},
                    {"segment_id": "seg-4", "source": "file", "quality": "overlap", "group": None, "voiced_ms": 900},
                ],
                "group_suggestions": {},
            },
        )
        self.assertEqual(comp.status_code, 200)

        view_a = self.client.get(f"/live/v2/meetings/{mid_a}/speaker-local", headers=self._owner_headers()).get_json()
        self.assertEqual(len(view_a["groups"]), 2)
        self.assertEqual(view_a["segments"]["seg-1"]["state"], "anonymous")
        self.assertEqual(view_a["segments"]["seg-4"]["state"], "overlap")
        self.assertFalse(view_a["segments"]["seg-4"]["can_enroll"])

        # 3. Name group g1 and enroll voiceprint from seg-1.
        enroll = self.client.post(
            "/live/v2/speaker-local/profiles/enroll",
            headers=self._owner_headers(),
            json={"meeting_id": mid_a, "segment_id": "seg-1", "display_name": "合成王工", "expiry_days": 180, "consent_confirmed": True},
        )
        self.assertEqual(enroll.status_code, 201)
        pid = enroll.get_json()["profile_id"]
        sid = enroll.get_json()["sample_id"]

        # Short segment (<2.5s) must fail enrollment.
        short_enroll = self.client.post(
            "/live/v2/speaker-local/profiles/enroll",
            headers=self._owner_headers(),
            json={"meeting_id": mid_a, "segment_id": "seg-4", "display_name": "短句", "expiry_days": 90, "consent_confirmed": True},
        )
        self.assertEqual(short_enroll.status_code, 409)

        # Native seals vault sample & posts active receipt.
        pending2 = self.client.get("/internal/live/v2/speaker-local/pending", headers=self._native_headers()).get_json()
        self.assertEqual(len(pending2["enrollments"]), 1)
        gen_id = "C01E0001-7EAB-44F3-B082-000000008201"
        rec = self.client.post(
            f"/internal/live/v2/speaker-local/samples/{sid}/receipt",
            headers=self._native_headers(),
            json={"sample_version": 1, "outcome": "active", "model_generation": gen_id, "voiced_ms": 4200},
        )
        self.assertEqual(rec.status_code, 200)
        self.assertEqual(rec.get_json()["state"], "active")

        # 4. Verify anonymous snapshot is NEVER polluted by speaker names!
        snap_a = self.client.get(f"/live/v2/meetings/{mid_a}/snapshot", headers=self._owner_headers()).get_json()
        for seg in snap_a["segments"]:
            self.assertNotIn("合成王工", json.dumps(seg, ensure_ascii=False))

        # 5. Meeting B (live active): auto-enabled via live-config, ingests live suggestion, confirms & undoes!
        mid_b = self._create_meeting_with_segments(title="合成会议B", input_kind="live", ended=False)
        lcfg = self.client.get(f"/internal/live/v2/meetings/{mid_b}/speaker-local/live-config", headers=self._native_headers()).get_json()
        self.assertTrue(lcfg["enabled"])
        self.assertEqual(len(lcfg["active_samples"]), 1)
        self.assertEqual(lcfg["active_samples"][0]["profile_id"], pid)

        live_seg = self.client.post(
            f"/internal/live/v2/meetings/{mid_b}/speaker-local/live-segment",
            headers=self._native_headers(),
            json={
                "capture_epoch": "ep1",
                "source": "microphone",
                "segment_id": "seg-1",
                "quality": "speech",
                "group": "m_g1",
                "voiced_ms": 4100,
                "suggested_profile_id": pid,
                "confidence_band": "high",
            },
        )
        self.assertEqual(live_seg.status_code, 200)
        view_b = self.client.get(f"/live/v2/meetings/{mid_b}/speaker-local", headers=self._owner_headers()).get_json()
        self.assertEqual(view_b["segments"]["seg-1"]["state"], "suggested")
        self.assertEqual(view_b["segments"]["seg-1"]["suggested_name"], "合成王工")

        # Named export must NOT include unconfirmed suggestion!
        exp_before = self.client.post(f"/live/v2/meetings/{mid_b}/speaker-local/named-export", headers=self._owner_headers(), json={}).get_json()
        self.assertNotIn("合成王工", exp_before["content"])

        # Owner confirms suggestion -> becomes confirmed; undo reverts to suggested!
        confirmed = self.client.post(
            f"/live/v2/meetings/{mid_b}/speaker-local/label",
            headers=self._owner_headers(),
            json={"action": "confirm_suggestion", "group_id": "m_g1"},
        ).get_json()
        self.assertEqual(confirmed["segments"]["seg-1"]["state"], "confirmed")
        self.assertEqual(confirmed["segments"]["seg-1"]["display_name"], "合成王工")
        exp_after = self.client.post(f"/live/v2/meetings/{mid_b}/speaker-local/named-export", headers=self._owner_headers(), json={}).get_json()
        self.assertIn("合成王工", exp_after["content"])

        undone = self.client.post(
            f"/live/v2/meetings/{mid_b}/speaker-local/label",
            headers=self._owner_headers(),
            json={"action": "undo"},
        ).get_json()
        self.assertEqual(undone["segments"]["seg-1"]["state"], "suggested")

        # Reject suggestion hides it permanently for this group.
        rejected = self.client.post(
            f"/live/v2/meetings/{mid_b}/speaker-local/label",
            headers=self._owner_headers(),
            json={"action": "reject_suggestion", "group_id": "m_g1"},
        ).get_json()
        self.assertEqual(rejected["segments"]["seg-1"]["state"], "anonymous")

        # 6. Deleting source meeting A triggers cleanup_pending for vault sample!
        del_r = self.client.delete(
            f"/live/v2/meetings/{mid_a}",
            headers=self._owner_headers(),
            json={"confirmation": mid_a},
        )
        self.assertEqual(del_r.status_code, 200, del_r.get_data(as_text=True))
        pending3 = self.client.get("/internal/live/v2/speaker-local/pending", headers=self._native_headers()).get_json()
        self.assertEqual(len(pending3["removals"]), 1)
        self.assertEqual(pending3["removals"][0]["sample_id"], sid)

        # Native confirms physical erasure.
        rm_rec = self.client.post(
            f"/internal/live/v2/speaker-local/samples/{sid}/receipt",
            headers=self._native_headers(),
            json={"sample_version": pending3["removals"][0]["sample_version"], "outcome": "removed"},
        )
        self.assertEqual(rm_rec.status_code, 200)
        self.assertEqual(rm_rec.get_json()["state"], "removed")

    def test_custom_output_root_etag_304_waiting_vault_cleanup_and_update_readiness(self):
        # P1-7: Desktop owner /home and /snapshot preserve HTTP 304 ETag caching when speaker_local_available=True.
        mid = self._create_meeting_with_segments(title="合成自定义目录会议", input_kind="audio_file", ended=True)
        h1 = self.client.get("/live/v2/home", headers=self._owner_headers())
        self.assertEqual(h1.status_code, 200)
        self.assertTrue(h1.get_json()["capabilities"]["speaker_local_available"])
        self.assertFalse(h1.get_json()["capabilities"]["speaker_local_enabled"])
        etag_home = h1.headers.get("ETag")
        self.assertTrue(etag_home)
        h2 = self.client.get("/live/v2/home", headers={**self._owner_headers(), "If-None-Match": etag_home})
        self.assertEqual(h2.status_code, 304)

        s1 = self.client.get(f"/live/v2/meetings/{mid}/snapshot", headers=self._owner_headers())
        self.assertEqual(s1.status_code, 200)
        etag_snap = s1.headers.get("ETag")
        self.assertTrue(etag_snap)
        s2 = self.client.get(f"/live/v2/meetings/{mid}/snapshot", headers={**self._owner_headers(), "If-None-Match": etag_snap})
        self.assertEqual(s2.status_code, 304)

        # Turning on speaker_local invalidates the ETag cleanly.
        self.client.put(
            "/live/v2/speaker-local/settings",
            headers=self._owner_headers(),
            json={"enabled": True, "auto_enable_new_meetings": False, "live_suggestions_enabled": True},
        )
        h3 = self.client.get("/live/v2/home", headers={**self._owner_headers(), "If-None-Match": etag_home})
        self.assertEqual(h3.status_code, 200)
        self.assertTrue(h3.get_json()["capabilities"]["speaker_local_enabled"])

        # P0-1: Custom per-meeting output_root propagates to pending enrollments & claimed analysis tracks.
        custom_root = (self.root / "custom-meetings").resolve()
        custom_root.mkdir(mode=0o700)
        with self.wb.store.transaction() as db:
            m = self.wb.store._get(db, "wb_meeting", mid)
            rel_dir = m["directory"]
            (custom_root / rel_dir).mkdir(parents=True, exist_ok=True)
            audio_rel = f"{rel_dir}/imported.m4a"
            (custom_root / audio_rel).write_bytes(b"synthetic-custom-root-audio")
            m["output_root"] = str(custom_root)
            self.wb.store._put(db, "wb_meeting", mid, m)

        enr = self.client.post(
            "/live/v2/speaker-local/profiles/enroll",
            headers=self._owner_headers(),
            json={"meeting_id": mid, "segment_id": "seg-1", "display_name": "合成自定义人", "expiry_days": 90, "consent_confirmed": True},
        )
        self.assertEqual(enr.status_code, 201, enr.get_data(as_text=True))
        sid = enr.get_json()["sample_id"]
        pid = enr.get_json()["profile_id"]

        pending = self.client.get("/internal/live/v2/speaker-local/pending", headers=self._native_headers()).get_json()
        self.assertEqual(pending["enrollments"][0]["output_root"], str(custom_root))

        # Trigger analysis and verify claim includes custom output_root + update_readiness blocks while queued.
        an = self.client.post(f"/live/v2/meetings/{mid}/speaker-local/analyze", headers=self._owner_headers(), json={})
        self.assertEqual(an.status_code, 200)
        readiness = self.client.get("/live/v2/update-readiness", headers=self._owner_headers()).get_json()
        self.assertFalse(readiness["can_install"])
        job_id = an.get_json()["analysis"]["job_id"]
        claim = self.client.post(f"/internal/live/v2/speaker-local/analyze/{job_id}/claim", headers=self._native_headers(), json={}).get_json()
        self.assertEqual(claim["tracks"][0]["output_root"], str(custom_root))
        self.client.post(f"/internal/live/v2/speaker-local/analyze/{job_id}/complete", headers=self._native_headers(), json={"ok": True, "segments": []})

        # P1-1: Forgetting a waiting_vault sample before receipt MUST transition to cleanup_pending (not removed)
        # so any in-flight native write is deterministically erased or attested unallocated.
        forget = self.client.patch(
            f"/live/v2/speaker-local/profiles/{pid}",
            headers=self._owner_headers(),
            json={"action": "forget"},
        )
        self.assertEqual(forget.status_code, 200)
        pending_after_forget = self.client.get("/internal/live/v2/speaker-local/pending", headers=self._native_headers()).get_json()
        self.assertEqual(len(pending_after_forget["removals"]), 1)
        self.assertEqual(pending_after_forget["removals"][0]["sample_id"], sid)
        # Stale receipt from in-flight enrollment returns 409 so native compensates locally.
        stale = self.client.post(
            f"/internal/live/v2/speaker-local/samples/{sid}/receipt",
            headers=self._native_headers(),
            json={"sample_version": 1, "outcome": "active", "model_generation": "C01E0001-7EAB-44F3-B082-000000008201"},
        )
        self.assertEqual(stale.status_code, 409)
        # update_readiness also blocks while cleanup_pending remains.
        readiness2 = self.client.get("/live/v2/update-readiness", headers=self._owner_headers()).get_json()
        self.assertFalse(readiness2["can_install"])
        # Confirming unallocated clears readiness.
        clr = self.client.post(
            f"/internal/live/v2/speaker-local/samples/{sid}/receipt",
            headers=self._native_headers(),
            json={"sample_version": pending_after_forget["removals"][0]["sample_version"], "outcome": "unallocated"},
        )
        self.assertEqual(clr.status_code, 200)
        readiness3 = self.client.get("/live/v2/update-readiness", headers=self._owner_headers()).get_json()
        self.assertTrue(readiness3["can_install"])


if __name__ == "__main__":
    unittest.main()
