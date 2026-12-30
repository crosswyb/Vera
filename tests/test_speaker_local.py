"""Contract & adversarial tests for production local speaker diarization and voiceprints (build 83 v3)."""

import hashlib
import json
import secrets
import tempfile
import unittest
from pathlib import Path

from live.recording_archive import identity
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
        self.clock = 1_750_000_000.0
        self.app = create_app(
            self.db_path,
            {
                "TESTING": True,
                "WORKBENCH_ROOT": self.output_root,
                "WORKBENCH_SPEAKER_LOCAL_TOKEN": self.local_token,
                "WORKBENCH_SPEECH_TOKEN": self.local_token,
                "WORKBENCH_CAPABILITIES": {"audio_enabled": True},
            },
        )
        self.client = self.app.test_client()
        self.wb = self.app.extensions["workbench"]
        self.sl = self.wb.speaker_local
        self.sl.now = lambda: self.clock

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

    def _enable_feature(self, auto_enable=True, live_suggestions=True):
        r = self.client.put(
            "/live/v2/speaker-local/settings",
            headers=self._owner_headers(),
            json={
                "enabled": True,
                "auto_enable_new_meetings": auto_enable,
                "live_suggestions_enabled": live_suggestions,
            },
        )
        self.assertEqual(r.status_code, 200, r.get_data(as_text=True))
        return r.get_json()

    def _create_meeting_with_segments(
        self,
        title="合成多发言人会议",
        input_kind="live",
        ended=True,
        segments=None,
        create_audio_file=True,
    ):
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
            if create_audio_file:
                (self.output_root / audio_rel).write_bytes(b"synthetic-audio-placeholder")
            if input_kind == "live":
                if not ended:
                    meeting["capture_epochs"] = {"ep1": {"state": "recording", "sources": ["microphone"]}}
                meeting["recordings"] = [{
                    "id": "ep1:microphone",
                    "epoch": "ep1",
                    "source": "microphone",
                    "state": "saved",
                    "path": audio_rel,
                    "duration_ms": 20_000,
                    "started_at": self.clock,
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
                meeting["audio_import"] = {
                    "import_id": "imp1",
                    "state": "completed",
                    "original_path": audio_rel,
                    "original_state": "saved",
                }
            if create_audio_file:
                meeting["recordings"][0]["identity"] = identity(self.output_root / audio_rel)
            if ended:
                meeting["state"] = "ended"
            self.wb.store._put(db, "wb_meeting", mid, meeting)

            source = "microphone" if input_kind == "live" else "file"
            epoch = "ep1" if input_kind == "live" else "imp1"
            segs = segments if segments is not None else [
                ("seg-1", 0, 5000, "今天我们对齐第一季度的接口联调计划。"),
                ("seg-2", 5500, 10500, "前端状态机本周五之前可以完成联调。"),
                ("seg-3", 11000, 16500, "那我这边同步补齐回归测试和文档。"),
                ("seg-4", 17000, 18200, "好的没问题。"),
            ]
            for idx, (sid, start_ms, end_ms, text) in enumerate(segs, start=1):
                self.wb.store._put(db, "wb_segment", f"{mid}:{sid}", {
                    "id": sid,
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
                    "received_at": self.clock + idx,
                })
        return mid

    def _speaker_view(self, mid):
        response = self.client.get(f"/live/v2/meetings/{mid}/speaker-local", headers=self._owner_headers())
        self.assertEqual(response.status_code, 200, response.get_data(as_text=True))
        return response.get_json()

    def _record(self, mid, kind="wb_voice_local_meeting"):
        with self.wb.store.read_transaction() as db:
            return self.wb.store._get(db, kind, mid)

    def _change_segment(self, mid, sid, **changes):
        with self.wb.store.transaction() as db:
            key = f"{mid}:{sid}"
            segment = self.wb.store._get(db, "wb_segment", key)
            segment.update(changes)
            self.wb.store._put(db, "wb_segment", key, segment)

    def _label(self, mid, action, *, segment=None, group=None, view=None, status=200, **fields):
        payload = {"action": action, **fields}
        if segment:
            row = (view or self._speaker_view(mid))["segments"][segment]
            payload.update(segment_id=segment, expected_segment_token=row["segment_state_token"])
        if group:
            groups = (view or self._speaker_view(mid))["groups"]
            row = next(g for g in groups if g["group_id"] == group)
            payload.update(group_id=group, expected_group_token=row["group_state_token"])
        response = self.client.post(
            f"/live/v2/meetings/{mid}/speaker-local/label", headers=self._owner_headers(), json=payload
        )
        self.assertEqual(response.status_code, status, response.get_data(as_text=True))
        return response.get_json()

    def test_remember_during_capture(self):
        self._enable_feature()
        mid = self._create_meeting_with_segments(ended=False)
        with self.wb.store.transaction() as db:
            meeting = self.wb.store._get(db, "wb_meeting", mid)
            meeting["recordings"][0]["state"] = "recording"
            self.wb.store._put(db, "wb_meeting", mid, meeting)
        session = self._live_session(mid)
        self._classify(mid, session, "seg-1")
        self.assertFalse(self._speaker_view(mid)["segments"]["seg-1"]["can_enroll"])
        view = self._label(mid, "name_segment", segment="seg-1", display_name="合成甲", remember_days=180)
        self.assertIn("正在本机", view["voice_notice"])
        legacy = self.client.get("/internal/live/v2/speaker-local/pending", headers=self._native_headers())
        self.assertEqual(legacy.get_json()["enrollments"], [])
        response = self.client.get("/internal/live/v2/speaker-local/pending?bounded_voice=1", headers=self._native_headers())
        item, = response.get_json()["enrollments"]
        self.assertIsNone(item["audio_path"])
        self.assertEqual(item["live_capture"]["session_id"], session)
        with self.wb.store.read_transaction() as db:
            self.assertIsNone(db.execute("SELECT 1 FROM records WHERE kind=? AND id=?",
                                         ("wb_voice_local_profile", item["profile_id"])).fetchone())
        receipt = self.client.post(
            f"/internal/live/v2/speaker-local/samples/{item['sample_id']}/receipt",
            headers=self._native_headers(),
            json={"outcome": "active", "sample_version": 1, "voiced_ms": 4000,
                  "model_generation": "C01E0001-7EAB-44F3-B082-000000008201"},
        )
        self.assertEqual(receipt.status_code, 200, receipt.get_json())
        self.assertEqual(self._record(item["profile_id"], "wb_voice_local_profile")["display_name"], "合成甲")
        self._label(mid, "undo")
        self.assertEqual(self._record(item["sample_id"], "wb_voice_local_sample")["state"], "cleanup_pending")

    def test_close_beats_late_ring_miss_and_same_person_label(self):
        self._enable_feature()
        mid = self._create_meeting_with_segments(ended=False)
        def recording(status):
            with self.wb.store.transaction() as db:
                meeting = self.wb.store._get(db, "wb_meeting", mid)
                meeting["recordings"][0]["state"] = status
                self.wb.store._put(db, "wb_meeting", mid, meeting)
                if status == "saved":
                    self.sl.recording_closed(db, meeting, "ep1", "microphone")
        recording("recording")
        session = self._live_session(mid)
        for key in ("seg-1", "seg-4"):
            self._classify(mid, session, key)
        self._label(mid, "name_segment", segment="seg-1", display_name="合成乙")
        example = self._speaker_view(mid)["segments"]["seg-4"]["voice_example"]
        view = self._label(mid, "name_segment", segment="seg-4", display_name="合成乙",
                           remember_days=30, voice_scope_token=example["token"])
        sid = view["voice_pending"][0]["sample_id"]
        named = self._label(mid, "name_segment", segment="seg-1", display_name="合成乙")
        self.assertEqual(named["voice_pending"], view["voice_pending"])
        recording("saved")
        response = self.client.post(f"/internal/live/v2/speaker-local/samples/{sid}/receipt",
                                    headers=self._native_headers(), json={"outcome": "await_file", "sample_version": 1})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self._record(sid, "wb_voice_local_sample")["state"], "waiting_vault")
        self.assertTrue(self._record(sid, "wb_voice_local_sample")["audio_path"])
        self._label(mid, "name_segment", segment="seg-1", display_name="合成丙")
        self.assertEqual(self._record(sid, "wb_voice_local_sample")["state"], "cleanup_pending")

    def test_short_sentence_freezes_displayed_example_not_future_speech(self):
        self._enable_feature()
        mid = self._create_meeting_with_segments(ended=False)
        session = self._live_session(mid)
        for key in ("seg-1", "seg-4"):
            self._classify(mid, session, key)
        row = self._speaker_view(mid)["segments"]["seg-4"]
        example = row["voice_example"]
        self.assertEqual(example["segment_id"], "seg-1")
        view = self._label(mid, "name_segment", segment="seg-4", display_name="合成甲",
                           remember_days=90, voice_scope_token=example["token"])
        self.assertIn("正在本机", view["voice_notice"])
        self._classify(mid, session, "seg-2")
        pending = self.client.get("/internal/live/v2/speaker-local/pending?bounded_voice=1", headers=self._native_headers())
        item, = pending.get_json()["enrollments"]
        sample = self._record(item["sample_id"], "wb_voice_local_sample")
        self.assertEqual(sample["segment_id"], "seg-1")
        self.assertEqual(sample["choices"], [])

    def test_short_sentence_uses_only_a_confirmed_frozen_selection(self):
        self._enable_feature()
        mid = self._create_meeting_with_segments(ended=False)
        session = self._live_session(mid)
        for key in ("seg-1", "seg-2", "seg-4"):
            self._classify(mid, session, key)
        view = self._label(mid, "name_group", group="L1_m_g1", display_name="合成乙")
        scope = view["segments"]["seg-4"]["voice_scope"]
        self.assertEqual(scope["count"], 3)
        view = self._label(mid, "name_segment", segment="seg-4", display_name="合成乙",
                           remember_days=90, voice_scope_token=scope["token"])
        self.assertIn("正在本机", view["voice_notice"])
        pending = self._speaker_view(mid)["voice_pending"]
        self.assertEqual(len(pending), 1)
        row = pending[0]
        sid = row["sample_id"]
        sample = self._record(sid, "wb_voice_local_sample")
        self.assertIn(sample["segment_id"], ("seg-1", "seg-2"))
        url = f"/internal/live/v2/speaker-local/samples/{sid}/receipt"
        response = self.client.post(url, headers=self._native_headers(),
                                    json={"outcome": "unsuitable", "sample_version": 1})
        self.assertEqual(response.status_code, 200)
        alternate = self._record(sid, "wb_voice_local_sample")
        self.assertEqual({sample["segment_id"], alternate["segment_id"]}, {"seg-1", "seg-2"})
        cancel = self.client.delete(f"/live/v2/speaker-local/profiles/{row['profile_id']}/samples/{sid}",
                                    headers=self._owner_headers(), json={})
        self.assertEqual(cancel.status_code, 200)
        self.assertFalse(self._speaker_view(mid)["voice_pending"])
        self.assertEqual(self.client.post(url, headers=self._native_headers(), json={
            "outcome": "active", "sample_version": 2, "voiced_ms": 3500,
            "model_generation": "C01E0001-7EAB-44F3-B082-000000008201",
        }).status_code, 409)

    def test_live_snapshot_missed_then_file_ready(self):
        self._enable_feature()
        mid = self._create_meeting_with_segments(ended=False)
        with self.wb.store.transaction() as db:
            meeting = self.wb.store._get(db, "wb_meeting", mid)
            meeting["recordings"][0]["state"] = "recording"
            self.wb.store._put(db, "wb_meeting", mid, meeting)
        self._label(mid, "name_segment", segment="seg-1", display_name="合成乙", remember_days=30)
        def jobs():
            return self.client.get("/internal/live/v2/speaker-local/pending?bounded_voice=1",
                                   headers=self._native_headers()).get_json()["enrollments"]
        self.assertFalse(jobs())
        with self.wb.store.transaction() as db:
            meeting["recordings"][0]["state"] = "saved"
            self.wb.store._put(db, "wb_meeting", mid, meeting)
            self.sl.recording_closed(db, meeting, "ep1", "microphone")
        item, = jobs()
        self.assertTrue(item["bounded"])
        self.assertTrue(item["audio_path"])
        self.assertNotIn("live_capture", item)

    def _live_session(self, mid):
        response = self.client.get(
            f"/internal/live/v2/meetings/{mid}/speaker-local/live-config?allocate_session=1&capture_epoch=ep1",
            headers=self._native_headers(),
        )
        session = response.get_json()["live_session_id"]
        self._ack_microphone(mid, session)
        return session

    def _ack_microphone(self, mid, session):
        ack = self.client.post(
            f"/internal/live/v2/meetings/{mid}/speaker-local/live-boundary", headers=self._native_headers(),
            json={"live_session_id": session, "capture_epoch": "ep1", "authorized_start_frames": {"microphone": 0}},
        )
        self.assertTrue(ack.get_json()["accepted"])

    def _classify(self, mid, session, sid, **fields):
        seg = self._record(f"{mid}:{sid}", "wb_segment")
        payload = {k: seg[k] for k in (
            "segment_id", "capture_epoch", "source", "revision", "audio_start_ms", "audio_end_ms",
        )}
        payload.update(live_session_id=session, quality="speech", group="g1")
        payload.update(fields)
        response = self.client.post(
            f"/internal/live/v2/meetings/{mid}/speaker-local/live-segment",
            headers=self._native_headers(), json=payload,
        )
        self.assertEqual(response.status_code, 200, response.get_data(as_text=True))
        return response.get_json()["accepted"]

    def _request_analysis(self, mid):
        # Hand-built historical tracks have no live consent receipt. Grant only this analysis.
        view = self._speaker_view(mid)
        consent = ({"include_history": True, "expected_consent_token": view["consent_token"]}
                   if view["history_consent_required"] else {})
        return self.client.post(f"/live/v2/meetings/{mid}/speaker-local/analyze",
                                headers=self._owner_headers(), json=consent)

    def _reanalyze(self, mid, *, ok=True):
        job = self._request_analysis(mid).get_json()["analysis"]["job_id"]
        url = f"/internal/live/v2/speaker-local/analyze/{job}"
        claim = self.client.post(f"{url}/claim", headers=self._native_headers(), json={}).get_json()
        rows = [
            {"segment_id": seg["segment_id"], "source": track["source"], "epoch": track["epoch"],
             "quality": "speech", "group": "g1"}
            for track in claim["tracks"] for seg in track["segments"]
        ]
        response = self.client.post(
            f"{url}/complete", headers=self._native_headers(),
            json={"ok": ok, "claim_token": claim["claim_token"], "segments": rows if ok else []},
        )
        self.assertEqual(response.status_code, 200, response.get_data(as_text=True))
        return self._speaker_view(mid)

    def _enroll_and_activate(self, mid, segment_id, display_name="合成王工", profile_id=None):
        payload = {
            "meeting_id": mid,
            "segment_id": segment_id,
            "expected_segment_token": self._speaker_view(mid)["segments"][segment_id]["segment_state_token"],
            "expiry_days": 180,
            "consent_confirmed": True,
        }
        if profile_id:
            payload["profile_id"] = profile_id
        else:
            payload["display_name"] = display_name
        r = self.client.post("/live/v2/speaker-local/profiles/enroll", headers=self._owner_headers(), json=payload)
        self.assertEqual(r.status_code, 201, r.get_data(as_text=True))
        data = r.get_json()
        sid = data["sample_id"]
        pid = data["profile_id"]
        rec = self.client.post(
            f"/internal/live/v2/speaker-local/samples/{sid}/receipt",
            headers=self._native_headers(),
            json={
                "sample_version": 1,
                "outcome": "active",
                "model_generation": "C01E0001-7EAB-44F3-B082-000000008201",
                "voiced_ms": 4200,
            },
        )
        self.assertEqual(rec.status_code, 200, rec.get_data(as_text=True))
        return pid, sid

    def _export(self, mid):
        return self.client.post(
            f"/live/v2/meetings/{mid}/speaker-local/named-export", headers=self._owner_headers(), json={},
        ).get_json()["content"]

    def _assert_manual(self, mid, sid, name):
        segment = self._record(f"{mid}:{sid}", "wb_segment")
        state = self._record(mid)
        entry = state["confirmed_segments"][sid]
        basis = [segment[k] for k in ("capture_epoch", "source", "audio_start_ms", "audio_end_ms")]
        self.assertEqual(entry["basis"], basis)
        self.assertEqual(entry["display_name"], name)
        self.assertEqual(entry["provenance"], "manual")
        if sid in state["segment_overrides"]:
            self.assertEqual(state["segment_overrides"][sid]["basis"], basis)

    def _mixed_legacy_meeting(self):
        mid = self._create_meeting_with_segments(ended=False)
        session = self._live_session(mid)
        for i in range(1, 5):
            self.assertTrue(self._classify(mid, session, f"seg-{i}", quality="overlap" if i == 4 else "speech"))
        self._label(mid, "name_segment", segment="seg-2", display_name="丙")
        state = self._record(mid)
        state["legacy_review_groups"] = {"L1_m_g1": {"display_name": "乙"}}
        state["legacy_review_segments"] = {"seg-1": {"display_name": "甲"}}
        with self.wb.store.transaction() as db:
            self.wb.store._put(db, "wb_voice_local_meeting", mid, state)
        return mid

    def test_legacy_import_digest_supports_analysis_and_rejects_replacement(self):
        self._enable_feature()
        mid = self._create_meeting_with_segments(input_kind="audio_file")
        with self.wb.store.transaction() as db:
            meeting = self.wb.store._get(db, "wb_meeting", mid)
            track = meeting["recordings"][0]
            track.pop("identity")
            path = self.output_root / track["path"]
            meeting["audio_import"]["audio_digest"] = hashlib.sha256(path.read_bytes()).hexdigest()
            self.wb.store._put(db, "wb_meeting", mid, meeting)
        consent = f"/live/v2/meetings/{mid}/speaker-local/consent"
        for enabled in (False, True):
            view = self.client.post(consent, headers=self._owner_headers(), json={"enabled": enabled}).get_json()
            self.assertEqual(view["can_analyze"], enabled)
        self.assertTrue(view["segments"]["seg-1"]["can_enroll"])
        self.sl._verified_imports.clear()
        view = self._label(mid, "name_segment", segment="seg-1", view=view, display_name="甲")
        self.assertTrue(view["can_analyze"])
        self.sl._verified_imports.clear()
        result = self.client.post(f"/live/v2/meetings/{mid}/speaker-local/analyze",
                                  headers=self._owner_headers(), json={
                                      "include_history": True, "expected_consent_token": view["consent_token"],
                                  })
        job = result.get_json()["analysis"]["job_id"]
        self.sl._verified_imports.clear()
        claim = self.client.post(f"/internal/live/v2/speaker-local/analyze/{job}/claim",
                                 headers=self._native_headers(), json={})
        self.assertEqual(claim.get_json()["tracks"][0]["audio_identity"], identity(path))
        path.write_bytes(b"substituted synthetic audio")
        view = self._speaker_view(mid)
        self.assertFalse(view["can_analyze"])
        self.assertFalse(view["segments"]["seg-1"]["can_enroll"])
        self.assertEqual(self._request_analysis(mid).status_code, 409)

    def test_missing_short_segment_track_disables_full_analysis(self):
        self._enable_feature()
        mid = self._create_meeting_with_segments()
        self._change_segment(mid, "seg-4", source="system")
        self.assertFalse(self._speaker_view(mid)["can_analyze"])
        self.assertEqual(self._request_analysis(mid).status_code, 409)

    def test_legacy_inherited_review_survives_reanalysis_only_on_previous_members(self):
        self._enable_feature()
        mid = self._mixed_legacy_meeting()
        rows = self._reanalyze(mid)["segments"]
        self.assertEqual(rows["seg-3"]["legacy_review_name"], "乙")
        self.assertEqual(rows["seg-3"]["legacy_review_scope"], "segment")
        self.assertEqual(rows["seg-1"]["legacy_review_name"], "甲")
        self.assertEqual(rows["seg-2"]["display_name"], "丙")
        self.assertNotEqual(rows["seg-4"].get("legacy_review_name"), "乙")

    def test_legacy_row_confirm_or_clear_never_expands_to_the_group(self):
        self._enable_feature()
        mid = self._mixed_legacy_meeting()
        view = self._speaker_view(mid)
        self.assertEqual(view["segments"]["seg-1"]["legacy_review_scope"], "segment")
        self.assertEqual(view["segments"]["seg-3"]["legacy_review_scope"], "group")
        one = self._label(mid, "confirm_legacy_segment", segment="seg-1")
        self._assert_manual(mid, "seg-1", "甲")
        self.assertEqual(one["segments"]["seg-3"]["state"], "legacy_review")
        self.assertNotIn("乙", self._export(mid))
        self._label(mid, "undo")
        cleared = self._label(mid, "clear_legacy_segment", segment="seg-1")
        self.assertEqual(cleared["segments"]["seg-1"]["state"], "anonymous")
        self.assertTrue(self._record(mid)["segment_overrides"]["seg-1"]["cleared"])
        final = self._label(mid, "confirm_legacy_segment", segment="seg-3")
        self._assert_manual(mid, "seg-3", "乙")
        self.assertEqual(final["segments"]["seg-2"]["display_name"], "丙")
        self.assertEqual(self._record(mid)["legacy_review_groups"], {})
        self.assertNotIn("legacy_review_name", final["groups"][0])
        self._label(mid, "undo")
        self._label(mid, "clear_legacy_segment", segment="seg-3")
        self.assertTrue(self._record(mid)["segment_overrides"]["seg-3"]["cleared"])
        self.assertEqual(self._record(mid)["legacy_review_groups"], {})

    def test_legacy_group_protects_independent_names_reviews_and_overlap(self):
        self._enable_feature()
        mid = self._mixed_legacy_meeting()
        group = "L1_m_g1"
        after = self._label(mid, "confirm_legacy_group", group=group)
        self.assertEqual(after["segments"]["seg-1"]["legacy_review_name"], "甲")
        self.assertEqual(after["segments"]["seg-2"]["display_name"], "丙")
        self._assert_manual(mid, "seg-3", "乙")
        self.assertEqual(after["segments"]["seg-4"]["state"], "overlap")
        self.assertEqual(self._export(mid).count("乙**"), 1)
        self._label(mid, "undo")
        after = self._label(mid, "clear_legacy_group", group=group)
        self.assertEqual(after["segments"]["seg-1"]["legacy_review_name"], "甲")
        self.assertEqual(after["segments"]["seg-3"]["state"], "anonymous")
        self._label(mid, "undo")
        self._label(mid, "name_segment", segment="seg-3", display_name="丁")
        state = self._record(mid)
        state["legacy_review_groups"] = {group: {"display_name": "乙"}}
        with self.wb.store.transaction() as db:
            self.wb.store._put(db, "wb_voice_local_meeting", mid, state)
        self.assertNotIn("legacy_review_name", self._speaker_view(mid)["groups"][0])

    def test_legacy_group_does_not_collapse_distinct_missing_profiles_with_same_name(self):
        self._enable_feature()
        mid = self._mixed_legacy_meeting()
        state = self._record(mid)
        state["legacy_review_segments"]["seg-1"] = {"display_name": "乙", "profile_id": "a" * 32}
        state["legacy_review_groups"]["L1_m_g1"]["profile_id"] = "b" * 32
        with self.wb.store.transaction() as db:
            self.wb.store._put(db, "wb_voice_local_meeting", mid, state)
        preview = self._speaker_view(mid)
        self.assertEqual(preview["groups"][0]["legacy_review_count"], 1)
        after = self._label(mid, "confirm_legacy_group", group="L1_m_g1")
        self.assertEqual(after["segments"]["seg-1"]["state"], "legacy_review")
        self.assertEqual(after["segments"]["seg-3"]["state"], "confirmed")
        self.assertEqual(after["groups"][0]["legacy_review_count"], 0)

    def test_tentative_actions_use_current_effective_members_and_precise_row_scope(self):
        self._enable_feature()
        mid = self._create_meeting_with_segments(
            ended=False, segments=[(str(i), i * 3000, (i + 1) * 3000, f"合成第{i}句") for i in range(7)],
        )
        session = self._live_session(mid)
        self._classify(mid, session, "0")
        group = "L1_m_g1"
        self._label(mid, "name_group", group=group, display_name="甲")
        self._assert_manual(mid, "0", "甲")
        for i in range(1, 7):
            self._classify(mid, session, str(i), quality="overlap" if i == 6 else "speech")
        self._label(mid, "clear_segment", segment="1")
        self._label(mid, "name_segment", segment="2", display_name="丙")
        state = self._record(mid)
        state["legacy_review_segments"]["5"] = {"display_name": "旧"}
        with self.wb.store.transaction() as db:
            self.wb.store._put(db, "wb_voice_local_meeting", mid, state)
        before = self._speaker_view(mid)
        self._label(mid, "confirm_tentative_segment", segment="1", status=409)
        one = self._label(mid, "confirm_tentative_segment", segment="3")
        self._assert_manual(mid, "3", "甲")
        self.assertEqual(one["segments"]["4"]["state"], "tentative_group")
        self._label(mid, "confirm_tentative_group", group=group, view=before, status=409)
        all_new = self._label(mid, "confirm_tentative_group", group=group)
        self._assert_manual(mid, "4", "甲")
        rows = all_new["segments"]
        self.assertEqual(rows["1"]["state"], "anonymous")
        self.assertEqual(rows["2"]["display_name"], "丙")
        self.assertEqual(rows["5"]["state"], "legacy_review")
        self.assertEqual(rows["6"]["state"], "overlap")
        self.assertEqual(self._export(mid).count("甲**"), 3)
        self._label(mid, "confirm_tentative_group", group=group, status=409)

    def test_unclassified_finals_are_labelable_before_late_classification(self):
        self._enable_feature()
        mid = self._create_meeting_with_segments(ended=False)
        original = self._speaker_view(mid)
        self.assertEqual(len(original["segments"]), 4)
        self.assertTrue(all(s["state"] == "unresolved" for s in original["segments"].values()))
        self._label(mid, "name_segment", segment="seg-1", display_name="甲")
        self._assert_manual(mid, "seg-1", "甲")
        session = self._live_session(mid)
        self._classify(mid, session, "seg-1")
        self._classify(mid, session, "seg-2")
        self.assertEqual(self._speaker_view(mid)["segments"]["seg-1"]["display_name"], "甲")
        self.assertEqual(self._export(mid).count("甲**"), 1)
        for sid, change in [
            ("seg-2", {"transcript_disputed": True}), ("seg-3", {"type": "transcript.retracted"}),
            ("seg-4", {"audio_end_ms": 1}),
        ]:
            self._change_segment(mid, sid, **change)
            self.assertNotIn(sid, self._speaker_view(mid)["segments"])
            self._label(mid, "name_segment", segment=sid, display_name="乙", view=original, status=409)

    def test_basis_changed_before_live_write_or_reanalysis_downgrades_both_name_sources(self):
        self._enable_feature()
        for use_live in (True, False):
            with self.subTest(use_live=use_live):
                mid = self._create_meeting_with_segments(ended=False)
                session = self._live_session(mid)
                self._classify(mid, session, "seg-1")
                self._label(mid, "name_segment", segment="seg-1", display_name="旧实名")
                self._change_segment(mid, "seg-1", revision=2, text="只修订文字")
                self.assertIn("旧实名", self._export(mid))
                self._change_segment(mid, "seg-1", revision=3, audio_start_ms=5500, audio_end_ms=10500)
                before = self._record(mid)
                self.assertNotIn("旧实名", self._export(mid))
                row = self._speaker_view(mid)["segments"]["seg-1"]
                self.assertEqual(row["state"], "legacy_review")
                self.assertIsNone(row["group"])
                self.assertEqual(before, self._record(mid), "read-only projection must not mutate persisted state")
                if use_live:
                    self.assertTrue(self._classify(mid, session, "seg-1", group="g2"))
                else:
                    self._reanalyze(mid)
                state = self._record(mid)
                self.assertNotIn("seg-1", state["confirmed_segments"])
                self.assertNotIn("seg-1", state["segment_overrides"])
                self.assertEqual(state["legacy_review_segments"]["seg-1"]["reason"], "audio_window_changed")
                self.assertFalse(state["group_labels"])
                self.assertNotIn("旧实名", self._export(mid))

    def test_changed_anchor_removes_stale_tentative_name_despite_another_individual_label(self):
        self._enable_feature()
        mid = self._create_meeting_with_segments(ended=False)
        session = self._live_session(mid)
        self._classify(mid, session, "seg-1")
        self._label(mid, "name_group", group="L1_m_g1", display_name="旧组名")
        for sid in ("seg-2", "seg-3", "seg-4"):
            self._classify(mid, session, sid)
        self._label(mid, "name_segment", segment="seg-2", display_name="另一个人")
        self._label(mid, "clear_segment", segment="seg-4")
        self._change_segment(mid, "seg-1", source="system")
        self._change_segment(mid, "seg-4", capture_epoch="ep2")
        after = self._speaker_view(mid)
        self.assertEqual(after["segments"]["seg-1"]["state"], "legacy_review")
        self.assertEqual(after["segments"]["seg-3"]["state"], "anonymous")
        self.assertEqual(after["segments"]["seg-4"]["state"], "unresolved")
        self._label(mid, "name_segment", segment="seg-3", display_name="确认新名")
        state = self._record(mid)
        self.assertNotIn("seg-1", state["confirmed_segments"])
        self.assertNotIn("seg-4", state["segment_overrides"])
        self.assertFalse(state["group_labels"])

    def test_undo_never_revives_an_unanchored_group_after_live_reclassification(self):
        self._enable_feature()
        mid = self._create_meeting_with_segments(ended=False)
        session = self._live_session(mid)
        self._classify(mid, session, "seg-1")
        self._label(mid, "name_group", group="L1_m_g1", display_name="原姓名")
        self._classify(mid, session, "seg-2")
        self._label(mid, "name_segment", segment="seg-3", display_name="无关标注")
        self._change_segment(mid, "seg-1", audio_start_ms=200)
        self._classify(mid, session, "seg-1", group="g2")
        self.assertEqual(self._speaker_view(mid)["segments"]["seg-2"]["state"], "anonymous")
        restored = self._label(mid, "undo")
        self.assertEqual(restored["segments"]["seg-2"]["state"], "anonymous")
        self.assertNotIn("原姓名", self._export(mid))

    def test_explicit_manual_rename_unlinks_both_records_and_rejects_invalid_profile(self):
        self._enable_feature()
        mid = self._create_meeting_with_segments(ended=False)
        session = self._live_session(mid)
        self._classify(mid, session, "seg-1")
        pid, _ = self._enroll_and_activate(mid, "seg-1", "旧档案")
        self._label(mid, "name_segment", segment="seg-1", profile_id=pid, display_name="旧档案")
        self._label(mid, "name_segment", segment="seg-1", display_name="手改")
        state = self._record(mid)
        for key in ("confirmed_segments", "segment_overrides"):
            self.assertIsNone(state[key]["seg-1"].get("profile_id"))
        self.client.patch(f"/live/v2/speaker-local/profiles/{pid}", headers=self._owner_headers(),
                          json={"action": "rename", "display_name": "旧档案新名"})
        self.assertIn("手改", self._export(mid))
        for field, value in [("owner_id", "other"), ("project_id", "other"), ("state", "forgotten")]:
            altered = self._record(pid, "wb_voice_local_profile")
            with self.wb.store.transaction() as db:
                self.wb.store._put(db, "wb_voice_local_profile", pid, {**altered, field: value})
            self._label(mid, "name_segment", segment="seg-1", profile_id=pid, display_name="无效", status=404)
            with self.wb.store.transaction() as db:
                self.wb.store._put(db, "wb_voice_local_profile", pid, altered)

    def test_undo_cannot_recover_a_suggestion_whose_source_was_recut(self):
        self._enable_feature()
        profile, _ = self._enroll_and_activate(self._create_meeting_with_segments(), "seg-1")
        mid = self._create_meeting_with_segments(ended=False)
        session = self._live_session(mid)
        cfg = self.client.get(f"/internal/live/v2/meetings/{mid}/speaker-local/live-config?capture_epoch=ep1",
                              headers=self._native_headers()).get_json()
        self.assertTrue(self._classify(mid, session, "seg-1", suggested_profile_id=profile, confidence_band="high",
                                       used_match_snapshot_digest=cfg["match_snapshot_digest"]))
        self.assertTrue(self._classify(mid, session, "seg-2"))
        view = self._label(mid, "name_segment", segment="seg-3", display_name="合成丙")
        self.assertEqual(view["segments"]["seg-2"]["state"], "suggested")
        for revision, start in [(2, 150), (3, 0)]:
            self._change_segment(mid, "seg-1", audio_start_ms=start, revision=revision, acoustic_revision=revision)
            with self.wb.store.transaction() as db:
                self.wb.speaker_local.reconcile_changed_audio_in(db, self.wb.store._get(db, "wb_meeting", mid))
        self.assertEqual(self._speaker_view(mid)["segments"]["seg-2"]["state"], "anonymous")
        undone = self._label(mid, "undo")
        self.assertEqual(undone["segments"]["seg-2"]["state"], "anonymous")

    def test_recut_and_return_never_reactivates_old_authorizations(self):
        self._enable_feature()
        mid = self._create_meeting_with_segments(ended=False)
        self._change_segment(mid, "seg-1", acoustic_revision=1)

        def recut(n, start):
            self._change_segment(mid, "seg-1", audio_start_ms=start, revision=n, acoustic_revision=n)
            with self.wb.store.transaction() as db:
                meeting = self.wb.store._get(db, "wb_meeting", mid)
                self.wb.speaker_local.reconcile_changed_audio_in(db, meeting)

        before = self._speaker_view(mid)
        token = before["segments"]["seg-1"]["segment_state_token"]
        saved = self.client.post("/live/v2/speaker-local/profiles/enroll", headers=self._owner_headers(),
                                 json={"meeting_id": mid, "segment_id": "seg-1", "display_name": "合成甲",
                                       "expected_segment_token": token, "consent_confirmed": True})
        self.assertEqual(saved.status_code, 201)
        self._label(mid, "name_segment", segment="seg-1", display_name="合成甲")
        self._label(mid, "name_segment", segment="seg-2", display_name="合成乙")
        origin = self._speaker_view(mid)
        self._change_segment(mid, "seg-1", revision=2, text="仅校正文字")
        self.assertEqual(self._speaker_view(mid)["consent_token"], origin["consent_token"])
        recut(3, 200)
        recut(4, 0)
        after = self._label(mid, "undo")
        self.assertEqual(after["segments"]["seg-1"]["state"], "legacy_review")
        self.assertNotEqual(after["consent_token"], origin["consent_token"])
        self.assertFalse(self.client.get("/internal/live/v2/speaker-local/pending",
                                         headers=self._native_headers()).get_json()["enrollments"])
        self._label(mid, "clear_legacy_segment", segment="seg-1")
        fresh = self._speaker_view(mid)
        recut(5, 100)
        recut(6, 0)
        self.assertNotEqual(self._speaker_view(mid)["segments"]["seg-1"]["segment_state_token"],
                            fresh["segments"]["seg-1"]["segment_state_token"])
        self._label(mid, "name_segment", segment="seg-1", display_name="重试", view=fresh, status=409)

    def test_enrollment_requires_exact_preview_and_rechecks_before_dispatch_and_activation(self):
        self._enable_feature()
        mid = self._create_meeting_with_segments(ended=False)
        session = self._live_session(mid)
        self._classify(mid, session, "seg-1")
        first = self._speaker_view(mid)

        def enroll(**fields):
            return self.client.post(
                "/live/v2/speaker-local/profiles/enroll", headers=self._owner_headers(),
                json={"meeting_id": mid, "segment_id": "seg-1", "display_name": "预览",
                      "consent_confirmed": True, **fields},
            )

        row = first["segments"]["seg-1"]
        token = row["segment_state_token"]
        group = {"group_id": row["group"], "expected_group_token": row["group_state_token"]}
        self.assertEqual(enroll().status_code, 400)
        self.assertEqual(enroll(expected_segment_token=token, consent_confirmed=1).status_code, 400)
        for key, value in group.items():
            self.assertEqual(enroll(expected_segment_token=token, **{key: value}).status_code, 400)
        self._classify(mid, session, "seg-2")
        self.assertEqual(enroll(expected_segment_token=token, **group).status_code, 409)
        self.assertEqual(enroll(expected_segment_token=token, segment_id="seg-2").status_code, 409)
        self._change_segment(mid, "seg-1", audio_start_ms=5500, audio_end_ms=10500)
        stale = enroll(expected_segment_token=token)
        self.assertEqual(stale.status_code, 409)
        self.assertEqual(stale.get_json()["code"], "speaker_state_conflict")
        with self.wb.store.read_transaction() as db:
            for kind in ("wb_voice_local_profile", "wb_voice_local_sample"):
                self.assertFalse(self.wb.store._all(db, kind))
        for dispatch_first in (False, True):
            fresh = self._speaker_view(mid)["segments"]["seg-1"]
            saved = enroll(expected_segment_token=fresh["segment_state_token"])
            self.assertEqual(saved.status_code, 201, saved.get_data(as_text=True))
            sid = saved.get_json()["sample_id"]
            self.assertEqual(self._record(sid, "wb_voice_local_sample")["basis"], ["ep1", "microphone", 5500, 10500])
            if dispatch_first:
                pending = self.client.get("/internal/live/v2/speaker-local/pending", headers=self._native_headers()).get_json()
                self.assertEqual(pending["enrollments"][0]["sample_id"], sid)
            self._change_segment(mid, "seg-1", audio_start_ms=0, audio_end_ms=5000)
            if dispatch_first:
                late = self.client.post(
                    f"/internal/live/v2/speaker-local/samples/{sid}/receipt", headers=self._native_headers(),
                    json={"outcome": "active", "sample_version": 1, "model_generation": "C01E0001-7EAB-44F3-B082-000000008201"},
                )
                self.assertEqual(late.status_code, 409)
                self.assertEqual(self._record(sid, "wb_voice_local_sample")["state"], "cleanup_pending")
            pending = self.client.get("/internal/live/v2/speaker-local/pending", headers=self._native_headers()).get_json()
            self.assertEqual(pending["enrollments"], [])
            self.assertIn(sid, [s["sample_id"] for s in pending["removals"]])
            self._change_segment(mid, "seg-1", audio_start_ms=5500, audio_end_ms=10500)

    def test_group_enrollment_can_name_frozen_scope_without_editing_an_existing_profile(self):
        self._enable_feature()
        mid = self._create_meeting_with_segments(ended=False)
        session = self._live_session(mid)
        pid, _ = self._enroll_and_activate(mid, "seg-1", "甲")
        self._classify(mid, session, "seg-2")
        group = "L1_m_g1"
        view = self._label(mid, "name_group", group=group, display_name="甲", profile_id=pid)
        row = view["segments"]["seg-2"]
        payload = {
            "meeting_id": mid, "segment_id": "seg-2", "profile_id": pid, "consent_confirmed": True,
            "expected_segment_token": row["segment_state_token"],
            "group_id": group, "expected_group_token": row["group_state_token"],
        }
        url = "/live/v2/speaker-local/profiles/enroll"
        conflict = self.client.post(url, headers=self._owner_headers(), json={**payload, "display_name": "乙"})
        self.assertEqual(conflict.status_code, 409)
        result = self.client.post(url, headers=self._owner_headers(), json=payload)
        self.assertEqual(result.status_code, 201, result.get_data(as_text=True))
        self.assertEqual(self._record(pid, "wb_voice_local_profile")["display_name"], "甲")
        self._label(mid, "name_group", group=group, display_name="甲", profile_id=pid, view=view)
        self.assertEqual(self._export(mid).count("甲**"), 1)

    def test_sample_activation_status_matches_request_version_and_rechecks_physical_audio(self):
        self._enable_feature()
        mid = self._create_meeting_with_segments()
        with self.wb.store.read_transaction() as db:
            actor = next(m for m in self.wb.store._all(db, "member") if m["role"] == "agent")
        pid, sid = self._enroll_and_activate(mid, "seg-1")
        self.assertEqual(self.sl.sample_activation_status(actor, sid, 1)["state"], "active")
        self.assertEqual(self.sl.sample_activation_status(actor, sid, 2)["state"], "inactive")
        removed = self.client.delete(
            f"/live/v2/speaker-local/profiles/{pid}/samples/{sid}", headers=self._owner_headers(), json={},
        )
        self.assertEqual(removed.status_code, 200, removed.get_data(as_text=True))
        self.assertEqual(self.sl.sample_activation_status(actor, sid, 1)["state"], "inactive")
        token = self._speaker_view(mid)["segments"]["seg-2"]["segment_state_token"]
        response = self.client.post(
            "/live/v2/speaker-local/profiles/enroll", headers=self._owner_headers(),
            json={"meeting_id": mid, "segment_id": "seg-2", "profile_id": pid, "consent_confirmed": True,
                  "expected_segment_token": token},
        )
        sample = response.get_json()["sample_id"]
        self.assertEqual(self.sl.sample_activation_status(actor, sample, 1)["state"], "pending")
        track = self._record(mid, "wb_meeting")["recordings"][0]
        (self.output_root / track["path"]).write_bytes(b"different-audio")
        self.assertEqual(self.sl.sample_activation_status(actor, sample, 1)["state"], "inactive")
        self.assertEqual(self._record(sample, "wb_voice_local_sample")["state"], "waiting_vault")
        pending = self.client.get("/internal/live/v2/speaker-local/pending", headers=self._native_headers()).get_json()
        self.assertEqual(pending["enrollments"], [])
        self.assertEqual(self._record(sample, "wb_voice_local_sample")["state"], "cleanup_pending")

    def test_disabled_or_reenabled_meeting_cannot_reuse_old_tokens_undo_or_enrollment(self):
        self._enable_feature()
        for master in (True, False):
            with self.subTest(master=master):
                mid = self._create_meeting_with_segments(ended=False)
                session = self._live_session(mid)
                self._classify(mid, session, "seg-1")
                view = self._label(mid, "name_group", group="L1_m_g1", display_name="甲")
                old_row = view["segments"]["seg-1"]
                request = {
                    "meeting_id": mid, "segment_id": "seg-1", "display_name": "甲", "consent_confirmed": True,
                    "expected_segment_token": old_row["segment_state_token"],
                }
                pending = self.client.post(
                    "/live/v2/speaker-local/profiles/enroll", headers=self._owner_headers(), json=request,
                )
                self.assertEqual(pending.status_code, 201)
                sid = pending.get_json()["sample_id"]
                switch = self.client.put if master else self.client.post
                url = "/live/v2/speaker-local/settings" if master else f"/live/v2/meetings/{mid}/speaker-local/consent"
                self.assertEqual(switch(url, headers=self._owner_headers(), json={"enabled": False}).status_code, 200)
                for op in ("undo", "clear_group"):
                    fields = {"group": "L1_m_g1", "view": view} if op == "clear_group" else {}
                    self.assertEqual(self._label(mid, op, **fields, status=409)["code"], "speaker_disabled")
                self.assertFalse(self._speaker_view(mid)["can_undo"])
                self.assertEqual(self._record(sid, "wb_voice_local_sample")["state"], "cleanup_pending")
                self.assertEqual(switch(url, headers=self._owner_headers(), json={"enabled": True}).status_code, 200)
                self._label(mid, "undo", status=409)
                self._label(mid, "clear_group", group="L1_m_g1", view=view, status=409)
                self._label(mid, "clear_segment", segment="seg-1", view=view, status=409)
                self.assertEqual(self.client.post(
                    "/live/v2/speaker-local/profiles/enroll", headers=self._owner_headers(), json=request,
                ).status_code, 409)
                self.assertFalse(self._classify(mid, session, "seg-1"))
                if master:
                    self._enable_feature()

    def test_undo_only_restores_current_generation_and_existing_manual_groups(self):
        self._enable_feature()
        mid = self._create_meeting_with_segments(ended=False)
        session = self._live_session(mid)
        self._classify(mid, session, "seg-1")
        self._classify(mid, session, "seg-2", group="g2")
        view = self._speaker_view(mid)
        self._label(
            mid, "merge_groups", group="L1_m_g1", target_group_id="L1_m_g2",
            expected_target_group_token=view["segments"]["seg-2"]["group_state_token"],
        )
        self.assertEqual(self._record(mid)["segment_overrides"]["seg-1"]["basis"], ["ep1", "microphone", 0, 5000])
        self._label(mid, "name_segment", segment="seg-1", display_name="甲")
        self._classify(mid, session, "seg-2", group="g3")
        undo = self._label(mid, "undo")
        self.assertEqual(undo["segments"]["seg-1"]["group"], "L1_m_g1")
        self._live_session(mid)
        self._label(mid, "undo", status=409)
        self._label(mid, "name_segment", segment="seg-1", display_name="乙")
        self.assertTrue(self._reanalyze(mid, ok=False)["can_undo"])
        self._label(mid, "undo")
        self._label(mid, "name_segment", segment="seg-1", display_name="丙")
        self.assertFalse(self._reanalyze(mid)["can_undo"])
        self.assertEqual(self._record(mid)["history"], [])
        self._label(mid, "undo", status=409)

    def test_live_requires_active_session_real_epoch_and_matching_acoustic_revision(self):
        self._enable_feature()
        mid = self._create_meeting_with_segments(ended=False)
        self.assertFalse(self._classify(mid, "stale", "seg-1"))
        session = self._live_session(mid)
        payload = {
            "capture_epoch": "ep1", "source": "microphone", "segment_id": "seg-1", "revision": 1,
            "live_session_id": session, "audio_start_ms": 0, "audio_end_ms": 5000, "quality": "speech",
        }
        for missing in ("live_session_id", "revision", "audio_start_ms", "audio_end_ms"):
            response = self.client.post(
                f"/internal/live/v2/meetings/{mid}/speaker-local/live-segment", headers=self._native_headers(),
                json={k: v for k, v in payload.items() if k != missing},
            )
            self.assertEqual(response.status_code, 400, missing)
        self.assertFalse(self._classify(mid, session, "seg-1", revision=2))
        self.assertFalse(self._classify(mid, session, "seg-1", group="L1_s_g1"))
        self._change_segment(mid, "seg-1", revision=2, acoustic_revision=1, text="第一处文字精修")
        self.assertTrue(self._classify(mid, session, "seg-1", revision=1))
        self._change_segment(mid, "seg-1", revision=4, acoustic_revision=3, text="换窗再换回后精修")
        self.assertFalse(self._classify(mid, session, "seg-1", revision=1))
        self.assertTrue(self._classify(mid, session, "seg-1", revision=3))
        self._change_segment(mid, "seg-1", capture_epoch="ep2")
        self.assertFalse(self._classify(mid, session, "seg-1"))

    def test_migration_recovers_verified_original_event_but_never_guesses_from_current_audio(self):
        self._enable_feature()
        mid = self._create_meeting_with_segments()
        state = self._record(mid)
        state["schema_version"] = 2
        names = {"seg-1": "可信", "seg-2": "换窗", "seg-3": "缺证", "seg-4": "轨道冲突"}
        state["confirmed_segments"] = {sid: {"display_name": name} for sid, name in names.items()}
        state["segments"] = {"seg-4": {"epoch": "ep1", "source": "system"}}
        with self.wb.store.transaction() as db:
            self.wb.store._put(db, "wb_voice_local_meeting", mid, state)
            meeting = self.wb.store._get(db, "wb_meeting", mid)
            for sid in ("seg-1", "seg-2", "seg-4"):
                original = self.wb.store._get(db, "wb_segment", f"{mid}:{sid}")
                self.wb.store._append(db, meeting, f"test-{sid}", "transcript.final", state["owner_id"], original)
            self.wb.store._put(db, "wb_meeting", mid, meeting)
        self._change_segment(mid, "seg-1", revision=2, text="同时间的精修")
        self._change_segment(mid, "seg-2", revision=2, audio_start_ms=7000)
        rows = self._speaker_view(mid)["segments"]
        self.assertEqual(rows["seg-1"]["state"], "confirmed")
        for sid in ("seg-2", "seg-3", "seg-4"):
            self.assertEqual(rows[sid]["state"], "legacy_review")
            self.assertEqual(rows[sid]["legacy_review_name"], names[sid])
            self.assertNotIn(names[sid], self._export(mid))

    def test_migration_never_uses_latest_classification_to_disambiguate_a_legacy_name(self):
        self._enable_feature()
        for version in (1, 2):
            with self.subTest(version=version):
                mid = self._create_meeting_with_segments()
                state = self._record(mid)
                state["schema_version"] = version
                state["confirmed_segments"] = {"seg-1": {"display_name": "旧姓名"}}
                with self.wb.store.transaction() as db:
                    m = self.wb.store._get(db, "wb_meeting", mid)
                    seg = self.wb.store._get(db, "wb_segment", mid + ":seg-1")
                    self.wb.store._append(db, m, "first", "transcript.final", state["owner_id"], dict(seg))
                    seg.update(revision=2, audio_start_ms=5000, audio_end_ms=10000)
                    self.wb.store._append(db, m, "second", "transcript.final", state["owner_id"], seg)
                    self.wb.store._put(db, "wb_segment", mid + ":seg-1", seg)
                    state["segments"] = {"seg-1": dict(epoch="ep1", source="microphone", group="g1",
                                                       quality="speech", audio_start_ms=5000, audio_end_ms=10000)}
                    self.wb.store._put(db, "wb_voice_local_meeting", mid, state)
                    self.wb.store._put(db, "wb_meeting", mid, m)
                self.assertEqual(self._speaker_view(mid)["segments"]["seg-1"]["state"], "legacy_review")
                self.assertNotIn("旧姓名", self._export(mid))

    def test_v2_explicit_unlink_repairs_the_other_half_of_the_same_manual_name(self):
        self._enable_feature()
        mid = self._create_meeting_with_segments()
        pid = secrets.token_hex(16)
        state = self._record(mid)
        state.update(schema_version=2,
                     segments={"seg-1": dict(epoch="ep1", source="microphone", quality="speech",
                                             audio_start_ms=0, audio_end_ms=5000)},
                     segment_overrides={"seg-1": dict(display_name="用户手改", profile_id=pid)},
                     confirmed_segments={"seg-1": dict(display_name="用户手改", profile_id=None)})
        with self.wb.store.transaction() as db:
            self.wb.store._put(db, "wb_voice_local_meeting", mid, state)
            self.wb.store._put(db, "wb_voice_local_profile", pid, {
                "profile_id": pid, "display_name": "后来改名", "state": "active", "owner_id": state["owner_id"],
                "project_id": state["project_id"], "version": 2,
            })
        self.assertIn("用户手改", self._export(mid))
        self.assertNotIn("后来改名", self._export(mid))
        self.wb.recover(publish=False)
        for field in ("confirmed_segments", "segment_overrides"):
            self.assertIsNone(self._record(mid)[field]["seg-1"].get("profile_id"))

    def test_v1_and_v2_tombstones_scope_verified_manual_basis_and_idempotent_recovery(self):
        self._enable_feature()
        other = self._create_meeting_with_segments()
        for tombstone_scope in ("other", "foreign_owner", "self", "unknown", "unlocated_segment"):
            for version in (1, 2):
                with self.subTest(version=version, tombstone=tombstone_scope):
                    mid = self._create_meeting_with_segments()
                    state = self._record(mid)
                    state["schema_version"] = version
                    state["segments"] = {
                        f"seg-{i}": {"epoch": "ep1", "source": "microphone", "quality": "speech", "group": "g1",
                                     "audio_start_ms": start, "audio_end_ms": end}
                        for i, start, end in [(1, 0, 5000), (2, 5500, 10500), (3, 11000, 16500)]
                    }
                    state["segment_overrides"] = {
                        "seg-1": {"display_name": "无法证实来源"},
                        "seg-2": {"display_name": "人工已证", "provenance": "manual",
                                  "basis": ["ep1", "microphone", 5500, 10500]},
                        "seg-3": {"display_name": "关联样本"},
                        "seg-4": {"display_name": "无历史依据", "provenance": "manual"},
                    }
                    if version == 2:
                        state["confirmed_segments"] = dict(state["segment_overrides"])
                    state["history"] = [{"confirmed_segments": {"seg-1": {"display_name": "旧历史"}}}]
                    self._change_segment(mid, "seg-4", revision=2, audio_start_ms=17500)
                    tomb_id = secrets.token_hex(16)
                    tomb = {"project_id": state["project_id"], "owner_id": state["owner_id"],
                            "profile_id": secrets.token_hex(16), "meeting_id": mid, "state": "removed", "version": 3}
                    if tombstone_scope == "other":
                        tomb["meeting_id"] = other
                    elif tombstone_scope == "foreign_owner":
                        tomb["owner_id"] = "other"
                    elif tombstone_scope in {"unknown", "unlocated_segment"}:
                        tomb.pop("meeting_id")
                        if tombstone_scope == "unlocated_segment":
                            tomb["segment_id"] = "seg-1"
                    with self.wb.store.transaction() as db:
                        self.wb.store._put(db, "wb_voice_local_meeting", mid, state)
                        self.wb.store._put(db, "wb_voice_local_sample", tomb_id, tomb)
                        self.wb.store._put(db, "wb_voice_local_sample", secrets.token_hex(16), {
                            **tomb, "owner_id": state["owner_id"], "meeting_id": mid, "segment_id": "seg-3", "state": "failed",
                        })
                    first = self._speaker_view(mid)
                    self.assertEqual(first["schema_version"], 3)
                    self.assertEqual(self._record(mid), state)
                    untrusted = tombstone_scope in {"self", "unknown", "unlocated_segment"}
                    self.assertEqual(first["segments"]["seg-1"]["state"], "legacy_review" if untrusted else "confirmed")
                    self.assertEqual(first["segments"]["seg-2"]["state"], "confirmed")
                    self.assertEqual(first["segments"]["seg-3"]["state"], "legacy_review")
                    self.assertEqual(first["segments"]["seg-4"]["state"], "legacy_review")
                    self.assertFalse(first["can_undo"])
                    self.wb.recover(publish=False)
                    persisted = self._record(mid)
                    self.assertEqual(persisted["schema_version"], 3)
                    self.assertEqual(persisted["history"], [])
                    self.assertNotIn("seg-3", persisted["segment_overrides"])
                    if not untrusted:
                        retained = persisted["confirmed_segments"]["seg-1"]
                        self.assertEqual(retained["basis"], ["ep1", "microphone", 0, 5000])
                        self.assertNotEqual(retained.get("provenance"), "manual")
                    self.assertEqual(self._record(tomb_id, "wb_voice_local_sample"), tomb)
                    self.wb.recover(publish=False)
                    self.assertEqual(self._record(mid), persisted)
                    self.assertEqual(first["segments"], self._speaker_view(mid)["segments"])

    def test_disabled_by_default_and_blocks_without_opt_in(self):
        home = self.client.get("/live/v2/home", headers=self._owner_headers()).get_json()
        self.assertTrue(home["capabilities"]["speaker_local_available"])
        self.assertFalse(home["capabilities"]["speaker_local_enabled"])

        cfg = self.client.get("/live/v2/speaker-local/settings", headers=self._owner_headers()).get_json()
        self.assertFalse(cfg["enabled"])
        self.assertFalse(cfg["auto_enable_new_meetings"])

        mid = self._create_meeting_with_segments()
        r1 = self.client.post(f"/live/v2/meetings/{mid}/speaker-local/analyze", headers=self._owner_headers(), json={})
        self.assertEqual(r1.status_code, 409)
        r2 = self.client.post(
            "/live/v2/speaker-local/profiles/enroll",
            headers=self._owner_headers(),
            json={"meeting_id": mid, "segment_id": "seg-1", "display_name": "合成甲", "expiry_days": 180,
                  "consent_confirmed": True, "expected_segment_token": "disabled-preview"},
        )
        self.assertEqual(r2.status_code, 409)
        live_cfg = self.client.get(f"/internal/live/v2/meetings/{mid}/speaker-local/live-config", headers=self._native_headers()).get_json()
        self.assertFalse(live_cfg["enabled"])

    def test_auth_boundaries_reject_wrong_token_or_role(self):
        r_bad_tok = self.client.get("/internal/live/v2/speaker-local/pending", headers=self._native_headers("wrong-token"))
        self.assertEqual(r_bad_tok.status_code, 404)
        r_agent_owner = self.client.get("/live/v2/speaker-local/profiles", headers={"Authorization": f"Bearer {self.agent_token}"})
        self.assertEqual(r_agent_owner.status_code, 404)

    def test_full_end_to_end_analysis_enrollment_suggestion_undo_and_deletion(self):
        self._enable_feature(auto_enable=True, live_suggestions=True)

        # New audio_file meeting auto-enables on create (R11 / F11).
        mid_a = self._create_meeting_with_segments(title="合成会议A", input_kind="audio_file", ended=True)
        init_view = self.client.get(f"/live/v2/meetings/{mid_a}/speaker-local", headers=self._owner_headers()).get_json()
        self.assertTrue(init_view["enabled"])

        r_ana = self._request_analysis(mid_a)
        self.assertEqual(r_ana.status_code, 200)
        job_id = r_ana.get_json()["analysis"]["job_id"]

        claim = self.client.post(f"/internal/live/v2/speaker-local/analyze/{job_id}/claim", headers=self._native_headers(), json={}).get_json()
        self.assertEqual(len(claim["tracks"]), 1)
        self.assertEqual(len(claim["tracks"][0]["segments"]), 4)
        claim_token = claim["claim_token"]

        comp = self.client.post(
            f"/internal/live/v2/speaker-local/analyze/{job_id}/complete",
            headers=self._native_headers(),
            json={
                "ok": True,
                "claim_token": claim_token,
                "segments": [
                    {"segment_id": "seg-1", "epoch": "imp1", "source": "file", "quality": "speech", "group": "g1", "voiced_ms": 4200},
                    {"segment_id": "seg-2", "epoch": "imp1", "source": "file", "quality": "speech", "group": "g2", "voiced_ms": 4000},
                    {"segment_id": "seg-3", "epoch": "imp1", "source": "file", "quality": "speech", "group": "g1", "voiced_ms": 4800},
                    {"segment_id": "seg-4", "epoch": "imp1", "source": "file", "quality": "overlap", "group": None, "voiced_ms": 900},
                ],
                "group_suggestions": {},
            },
        )
        self.assertEqual(comp.status_code, 200, comp.get_data(as_text=True))

        view_a = self.client.get(f"/live/v2/meetings/{mid_a}/speaker-local", headers=self._owner_headers()).get_json()
        self.assertEqual(len(view_a["groups"]), 2)
        self.assertEqual(view_a["groups"][0]["group_id"], "A_1_g1")
        self.assertEqual(view_a["segments"]["seg-1"]["state"], "anonymous")
        self.assertEqual(view_a["segments"]["seg-4"]["state"], "overlap")
        self.assertFalse(view_a["segments"]["seg-4"]["can_enroll"])

        # F03 / R03: Enroll voiceprint from seg-1 MUST NOT implicitly mutate meeting labels!
        pid, sid = self._enroll_and_activate(mid_a, "seg-1", "合成王工")
        view_a_after = self.client.get(f"/live/v2/meetings/{mid_a}/speaker-local", headers=self._owner_headers()).get_json()
        self.assertEqual(view_a_after["segments"]["seg-1"]["state"], "anonymous")
        self.assertEqual(view_a_after["segments"]["seg-3"]["state"], "anonymous")

        # Short segment (<2.5s) fails enrollment.
        short_enroll = self.client.post(
            "/live/v2/speaker-local/profiles/enroll",
            headers=self._owner_headers(),
            json={"meeting_id": mid_a, "segment_id": "seg-4", "display_name": "短句", "expiry_days": 90,
                  "consent_confirmed": True, "expected_segment_token": view_a["segments"]["seg-4"]["segment_state_token"]},
        )
        self.assertEqual(short_enroll.status_code, 409)

        # Anonymous snapshot never polluted by speaker names.
        snap_a = self.client.get(f"/live/v2/meetings/{mid_a}/snapshot", headers=self._owner_headers()).get_json()
        for seg in snap_a["segments"]:
            self.assertNotIn("合成王工", json.dumps(seg, ensure_ascii=False))

        # Meeting B (live active): auto-enabled on create, allocates live_session_id, ingests suggestion, confirms & undoes!
        mid_b = self._create_meeting_with_segments(title="合成会议B", input_kind="live", ended=False)
        lcfg = self.client.get(
            f"/internal/live/v2/meetings/{mid_b}/speaker-local/live-config?allocate_session=1&capture_epoch=ep1",
            headers=self._native_headers(),
        ).get_json()
        self.assertTrue(lcfg["enabled"])
        self.assertTrue(lcfg["live_session_id"].startswith("ls_1_"))
        self.assertEqual(len(lcfg["active_samples"]), 1)
        self._ack_microphone(mid_b, lcfg["live_session_id"])
        digest_b = lcfg["match_snapshot_digest"]

        live_seg = self.client.post(
            f"/internal/live/v2/meetings/{mid_b}/speaker-local/live-segment",
            headers=self._native_headers(),
            json={
                "capture_epoch": "ep1",
                "live_session_id": lcfg["live_session_id"],
                "source": "microphone",
                "segment_id": "seg-1",
                "revision": 1,
                "audio_start_ms": 0,
                "audio_end_ms": 5000,
                "quality": "speech",
                "group": "g1",
                "voiced_ms": 4100,
                "suggested_profile_id": pid,
                "confidence_band": "high",
                "used_match_snapshot_digest": digest_b,
            },
        )
        self.assertEqual(live_seg.status_code, 200)
        self.assertTrue(live_seg.get_json()["accepted"])
        ns_gid = live_seg.get_json()["group"]
        self.assertEqual(ns_gid, "L1_m_g1")

        view_b = self.client.get(f"/live/v2/meetings/{mid_b}/speaker-local", headers=self._owner_headers()).get_json()
        self.assertEqual(view_b["segments"]["seg-1"]["state"], "suggested")
        self.assertEqual(view_b["segments"]["seg-1"]["suggested_name"], "合成王工")
        grp_token = view_b["groups"][0]["group_state_token"]

        # Named export excludes unconfirmed suggestion.
        exp_before = self.client.post(f"/live/v2/meetings/{mid_b}/speaker-local/named-export", headers=self._owner_headers(), json={}).get_json()
        self.assertNotIn("合成王工", exp_before["content"])

        # Owner confirms suggestion with profile_id + expected_group_token.
        confirmed = self.client.post(
            f"/live/v2/meetings/{mid_b}/speaker-local/label",
            headers=self._owner_headers(),
            json={
                "action": "confirm_suggestion",
                "group_id": ns_gid,
                "profile_id": pid,
                "expected_group_token": grp_token,
            },
        )
        self.assertEqual(confirmed.status_code, 200, confirmed.get_data(as_text=True))
        self.assertEqual(confirmed.get_json()["segments"]["seg-1"]["state"], "confirmed")
        self._assert_manual(mid_b, "seg-1", "合成王工")
        exp_after = self.client.post(f"/live/v2/meetings/{mid_b}/speaker-local/named-export", headers=self._owner_headers(), json={}).get_json()
        self.assertIn("合成王工", exp_after["content"])

        undone = self.client.post(
            f"/live/v2/meetings/{mid_b}/speaker-local/label",
            headers=self._owner_headers(),
            json={"action": "undo"},
        ).get_json()
        self.assertEqual(undone["segments"]["seg-1"]["state"], "suggested")

        # Reject suggestion hides it permanently (even across group ID changes!).
        rej_token = undone["groups"][0]["group_state_token"]
        rejected = self.client.post(
            f"/live/v2/meetings/{mid_b}/speaker-local/label",
            headers=self._owner_headers(),
            json={"action": "reject_suggestion", "group_id": ns_gid, "profile_id": pid, "expected_group_token": rej_token},
        ).get_json()
        self.assertEqual(rejected["segments"]["seg-1"]["state"], "anonymous")

        # Deleting source meeting A triggers cleanup_pending for vault sample!
        del_r = self.client.delete(
            f"/live/v2/meetings/{mid_a}",
            headers=self._owner_headers(),
            json={"confirmation": mid_a},
        )
        self.assertEqual(del_r.status_code, 200, del_r.get_data(as_text=True))
        pending3 = self.client.get("/internal/live/v2/speaker-local/pending", headers=self._native_headers()).get_json()
        self.assertEqual(len(pending3["removals"]), 1)
        self.assertEqual(pending3["removals"][0]["sample_id"], sid)

        rm_rec = self.client.post(
            f"/internal/live/v2/speaker-local/samples/{sid}/receipt",
            headers=self._native_headers(),
            json={"sample_version": pending3["removals"][0]["sample_version"], "outcome": "removed"},
        )
        self.assertEqual(rm_rec.status_code, 200)
        self.assertEqual(rm_rec.get_json()["state"], "removed")

    def test_f01_canonical_segment_id_and_qwen_two_pass_refinement_dedup(self):
        """F01 + Blind Spot 4: Workbench.audio returns canonical_segment_id & suppresses Pass-2 pure-text re-classification."""
        self._enable_feature(auto_enable=True, live_suggestions=True)
        r_m = self.client.post(
            "/live/v2/meetings",
            headers=self._owner_headers(),
            json={"title": "实时双轨测试", "data_scope": "real", "input_kind": "live"},
        )
        mid = r_m.get_json()["id"]
        epoch = "ep-dual-01"
        cap = self.client.post(
            f"/internal/live/v2/meetings/{mid}/recordings",
            headers={**self._native_headers(), "X-ZSJH-Speech-Token": self.local_token},
            json={"recording_id": epoch, "sources": ["microphone", "system"], "speaker_ready": True,
                  "settings_revision": self.wb.provider_settings.current.revision},
        )
        self.assertEqual(cap.status_code, 200, cap.get_data(as_text=True))

        # Both microphone and system emit short segment_id "s1"!
        ev_mic = {
            "meeting_id": mid,
            "type": "transcript.final",
            "capture_epoch": epoch,
            "source": "microphone",
            "stream_id": f"microphone-{epoch}",
            "seq": 1,
            "occurred_at": "2026-12-22T08:00:00Z",
            "segment_id": "s1",
            "revision": 1,
            "audio_start_ms": 0,
            "audio_end_ms": 4000,
            "text": "本地麦克风初转写",
            "code": "pending_refinement",
            "provider": "apple_local",
        }
        res_mic = self.client.post(
            f"/internal/live/v2/meetings/{mid}/audio-events",
            headers={"Authorization": f"Bearer {self.agent_token}"},
            json=ev_mic,
        )
        self.assertEqual(res_mic.status_code, 200, res_mic.get_data(as_text=True))
        mic_body = res_mic.get_json()
        self.assertEqual(mic_body["canonical_segment_id"], f"{epoch}:microphone-{epoch}:s1")
        self.assertTrue(mic_body["needs_acoustic_classification"])

        # Pass-2 qwen_local text-only refinement with identical audio window -> needs_acoustic_classification=False!
        ev_mic_p2 = {
            **ev_mic,
            "seq": 2,
            "revision": 2,
            "supersedes_revision": 1,
            "text": "本地麦克风精修文本",
            "code": "refined",
            "provider": "qwen_local",
        }
        res_mic_p2 = self.client.post(
            f"/internal/live/v2/meetings/{mid}/audio-events",
            headers={"Authorization": f"Bearer {self.agent_token}"},
            json=ev_mic_p2,
        )
        self.assertEqual(res_mic_p2.status_code, 200, res_mic_p2.get_data(as_text=True))
        self.assertFalse(res_mic_p2.get_json()["needs_acoustic_classification"])
        self.assertEqual(res_mic_p2.get_json()["current_revision"], 2)

        # Out-of-order duplicate replay of Pass-1 after Pass-2 -> current_revision=2, needs_acoustic_classification=False!
        res_replay = self.client.post(
            f"/internal/live/v2/meetings/{mid}/audio-events",
            headers={"Authorization": f"Bearer {self.agent_token}"},
            json=ev_mic,
        )
        self.assertEqual(res_replay.status_code, 200)
        self.assertEqual(res_replay.get_json()["current_revision"], 2)
        self.assertFalse(res_replay.get_json()["needs_acoustic_classification"])

        # System track also emits short segment_id "s1" without colliding!
        ev_sys = {
            "meeting_id": mid,
            "type": "transcript.final",
            "capture_epoch": epoch,
            "source": "system",
            "stream_id": f"system-{epoch}",
            "seq": 1,
            "occurred_at": "2026-12-22T08:00:01Z",
            "segment_id": "s1",
            "revision": 1,
            "audio_start_ms": 500,
            "audio_end_ms": 4500,
            "text": "远端电脑声音原话",
            "provider": "apple_local",
        }
        res_sys = self.client.post(
            f"/internal/live/v2/meetings/{mid}/audio-events",
            headers={"Authorization": f"Bearer {self.agent_token}"},
            json=ev_sys,
        )
        self.assertEqual(res_sys.status_code, 200)
        sys_body = res_sys.get_json()
        self.assertEqual(sys_body["canonical_segment_id"], f"{epoch}:system-{epoch}:s1")
        self.assertTrue(sys_body["needs_acoustic_classification"])

        lcfg = self.client.get(
            f"/internal/live/v2/meetings/{mid}/speaker-local/live-config?capture_epoch={epoch}",
            headers=self._native_headers(),
        ).get_json()
        sess = lcfg["live_session_id"]

        # Short uncanonicalized "s1" MUST be rejected!
        bad_short = self.client.post(
            f"/internal/live/v2/meetings/{mid}/speaker-local/live-segment",
            headers=self._native_headers(),
            json={"capture_epoch": epoch, "live_session_id": sess, "source": "microphone", "segment_id": "s1",
                  "revision": 1, "audio_start_ms": 0, "audio_end_ms": 4000, "quality": "speech", "group": "g1", "voiced_ms": 3000},
        ).get_json()
        self.assertFalse(bad_short["accepted"])

        # Canonical mic & sys both succeed into distinct L1_m_g1 & L1_s_g1.
        ok_mic = self.client.post(
            f"/internal/live/v2/meetings/{mid}/speaker-local/live-segment",
            headers=self._native_headers(),
            json={
                "capture_epoch": epoch, "live_session_id": sess, "source": "microphone",
                "segment_id": mic_body["canonical_segment_id"], "revision": 1, "audio_start_ms": 0, "audio_end_ms": 4000,
                "quality": "speech", "group": "g1", "voiced_ms": 3600,
            },
        ).get_json()
        ok_sys = self.client.post(
            f"/internal/live/v2/meetings/{mid}/speaker-local/live-segment",
            headers=self._native_headers(),
            json={
                "capture_epoch": epoch, "live_session_id": sess, "source": "system",
                "segment_id": sys_body["canonical_segment_id"], "revision": 1, "audio_start_ms": 500, "audio_end_ms": 4500,
                "quality": "speech", "group": "g1", "voiced_ms": 3500,
            },
        ).get_json()
        self.assertTrue(ok_mic["accepted"] and ok_sys["accepted"])
        self.assertEqual(ok_mic["group"], "L1_m_g1")
        self.assertEqual(ok_sys["group"], "L1_s_g1")

        # Late unresolved for exact same window MUST NOT downgrade existing speech!
        late_unres = self.client.post(
            f"/internal/live/v2/meetings/{mid}/speaker-local/live-segment",
            headers=self._native_headers(),
            json={
                "capture_epoch": epoch, "live_session_id": sess, "source": "microphone",
                "segment_id": mic_body["canonical_segment_id"], "revision": 1, "audio_start_ms": 0, "audio_end_ms": 4000,
                "quality": "unresolved", "group": None, "voiced_ms": 0,
            },
        ).get_json()
        self.assertFalse(late_unres["accepted"])
        view = self.client.get(f"/live/v2/meetings/{mid}/speaker-local", headers=self._owner_headers()).get_json()
        self.assertEqual(view["segments"][mic_body["canonical_segment_id"]]["group"], "L1_m_g1")
        self.assertEqual(view["segments"][sys_body["canonical_segment_id"]]["group"], "L1_s_g1")

    def test_f02_route_scoped_2mib_payload_and_completeness_integrity(self):
        """F02 + G6: 583-segment >100 KB payload passes on /complete (413 stays on other routes); partial/duplicate/missing-track rejected."""
        self._enable_feature()
        # 583 UUID-prefixed segments (~104 KB JSON).
        ep = "AAAAAAAA-BBBB-CCCC-DDDD-EEEEEEEEEEEE"
        segs = [(f"{ep}:microphone-{ep}:s{i}", i * 5000, i * 5000 + 4000, f"合成长会第 {i} 句。") for i in range(1, 584)]
        mid = self._create_meeting_with_segments(title="62分钟长会583段", input_kind="audio_file", ended=True, segments=segs)
        r_ana = self._request_analysis(mid)
        self.assertEqual(r_ana.status_code, 200)
        job_id = r_ana.get_json()["analysis"]["job_id"]
        claim = self.client.post(f"/internal/live/v2/speaker-local/analyze/{job_id}/claim", headers=self._native_headers(), json={}).get_json()
        ctok = claim["claim_token"]

        # Partial result (only 1 of 583 segments) MUST be rejected HTTP 400!
        r_partial = self.client.post(
            f"/internal/live/v2/speaker-local/analyze/{job_id}/complete",
            headers=self._native_headers(),
            json={
                "ok": True,
                "claim_token": ctok,
                "segments": [{"segment_id": segs[0][0], "epoch": "imp1", "source": "file", "quality": "speech", "group": "g1", "voiced_ms": 3000}],
            },
        )
        self.assertEqual(r_partial.status_code, 400)

        # Full 583-segment compact payload (>100 KB) succeeds HTTP 200!
        full_rows = [
            {"segment_id": sid, "epoch": "imp1", "source": "file", "quality": "speech", "group": f"g{(idx % 3) + 1}", "voiced_ms": 3500}
            for idx, (sid, _, _, _) in enumerate(segs)
        ]
        raw_bytes = len(json.dumps({"ok": True, "claim_token": ctok, "segments": full_rows}).encode("utf-8"))
        self.assertGreater(raw_bytes, 65536)
        r_ok = self.client.post(
            f"/internal/live/v2/speaker-local/analyze/{job_id}/complete",
            headers=self._native_headers(),
            json={"ok": True, "claim_token": ctok, "segments": full_rows, "diagnostics": {"engine_ms": 18200, "payload_bytes": raw_bytes}},
        )
        self.assertEqual(r_ok.status_code, 200, r_ok.get_data(as_text=True))

        # Idempotent retry of same completed claim_token returns HTTP 200 without degrading.
        r_retry = self.client.post(
            f"/internal/live/v2/speaker-local/analyze/{job_id}/complete",
            headers=self._native_headers(),
            json={"ok": True, "claim_token": ctok, "segments": full_rows},
        )
        self.assertEqual(r_retry.status_code, 200)

        # Other routes STILL enforce 64 KiB limit!
        r_413 = self.client.put(
            "/live/v2/speaker-local/settings",
            headers=self._owner_headers(),
            data=json.dumps({"enabled": True, "pad": "x" * 70_000}),
            content_type="application/json",
        )
        self.assertEqual(r_413.status_code, 413)

        # Missing track pre-flight guard (4 segments: 3 mic + 1 system, only mic file saved -> 409!).
        mid_miss = self._create_meeting_with_segments(title="缺轨测试", input_kind="live", ended=True)
        with self.wb.store.transaction() as db:
            self.wb.store._put(db, "wb_segment", f"{mid_miss}:sys-1", {
                "id": "sys-1", "meeting_id": mid_miss, "segment_id": "sys-1",
                "type": "transcript.final", "revision": 1, "capture_epoch": "ep1",
                "source": "system", "stream_id": "system-ep1", "audio_start_ms": 1000, "audio_end_ms": 4000,
                "text": "缺失系统音频轨的发言", "event_seq": 5, "received_at": self.clock + 5,
            })
        r_miss = self.client.post(f"/live/v2/meetings/{mid_miss}/speaker-local/analyze", headers=self._owner_headers(), json={})
        self.assertEqual(r_miss.status_code, 409)

    def test_g1_preview_only_confirmation_tentative_group_and_reanalysis_rescue(self):
        """G1 (V1.2 L91): Confirming 3 utterances keeps subsequent 80 live utterances tentative_group; offline reanalysis rescues mis-clustered interruption."""
        self._enable_feature()
        segs = [(f"s{i}", i * 4000, i * 4000 + 3500, f"会议原话 {i}") for i in range(1, 16)]
        mid = self._create_meeting_with_segments(title="预览确认铁律测试", input_kind="live", ended=False, segments=segs)
        lcfg = self.client.get(
            f"/internal/live/v2/meetings/{mid}/speaker-local/live-config?allocate_session=1&capture_epoch=ep1",
            headers=self._native_headers(),
        ).get_json()
        sess1 = lcfg["live_session_id"]
        self._ack_microphone(mid, sess1)

        # First 3 utterances land in L1_m_g1; host previews & confirms them as "王工".
        for sid, s_ms, e_ms, _ in segs[:3]:
            self.client.post(
                f"/internal/live/v2/meetings/{mid}/speaker-local/live-segment",
                headers=self._native_headers(),
                json={"capture_epoch": "ep1", "live_session_id": sess1, "source": "microphone", "segment_id": sid,
                      "revision": 1, "audio_start_ms": s_ms, "audio_end_ms": e_ms, "quality": "speech", "group": "g1", "voiced_ms": 3000},
            )
        v1 = self.client.get(f"/live/v2/meetings/{mid}/speaker-local", headers=self._owner_headers()).get_json()
        tok = v1["groups"][0]["group_state_token"]
        self.assertEqual(
            self.client.post(
                f"/live/v2/meetings/{mid}/speaker-local/label",
                headers=self._owner_headers(),
                json={"action": "name_group", "group_id": "L1_m_g1", "display_name": "王工", "expected_group_token": tok},
            ).status_code,
            200,
        )

        # Utterances s4..s15 arrive later in L1_m_g1 (suppose s4 is actually an interruption by "乙" mis-clustered live!).
        for sid, s_ms, e_ms, _ in segs[3:]:
            self.client.post(
                f"/internal/live/v2/meetings/{mid}/speaker-local/live-segment",
                headers=self._native_headers(),
                json={"capture_epoch": "ep1", "live_session_id": sess1, "source": "microphone", "segment_id": sid,
                      "revision": 1, "audio_start_ms": s_ms, "audio_end_ms": e_ms, "quality": "speech", "group": "g1", "voiced_ms": 3000},
            )
        v2 = self.client.get(f"/live/v2/meetings/{mid}/speaker-local", headers=self._owner_headers()).get_json()
        for sid in ("s1", "s2", "s3"):
            self.assertEqual(v2["segments"][sid]["state"], "confirmed")
        for sid in ("s4", "s5", "s15"):
            self.assertEqual(v2["segments"][sid]["state"], "tentative_group")
            self.assertEqual(v2["segments"][sid]["tentative_display_name"], "王工")
        self.assertEqual(v2["groups"][0]["confirmed_count"], 3)
        self.assertEqual(v2["groups"][0]["tentative_count"], 12)

        # Named export MUST attribute ONLY s1..s3 to "王工", NEVER unpreviewed s4..s15!
        exp = self.client.post(f"/live/v2/meetings/{mid}/speaker-local/named-export", headers=self._owner_headers(), json={}).get_json()["content"]
        self.assertEqual(exp.count("王工**："), 3)

        # Same-epoch toggle OFF then ON allocates L2_m_g1 (zero collision with L1_m_g1!).
        self.client.post(f"/live/v2/meetings/{mid}/speaker-local/consent", headers=self._owner_headers(), json={"enabled": False})
        self.client.post(f"/live/v2/meetings/{mid}/speaker-local/consent", headers=self._owner_headers(), json={"enabled": True})
        lcfg2 = self.client.get(
            f"/internal/live/v2/meetings/{mid}/speaker-local/live-config?allocate_session=1&capture_epoch=ep1",
            headers=self._native_headers(),
        ).get_json()
        self.assertTrue(lcfg2["live_session_id"].startswith("ls_2_"))

        # Offline re-analysis correctly separates s4 ("乙") into g2, while keeping s1..s3 + s5..s15 in g1!
        r_ana = self._request_analysis(mid)
        job_id = r_ana.get_json()["analysis"]["job_id"]
        claim = self.client.post(f"/internal/live/v2/speaker-local/analyze/{job_id}/claim", headers=self._native_headers(), json={}).get_json()
        rows = [
            {"segment_id": sid, "epoch": "ep1", "source": "microphone", "quality": "speech", "group": "g2" if sid == "s4" else "g1", "voiced_ms": 3000}
            for sid, _, _, _ in segs
        ]
        comp = self.client.post(
            f"/internal/live/v2/speaker-local/analyze/{job_id}/complete",
            headers=self._native_headers(),
            json={"ok": True, "claim_token": claim["claim_token"], "segments": rows},
        )
        self.assertEqual(comp.status_code, 200)
        v3 = self.client.get(f"/live/v2/meetings/{mid}/speaker-local", headers=self._owner_headers()).get_json()
        # s4 was rescued into A_1_g2 as anonymous (NOT stuck as "王工"!).
        self.assertEqual(v3["segments"]["s4"]["group"], "A_1_g2")
        self.assertEqual(v3["segments"]["s4"]["state"], "anonymous")
        # s1..s3 stayed confirmed "王工"; s5..s15 are tentative_group on A_1_g1 ready for 1-click confirmation!
        for sid in ("s1", "s2", "s3"):
            self.assertEqual(v3["segments"][sid]["state"], "confirmed")
        self.assertEqual(v3["segments"]["s5"]["state"], "tentative_group")
        self.assertEqual(v3["segments"]["s5"]["tentative_display_name"], "王工")

    def test_g2_build82_legacy_v1_migration_safety_and_idempotency(self):
        """G2: Legacy build-82 tainted labels demote to legacy_review (not exported); cleared names stay cleared; manual pure override kept; v1 undo cleared."""
        self._enable_feature()
        mid = self._create_meeting_with_segments(title="旧库迁移测试", input_kind="audio_file", ended=True)
        # Seed a failed enrollment sample on seg-1 (build 82 F03 ungrouped branch) & active sample on seg-2 (cleared later).
        with self.wb.store.transaction() as db:
            owner_id = next(m["id"] for m in self.wb.store._all(db, "member") if m["role"] == "owner")
            pid = secrets.token_hex(16)
            proj_id = self.wb.store._get(db, "wb_meeting", mid)["project_id"]
            self.wb.store._put(db, "wb_voice_local_profile", pid, {
                "project_id": proj_id, "owner_id": owner_id, "display_name": "旧甲", "state": "active", "version": 1,
            })
            self.wb.store._put(db, "wb_voice_local_sample", secrets.token_hex(16), {
                "project_id": proj_id, "owner_id": owner_id, "profile_id": pid,
                "meeting_id": mid, "segment_id": "seg-1", "state": "failed", "version": 2,
            })
            self.wb.store._put(db, "wb_voice_local_sample", secrets.token_hex(16), {
                "project_id": proj_id, "owner_id": owner_id, "profile_id": pid,
                "meeting_id": mid, "segment_id": "seg-2", "state": "active", "version": 2,
                "model_generation": "C01E0001-7EAB-44F3-B082-000000008201", "expires_at": self.clock + 86400,
            })
            # Inject raw build-82 (no schema_version) meeting state.
            self.wb.store._put(db, "wb_voice_local_meeting", mid, {
                "project_id": proj_id, "owner_id": owner_id, "meeting_id": mid,
                "enabled": True, "match_enabled": True, "version": 4,
                "analysis_job": {"state": "completed"},
                "segments": {
                    "seg-1": {"quality": "speech", "group": None, "voiced_ms": 4000, "source": "file",
                              "epoch": "imp1", "audio_start_ms": 0, "audio_end_ms": 5000},
                    "seg-2": {"quality": "speech", "group": "g2", "voiced_ms": 4000, "source": "file",
                              "epoch": "imp1", "audio_start_ms": 5500, "audio_end_ms": 10500},
                    "seg-3": {"quality": "speech", "group": "g1", "voiced_ms": 4000, "source": "file",
                              "epoch": "imp1", "audio_start_ms": 11000, "audio_end_ms": 16500},
                    "seg-4": {"quality": "speech", "group": "g1", "voiced_ms": 3000, "source": "file",
                              "epoch": "imp1", "audio_start_ms": 17000, "audio_end_ms": 18200},
                },
                "group_labels": {"g1": {"display_name": "旧组污染名", "confirmed": True}},
                "segment_overrides": {
                    "seg-1": {"display_name": "旧甲"},          # tainted by failed sample on seg-1 -> legacy_review
                    "seg-2": {"cleared": True},                  # explicitly cleared -> MUST stay anonymous even with active sample!
                    "seg-3": {"display_name": "纯手工单句名"},   # no sample on seg-3 -> preserved as confirmed!
                    "seg-4": {"manual_group": "ghost_g99"},      # orphaned manual_group -> stripped!
                },
                "group_suggestions": {},
                "rejected_suggestions": {},
                "history": [{"group_labels": {"g2": {"display_name": "绝不应恢复"}}}],
            })

        view1 = self.client.get(f"/live/v2/meetings/{mid}/speaker-local", headers=self._owner_headers()).get_json()
        self.assertEqual(view1["segments"]["seg-1"]["state"], "legacy_review")
        self.assertEqual(view1["segments"]["seg-2"]["state"], "anonymous")
        self.assertEqual(view1["segments"]["seg-3"]["state"], "confirmed")
        self.assertEqual(view1["segments"]["seg-3"]["display_name"], "纯手工单句名")
        self.assertEqual(view1["segments"]["seg-4"]["state"], "legacy_review")
        self.assertEqual(view1["segments"]["seg-4"]["group"], "g1")  # ghost_g99 stripped!
        self.assertFalse(view1["can_undo"])  # v1 history cleared!

        exp = self.client.post(f"/live/v2/meetings/{mid}/speaker-local/named-export", headers=self._owner_headers(), json={}).get_json()["content"]
        self.assertIn("纯手工单句名", exp)
        self.assertNotIn("旧甲", exp)
        self.assertNotIn("旧组污染名", exp)

        # Idempotent on second read & persisted mutation!
        view2 = self.client.get(f"/live/v2/meetings/{mid}/speaker-local", headers=self._owner_headers()).get_json()
        self.assertEqual(view1["segments"], view2["segments"])

    def test_g4_g5_rename_toctou_member_unchanged_conflict_partial_sample_aba_and_span_rejection(self):
        """F05 + F07 + G4 + G5: Profile rename blocks stale confirm_token; member-unchanged concurrent clear blocked; partial sample delete & ON->OFF->ON ABA invalidate suggestions; rejections survive group ID rotation."""
        self._enable_feature()
        mid_src1 = self._create_meeting_with_segments(title="样本源1", input_kind="audio_file", ended=True)
        mid_src2 = self._create_meeting_with_segments(title="样本源2", input_kind="audio_file", ended=True)
        pid, sid1 = self._enroll_and_activate(mid_src1, "seg-1", "甲")
        _, sid2 = self._enroll_and_activate(mid_src2, "seg-1", profile_id=pid)

        mid_t = self._create_meeting_with_segments(title="目标测试会", input_kind="audio_file", ended=True)
        job1 = self._request_analysis(mid_t).get_json()["analysis"]["job_id"]
        claim1 = self.client.post(f"/internal/live/v2/speaker-local/analyze/{job1}/claim", headers=self._native_headers(), json={}).get_json()
        digest1 = claim1["match_snapshot_digest"]
        rows = [
            {"segment_id": f"seg-{i}", "epoch": "imp1", "source": "file", "quality": "speech", "group": "g1" if i <= 2 else "g2", "voiced_ms": 3000}
            for i in range(1, 5)
        ]
        self.assertEqual(
            self.client.post(
                f"/internal/live/v2/speaker-local/analyze/{job1}/complete",
                headers=self._native_headers(),
                json={
                    "ok": True,
                    "claim_token": claim1["claim_token"],
                    "segments": rows,
                    "group_suggestions": {"g1": {"profile_id": pid, "confidence_band": "high"}},
                    "used_match_snapshot_digest": digest1,
                },
            ).status_code,
            200,
        )

        # 1. Profile renamed 甲 -> 乙 while meeting version stays identical -> stale confirm_token MUST return 409!
        v_before_rename = self.client.get(f"/live/v2/meetings/{mid_t}/speaker-local", headers=self._owner_headers()).get_json()
        tok_g1_old = v_before_rename["groups"][0]["group_state_token"]
        tok_g2_old = v_before_rename["groups"][1]["group_state_token"]
        self.client.patch(f"/live/v2/speaker-local/profiles/{pid}", headers=self._owner_headers(), json={"action": "rename", "display_name": "乙"})
        r_stale_confirm = self.client.post(
            f"/live/v2/meetings/{mid_t}/speaker-local/label",
            headers=self._owner_headers(),
            json={"action": "confirm_suggestion", "group_id": "A_1_g1", "profile_id": pid, "expected_group_token": tok_g1_old},
        )
        self.assertEqual(r_stale_confirm.status_code, 409)

        # Unrelated group A_1_g2 token is unaffected by A_1_g1's profile rename!
        r_g2_name = self.client.post(
            f"/live/v2/meetings/{mid_t}/speaker-local/label",
            headers=self._owner_headers(),
            json={"action": "name_group", "group_id": "A_1_g2", "display_name": "丙", "expected_group_token": tok_g2_old},
        )
        self.assertEqual(r_g2_name.status_code, 200)

        # 2. Member-unchanged write conflict: Window B tries to clear A_1_g2 using stale tok_g2_old -> 409!
        r_stale_clear = self.client.post(
            f"/live/v2/meetings/{mid_t}/speaker-local/label",
            headers=self._owner_headers(),
            json={"action": "clear_group", "group_id": "A_1_g2", "expected_group_token": tok_g2_old},
        )
        self.assertEqual(r_stale_clear.status_code, 409)

        # 3. Partial sample deletion (delete sid1 while sid2 remains active) -> old suggestion MUST vanish immediately!
        r_del_s1 = self.client.delete(
            f"/live/v2/speaker-local/profiles/{pid}/samples/{sid1}",
            headers=self._owner_headers(),
            json={},
        )
        self.assertEqual(r_del_s1.status_code, 200, r_del_s1.get_data(as_text=True))
        v_after_partial = self.client.get(f"/live/v2/meetings/{mid_t}/speaker-local", headers=self._owner_headers()).get_json()
        self.assertEqual(v_after_partial["segments"]["seg-1"]["state"], "anonymous")
        self.assertTrue(v_after_partial["suggestions_stale"])

        # 4. Re-analyze with remaining sid2 -> reject suggestion on A_2_g1 -> re-analyze again (A_3_g9) -> rejection inherited!
        job2 = self._request_analysis(mid_t).get_json()["analysis"]["job_id"]
        claim2 = self.client.post(f"/internal/live/v2/speaker-local/analyze/{job2}/claim", headers=self._native_headers(), json={}).get_json()
        self.client.post(
            f"/internal/live/v2/speaker-local/analyze/{job2}/complete",
            headers=self._native_headers(),
            json={
                "ok": True,
                "claim_token": claim2["claim_token"],
                "segments": rows,
                "group_suggestions": {"g1": {"profile_id": pid, "confidence_band": "high"}},
                "used_match_snapshot_digest": claim2["match_snapshot_digest"],
            },
        )
        v_j2 = self.client.get(f"/live/v2/meetings/{mid_t}/speaker-local", headers=self._owner_headers()).get_json()
        self.assertEqual(v_j2["segments"]["seg-1"]["state"], "suggested")
        tok_j2_g1 = v_j2["groups"][0]["group_state_token"]
        self.client.post(
            f"/live/v2/meetings/{mid_t}/speaker-local/label",
            headers=self._owner_headers(),
            json={"action": "reject_suggestion", "group_id": "A_2_g1", "profile_id": pid, "expected_group_token": tok_j2_g1},
        )

        # Toggle suggestions OFF -> ON (ABA test): undo MUST NOT resurrect pre-OFF suggestion!
        self.client.put("/live/v2/speaker-local/settings", headers=self._owner_headers(), json={"enabled": True, "auto_enable_new_meetings": True, "live_suggestions_enabled": False})
        self.client.put("/live/v2/speaker-local/settings", headers=self._owner_headers(), json={"enabled": True, "auto_enable_new_meetings": True, "live_suggestions_enabled": True})
        v_undone = self.client.post(f"/live/v2/meetings/{mid_t}/speaker-local/label", headers=self._owner_headers(), json={"action": "undo"}).get_json()
        self.assertEqual(v_undone["segments"]["seg-1"]["state"], "anonymous")

        # Re-reject and re-analyze under a brand-new group label "g9" -> span-inherited rejection blocks suggestion!
        job3 = self._request_analysis(mid_t).get_json()["analysis"]["job_id"]
        claim3 = self.client.post(f"/internal/live/v2/speaker-local/analyze/{job3}/claim", headers=self._native_headers(), json={}).get_json()
        rows_g9 = [
            {"segment_id": f"seg-{i}", "epoch": "imp1", "source": "file", "quality": "speech", "group": "g9" if i <= 2 else "g8", "voiced_ms": 3000}
            for i in range(1, 5)
        ]
        # Complete with stale digest1 -> STILL completes anonymous groups (never fails!) and drops stale suggestions!
        r_stale_dig = self.client.post(
            f"/internal/live/v2/speaker-local/analyze/{job3}/complete",
            headers=self._native_headers(),
            json={
                "ok": True,
                "claim_token": claim3["claim_token"],
                "segments": rows_g9,
                "group_suggestions": {"g9": {"profile_id": pid, "confidence_band": "high"}},
                "used_match_snapshot_digest": digest1,
            },
        )
        self.assertEqual(r_stale_dig.status_code, 200)
        v_j3 = self.client.get(f"/live/v2/meetings/{mid_t}/speaker-local", headers=self._owner_headers()).get_json()
        self.assertEqual(v_j3["analysis"]["state"], "completed")
        self.assertEqual(v_j3["segments"]["seg-1"]["group"], "A_3_g9")
        self.assertEqual(v_j3["segments"]["seg-1"]["state"], "anonymous")

        # Now reject explicitly on A_3_g9 after matching with valid digest, then rotate to A_4_g7!
        job4 = self._request_analysis(mid_t).get_json()["analysis"]["job_id"]
        claim4 = self.client.post(f"/internal/live/v2/speaker-local/analyze/{job4}/claim", headers=self._native_headers(), json={}).get_json()
        self.client.post(
            f"/internal/live/v2/speaker-local/analyze/{job4}/complete",
            headers=self._native_headers(),
            json={
                "ok": True,
                "claim_token": claim4["claim_token"],
                "segments": rows_g9,
                "group_suggestions": {"g9": {"profile_id": pid, "confidence_band": "high"}},
                "used_match_snapshot_digest": claim4["match_snapshot_digest"],
            },
        )
        v_j4 = self.client.get(f"/live/v2/meetings/{mid_t}/speaker-local", headers=self._owner_headers()).get_json()
        tok_g9 = next(g["group_state_token"] for g in v_j4["groups"] if g["group_id"] == "A_4_g9")
        self.client.post(
            f"/live/v2/meetings/{mid_t}/speaker-local/label",
            headers=self._owner_headers(),
            json={"action": "reject_suggestion", "group_id": "A_4_g9", "profile_id": pid, "expected_group_token": tok_g9},
        )
        job5 = self._request_analysis(mid_t).get_json()["analysis"]["job_id"]
        claim5 = self.client.post(f"/internal/live/v2/speaker-local/analyze/{job5}/claim", headers=self._native_headers(), json={}).get_json()
        self.assertIn(pid, claim5["rejected_by_segment"].get("seg-1", []))
        rows_g7 = [
            {"segment_id": f"seg-{i}", "epoch": "imp1", "source": "file", "quality": "speech", "group": "g7" if i <= 2 else "g6", "voiced_ms": 3000}
            for i in range(1, 5)
        ]
        self.client.post(
            f"/internal/live/v2/speaker-local/analyze/{job5}/complete",
            headers=self._native_headers(),
            json={
                "ok": True,
                "claim_token": claim5["claim_token"],
                "segments": rows_g7,
                "group_suggestions": {"g7": {"profile_id": pid, "confidence_band": "high"}},
                "used_match_snapshot_digest": claim5["match_snapshot_digest"],
            },
        )
        v_j5 = self.client.get(f"/live/v2/meetings/{mid_t}/speaker-local", headers=self._owner_headers()).get_json()
        self.assertEqual(v_j5["segments"]["seg-1"]["state"], "anonymous")

    def test_f09_f10_f11_recovery_heartbeat_serverless_expiry_and_multi_epoch_export(self):
        """F09 + F10 + F11 + G6: Serverless queued/running TTL expiry, fast-lane heartbeat renewal, cold recover(), multi-epoch order, historical meeting not auto-enabled."""
        # Create historical meeting while feature is OFF.
        mid_hist = self._create_meeting_with_segments(title="历史旧会", input_kind="live", ended=True)
        self._enable_feature(auto_enable=True)
        # Historical meeting MUST NOT auto-enable on live-config read!
        lcfg_hist = self.client.get(f"/internal/live/v2/meetings/{mid_hist}/speaker-local/live-config", headers=self._native_headers()).get_json()
        self.assertFalse(lcfg_hist["enabled"])

        # Queued job expires after 60s even with ZERO native polling -> update_readiness unblocks!
        mid = self._create_meeting_with_segments(title="租约自愈测试", input_kind="audio_file", ended=True)
        r_q = self._request_analysis(mid)
        self.assertEqual(r_q.status_code, 200)
        self.assertFalse(self.client.get("/live/v2/update-readiness", headers=self._owner_headers()).get_json()["can_install"])
        self.clock += 65.0
        self.assertTrue(self.client.get("/live/v2/update-readiness", headers=self._owner_headers()).get_json()["can_install"])
        self.assertEqual(self.client.get(f"/live/v2/meetings/{mid}/speaker-local", headers=self._owner_headers()).get_json()["analysis"]["state"], "failed")

        # Running job renewed via fast-lane /pending heartbeat stays alive past 45s, then expires 45s after last heartbeat!
        job2 = self._request_analysis(mid).get_json()["analysis"]["job_id"]
        claim2 = self.client.post(f"/internal/live/v2/speaker-local/analyze/{job2}/claim", headers=self._native_headers(), json={}).get_json()
        tok2 = claim2["claim_token"]
        self.clock += 30.0
        self.client.get(f"/internal/live/v2/speaker-local/pending?heartbeat_job_id={job2}&claim_token={tok2}", headers=self._native_headers())
        self.clock += 30.0
        # Still alive (30s since heartbeat < 45s)!
        self.assertFalse(self.client.get("/live/v2/update-readiness", headers=self._owner_headers()).get_json()["can_install"])
        # Cold process boot recover() immediately marks running job failed & releases update readiness!
        self.wb.recover(publish=False)
        self.assertTrue(self.client.get("/live/v2/update-readiness", headers=self._owner_headers()).get_json()["can_install"])
        # Stale claim_token after recover() is rejected HTTP 409!
        r_zombie = self.client.post(
            f"/internal/live/v2/speaker-local/analyze/{job2}/complete",
            headers=self._native_headers(),
            json={"ok": True, "claim_token": tok2, "segments": []},
        )
        self.assertEqual(r_zombie.status_code, 409)

        # Multi-epoch chronological export ordering & cumulative clock offset (F10 / R10).
        mid_ep = self._create_meeting_with_segments(title="多轮排序测试", input_kind="live", ended=True, segments=[])
        with self.wb.store.transaction() as db:
            m = self.wb.store._get(db, "wb_meeting", mid_ep)
            rel_dir = m["directory"]
            (self.output_root / rel_dir / "ep2.m4a").write_bytes(b"ep2-audio")
            m["recordings"] = [
                {"id": "ep1:microphone", "epoch": "ep1", "source": "microphone", "state": "saved", "path": f"{rel_dir}/01-原始音频-microphone-ep1.m4a", "duration_ms": 30_000, "started_at": 1000.0},
                {"id": "ep2:microphone", "epoch": "ep2", "source": "microphone", "state": "saved", "path": f"{rel_dir}/ep2.m4a", "duration_ms": 20_000, "started_at": 1040.0},
            ]
            self.wb.store._put(db, "wb_meeting", mid_ep, m)
            self.wb.store._put(db, "wb_segment", f"{mid_ep}:s_ep1", {
                "id": "s_ep1", "meeting_id": mid_ep, "segment_id": "s_ep1", "type": "transcript.final", "revision": 1,
                "capture_epoch": "ep1", "source": "microphone", "stream_id": "m-ep1",
                "audio_start_ms": 20_000, "audio_end_ms": 25_000, "text": "第一轮二十秒发言", "event_seq": 1, "received_at": 1020.0,
            })
            self.wb.store._put(db, "wb_segment", f"{mid_ep}:s_ep2", {
                "id": "s_ep2", "meeting_id": mid_ep, "segment_id": "s_ep2", "type": "transcript.final", "revision": 1,
                "capture_epoch": "ep2", "source": "microphone", "stream_id": "m-ep2",
                "audio_start_ms": 1_000, "audio_end_ms": 5_000, "text": "第二轮第一秒发言", "event_seq": 2, "received_at": 1041.0,
            })
        exp_ep = self.client.post(f"/live/v2/meetings/{mid_ep}/speaker-local/named-export", headers=self._owner_headers(), json={}).get_json()["content"]
        self.assertLess(exp_ep.index("第一轮二十秒发言"), exp_ep.index("第二轮第一秒发言"))
        self.assertIn("[00:20]", exp_ep)
        self.assertIn("[00:31]", exp_ep)

    def test_custom_output_root_etag_304_waiting_vault_cleanup_and_round_robin_removals(self):
        mid = self._create_meeting_with_segments(title="合成自定义目录会议", input_kind="audio_file", ended=True)
        h1 = self.client.get("/live/v2/home", headers=self._owner_headers())
        self.assertEqual(h1.status_code, 200)
        etag_home = h1.headers.get("ETag")
        self.assertEqual(self.client.get("/live/v2/home", headers={**self._owner_headers(), "If-None-Match": etag_home}).status_code, 304)

        self._enable_feature(auto_enable=False)
        self.assertEqual(self.client.get("/live/v2/home", headers={**self._owner_headers(), "If-None-Match": etag_home}).status_code, 200)

        custom_root = (self.root / "custom-meetings").resolve()
        custom_root.mkdir(mode=0o700)
        with self.wb.store.transaction() as db:
            m = self.wb.store._get(db, "wb_meeting", mid)
            rel_dir = m["directory"]
            (custom_root / rel_dir).mkdir(parents=True, exist_ok=True)
            (custom_root / f"{rel_dir}/imported.m4a").write_bytes(b"synthetic-custom-root-audio")
            m["output_root"] = str(custom_root)
            m["recordings"][0]["identity"] = identity(custom_root / f"{rel_dir}/imported.m4a")
            self.wb.store._put(db, "wb_meeting", mid, m)

        consent = self.client.post(
            f"/live/v2/meetings/{mid}/speaker-local/consent", headers=self._owner_headers(), json={"enabled": True},
        ).get_json()
        enr = self.client.post(
            "/live/v2/speaker-local/profiles/enroll",
            headers=self._owner_headers(),
            json={"meeting_id": mid, "segment_id": "seg-1", "display_name": "合成自定义人", "expiry_days": 90,
                  "consent_confirmed": True, "expected_segment_token": consent["segments"]["seg-1"]["segment_state_token"]},
        )
        self.assertEqual(enr.status_code, 201)
        sid = enr.get_json()["sample_id"]
        pid = enr.get_json()["profile_id"]

        pending = self.client.get("/internal/live/v2/speaker-local/pending", headers=self._native_headers()).get_json()
        self.assertEqual(pending["enrollments"][0]["output_root"], str(custom_root))

        # Master switch OFF freezes waiting_vault -> cleanup_pending and still serves removals!
        self.client.put("/live/v2/speaker-local/settings", headers=self._owner_headers(), json={"enabled": False, "auto_enable_new_meetings": False, "live_suggestions_enabled": True})
        pending_off = self.client.get("/internal/live/v2/speaker-local/pending", headers=self._native_headers()).get_json()
        self.assertFalse(pending_off["feature_enabled"])
        self.assertEqual(len(pending_off["removals"]), 1)
        self.assertEqual(pending_off["removals"][0]["sample_id"], sid)
        self.assertEqual(pending_off["enrollments"], [])

        # Confirming unallocated clears update readiness.
        clr = self.client.post(
            f"/internal/live/v2/speaker-local/samples/{sid}/receipt",
            headers=self._native_headers(),
            json={"sample_version": pending_off["removals"][0]["sample_version"], "outcome": "unallocated"},
        )
        self.assertEqual(clr.status_code, 200)
        self.assertTrue(self.client.get("/live/v2/update-readiness", headers=self._owner_headers()).get_json()["can_install"])

        # Fair round-robin removal rotation across 25 cleanup_pending items (item 21+ never starved!).
        with self.wb.store.transaction() as db:
            owner_id = next(m["id"] for m in self.wb.store._all(db, "member") if m["role"] == "owner")
            proj_id = self.wb.store._get(db, "wb_meeting", mid)["project_id"]
            all_ids = []
            for i in range(25):
                rsid = f"{i:032x}"
                all_ids.append(rsid)
                self.wb.store._put(db, "wb_voice_local_sample", rsid, {
                    "project_id": proj_id, "owner_id": owner_id, "profile_id": pid,
                    "meeting_id": mid, "state": "cleanup_pending", "version": 2,
                    "physical_version": 1, "model_generation": "C01E0001-7EAB-44F3-B082-000000008201",
                    "last_attempt_at": 0.0,
                })
        p_r1 = self.client.get("/internal/live/v2/speaker-local/pending", headers=self._native_headers()).get_json()["removals"]
        self.clock += 2.0
        p_r2 = self.client.get("/internal/live/v2/speaker-local/pending", headers=self._native_headers()).get_json()["removals"]
        seen_ids = {r["sample_id"] for r in p_r1} | {r["sample_id"] for r in p_r2}
        self.assertEqual(len(seen_ids), 25)

    def test_merged_audio_fallback_and_count_descending_group_order(self):
        """Archived single-epoch merged_audio fallback (when raw .caf tracks were cleaned),
        safety refusals on multi-epoch/alignment_warning, count-descending group numbering,
        and structured speaker_state_conflict code on CAS 409.
        """
        self._enable_feature(auto_enable=True)
        mid = self._create_meeting_with_segments(
            title="合成归档合轨测试会",
            input_kind="live",
            ended=True,
            create_audio_file=False,
            segments=[
                ("s1", 0, 4000, "少量发言人第一句"),
                ("s2", 4500, 9000, "主讲人第一句"),
                ("s3", 9500, 14000, "主讲人第二句"),
                ("s4", 14500, 19000, "主讲人第三句"),
            ],
        )
        # Simulate post-archive state: original .caf deleted, merged_audio saved & single-epoch aligned.
        with self.wb.store.transaction() as db:
            m = self.wb.store._get(db, "wb_meeting", mid)
            rel_dir = m["directory"]
            merged_rel = f"{rel_dir}/01-完整会议音频.m4a"
            (self.output_root / merged_rel).write_bytes(b"synthetic-merged-m4a-bytes")
            m["recordings"] = [
                {
                    "id": "ep1:microphone",
                    "epoch": "ep1",
                    "source": "microphone",
                    "state": "partial",
                    "path": f"{rel_dir}/01-原始音频-microphone-ep1.caf",
                    "duration_ms": 20_000,
                }
            ]
            m["merged_audio"] = {
                "state": "saved",
                "path": merged_rel,
                "identity": identity(self.output_root / merged_rel),
                "duration_ms": 20_000,
                "epoch_count": 1,
                "alignment_warning": False,
                "source_ids": ["ep1:microphone", "ep1:system"],
            }
            self.wb.store._put(db, "wb_meeting", mid, m)

        # 1. Trigger, claim, and complete analysis using merged_audio fallback!
        tr = self._request_analysis(mid)
        self.assertEqual(tr.status_code, 200, tr.get_data(as_text=True))
        job_id = tr.get_json()["analysis"]["job_id"]

        cl = self.client.post(f"/internal/live/v2/speaker-local/analyze/{job_id}/claim", headers=self._native_headers(), json={})
        self.assertEqual(cl.status_code, 200, cl.get_data(as_text=True))
        claim = cl.get_json()
        self.assertEqual(len(claim["tracks"]), 1)
        self.assertEqual(claim["tracks"][0]["source"], "merged")
        self.assertTrue(claim["tracks"][0]["audio_path"].endswith("01-完整会议音频.m4a"))

        # Complete with g_small having 1 seg (first in transcript) and g_big having 3 segs -> g_big MUST be 声音 1!
        comp = self.client.post(
            f"/internal/live/v2/speaker-local/analyze/{job_id}/complete",
            headers=self._native_headers(),
            json={
                "ok": True,
                "claim_token": claim["claim_token"],
                "segments": [
                    {"segment_id": "s1", "epoch": "ep1", "source": "merged", "quality": "speech", "group": "g2", "voiced_ms": 3500},
                    {"segment_id": "s2", "epoch": "ep1", "source": "merged", "quality": "speech", "group": "g1", "voiced_ms": 4000},
                    {"segment_id": "s3", "epoch": "ep1", "source": "merged", "quality": "speech", "group": "g1", "voiced_ms": 4000},
                    {"segment_id": "s4", "epoch": "ep1", "source": "merged", "quality": "speech", "group": "g1", "voiced_ms": 4000},
                ],
                "group_suggestions": {},
            },
        )
        self.assertEqual(comp.status_code, 200, comp.get_data(as_text=True))

        view = self.client.get(f"/live/v2/meetings/{mid}/speaker-local", headers=self._owner_headers()).get_json()
        self.assertEqual(len(view["groups"]), 2)
        # Count-descending: 3-segment group MUST be first ("声音 1", group_number=1), 1-segment group second ("声音 2")
        self.assertEqual(view["groups"][0]["segment_count"], 3)
        self.assertEqual(view["groups"][0]["group_number"], 1)
        self.assertEqual(view["groups"][0]["label_display"], "声音 1")
        self.assertEqual(view["groups"][1]["segment_count"], 1)
        self.assertEqual(view["groups"][1]["group_number"], 2)
        self.assertEqual(view["groups"][1]["label_display"], "声音 2")
        self.assertTrue(view["segments"]["s2"]["can_enroll"])
        merged = self._record(mid)["segments"]["s2"]
        self.assertEqual(merged["source"], "merged")
        self.assertEqual(merged["original_source"], "microphone")
        self.assertEqual(merged["basis"], ["ep1", "microphone", 4500, 9000])

        # 2. Enrolling voiceprint also resolves merged_audio seamlessly.
        enr = self.client.post(
            "/live/v2/speaker-local/profiles/enroll",
            headers=self._owner_headers(),
            json={"meeting_id": mid, "segment_id": "s2", "display_name": "合成合轨主讲", "expiry_days": 180,
                  "consent_confirmed": True, "expected_segment_token": view["segments"]["s2"]["segment_state_token"]},
        )
        self.assertEqual(enr.status_code, 201, enr.get_data(as_text=True))
        pend = self.client.get("/internal/live/v2/speaker-local/pending", headers=self._native_headers()).get_json()
        self.assertTrue(pend["enrollments"][0]["audio_path"].endswith("01-完整会议音频.m4a"))

        # 3. CAS 409 returns structured code="speaker_state_conflict".
        bad_cas = self.client.post(
            f"/live/v2/meetings/{mid}/speaker-local/label",
            headers=self._owner_headers(),
            json={
                "action": "name_group",
                "group_id": view["groups"][0]["group_id"],
                "display_name": "合成冲突测试",
                "expected_group_token": "stale-token-000000000000",
            },
        )
        self.assertEqual(bad_cas.status_code, 409)
        self.assertEqual(bad_cas.get_json().get("code"), "speaker_state_conflict")

        # 4. Unsafe merged_audio (alignment_warning=True or epoch_count=2) MUST be refused cleanly!
        for mut in ({"alignment_warning": True}, {"epoch_count": 2, "alignment_warning": False}):
            with self.wb.store.transaction() as db:
                m = self.wb.store._get(db, "wb_meeting", mid)
                m["merged_audio"].update(mut)
                self.wb.store._put(db, "wb_meeting", mid, m)
            bad_tr = self._request_analysis(mid)
            self.assertEqual(bad_tr.status_code, 409, f"Expected 409 for {mut}: {bad_tr.get_data(as_text=True)}")

        # 5. Enrollment rejects overlap quality & unanalyzed cross-source overlap on merged_audio fallback!
        mid_ov = self._create_meeting_with_segments(
            title="合轨叠音防线测试",
            input_kind="live",
            ended=True,
            segments=[
                ("m1", 1000, 5000, "麦克风主讲原话"),
                ("m2", 12000, 16000, "单独安静原话"),
            ],
        )
        with self.wb.store.transaction() as db:
            m_ov = self.wb.store._get(db, "wb_meeting", mid_ov)
            rel_dir = m_ov["directory"]
            merged_rel = f"{rel_dir}/01-完整会议音频.m4a"
            (self.output_root / merged_rel).write_bytes(b"synthetic-merged-m4a-bytes")
            m_ov["recordings"] = []
            m_ov["merged_audio"] = {
                "state": "saved",
                "path": merged_rel,
                "identity": identity(self.output_root / merged_rel),
                "duration_ms": 20_000,
                "epoch_count": 1,
                "alignment_warning": False,
                "source_ids": ["ep1:microphone", "ep1:system"],
            }
            self.wb.store._put(db, "wb_meeting", mid_ov, m_ov)
            # Add an overlapping system-source segment in the exact same [2000, 4500] window as m1.
            self.wb.store._put(
                db,
                "wb_segment",
                f"{mid_ov}:sys1",
                {
                    "meeting_id": mid_ov,
                    "project_id": m_ov["project_id"],
                    "segment_id": "sys1",
                    "type": "transcript.final",
                    "source": "system",
                    "capture_epoch": "ep1",
                    "audio_start_ms": 2000,
                    "audio_end_ms": 4500,
                    "text": "远端同步插话",
                    "transcript_order": 2,
                    "event_seq": 2,
                    "occurred_at": "10:00:02",
                    "retracted": False,
                },
            )
        # Before merged-audio analysis, m1 overlaps sys1 -> MUST be rejected (409) and can_enroll=False,
        # while non-overlapping m2 is allowed!
        v_ov = self.client.get(f"/live/v2/meetings/{mid_ov}/speaker-local", headers=self._owner_headers()).get_json()
        self.assertFalse(v_ov["segments"].get("m1", {}).get("can_enroll", False))
        r_ov_m1 = self.client.post(
            "/live/v2/speaker-local/profiles/enroll",
            headers=self._owner_headers(),
            json={"meeting_id": mid_ov, "segment_id": "m1", "display_name": "跨轨混音误录", "expiry_days": 180,
                  "consent_confirmed": True, "expected_segment_token": v_ov["segments"]["m1"]["segment_state_token"]},
        )
        self.assertEqual(r_ov_m1.status_code, 409)
        r_ov_m2 = self.client.post(
            "/live/v2/speaker-local/profiles/enroll",
            headers=self._owner_headers(),
            json={"meeting_id": mid_ov, "segment_id": "m2", "display_name": "干净合轨样本", "expiry_days": 180,
                  "consent_confirmed": True, "expected_segment_token": v_ov["segments"]["m2"]["segment_state_token"]},
        )
        self.assertEqual(r_ov_m2.status_code, 201, r_ov_m2.get_data(as_text=True))

    def test_legacy_archived_m4a_and_predigest_import_enable_analysis_and_seal_identity(self):
        self._enable_feature()

        # Sub-case A: Pre-2026-12-22 single-track archived live .m4a (no identity/archive_identity/merged_audio).
        mid_a = self._create_meeting_with_segments(input_kind="live", ended=True)
        with self.wb.store.transaction() as db:
            m_a = self.wb.store._get(db, "wb_meeting", mid_a)
            track_a = m_a["recordings"][0]
            path_a = self.output_root / track_a["path"]
            payload_a = b"synthetic-legacy-single-track-m4a-bytes"
            path_a.write_bytes(payload_a)
            st_a = path_a.lstat()
            track_a.pop("identity", None)
            track_a.pop("archive_identity", None)
            track_a.pop("verified_track_archive", None)
            track_a["archive_state"] = "saved"
            track_a["bytes"] = len(payload_a)
            track_a["closed_identity"] = [st_a.st_dev ^ 3, 777777, len(payload_a) * 20, 12345]
            m_a.pop("merged_audio", None)
            self.wb.store._put(db, "wb_meeting", mid_a, m_a)

        view_a = self._speaker_view(mid_a)
        self.assertTrue(view_a["can_analyze"])
        self.assertTrue(view_a["segments"]["seg-1"]["can_enroll"])

        res_a = self._request_analysis(mid_a)
        self.assertEqual(res_a.status_code, 200, res_a.get_data(as_text=True))
        job_a = res_a.get_json()["analysis"]["job_id"]
        claim_a = self.client.post(
            f"/internal/live/v2/speaker-local/analyze/{job_a}/claim",
            headers=self._native_headers(),
            json={},
        )
        self.assertEqual(claim_a.status_code, 200, claim_a.get_data(as_text=True))
        self.assertEqual(claim_a.get_json()["tracks"][0]["audio_identity"], identity(path_a))

        # Sealed legacy_verified_identity must persist in DB yet remain redacted from /snapshot.
        with self.wb.store.read_transaction() as db:
            stored_a = self.wb.store._get(db, "wb_meeting", mid_a)["recordings"][0]
        self.assertEqual(stored_a.get("legacy_verified_identity"), identity(path_a))
        snap_a = self.client.get(f"/live/v2/meetings/{mid_a}/snapshot", headers=self._owner_headers()).get_json()
        self.assertNotIn("legacy_verified_identity", snap_a["meeting"]["recordings"][0])

        # Even a same-byte-length replacement (new inode via atomic rename) must now fail closed!
        swap_a = path_a.with_suffix(".swap")
        swap_a.write_bytes(b"X" * len(payload_a))
        swap_a.replace(path_a)
        view_a_after = self._speaker_view(mid_a)
        self.assertFalse(view_a_after["can_analyze"])
        self.assertFalse(view_a_after["segments"]["seg-1"]["can_enroll"])

        # Sub-case B: Pre-2026-12-10 audio_file import without audio_digest/closed_identity/identity.
        mid_b = self._create_meeting_with_segments(input_kind="audio_file", ended=True)
        with self.wb.store.transaction() as db:
            m_b = self.wb.store._get(db, "wb_meeting", mid_b)
            track_b = m_b["recordings"][0]
            path_b = self.output_root / track_b["path"]
            payload_b = b"synthetic-predigest-import-audio-bytes!"
            path_b.write_bytes(payload_b)
            track_b.pop("identity", None)
            track_b.pop("closed_identity", None)
            track_b["bytes"] = len(payload_b)
            m_b["audio_import"].pop("audio_digest", None)
            m_b["audio_import"]["bytes"] = len(payload_b)
            self.wb.store._put(db, "wb_meeting", mid_b, m_b)

        view_b = self._speaker_view(mid_b)
        self.assertTrue(view_b["can_analyze"])
        self.assertTrue(view_b["segments"]["seg-1"]["can_enroll"])
        res_b = self._request_analysis(mid_b)
        self.assertEqual(res_b.status_code, 200, res_b.get_data(as_text=True))
        # Same-byte-length replacement after sealing must fail closed.
        swap_b = path_b.with_suffix(".swap")
        swap_b.write_bytes(b"Y" * len(payload_b))
        swap_b.replace(path_b)
        view_b_after = self._speaker_view(mid_b)
        self.assertFalse(view_b_after["can_analyze"])
        self.assertFalse(view_b_after["segments"]["seg-1"]["can_enroll"])

        # Sub-case C: Reboot st_dev shift on modern sealed recording stays valid and claims live identity.
        mid_c = self._create_meeting_with_segments(input_kind="live", ended=True)
        with self.wb.store.transaction() as db:
            m_c = self.wb.store._get(db, "wb_meeting", mid_c)
            track_c = m_c["recordings"][0]
            path_c = self.output_root / track_c["path"]
            cur_c = identity(path_c)
            track_c["identity"] = [cur_c[0] ^ 7, cur_c[1], cur_c[2], cur_c[3]]
            self.wb.store._put(db, "wb_meeting", mid_c, m_c)

        view_c = self._speaker_view(mid_c)
        self.assertTrue(view_c["can_analyze"])
        res_c = self._request_analysis(mid_c)
        self.assertEqual(res_c.status_code, 200, res_c.get_data(as_text=True))
        job_c = res_c.get_json()["analysis"]["job_id"]
        claim_c = self.client.post(
            f"/internal/live/v2/speaker-local/analyze/{job_c}/claim",
            headers=self._native_headers(),
            json={},
        )
        self.assertEqual(claim_c.status_code, 200, claim_c.get_data(as_text=True))
        self.assertEqual(claim_c.get_json()["tracks"][0]["audio_identity"], identity(path_c))

    def test_st_dev_change_preserves_pending_enrollment_and_analysis_manifest(self):
        from live.recording_archive import identity
        from live.speaker_local import SAMPLE_KIND, MEETING_KIND

        self._enable_feature()
        mid = self._create_meeting_with_segments(input_kind="live", ended=True)
        seg_view = self._speaker_view(mid)["segments"]
        seg1_id, seg2_id = sorted(seg_view.keys())[:2]
        # 1. Enroll a sample -> waiting_vault
        res = self.client.post(
            "/live/v2/speaker-local/profiles/enroll",
            headers=self._owner_headers(),
            json={
                "meeting_id": mid,
                "segment_id": seg1_id,
                "expected_segment_token": seg_view[seg1_id]["segment_state_token"],
                "display_name": "合成发言人甲",
                "consent_confirmed": True,
                "expiry_days": 30,
            },
        )
        self.assertEqual(res.status_code, 201, res.get_data(as_text=True))
        sample_id = res.get_json()["sample_id"]

        # Simulate APFS reboot st_dev shift on the persisted sample audio_identity
        with self.wb.store.transaction() as db:
            sample = self.wb.store._get(db, SAMPLE_KIND, sample_id)
            old_id = list(sample["audio_identity"])
            sample["audio_identity"] = [old_id[0] + 1, old_id[1], old_id[2], old_id[3]]
            self.wb.store._put(db, SAMPLE_KIND, sample_id, sample)

        # Pending poll must still dispatch the sample (not freeze it into cleanup_pending!)
        pending = self.client.get(
            "/internal/live/v2/speaker-local/pending",
            headers=self._native_headers(),
        )
        self.assertEqual(pending.status_code, 200, pending.get_data(as_text=True))
        body = pending.get_json()
        self.assertEqual([e["sample_id"] for e in body["enrollments"]], [sample_id])
        self.assertEqual(body["removals"], [])

        # Activation receipt must succeed across st_dev shift
        act = self.client.post(
            f"/internal/live/v2/speaker-local/samples/{sample_id}/receipt",
            headers=self._native_headers(),
            json={
                "sample_version": 1,
                "outcome": "active",
                "model_generation": "C01E0001-7EAB-44F3-B082-000000008201",
                "voiced_ms": 3200,
            },
        )
        self.assertEqual(act.status_code, 200, act.get_data(as_text=True))
        self.assertEqual(act.get_json()["state"], "active")

        # 2. Mutating st_ino on a waiting_vault sample MUST still fail closed into cleanup_pending
        res2 = self.client.post(
            "/live/v2/speaker-local/profiles/enroll",
            headers=self._owner_headers(),
            json={
                "meeting_id": mid,
                "segment_id": seg2_id,
                "expected_segment_token": self._speaker_view(mid)["segments"][seg2_id]["segment_state_token"],
                "display_name": "合成发言人乙",
                "consent_confirmed": True,
                "expiry_days": 30,
            },
        )
        self.assertEqual(res2.status_code, 201, res2.get_data(as_text=True))
        sample2_id = res2.get_json()["sample_id"]
        with self.wb.store.transaction() as db:
            sample2 = self.wb.store._get(db, SAMPLE_KIND, sample2_id)
            bad_id = list(sample2["audio_identity"])
            sample2["audio_identity"] = [bad_id[0], bad_id[1] + 1, bad_id[2], bad_id[3]]
            self.wb.store._put(db, SAMPLE_KIND, sample2_id, sample2)
        pending2 = self.client.get(
            "/internal/live/v2/speaker-local/pending",
            headers=self._native_headers(),
        ).get_json()
        self.assertEqual(pending2["enrollments"], [])
        self.assertEqual([r["sample_id"] for r in pending2["removals"]], [sample2_id])

        # 3. Queued analysis job v2 audio_manifest survives st_dev shift, rejects inode change,
        # and legacy v1 manifest remains valid when st_dev is unchanged.
        ana = self._request_analysis(mid)
        self.assertEqual(ana.status_code, 200, ana.get_data(as_text=True))
        job_id = ana.get_json()["analysis"]["job_id"]
        with self.wb.store.read_transaction() as db:
            mstate = self.wb.store._get(db, MEETING_KIND, mid)
            manifest = mstate["analysis_job"]["audio_manifest"]
        self.assertTrue(manifest.startswith("v2:"), manifest)

        with self.wb.store.read_transaction() as db:
            m = self.wb.store._get(db, "wb_meeting", mid)
            _, expected_now, _ = self.wb.speaker_local._build_analysis_manifest(db, m)
        shifted = {
            sid: {**row, "audio_identity": [row["audio_identity"][0] + 9, *row["audio_identity"][1:4]]}
            for sid, row in expected_now.items()
        }
        self.assertEqual(
            self.wb.speaker_local._manifest_digest(expected_now),
            self.wb.speaker_local._manifest_digest(shifted),
        )
        tampered = {
            sid: {**row, "audio_identity": [row["audio_identity"][0], row["audio_identity"][1] + 1, *row["audio_identity"][2:4]]}
            for sid, row in expected_now.items()
        }
        self.assertNotEqual(
            self.wb.speaker_local._manifest_digest(expected_now),
            self.wb.speaker_local._manifest_digest(tampered),
        )

        # Legacy v1 digest compatibility check on claim_analysis
        with self.wb.store.transaction() as db:
            mstate = self.wb.store._get(db, MEETING_KIND, mid)
            mstate["analysis_job"]["audio_manifest"] = self.wb.speaker_local._manifest_digest_v1(expected_now)
            self.wb.store._put(db, MEETING_KIND, mid, mstate)
        claim = self.client.post(
            f"/internal/live/v2/speaker-local/analyze/{job_id}/claim",
            headers=self._native_headers(),
            json={},
        )
        self.assertEqual(claim.status_code, 200, claim.get_data(as_text=True))
        self.assertEqual(claim.get_json()["tracks"][0]["audio_identity"], identity(self.output_root / m["recordings"][0]["path"]))

    def test_pending_jobs_skips_inactive_historical_meetings_and_preserves_sweeps(self):
        """Idle /pending polls take the read-only fast path without deserializing historical ended meetings,
        while queued/running analysis expiry, heartbeat renewal, sample expiry, and removal rotation still run."""
        self._enable_feature(auto_enable=True)

        # Seed multiple ended historical meetings with sizable speaker-local payloads.
        historical_ids = []
        for idx in range(3):
            mid_h = self._create_meeting_with_segments(
                title=f"合成历史会议-{idx + 1}",
                input_kind="live",
                ended=True,
                segments=[
                    (f"hseg-{idx}-{j}", j * 4000, j * 4000 + 3500, f"历史句{j}")
                    for j in range(40)
                ],
            )
            historical_ids.append(mid_h)
            with self.wb.store.read_transaction() as db:
                st = self.wb.store._get(db, "wb_voice_local_meeting", mid_h)
            if st is None:
                self.client.post(f"/live/v2/meetings/{mid_h}/speaker-local/consent", headers=self._owner_headers(), json={"enabled": True})
        hist_versions_before = {}
        with self.wb.store.read_transaction() as db:
            for mid_h in historical_ids:
                st = self.wb.store._get(db, "wb_voice_local_meeting", mid_h)
                hist_versions_before[mid_h] = int((st or {}).get("version", 0))

        # Seed one active live meeting with an active live session.
        mid_live = self._create_meeting_with_segments(title="合成实时会议", input_kind="live", ended=False)
        session_id = self._live_session(mid_live)

        # Idle /pending poll must take the read-only fast path (zero write transactions) and report active live session.
        write_tx_count = 0
        orig_tx = self.wb.store.transaction

        def counted_tx():
            nonlocal write_tx_count
            write_tx_count += 1
            return orig_tx()

        self.wb.store.transaction = counted_tx
        try:
            r_idle = self.client.get("/internal/live/v2/speaker-local/pending", headers=self._native_headers())
        finally:
            self.wb.store.transaction = orig_tx
        self.assertEqual(r_idle.status_code, 200)
        body_idle = r_idle.get_json()
        self.assertEqual(write_tx_count, 0, "Idle /pending must not open a write transaction")
        self.assertIn(mid_live, body_idle["active_live_sessions"])
        self.assertEqual(body_idle["active_live_sessions"][mid_live]["session_id"], session_id)
        for mid_h in historical_ids:
            self.assertNotIn(mid_h, body_idle["active_live_sessions"])

        with self.wb.store.read_transaction() as db:
            for mid_h in historical_ids:
                st = self.wb.store._get(db, "wb_voice_local_meeting", mid_h)
                self.assertEqual(int((st or {}).get("version", 0)), hist_versions_before[mid_h])

        # Ended meeting with a queued analysis job is still discovered and expired by /pending after TTL.
        mid_q = historical_ids[0]
        r_req = self._request_analysis(mid_q)
        self.assertEqual(r_req.status_code, 200, r_req.get_data(as_text=True))
        p_queued = self.client.get("/internal/live/v2/speaker-local/pending", headers=self._native_headers()).get_json()
        self.assertEqual([a["meeting_id"] for a in p_queued["analyses"]], [mid_q])
        self.clock += 65.0
        p_expired = self.client.get("/internal/live/v2/speaker-local/pending", headers=self._native_headers()).get_json()
        self.assertEqual(p_expired["analyses"], [])
        self.assertEqual(self._speaker_view(mid_q)["analysis"]["state"], "failed")

        # Running analysis heartbeat via /pending still extends the 45s lease.
        job_run = self._request_analysis(mid_q).get_json()["analysis"]["job_id"]
        tok_run = self.client.post(
            f"/internal/live/v2/speaker-local/analyze/{job_run}/claim",
            headers=self._native_headers(),
            json={},
        ).get_json()["claim_token"]
        self.clock += 30.0
        p_hb = self.client.get(
            f"/internal/live/v2/speaker-local/pending?heartbeat_job_id={job_run}&claim_token={tok_run}",
            headers=self._native_headers(),
        ).get_json()
        self.assertEqual(p_hb["active_analysis_job_id"], job_run)
        self.clock += 30.0
        self.assertEqual(self._speaker_view(mid_q)["analysis"]["state"], "running")

        # Expired active sample still transitions to cleanup_pending and is surfaced in removals.
        pid, sid = self._enroll_and_activate(mid_q, "hseg-0-0", "合成过期测试人")
        self.assertTrue(pid and sid)
        with self.wb.store.transaction() as db:
            sample_row = self.wb.store._get(db, "wb_voice_local_sample", sid)
            sample_row["expires_at"] = self.clock - 1.0
            self.wb.store._put(db, "wb_voice_local_sample", sid, sample_row)
        p_rem = self.client.get("/internal/live/v2/speaker-local/pending", headers=self._native_headers()).get_json()
        self.assertTrue(any(r["sample_id"] == sid for r in p_rem["removals"]), p_rem["removals"])

    def test_has_group_label_and_tentative_state_token_projection(self):
        """has_group_label distinguishes named groups from anonymous/suggested/legacy groups even when cleared or tentative."""
        self._enable_feature()
        segs = [
            ("g1-1", 0, 3500, "合成张工第一句"),
            ("g1-2", 4000, 7500, "合成张工第二句"),
            ("g1-3", 8000, 11500, "合成张工第三句"),
            ("g2-1", 12000, 15500, "合成李工第一句"),
            ("g3-1", 16000, 19500, "合成匿名发言"),
            ("g4-1", 20000, 23500, "合成历史发言"),
        ]
        mid = self._create_meeting_with_segments(title="合成组命名投影测试", input_kind="live", ended=False, segments=segs)
        lcfg = self.client.get(
            f"/internal/live/v2/meetings/{mid}/speaker-local/live-config?allocate_session=1&capture_epoch=ep1",
            headers=self._native_headers(),
        ).get_json()
        sess = lcfg["live_session_id"]
        self._ack_microphone(mid, sess)

        # Enroll a profile on a separate meeting so g2 can receive a voiceprint suggestion.
        pid, _ = self._enroll_and_activate(mid, "g2-1", "合成周工")
        lcfg = self.client.get(
            f"/internal/live/v2/meetings/{mid}/speaker-local/live-config?capture_epoch=ep1",
            headers=self._native_headers(),
        ).get_json()
        digest = lcfg["match_snapshot_digest"]

        for sid, s_ms, e_ms, grp, sugg in [
            ("g1-1", 0, 3500, "g1", None),
            ("g1-2", 4000, 7500, "g1", None),
            ("g2-1", 12000, 15500, "g2", pid),
            ("g3-1", 16000, 19500, "g3", None),
            ("g4-1", 20000, 23500, "g4", None),
        ]:
            body = {
                "capture_epoch": "ep1", "live_session_id": sess, "source": "microphone",
                "segment_id": sid, "revision": 1, "audio_start_ms": s_ms, "audio_end_ms": e_ms,
                "quality": "speech", "group": grp, "voiced_ms": 3000,
            }
            if sugg:
                body["suggested_profile_id"] = sugg
                body["used_match_snapshot_digest"] = digest
            self.assertEqual(
                self.client.post(
                    f"/internal/live/v2/meetings/{mid}/speaker-local/live-segment",
                    headers=self._native_headers(),
                    json=body,
                ).status_code,
                200,
            )

        # Seed a legacy_review group on g4 directly.
        with self.wb.store.transaction() as db:
            st = self.wb.store._get(db, "wb_voice_local_meeting", mid)
            st["legacy_review_groups"]["L1_m_g4"] = {"display_name": "合成旧称呼", "profile_id": None}
            self.wb.store._put(db, "wb_voice_local_meeting", mid, st)

        v0 = self._speaker_view(mid)
        self.assertIsNone(v0["tentative_state_token"])
        by_gid = {g["group_id"]: g for g in v0["groups"]}
        self.assertFalse(by_gid["L1_m_g1"]["has_group_label"])
        self.assertFalse(by_gid["L1_m_g2"]["has_group_label"])
        self.assertEqual(by_gid["L1_m_g2"]["suggested_name"], "合成周工")
        self.assertFalse(by_gid["L1_m_g3"]["has_group_label"])
        self.assertFalse(by_gid["L1_m_g4"]["has_group_label"])
        self.assertEqual(by_gid["L1_m_g4"]["legacy_review_name"], "合成旧称呼")

        # Name g1 -> fully confirmed, has_group_label True, tentative_state_token None.
        v1 = self._label(mid, "name_group", group="L1_m_g1", display_name="合成张工")
        g1_v1 = next(g for g in v1["groups"] if g["group_id"] == "L1_m_g1")
        self.assertTrue(g1_v1["has_group_label"])
        self.assertTrue(g1_v1["confirmed"])
        self.assertIsNone(v1["tentative_state_token"])

        # Clear one segment of g1 -> confirmed becomes False, but has_group_label stays True!
        v2 = self._label(mid, "clear_segment", segment="g1-2")
        g1_v2 = next(g for g in v2["groups"] if g["group_id"] == "L1_m_g1")
        self.assertTrue(g1_v2["has_group_label"])
        self.assertFalse(g1_v2["confirmed"])
        self.assertEqual(g1_v2["tentative_count"], 0)
        self.assertIsNone(v2["tentative_state_token"])

        # New live utterance in g1 -> tentative_count=1, has_group_label=True, tentative_state_token populated.
        self.client.post(
            f"/internal/live/v2/meetings/{mid}/speaker-local/live-segment",
            headers=self._native_headers(),
            json={
                "capture_epoch": "ep1", "live_session_id": sess, "source": "microphone",
                "segment_id": "g1-3", "revision": 1, "audio_start_ms": 8000, "audio_end_ms": 11500,
                "quality": "speech", "group": "g1", "voiced_ms": 3000,
            },
        )
        v3 = self._speaker_view(mid)
        g1_v3 = next(g for g in v3["groups"] if g["group_id"] == "L1_m_g1")
        self.assertTrue(g1_v3["has_group_label"])
        self.assertFalse(g1_v3["confirmed"])
        self.assertEqual(g1_v3["tentative_count"], 1)
        self.assertIsInstance(v3["tentative_state_token"], str)
        self.assertEqual(len(v3["tentative_state_token"]), 24)

    def test_confirm_all_tentative_atomic_and_single_undo(self):
        """confirm_all_tentative atomically confirms all tentative groups, preserves cleared/overlap/overrides, and reverts in one undo."""
        self._enable_feature()
        segs = [
            ("a1", 0, 3500, "合成张工确认句"),
            ("a2", 4000, 7500, "合成张工清除句"),
            ("a3", 8000, 11500, "合成张工单句覆盖"),
            ("a4", 12000, 15500, "合成张工待核对句"),
            ("b1", 16000, 19500, "合成李工确认句"),
            ("b2", 20000, 23500, "合成李工待核对一"),
            ("b3", 24000, 27500, "合成李工待核对二"),
            ("ov1", 28000, 31500, "合成多人叠音"),
        ]
        mid = self._create_meeting_with_segments(title="合成批量收口测试", input_kind="live", ended=False, segments=segs)
        lcfg = self.client.get(
            f"/internal/live/v2/meetings/{mid}/speaker-local/live-config?allocate_session=1&capture_epoch=ep1",
            headers=self._native_headers(),
        ).get_json()
        sess = lcfg["live_session_id"]
        self._ack_microphone(mid, sess)

        # Initial utterances in g1 and g2.
        for sid, s_ms, e_ms, grp, qual in [
            ("a1", 0, 3500, "g1", "speech"),
            ("a2", 4000, 7500, "g1", "speech"),
            ("a3", 8000, 11500, "g1", "speech"),
            ("b1", 16000, 19500, "g2", "speech"),
            ("ov1", 28000, 31500, None, "overlap"),
        ]:
            self.client.post(
                f"/internal/live/v2/meetings/{mid}/speaker-local/live-segment",
                headers=self._native_headers(),
                json={
                    "capture_epoch": "ep1", "live_session_id": sess, "source": "microphone",
                    "segment_id": sid, "revision": 1, "audio_start_ms": s_ms, "audio_end_ms": e_ms,
                    "quality": qual, "group": grp, "voiced_ms": 3000,
                },
            )
        self._label(mid, "name_group", group="L1_m_g1", display_name="合成张工")
        self._label(mid, "name_group", group="L1_m_g2", display_name="合成李工")
        self._label(mid, "clear_segment", segment="a2")
        self._label(mid, "name_segment", segment="a3", display_name="合成赵工")

        # Subsequent tentative utterances arrive across both groups.
        for sid, s_ms, e_ms, grp in [
            ("a4", 12000, 15500, "g1"),
            ("b2", 20000, 23500, "g2"),
            ("b3", 24000, 27500, "g2"),
        ]:
            self.client.post(
                f"/internal/live/v2/meetings/{mid}/speaker-local/live-segment",
                headers=self._native_headers(),
                json={
                    "capture_epoch": "ep1", "live_session_id": sess, "source": "microphone",
                    "segment_id": sid, "revision": 1, "audio_start_ms": s_ms, "audio_end_ms": e_ms,
                    "quality": "speech", "group": grp, "voiced_ms": 3000,
                },
            )

        before = self._speaker_view(mid)
        tok = before["tentative_state_token"]
        self.assertTrue(tok)
        self.assertEqual(before["segments"]["a4"]["state"], "tentative_group")
        self.assertEqual(before["segments"]["b2"]["state"], "tentative_group")
        self.assertEqual(before["segments"]["b3"]["state"], "tentative_group")

        after = self._label(mid, "confirm_all_tentative", expected_tentative_token=tok)
        self.assertIsNone(after["tentative_state_token"])
        self.assertEqual(after["segments"]["a4"]["state"], "confirmed")
        self.assertEqual(after["segments"]["a4"]["display_name"], "合成张工")
        self.assertEqual(after["segments"]["b2"]["state"], "confirmed")
        self.assertEqual(after["segments"]["b2"]["display_name"], "合成李工")
        self.assertEqual(after["segments"]["b3"]["state"], "confirmed")
        self.assertEqual(after["segments"]["b3"]["display_name"], "合成李工")
        # Cleared, manual override, and overlap segments MUST remain untouched.
        self.assertEqual(after["segments"]["a2"]["state"], "anonymous")
        self.assertEqual(after["segments"]["a3"]["state"], "confirmed")
        self.assertEqual(after["segments"]["a3"]["display_name"], "合成赵工")
        self.assertEqual(after["segments"]["ov1"]["state"], "overlap")

        # Single undo reverts all 3 tentative utterances across both groups atomically.
        undone = self._label(mid, "undo")
        self.assertEqual(undone["segments"]["a4"]["state"], "tentative_group")
        self.assertEqual(undone["segments"]["b2"]["state"], "tentative_group")
        self.assertEqual(undone["segments"]["b3"]["state"], "tentative_group")
        self.assertEqual(undone["segments"]["a1"]["state"], "confirmed")
        self.assertEqual(undone["segments"]["b1"]["state"], "confirmed")
        self.assertEqual(undone["segments"]["a2"]["state"], "anonymous")
        self.assertEqual(undone["segments"]["a3"]["display_name"], "合成赵工")
        self.assertEqual(undone["tentative_state_token"], tok)

    def test_confirm_all_tentative_conflict_analysis_lock_and_validation(self):
        """confirm_all_tentative enforces 409 speaker_state_conflict (stale token, zero tentative, running analysis) and 400 validation."""
        self._enable_feature()
        segs = [
            ("c1", 0, 3500, "合成原话一"),
            ("c2", 4000, 7500, "合成原话二"),
            ("c3", 8000, 11500, "合成原话三"),
        ]
        mid = self._create_meeting_with_segments(title="合成并发校验测试", input_kind="live", ended=False, segments=segs)
        lcfg = self.client.get(
            f"/internal/live/v2/meetings/{mid}/speaker-local/live-config?allocate_session=1&capture_epoch=ep1",
            headers=self._native_headers(),
        ).get_json()
        sess = lcfg["live_session_id"]
        self._ack_microphone(mid, sess)

        self.client.post(
            f"/internal/live/v2/meetings/{mid}/speaker-local/live-segment",
            headers=self._native_headers(),
            json={
                "capture_epoch": "ep1", "live_session_id": sess, "source": "microphone",
                "segment_id": "c1", "revision": 1, "audio_start_ms": 0, "audio_end_ms": 3500,
                "quality": "speech", "group": "g1", "voiced_ms": 3000,
            },
        )
        self._label(mid, "name_group", group="L1_m_g1", display_name="合成张工")

        # 400 validation errors: missing token, mixed single-group fields, misused token on another action.
        for bad_payload in [
            {"action": "confirm_all_tentative"},
            {"action": "confirm_all_tentative", "expected_tentative_token": "tok-12345678", "group_id": "L1_m_g1"},
            {"action": "confirm_all_tentative", "expected_tentative_token": "tok-12345678", "segment_id": "c1"},
            {"action": "undo", "expected_tentative_token": "tok-12345678"},
        ]:
            r_bad = self.client.post(
                f"/live/v2/meetings/{mid}/speaker-local/label",
                headers=self._owner_headers(),
                json=bad_payload,
            )
            self.assertEqual(r_bad.status_code, 400, (bad_payload, r_bad.get_data(as_text=True)))

        # Zero tentative utterances -> 409 speaker_state_conflict.
        r_zero = self.client.post(
            f"/live/v2/meetings/{mid}/speaker-local/label",
            headers=self._owner_headers(),
            json={"action": "confirm_all_tentative", "expected_tentative_token": "stale-token-01"},
        )
        self.assertEqual(r_zero.status_code, 409)
        self.assertEqual(r_zero.get_json().get("code"), "speaker_state_conflict")

        # Add c2 -> capture token, then add c3 -> token becomes stale -> 409 speaker_state_conflict with zero mutation.
        self.client.post(
            f"/internal/live/v2/meetings/{mid}/speaker-local/live-segment",
            headers=self._native_headers(),
            json={
                "capture_epoch": "ep1", "live_session_id": sess, "source": "microphone",
                "segment_id": "c2", "revision": 1, "audio_start_ms": 4000, "audio_end_ms": 7500,
                "quality": "speech", "group": "g1", "voiced_ms": 3000,
            },
        )
        stale_tok = self._speaker_view(mid)["tentative_state_token"]
        self.client.post(
            f"/internal/live/v2/meetings/{mid}/speaker-local/live-segment",
            headers=self._native_headers(),
            json={
                "capture_epoch": "ep1", "live_session_id": sess, "source": "microphone",
                "segment_id": "c3", "revision": 1, "audio_start_ms": 8000, "audio_end_ms": 11500,
                "quality": "speech", "group": "g1", "voiced_ms": 3000,
            },
        )
        fresh_tok = self._speaker_view(mid)["tentative_state_token"]
        self.assertNotEqual(stale_tok, fresh_tok)

        r_stale = self.client.post(
            f"/live/v2/meetings/{mid}/speaker-local/label",
            headers=self._owner_headers(),
            json={"action": "confirm_all_tentative", "expected_tentative_token": stale_tok},
        )
        self.assertEqual(r_stale.status_code, 409)
        self.assertEqual(r_stale.get_json().get("code"), "speaker_state_conflict")
        self.assertEqual(self._speaker_view(mid)["segments"]["c2"]["state"], "tentative_group")

        # Queued / running offline analysis blocks confirm_all_tentative with 409 speaker_state_conflict.
        r_ana = self._request_analysis(mid)
        self.assertEqual(r_ana.status_code, 200, r_ana.get_data(as_text=True))
        r_queued = self.client.post(
            f"/live/v2/meetings/{mid}/speaker-local/label",
            headers=self._owner_headers(),
            json={"action": "confirm_all_tentative", "expected_tentative_token": fresh_tok},
        )
        self.assertEqual(r_queued.status_code, 409)
        self.assertEqual(r_queued.get_json().get("code"), "speaker_state_conflict")
        self.assertEqual(self._speaker_view(mid)["segments"]["c2"]["state"], "tentative_group")

        # After queued analysis expires (60s TTL), projected view.analysis.state becomes "failed", unblocking confirm_all_tentative.
        self.clock += 65.0
        r_ok = self.client.post(
            f"/live/v2/meetings/{mid}/speaker-local/label",
            headers=self._owner_headers(),
            json={"action": "confirm_all_tentative", "expected_tentative_token": fresh_tok},
        )
        self.assertEqual(r_ok.status_code, 200, r_ok.get_data(as_text=True))
        self.assertEqual(r_ok.get_json()["segments"]["c2"]["state"], "confirmed")
        self.assertEqual(r_ok.get_json()["segments"]["c3"]["state"], "confirmed")

    def test_live_group_merge_anchors_undo_evaporation_and_suggestion_withdrawal(self):
        self._enable_feature(auto_enable=True)
        mid_src = self._create_meeting_with_segments(title="合成建档源会议", input_kind="live", ended=True)
        pid_a, _ = self._enroll_and_activate(mid_src, "seg-1", "合成甲工")
        pid_b, _ = self._enroll_and_activate(mid_src, "seg-2", "合成乙工")

        mid = self._create_meeting_with_segments(
            title="合成实时聚类合并测试",
            input_kind="live",
            ended=False,
            segments=[
                ("s1", 0, 3500, "第一句匿名发言"),
                ("s2", 4000, 7500, "第二句分裂组发言"),
                ("s3", 8000, 11500, "第三句触发合并发言"),
                ("s4", 12000, 15500, "第四句用户锚定组发言"),
                ("s5", 16000, 19500, "第五句拒绝后合并复检"),
                ("s6", 20000, 23500, "第六句双峰撤回建议"),
                ("s7", 24000, 27500, "第七句手动合组撤销保护"),
            ],
        )
        session = self._live_session(mid)
        cfg = self.client.get(
            f"/internal/live/v2/meetings/{mid}/speaker-local/live-config?capture_epoch=ep1",
            headers=self._native_headers(),
        ).get_json()
        digest = cfg["match_snapshot_digest"]
        self.assertEqual(cfg["anchored_groups"], {"microphone": [], "system": []})

        # 1. Anonymous live merge (m_g1 -> m_g2) + evaporated 0-member m_g99 no-op preserving valid suggestion!
        self.assertTrue(self._classify(mid, session, "s1", group="m_g1"))
        self.assertTrue(self._classify(mid, session, "s2", group="m_g2"))
        r_merge = self.client.post(
            f"/internal/live/v2/meetings/{mid}/speaker-local/live-segment",
            headers=self._native_headers(),
            json={
                "segment_id": "s3",
                "capture_epoch": "ep1",
                "source": "microphone",
                "revision": 1,
                "audio_start_ms": 8000,
                "audio_end_ms": 11500,
                "live_session_id": session,
                "quality": "speech",
                "group": "m_g2",
                "merged_groups": ["m_g1", "m_g99"],
                "suggested_profile_id": pid_a,
                "confidence_band": "high",
                "used_match_snapshot_digest": digest,
            },
        ).get_json()
        self.assertTrue(r_merge["accepted"])
        self.assertEqual(r_merge["applied_merged_groups"], ["m_g1", "m_g99"])
        view = self._speaker_view(mid)
        self.assertEqual(view["segments"]["s1"]["group"], "L1_m_g2")
        self.assertEqual(view["segments"]["s2"]["group"], "L1_m_g2")
        self.assertEqual(view["segments"]["s3"]["group"], "L1_m_g2")
        self.assertEqual(view["segments"]["s1"]["suggested_profile_id"], pid_a)

        # 2. Bimodal clear_group_suggestion purges suggestion from both live state and undo history!
        self.assertTrue(self._classify(mid, session, "s4", group="m_g4"))
        self._label(mid, "name_group", group="L1_m_g4", display_name="合成丁工")
        # Naming L1_m_g4 recorded a history snapshot while L1_m_g2 had suggestion pid_a; L1_m_g2 MUST NOT be anchored!
        cfg_after_name = self.client.get(
            f"/internal/live/v2/meetings/{mid}/speaker-local/live-config?capture_epoch=ep1",
            headers=self._native_headers(),
        ).get_json()
        self.assertEqual(cfg_after_name["anchored_groups"]["microphone"], ["g4"])

        r_clear = self.client.post(
            f"/internal/live/v2/meetings/{mid}/speaker-local/live-segment",
            headers=self._native_headers(),
            json={
                "segment_id": "s6",
                "capture_epoch": "ep1",
                "source": "microphone",
                "revision": 1,
                "audio_start_ms": 20000,
                "audio_end_ms": 23500,
                "live_session_id": session,
                "quality": "speech",
                "group": "m_g2",
                "clear_group_suggestion": True,
                "used_match_snapshot_digest": digest,
            },
        ).get_json()
        self.assertTrue(r_clear["accepted"])
        self.assertNotIn("L1_m_g2", self._record(mid)["group_suggestions"])
        for snap in self._record(mid)["history"]:
            self.assertNotIn("L1_m_g2", snap.get("group_suggestions", {}))

        # 3. Anchored merge refusal (m_g4 is user-labeled) & cross-track refusal (s_g1) suppress tainted suggestion!
        r_refuse = self.client.post(
            f"/internal/live/v2/meetings/{mid}/speaker-local/live-segment",
            headers=self._native_headers(),
            json={
                "segment_id": "s5",
                "capture_epoch": "ep1",
                "source": "microphone",
                "revision": 1,
                "audio_start_ms": 16000,
                "audio_end_ms": 19500,
                "live_session_id": session,
                "quality": "speech",
                "group": "m_g5",
                "merged_groups": ["m_g4", "s_g1"],
                "suggested_profile_id": pid_b,
                "confidence_band": "high",
                "used_match_snapshot_digest": digest,
            },
        ).get_json()
        self.assertTrue(r_refuse["accepted"])
        self.assertEqual(r_refuse["applied_merged_groups"], [])
        self.assertIn("g4", r_refuse["anchored_groups"])
        self.assertEqual(self._speaker_view(mid)["segments"]["s4"]["group"], "L1_m_g4")
        self.assertNotIn("L1_m_g5", self._record(mid)["group_suggestions"])

        # 4. G5 rejection re-check: reject pid_b on L1_m_g5, give L1_m_g2 suggestion pid_b, then merge L1_m_g5 -> L1_m_g2!
        self._classify(
            mid,
            session,
            "s5",
            group="m_g5",
            suggested_profile_id=pid_b,
            confidence_band="medium",
            used_match_snapshot_digest=digest,
        )
        self._label(mid, "reject_suggestion", group="L1_m_g5")
        # Even though reject_suggestion pushed a history snapshot, anonymous L1_m_g5 is NOT locked as anchored!
        self._classify(
            mid,
            session,
            "s6",
            group="m_g2",
            suggested_profile_id=pid_b,
            confidence_band="high",
            used_match_snapshot_digest=digest,
        )
        self.assertEqual(self._speaker_view(mid)["segments"]["s6"]["suggested_profile_id"], pid_b)
        r_g5 = self.client.post(
            f"/internal/live/v2/meetings/{mid}/speaker-local/live-segment",
            headers=self._native_headers(),
            json={
                "segment_id": "s6",
                "capture_epoch": "ep1",
                "source": "microphone",
                "revision": 1,
                "audio_start_ms": 20000,
                "audio_end_ms": 23500,
                "live_session_id": session,
                "quality": "speech",
                "group": "m_g2",
                "merged_groups": ["m_g5"],
            },
        ).get_json()
        self.assertEqual(r_g5["applied_merged_groups"], ["m_g5"])
        self.assertNotIn("L1_m_g2", self._record(mid)["group_suggestions"])

        # 5. Manual merge_groups + Undo protection: underlying segments[sid].group AND manual_group are BOTH anchored!
        self._classify(mid, session, "s7", group="m_g7")
        v_before_manual = self._speaker_view(mid)
        tok_g7 = next(g for g in v_before_manual["groups"] if g["group_id"] == "L1_m_g7")["group_state_token"]
        tok_g2 = next(g for g in v_before_manual["groups"] if g["group_id"] == "L1_m_g2")["group_state_token"]
        res_manual = self.client.post(
            f"/live/v2/meetings/{mid}/speaker-local/label",
            headers=self._owner_headers(),
            json={
                "action": "merge_groups",
                "group_id": "L1_m_g7",
                "target_group_id": "L1_m_g2",
                "expected_group_token": tok_g7,
                "expected_target_group_token": tok_g2,
            },
        )
        self.assertEqual(res_manual.status_code, 200, res_manual.get_data(as_text=True))
        cfg_manual = self.client.get(
            f"/internal/live/v2/meetings/{mid}/speaker-local/live-config?capture_epoch=ep1",
            headers=self._native_headers(),
        ).get_json()
        self.assertTrue({"g2", "g4", "g7"}.issubset(set(cfg_manual["anchored_groups"]["microphone"])))

    def test_enroll_eligible_prefix_gate_nfkc_unique_names_shell_reuse_and_collision_receipt(self):
        from live.speaker_local import MAX_PROFILES

        self._enable_feature(auto_enable=True)
        mid = self._create_meeting_with_segments(
            title="合成声纹纯度与重名测试",
            input_kind="live",
            ended=False,
            segments=[
                ("seg-mixed", 0, 15000, "前十秒甲后五秒乙的交替发言"),
                ("seg-clean", 16000, 21000, "单人连续清晰发言样本一"),
                ("seg-clean-2", 22000, 27000, "单人连续清晰发言样本二"),
                ("seg-clean-3", 28000, 33000, "单人连续清晰发言样本三"),
            ],
        )
        session = self._live_session(mid)

        # 1. enroll_eligible=False disables can_enroll and rejects enroll_profile with 409.
        self._classify(mid, session, "seg-mixed", group="m_g1", enroll_eligible=False)
        self._classify(mid, session, "seg-clean", group="m_g2", enroll_eligible=True)
        view = self._speaker_view(mid)
        self.assertFalse(view["segments"]["seg-mixed"]["can_enroll"])
        self.assertTrue(view["segments"]["seg-clean"]["can_enroll"])
        r_inelig = self.client.post(
            "/live/v2/speaker-local/profiles/enroll",
            headers=self._owner_headers(),
            json={
                "meeting_id": mid,
                "segment_id": "seg-mixed",
                "expected_segment_token": view["segments"]["seg-mixed"]["segment_state_token"],
                "display_name": "合成混音人",
                "consent_confirmed": True,
            },
        )
        self.assertEqual(r_inelig.status_code, 409)

        # 2. Failed 0-sample shell profile + collision receipt resolution + reuse at MAX_PROFILES boundary!
        pid_existing, _ = self._enroll_and_activate(mid, "seg-clean", "合成林工 A")

        # Duplicate NFKC whitespace-collapsed name against active profile -> HTTP 409!
        r_dup = self.client.post(
            "/live/v2/speaker-local/profiles/enroll",
            headers=self._owner_headers(),
            json={
                "meeting_id": mid,
                "segment_id": "seg-clean-2",
                "expected_segment_token": self._speaker_view(mid)["segments"]["seg-clean-2"]["segment_state_token"],
                "display_name": " 合成林工　ａ ",
                "consent_confirmed": True,
            },
        )
        self.assertEqual(r_dup.status_code, 409)
        self.assertEqual(r_dup.get_json()["code"], "speaker_duplicate_profile_name")

        # Enroll a brand-new profile whose first sample fails with conflict_profile_id -> leaves 0-sample shell!
        r_shell = self.client.post(
            "/live/v2/speaker-local/profiles/enroll",
            headers=self._owner_headers(),
            json={
                "meeting_id": mid,
                "segment_id": "seg-clean-2",
                "expected_segment_token": self._speaker_view(mid)["segments"]["seg-clean-2"]["segment_state_token"],
                "display_name": "合成陈工",
                "consent_confirmed": True,
            },
        )
        self.assertEqual(r_shell.status_code, 201)
        shell_pid = r_shell.get_json()["profile_id"]
        shell_sid = r_shell.get_json()["sample_id"]
        rec_fail = self.client.post(
            f"/internal/live/v2/speaker-local/samples/{shell_sid}/receipt",
            headers=self._native_headers(),
            json={
                "sample_version": 1,
                "outcome": "failed",
                "conflict_profile_id": pid_existing,
                "error": "fallback",
            },
        )
        self.assertEqual(rec_fail.status_code, 200)
        profs = {p["profile_id"]: p for p in self.client.get("/live/v2/speaker-local/profiles", headers=self._owner_headers()).get_json()["profiles"]}
        self.assertIn("合成林工 A", profs[shell_pid]["samples"][0]["error"])

        # Rename another profile to an existing NFKC name -> HTTP 409!
        r_ren_dup = self.client.patch(
            f"/live/v2/speaker-local/profiles/{shell_pid}",
            headers=self._owner_headers(),
            json={"action": "rename", "display_name": "合成林工  a"},
        )
        self.assertEqual(r_ren_dup.status_code, 409)
        self.assertEqual(r_ren_dup.get_json()["code"], "speaker_duplicate_profile_name")

        # Fill profile table up to MAX_PROFILES (30) and prove retrying "合成陈工" reuses shell_pid in place!
        with self.wb.store.transaction() as db:
            owner_id = next(
                parsed["id"]
                for _, raw in db.execute("SELECT id, data FROM records WHERE kind='member'")
                if (parsed := json.loads(raw)) and parsed.get("role") == "owner"
            )
            project_id = self._record(mid)["project_id"]
            for idx in range(MAX_PROFILES - 2):
                filler_pid = f"{idx + 100:032x}"
                self.wb.store._put(db, "wb_voice_local_profile", filler_pid, {
                    "project_id": project_id,
                    "owner_id": owner_id,
                    "display_name": f"合成填充档案-{idx}",
                    "state": "active",
                    "version": 1,
                    "created_at": self.clock + idx,
                    "updated_at": self.clock + idx,
                })
        r_reuse = self.client.post(
            "/live/v2/speaker-local/profiles/enroll",
            headers=self._owner_headers(),
            json={
                "meeting_id": mid,
                "segment_id": "seg-clean-3",
                "expected_segment_token": self._speaker_view(mid)["segments"]["seg-clean-3"]["segment_state_token"],
                "display_name": "合成陈工",
                "consent_confirmed": True,
            },
        )
        self.assertEqual(r_reuse.status_code, 201, r_reuse.get_data(as_text=True))
        self.assertEqual(r_reuse.get_json()["profile_id"], shell_pid)

    def test_vault_cohort_digest_health_sync_and_warning_precedence(self):
        self._enable_feature(auto_enable=True)
        mid = self._create_meeting_with_segments(title="合成声纹库健康告警会议", input_kind="live", ended=True)
        pid1, _ = self._enroll_and_activate(mid, "seg-1", "合成赵工")
        self.clock += 1
        pid2, _ = self._enroll_and_activate(mid, "seg-2", "合成钱工")

        # 1. Before /vault-health is reported, /pending includes active_samples and vault_cohort_digest.
        p1 = self.client.get("/internal/live/v2/speaker-local/pending", headers=self._native_headers()).get_json()
        v_digest = p1["vault_cohort_digest"]
        self.assertTrue(v_digest)
        self.assertIsNone(p1["reported_vault_cohort_digest"])
        self.assertEqual(len(p1["active_samples"]), 2)

        # 2. Precedence 1: key_unavailable (signed vs unsigned_standard_workspace) overrides collisions & dup names.
        h_key = self.client.post(
            "/internal/live/v2/speaker-local/vault-health",
            headers=self._native_headers(),
            json={
                "vault_cohort_digest": v_digest,
                "status": "key_unavailable",
                "unsigned_standard_workspace": False,
                "colliding_profiles": [[pid2, pid1]],
            },
        )
        self.assertEqual(h_key.status_code, 200)
        self.assertIn("钥匙串声纹密钥暂不可读", self._speaker_view(mid)["vault_warning"])
        self.assertIn(
            "钥匙串声纹密钥暂不可读",
            self.client.get("/live/v2/speaker-local/profiles", headers=self._owner_headers()).get_json()["vault_warning"],
        )
        # While status != "ready", /pending continues supplying active_samples for 15s auto-recovery probes.
        p_unready = self.client.get("/internal/live/v2/speaker-local/pending", headers=self._native_headers()).get_json()
        self.assertIn("active_samples", p_unready)

        # 3. Precedence 2: status == "ready" with colliding_profiles -> omits active_samples on idle /pending & shows pair warning!
        self.client.post(
            "/internal/live/v2/speaker-local/vault-health",
            headers=self._native_headers(),
            json={
                "vault_cohort_digest": v_digest,
                "status": "ready",
                "unsigned_standard_workspace": False,
                "colliding_profiles": [[pid2, pid1]],
            },
        )
        p_ready = self.client.get("/internal/live/v2/speaker-local/pending", headers=self._native_headers()).get_json()
        self.assertNotIn("active_samples", p_ready)
        warn_col = self._speaker_view(mid)["vault_warning"]
        self.assertIn("「合成赵工」与「合成钱工」", warn_col)

        # Disabling live_suggestions_enabled hides meeting_view vault_warning while keeping Settings list_profiles warning!
        self._enable_feature(auto_enable=True, live_suggestions=False)
        p_after_toggle = self.client.get("/internal/live/v2/speaker-local/pending", headers=self._native_headers()).get_json()
        self.client.post(
            "/internal/live/v2/speaker-local/vault-health",
            headers=self._native_headers(),
            json={
                "vault_cohort_digest": p_after_toggle["vault_cohort_digest"],
                "status": "ready",
                "colliding_profiles": [[pid1, pid2]],
            },
        )
        self.assertIsNone(self._speaker_view(mid)["vault_warning"])
        self.assertIn(
            "高度重合",
            self.client.get("/live/v2/speaker-local/profiles", headers=self._owner_headers()).get_json()["vault_warning"],
        )

        # Pausing pid2 rotates vault_cohort_digest and clears collision warning immediately!
        self._enable_feature(auto_enable=True, live_suggestions=True)
        self.client.patch(
            f"/live/v2/speaker-local/profiles/{pid2}",
            headers=self._owner_headers(),
            json={"action": "pause"},
        )
        self.assertIsNone(self._speaker_view(mid)["vault_warning"])
        self.assertIsNone(
            self.client.get("/live/v2/speaker-local/profiles", headers=self._owner_headers()).get_json()["vault_warning"]
        )

    def test_live_subcluster_merge_respects_g5_rejection_records_and_batch_confirm(self):
        """G5 rejection_records block merging an excluded anonymous group into a same-profile named group and protect confirm_all_tentative."""
        self._enable_feature(auto_enable=True)
        mid_src = self._create_meeting_with_segments(title="合成声纹基准会议", input_kind="live", ended=True)
        pid_zhang, _ = self._enroll_and_activate(mid_src, "seg-1", "合成张工")

        mid = self._create_meeting_with_segments(
            title="合成G5拒绝防穿透测试",
            input_kind="live",
            ended=False,
            segments=[
                ("s1", 0, 3500, "合成张工确认首句"),
                ("s2", 4000, 7500, "合成相近异人被排除句"),
                ("s3", 8000, 11500, "合成张工同组跟随新句"),
            ],
        )
        session = self._live_session(mid)
        digest = self.client.get(
            f"/internal/live/v2/meetings/{mid}/speaker-local/live-config?capture_epoch=ep1",
            headers=self._native_headers(),
        ).get_json()["match_snapshot_digest"]

        # 1. Confirm L1_m_g1 as 合成张工 (pid_zhang).
        self._classify(
            mid,
            session,
            "s1",
            group="m_g1",
            suggested_profile_id=pid_zhang,
            confidence_band="high",
            used_match_snapshot_digest=digest,
        )
        self._label(mid, "confirm_suggestion", group="L1_m_g1", profile_id=pid_zhang)

        # 2. s2 arrives in m_g2 with suggestion pid_zhang; user clicks 「不是此人」 (reject_suggestion).
        self._classify(
            mid,
            session,
            "s2",
            group="m_g2",
            suggested_profile_id=pid_zhang,
            confidence_band="medium",
            used_match_snapshot_digest=digest,
        )
        self._label(mid, "reject_suggestion", group="L1_m_g2")

        # Both g1 (named) and g2 (explicitly rejected against active named profile pid_zhang) MUST be anchored!
        cfg_anchored = self.client.get(
            f"/internal/live/v2/meetings/{mid}/speaker-local/live-config?capture_epoch=ep1",
            headers=self._native_headers(),
        ).get_json()
        self.assertEqual(cfg_anchored["anchored_groups"]["microphone"], ["g1", "g2"])

        # 3. Even if an in-flight worker race emits group="m_g1", merged_groups=["m_g2"] on s3,
        # ingest_live_segment MUST refuse merging m_g2 into L1_m_g1!
        r_race = self.client.post(
            f"/internal/live/v2/meetings/{mid}/speaker-local/live-segment",
            headers=self._native_headers(),
            json={
                "segment_id": "s3",
                "capture_epoch": "ep1",
                "source": "microphone",
                "revision": 1,
                "audio_start_ms": 8000,
                "audio_end_ms": 11500,
                "live_session_id": session,
                "quality": "speech",
                "group": "m_g1",
                "merged_groups": ["m_g2"],
                "voiced_ms": 3000,
            },
        ).get_json()
        self.assertTrue(r_race["accepted"])
        self.assertEqual(r_race["applied_merged_groups"], [])
        self.assertEqual(r_race["anchored_groups"], ["g1", "g2"])

        v_mid = self._speaker_view(mid)
        self.assertEqual(v_mid["segments"]["s2"]["group"], "L1_m_g2")
        self.assertEqual(v_mid["segments"]["s2"]["state"], "anonymous")
        self.assertEqual(v_mid["segments"]["s3"]["group"], "L1_m_g1")
        self.assertEqual(v_mid["segments"]["s3"]["state"], "tentative_group")

        # 4. Post-meeting confirm_all_tentative locks s3 into 合成张工 while keeping rejected s2 strictly anonymous!
        v_after = self._label(mid, "confirm_all_tentative", expected_tentative_token=v_mid["tentative_state_token"])
        self.assertEqual(v_after["segments"]["s1"]["state"], "confirmed")
        self.assertEqual(v_after["segments"]["s3"]["state"], "confirmed")
        self.assertEqual(v_after["segments"]["s3"]["display_name"], "合成张工")
        self.assertEqual(v_after["segments"]["s2"]["group"], "L1_m_g2")
        self.assertEqual(v_after["segments"]["s2"]["state"], "anonymous")

    def test_meeting_deletion_fenced_states_return_409(self):
        """deleting and delete_failed meetings return HTTP 409 meeting_deletion_fenced across speaker-local endpoints."""
        self._enable_feature(auto_enable=True)
        mid = self._create_meeting_with_segments(title="合成删除围栏测试会议", input_kind="live", ended=True)
        tok_seg = self._speaker_view(mid)["segments"]["seg-1"]["segment_state_token"]

        for fenced_state in ("deleting", "delete_failed"):
            with self.wb.store.transaction() as db:
                m = self.wb.store._get(db, "wb_meeting", mid)
                m["state"] = fenced_state
                self.wb.store._put(db, "wb_meeting", mid, m)

            for method, path, payload in [
                ("GET", f"/live/v2/meetings/{mid}/speaker-local", None),
                ("POST", f"/live/v2/meetings/{mid}/speaker-local/consent", {"enabled": True}),
                ("POST", f"/live/v2/meetings/{mid}/speaker-local/analyze", {}),
                ("POST", f"/live/v2/meetings/{mid}/speaker-local/label", {"action": "undo"}),
                ("POST", f"/live/v2/meetings/{mid}/speaker-local/named-export", {}),
                (
                    "POST",
                    "/live/v2/speaker-local/profiles/enroll",
                    {
                        "meeting_id": mid,
                        "segment_id": "seg-1",
                        "expected_segment_token": tok_seg,
                        "display_name": "合成围栏测试人",
                        "consent_confirmed": True,
                    },
                ),
            ]:
                resp = (
                    self.client.get(path, headers=self._owner_headers())
                    if method == "GET"
                    else self.client.post(path, headers=self._owner_headers(), json=payload)
                )
                self.assertEqual(resp.status_code, 409, (fenced_state, method, path, resp.get_data(as_text=True)))
                self.assertEqual(resp.get_json().get("code"), "meeting_deletion_fenced", (fenced_state, path))


if __name__ == "__main__":
    unittest.main()
