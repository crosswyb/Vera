"""Targeted 50WH regression, parity, N-1 -> N upgrade, and harsh-condition tests for live/speaker_local.py."""

from __future__ import annotations

import json
import os
import random
import secrets
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from live.recording_archive import identity as file_identity
from live.speaker_attribution import _get as raw_get
from live.speaker_local import (
    LIVE_SEG_KIND,
    MAX_UNDO_HISTORY,
    MEETING_KIND,
    PROFILE_KIND,
    SAMPLE_KIND,
    SETTINGS_KIND,
    UNDO_KIND,
    MeetingLabelAction,
    NativeAnalyzeComplete,
    NativeAnalyzedSegment,
    NativeLiveSegment,
    SpeakerLocalService,
    _active_meetings_by_project,
    _active_profiles_by_project,
    _active_samples_by_project,
    _has_cleanup_pending_sample,
)
from live.store import LiveError, LiveStore
from live.workbench import Workbench


class Test50WHSpeakerLocal(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="vera-50wh-spk-test-")).resolve()
        self.state_dir = self.tmp / "state"
        self.out_dir = self.tmp / "out"
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self.out_dir.mkdir(parents=True, exist_ok=True)
        self._old_env = {
            k: os.environ.get(k)
            for k in ("VERA_WORKBENCH_STATE_DIR", "VERA_WORKBENCH_OUTPUT_ROOT")
        }
        os.environ["VERA_WORKBENCH_STATE_DIR"] = str(self.state_dir)
        os.environ["VERA_WORKBENCH_OUTPUT_ROOT"] = str(self.out_dir)
        self.clock = 1_700_000_000.0
        self.store = LiveStore(self.state_dir / "workbench.db")
        self.wb = Workbench(self.store, self.out_dir)
        self.sl = SpeakerLocalService(self.wb, now=lambda: self.clock)
        self.wb.speaker_local = self.sl
        self.proj_id = "proj-50wh-synth"
        self.owner_id = "owner-50wh-synth"
        self.agent_id = "agent-50wh-synth"
        with self.store.transaction() as db:
            self.store._put(db, "project", self.proj_id, {"id": self.proj_id, "name": "Synth"})
            self.store._put(
                db, "member", self.owner_id,
                {"id": self.owner_id, "project_id": self.proj_id, "role": "owner", "enabled": True, "name": "Owner"},
            )
            self.store._put(
                db, "member", self.agent_id,
                {"id": self.agent_id, "project_id": self.proj_id, "role": "agent", "enabled": True, "name": "Agent"},
            )
            self.store._put(db, SETTINGS_KIND, "default", {
                "enabled": True,
                "auto_enable_new_meetings": True,
                "live_suggestions_enabled": True,
                "version": 1,
                "match_auth_generation": 1,
                "global_consent_gen": 1,
            })
        self.owner = {"id": self.owner_id, "project_id": self.proj_id, "role": "owner"}
        self.agent = {"id": self.agent_id, "project_id": self.proj_id, "role": "agent"}

    def tearDown(self):
        self.store.close()
        for k, v in self._old_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _create_meeting(
        self,
        mid: str,
        *,
        state: str = "active",
        n_segs: int = 8,
        merged_fallback: bool = False,
        sources: tuple[str, ...] = ("microphone", "system"),
    ) -> dict:
        mtg_dir = self.out_dir / mid
        mtg_dir.mkdir(parents=True, exist_ok=True)
        recordings = []
        merged_audio = {}
        if merged_fallback:
            mp = mtg_dir / "merged.m4a"
            mp.write_bytes(b"SYNTHMERGED" * 256)
            merged_audio = {
                "state": "saved",
                "path": f"{mid}/merged.m4a",
                "epoch_count": 1,
                "alignment_warning": False,
                "duration_ms": max(10000, n_segs * 4000),
                "source_ids": [f"ep1:{s}" for s in sources],
                "identity": file_identity(mp),
            }
        else:
            for src in sources:
                fp = mtg_dir / f"{src}.m4a"
                fp.write_bytes(f"SYNTH-{src}".encode() * 256)
                recordings.append({
                    "id": f"ep1:{src}",
                    "epoch": "ep1",
                    "source": src,
                    "state": "saved",
                    "path": f"{mid}/{src}.m4a",
                    "duration_ms": max(10000, n_segs * 4000),
                    "identity": file_identity(fp),
                })
        meeting = {
            "id": mid,
            "project_id": self.proj_id,
            "title": f"Synthetic {mid}",
            "state": state,
            "mode": "real",
            "input_kind": "live",
            "folder": mid,
            "directory": mid,
            "output_root": str(self.out_dir),
            "created_at": self.clock,
            "updated_at": self.clock,
            "generation": 1,
            "recordings": recordings,
            "merged_audio": merged_audio,
            "capture_epochs": {"ep1": {"state": "recording", "sources": list(sources)}},
        }
        with self.store.transaction() as db:
            self.store._put(db, "wb_meeting", mid, meeting)
            mstate = SpeakerLocalService._empty_meeting_state(meeting, self.owner_id, {"live_suggestions_enabled": True})
            mstate["enabled"] = True
            self.store._put(db, MEETING_KIND, mid, mstate)
            for i in range(n_segs):
                sid = f"seg-{i}"
                src = sources[i % len(sources)]
                start_ms = i * 4000
                end_ms = start_ms + 3200
                self.store._put(db, "wb_segment", f"{mid}:{sid}", {
                    "id": sid,
                    "meeting_id": mid,
                    "segment_id": sid,
                    "type": "transcript.final",
                    "revision": 1,
                    "acoustic_revision": 1,
                    "capture_epoch": "ep1",
                    "source": src,
                    "stream_id": f"{src}-ep1",
                    "audio_start_ms": start_ms,
                    "audio_end_ms": end_ms,
                    "text": f"Synthetic line {i}",
                    "event_seq": i + 1,
                    "received_at": self.clock + i,
                })
        return meeting

    def _start_live_session(self, mid: str, sources: tuple[str, ...] = ("microphone", "system")) -> str:
        cfg = self.sl.live_config(self.agent, mid, allocate_session=True, capture_epoch="ep1")
        self.assertTrue(cfg["enabled"])
        sess_id = cfg["live_session_id"]
        with self.store.transaction() as db:
            ms = self.store._get(db, MEETING_KIND, mid)
            ms["active_live_session"]["authorized_start_frames"] = {s: 0 for s in sources}
            self.store._put(db, MEETING_KIND, mid, ms)
        return sess_id

    def _seed_profile_and_sample(self, name: str, *, state: str = "active", expires_in: float = 86400 * 30) -> tuple[str, str]:
        pid = secrets.token_hex(16)
        sid = secrets.token_hex(16)
        with self.store.transaction() as db:
            self.store._put(db, PROFILE_KIND, pid, {
                "project_id": self.proj_id,
                "owner_id": self.owner_id,
                "display_name": name,
                "state": "active",
                "version": 1,
                "created_at": self.clock,
                "updated_at": self.clock,
            })
            self.store._put(db, SAMPLE_KIND, sid, {
                "project_id": self.proj_id,
                "owner_id": self.owner_id,
                "profile_id": pid,
                "state": state,
                "model_generation": "C01E0001-7EAB-44F3-B082-000000008201",
                "physical_version": 1,
                "version": 1,
                "expires_at": self.clock + expires_in,
            })
        return pid, sid

    # MARK: - Target 1 & Target 2 Parity Tests

    def test_cross_source_overlap_index_bit_for_bit_parity(self):
        rng = random.Random(50_2026)
        epochs = ("ep1", "ep2", "ep3", None)
        sources = ("microphone", "system", "file", None)
        all_segs = []
        # Include adversarial touching, nested, identical, 1ms overlap, and degenerate intervals.
        fixed = [
            {"segment_id": "f0", "capture_epoch": "ep1", "source": "microphone", "audio_start_ms": 0, "audio_end_ms": 5000},
            {"segment_id": "f1", "capture_epoch": "ep1", "source": "system", "audio_start_ms": 5000, "audio_end_ms": 9000},
            {"segment_id": "f2", "capture_epoch": "ep1", "source": "system", "audio_start_ms": 4999, "audio_end_ms": 6000},
            {"segment_id": "f3", "capture_epoch": "ep1", "source": "microphone", "audio_start_ms": 5000, "audio_end_ms": 5000},
            {"segment_id": "f4", "capture_epoch": "ep1", "source": "file", "audio_start_ms": 1000, "audio_end_ms": 2000},
            {"segment_id": "f5", "capture_epoch": "ep2", "source": "microphone", "audio_start_ms": 0, "audio_end_ms": 5000},
            {"segment_id": "f6", "capture_epoch": "ep2", "source": "system", "audio_start_ms": 5000, "audio_end_ms": 10000},
            {"segment_id": "f7", "capture_epoch": "ep2", "source": "microphone", "audio_start_ms": 10000, "audio_end_ms": 15000},
        ]
        all_segs.extend(fixed)
        for i in range(400):
            s = rng.randint(0, 50_000)
            e = s + rng.choice([1, 50, 500, 3000, 8000])
            all_segs.append({
                "segment_id": f"r-{i}",
                "capture_epoch": rng.choice(epochs),
                "source": rng.choice(sources),
                "audio_start_ms": s,
                "audio_end_ms": e,
            })

        idx = SpeakerLocalService._build_cross_source_overlap_index(all_segs)
        for seg in all_segs:
            expected = SpeakerLocalService._has_cross_source_overlap(seg, all_segs)
            actual = SpeakerLocalService._has_cross_source_overlap_indexed(seg, idx)
            self.assertEqual(actual, expected, f"Mismatch for {seg}")

    def test_rejection_index_bit_for_bit_parity(self):
        rng = random.Random(50_9999)
        pids = [f"{i:032x}" for i in range(1, 21)]
        epochs = ("ep1", "ep2")
        sources = ("microphone", "system")

        segs_by_id = {}
        for i in range(300):
            sid = f"seg-{i}"
            s = rng.randint(0, 80_000)
            e = s + rng.choice([10, 500, 3000])
            segs_by_id[sid] = {
                "segment_id": sid,
                "capture_epoch": rng.choice(epochs),
                "source": rng.choice(sources),
                "audio_start_ms": s,
                "audio_end_ms": e,
            }

        records = []
        for r_i in range(30):
            pid = pids[r_i % len(pids)]  # duplicate pids across multiple records!
            spans = []
            for _ in range(15):
                s = rng.randint(0, 80_000)
                e = s + rng.choice([0, 1, 400, 2500])
                spans.append({"epoch": rng.choice(epochs), "source": rng.choice(sources), "start_ms": s, "end_ms": e})
            records.append({
                "profile_id": pid,
                "segment_ids": [f"seg-{rng.randint(0, 299)}" for _ in range(4)],
                "spans": spans,
            })
        mstate = {"rejection_records": records}

        def naive_rejected(member_sids: list[str]) -> set[str]:
            member_set = set(member_sids)
            member_spans = []
            for sid in member_sids:
                seg = segs_by_id.get(sid)
                if seg and isinstance(seg.get("audio_start_ms"), int) and isinstance(seg.get("audio_end_ms"), int):
                    member_spans.append({
                        "epoch": seg.get("capture_epoch") or "",
                        "source": seg.get("source") or "",
                        "start_ms": seg["audio_start_ms"],
                        "end_ms": seg["audio_end_ms"],
                    })
            out = set()
            for rec in records:
                pid = rec.get("profile_id")
                if not pid or pid in out:
                    continue
                if member_set.intersection(rec.get("segment_ids") or ()):
                    out.add(pid)
                    continue
                if any(SpeakerLocalService._spans_overlap(ms, rs) for ms in member_spans for rs in (rec.get("spans") or ())):
                    out.add(pid)
            return out

        rej_idx = SpeakerLocalService._build_rejection_index(mstate)
        # Single-segment parity
        for sid, seg in segs_by_id.items():
            expected = naive_rejected([sid])
            actual = self.sl._rejected_profiles_for_members(mstate, [sid], segs_by_id, rejection_index=rej_idx)
            self.assertEqual(actual, expected, f"Single-seg mismatch on {sid}")
            for pid in pids:
                self.assertEqual(
                    SpeakerLocalService._is_profile_rejected_for_segment(rej_idx, pid, sid, seg),
                    pid in expected,
                )
        # Multi-segment group parity
        all_sids = list(segs_by_id.keys())
        for _ in range(50):
            group = rng.sample(all_sids, k=rng.randint(1, 20))
            expected = naive_rejected(group)
            actual = self.sl._rejected_profiles_for_members(mstate, group, segs_by_id, rejection_index=rej_idx)
            self.assertEqual(actual, expected)

    # MARK: - Target 3: Partial Indexes & Cache Invalidation

    def test_partial_indexes_used_by_query_planner(self):
        with self.store.read_transaction() as db:
            idx_names = {
                r[0]
                for r in db.execute(
                    "SELECT name FROM sqlite_master WHERE type='index' "
                    "AND name IN ('idx_spk_active_mtgs', 'idx_spk_sample_state', 'idx_spk_active_profiles')"
                )
            }
            self.assertEqual(
                idx_names,
                {"idx_spk_active_mtgs", "idx_spk_sample_state", "idx_spk_active_profiles"},
            )
            plans = {
                "active_mtgs": [
                    r[3]
                    for r in db.execute(
                        """EXPLAIN QUERY PLAN
                           SELECT id, data FROM records
                           WHERE kind='wb_voice_local_meeting'
                             AND json_extract(data, '$.project_id')=?
                             AND (
                                 json_extract(data, '$.analysis_job.state') IN ('queued', 'running')
                                 OR json_extract(data, '$.active_live_session.session_id') IS NOT NULL
                             )""",
                        (self.proj_id,),
                    )
                ],
                "cleanup_sample": [
                    r[3]
                    for r in db.execute(
                        """EXPLAIN QUERY PLAN
                           SELECT 1 FROM records
                           WHERE kind='wb_voice_local_sample'
                             AND json_extract(data, '$.project_id')=?
                             AND json_extract(data, '$.state')='cleanup_pending'
                             AND json_extract(data, '$.state') IN ('waiting_vault', 'cleanup_pending', 'active')
                           LIMIT 1""",
                        (self.proj_id,),
                    )
                ],
                "active_samples": [
                    r[3]
                    for r in db.execute(
                        """EXPLAIN QUERY PLAN
                           SELECT id, data FROM records
                           WHERE kind='wb_voice_local_sample'
                             AND json_extract(data, '$.project_id')=?
                             AND json_extract(data, '$.state') IN ('waiting_vault', 'cleanup_pending', 'active')""",
                        (self.proj_id,),
                    )
                ],
                "active_profiles": [
                    r[3]
                    for r in db.execute(
                        """EXPLAIN QUERY PLAN
                           SELECT id, data FROM records
                           WHERE kind='wb_voice_local_profile'
                             AND json_extract(data, '$.project_id')=?
                             AND json_extract(data, '$.state') != 'forgotten'""",
                        (self.proj_id,),
                    )
                ],
            }
        self.assertTrue(any("idx_spk_active_mtgs" in line for line in plans["active_mtgs"]), plans["active_mtgs"])
        self.assertTrue(any("idx_spk_sample_state" in line for line in plans["cleanup_sample"]), plans["cleanup_sample"])
        self.assertTrue(any("idx_spk_sample_state" in line for line in plans["active_samples"]), plans["active_samples"])
        self.assertTrue(any("idx_spk_active_profiles" in line for line in plans["active_profiles"]), plans["active_profiles"])

    def test_pending_jobs_and_has_pending_work_cache_invalidation_and_clock_expiry(self):
        pid, sid = self._seed_profile_and_sample("SynthAlpha", expires_in=3600)
        p1 = self.sl.pending_jobs(self.agent)
        p2 = self.sl.pending_jobs(self.agent)  # warm cache hit
        self.assertEqual(p1, p2)
        self.assertIsNotNone(p1["match_snapshot_digest"])
        self.assertEqual(len(p1["active_samples"]), 1)

        with self.store.read_transaction() as db:
            self.assertFalse(self.sl.has_pending_work(db, self.proj_id))

        # Advance clock past sample expiry WITHOUT any DB write -> cache MUST miss and freeze sample!
        self.clock += 3601
        p3 = self.sl.pending_jobs(self.agent)
        self.assertIsNone(p3["match_snapshot_digest"])
        self.assertEqual(len(p3["removals"]), 1)
        self.assertEqual(p3["removals"][0]["sample_id"], sid)

        with self.store.read_transaction() as db:
            self.assertTrue(self.sl.has_pending_work(db, self.proj_id))
            self.assertTrue(_has_cleanup_pending_sample(db, self.proj_id))

    def test_poll_snapshot_cannot_reinsert_revoked_sample_in_new_generation(self):
        _, sid = self._seed_profile_and_sample("SynthAlpha")
        load = self.sl._load_active_cohort

        def revoke_before_load(*args, **kwargs):
            # pending_jobs has already established its WAL read snapshot.
            # A second connection commits the revocation before the cache fill.
            with self.store.transaction() as writer:
                sample = self.store._get(writer, SAMPLE_KIND, sid)
                sample["state"] = "cleanup_pending"
                self.store._put(writer, SAMPLE_KIND, sid, sample)
            return load(*args, **kwargs)

        with patch.object(self.sl, "_load_active_cohort", side_effect=revoke_before_load):
            self.sl.pending_jobs(self.agent)
        latest = self.sl.pending_jobs(self.agent)
        self.assertIsNone(latest["match_snapshot_digest"])
        self.assertNotIn("active_samples", latest)
        self.assertEqual([row["sample_id"] for row in latest["removals"]], [sid])

    # MARK: - Target 4: Incremental apply_label Parity & Compact Undo Delta

    def test_apply_label_incremental_refresh_exact_parity_all_actions(self):
        mid = "mtg-all-actions"
        self._create_meeting(mid, state="active", n_segs=10)
        pid_a, _ = self._seed_profile_and_sample("SynthAlpha")
        pid_b, _ = self._seed_profile_and_sample("SynthBeta")
        sess_id = self._start_live_session(mid)

        # Ingest 10 live segments across 3 groups (g1: 4, g2: 3, g3: 3)
        cfg = self.sl.live_config(self.agent, mid, capture_epoch="ep1")
        digest = cfg["match_snapshot_digest"]
        for i in range(10):
            grp = "g1" if i < 4 else ("g2" if i < 7 else "g3")
            sugg_pid = pid_a if (i == 0) else (pid_b if i == 4 else None)
            req = NativeLiveSegment(
                capture_epoch="ep1",
                live_session_id=sess_id,
                source="microphone" if i % 2 == 0 else "system",
                segment_id=f"seg-{i}",
                revision=1,
                audio_start_ms=i * 4000,
                audio_end_ms=i * 4000 + 3200,
                quality="speech",
                group=grp,
                voiced_ms=2800,
                suggested_profile_id=sugg_pid,
                confidence_band="high" if sugg_pid else None,
                used_match_snapshot_digest=digest if sugg_pid else None,
            )
            self.assertTrue(self.sl.ingest_live_segment(self.agent, mid, req)["accepted"])

        def assert_apply_matches_fresh(req: MeetingLabelAction) -> dict:
            returned = self.sl.apply_label(self.owner, mid, req)
            fresh = self.sl.meeting_view(self.owner, mid)
            self.assertEqual(returned, fresh, f"Incremental view diverged on action={req.action}")
            return returned

        v = self.sl.meeting_view(self.owner, mid)
        g_m1 = "L1_m_g1"
        g_m2 = "L1_m_g2"
        g_m3 = "L1_m_g3"
        g_s1 = "L1_s_g1"

        # 1. confirm_suggestion on g_m1
        gtok = next(g["group_state_token"] for g in v["groups"] if g["group_id"] == g_m1)
        v = assert_apply_matches_fresh(MeetingLabelAction(
            action="confirm_suggestion", group_id=g_m1, profile_id=pid_a, expected_group_token=gtok,
        ))
        # 2. reject_suggestion on g_m2
        gtok = next(g["group_state_token"] for g in v["groups"] if g["group_id"] == g_m2)
        v = assert_apply_matches_fresh(MeetingLabelAction(
            action="reject_suggestion", group_id=g_m2, profile_id=pid_b, expected_group_token=gtok,
        ))
        # 3. name_segment
        v = assert_apply_matches_fresh(MeetingLabelAction(
            action="name_segment", segment_id="seg-6", display_name="ManualOne",
            expected_segment_token=v["segments"]["seg-6"]["segment_state_token"],
        ))
        # 4. clear_segment
        v = assert_apply_matches_fresh(MeetingLabelAction(
            action="clear_segment", segment_id="seg-6",
            expected_segment_token=v["segments"]["seg-6"]["segment_state_token"],
        ))
        # 5. name_group on g_m3
        gtok = next(g["group_state_token"] for g in v["groups"] if g["group_id"] == g_m3)
        v = assert_apply_matches_fresh(MeetingLabelAction(
            action="name_group", group_id=g_m3, display_name="HostThree", expected_group_token=gtok,
        ))
        # 6. merge_groups (g_s1 -> g_m3, triggers group_number reordering + tentative segments!)
        src_tok = next(g["group_state_token"] for g in v["groups"] if g["group_id"] == g_s1)
        dst_tok = next(g["group_state_token"] for g in v["groups"] if g["group_id"] == g_m3)
        v = assert_apply_matches_fresh(MeetingLabelAction(
            action="merge_groups", group_id=g_s1, target_group_id=g_m3,
            expected_group_token=src_tok, expected_target_group_token=dst_tok,
        ))
        # 7. confirm_tentative_segment
        tent_sid = next(sid for sid, row in v["segments"].items() if row["state"] == "tentative_group")
        v = assert_apply_matches_fresh(MeetingLabelAction(
            action="confirm_tentative_segment", segment_id=tent_sid,
            expected_segment_token=v["segments"][tent_sid]["segment_state_token"],
        ))
        # 8. confirm_tentative_group (if any left) or confirm_all_tentative
        if v.get("tentative_state_token"):
            v = assert_apply_matches_fresh(MeetingLabelAction(
                action="confirm_all_tentative", expected_tentative_token=v["tentative_state_token"],
            ))
        # 9. clear_group
        gtok = next(g["group_state_token"] for g in v["groups"] if g["group_id"] == g_m3)
        v = assert_apply_matches_fresh(MeetingLabelAction(
            action="clear_group", group_id=g_m3, expected_group_token=gtok,
        ))
        # 10. legacy group & segment review actions
        with self.store.transaction() as db:
            ms = self.store._get(db, MEETING_KIND, mid)
            ms["legacy_review_groups"][g_m2] = {"display_name": "LegacyGrp"}
            ms["legacy_review_segments"]["seg-8"] = {"display_name": "LegacySeg"}
            self.store._put(db, MEETING_KIND, mid, ms)
        v = self.sl.meeting_view(self.owner, mid)
        v = assert_apply_matches_fresh(MeetingLabelAction(
            action="confirm_legacy_segment", segment_id="seg-8",
            expected_segment_token=v["segments"]["seg-8"]["segment_state_token"],
        ))
        gtok = next(g["group_state_token"] for g in v["groups"] if g["group_id"] == g_m2)
        v = assert_apply_matches_fresh(MeetingLabelAction(
            action="confirm_legacy_group", group_id=g_m2, expected_group_token=gtok,
        ))
        # 11. undo back through multiple steps
        for _ in range(5):
            v = assert_apply_matches_fresh(MeetingLabelAction(action="undo"))

        # Verify hot mstate row has empty inline history and sibling undo record exists
        with self.store.read_transaction() as db:
            ms = self.store._get(db, MEETING_KIND, mid)
            undo_row = self.store._get(db, UNDO_KIND, mid)
        self.assertEqual(ms["history"], [])
        self.assertIsNotNone(undo_row)
        self.assertTrue(len(undo_row["entries"]) > 0)

    def test_undo_delta_scrubs_recut_suggestions_and_caps_at_20(self):
        mid = "mtg-undo-cap"
        self._create_meeting(mid, state="active", n_segs=6, sources=("microphone",))
        pid, _ = self._seed_profile_and_sample("SynthGamma")
        sess_id = self._start_live_session(mid, sources=("microphone",))
        digest = self.sl.live_config(self.agent, mid, capture_epoch="ep1")["match_snapshot_digest"]

        for i in range(6):
            req = NativeLiveSegment(
                capture_epoch="ep1", live_session_id=sess_id, source="microphone",
                segment_id=f"seg-{i}", revision=1, audio_start_ms=i * 4000, audio_end_ms=i * 4000 + 3200,
                quality="speech", group="g1" if i < 2 else "g2", voiced_ms=2500,
                suggested_profile_id=pid if i == 0 else None,
                confidence_band="high" if i == 0 else None,
                used_match_snapshot_digest=digest if i == 0 else None,
            )
            self.assertTrue(self.sl.ingest_live_segment(self.agent, mid, req)["accepted"])

        # Reject suggestion on L1_m_g1 -> delta_v1 stores old suggestion in put["group_suggestions"]!
        v = self.sl.meeting_view(self.owner, mid)
        gtok = next(g["group_state_token"] for g in v["groups"] if g["group_id"] == "L1_m_g1")
        v = self.sl.apply_label(self.owner, mid, MeetingLabelAction(
            action="reject_suggestion", group_id="L1_m_g1", profile_id=pid, expected_group_token=gtok,
        ))
        # Recut seg-0 -> reconcile_changed_audio_in MUST scrub L1_m_g1 from UNDO_KIND put["group_suggestions"]!
        with self.store.transaction() as db:
            seg0 = self.store._get(db, "wb_segment", f"{mid}:seg-0")
            seg0.update(audio_start_ms=200, revision=2, acoustic_revision=2)
            self.store._put(db, "wb_segment", f"{mid}:seg-0", seg0)
            self.sl.reconcile_changed_audio_in(db, self.store._get(db, "wb_meeting", mid))
        undone = self.sl.apply_label(self.owner, mid, MeetingLabelAction(action="undo"))
        self.assertEqual(undone["segments"]["seg-1"]["state"], "anonymous")

        # 25 consecutive labels cap at MAX_UNDO_HISTORY (20)
        cur = undone
        for i in range(25):
            tok = cur["segments"]["seg-2"]["segment_state_token"]
            cur = self.sl.apply_label(self.owner, mid, MeetingLabelAction(
                action="name_segment", segment_id="seg-2", display_name=f"Name_{i}", expected_segment_token=tok,
            ))
        with self.store.read_transaction() as db:
            undo_row = self.store._get(db, UNDO_KIND, mid)
            ms = self.store._get(db, MEETING_KIND, mid)
        self.assertEqual(ms["history"], [])
        self.assertEqual(len(undo_row["entries"]), MAX_UNDO_HISTORY)
        self.assertEqual(ms["undo_meta"]["count"], MAX_UNDO_HISTORY)

    # MARK: - N-1 -> N Dirty-State Upgrade & Erasure Test (MANDATORY)

    def test_n_minus_1_upgrade_legacy_inline_history_missing_indexes_and_erasure(self):
        mid = "mtg-n-minus-1"
        self._create_meeting(mid, state="active", n_segs=6, sources=("microphone",))
        sess_id = self._start_live_session(mid, sources=("microphone",))

        # Write a true N-1 state directly to SQLite: drop new partial indexes, write legacy inline history, no UNDO_KIND.
        with self.store.transaction() as db:
            db.execute("DROP INDEX IF EXISTS idx_spk_active_mtgs")
            db.execute("DROP INDEX IF EXISTS idx_spk_sample_state")
            db.execute("DROP INDEX IF EXISTS idx_spk_active_profiles")
            ms = self.store._get(db, MEETING_KIND, mid)
            ms["segments"] = {
                f"seg-{i}": {
                    "quality": "speech", "group": "L1_m_g1", "voiced_ms": 2500,
                    "source": "microphone", "epoch": "ep1",
                    "basis": ["ep1", "microphone", i * 4000, i * 4000 + 3200],
                    "acoustic_revision": 1, "live_session_id": sess_id, "revision": 1,
                    "audio_start_ms": i * 4000, "audio_end_ms": i * 4000 + 3200,
                }
                for i in range(6)
            }
            gens = {"global_consent_gen": 1, "consent_gen": 1, "analysis_gen": 0, "live_gen": ms["live_gen"]}
            snap1 = {
                "group_labels": {}, "confirmed_segments": {}, "segment_overrides": {},
                "group_suggestions": {}, "rejection_records": [], "legacy_review_groups": {},
                "legacy_review_segments": {}, **gens,
            }
            snap2 = {
                "group_labels": {},
                "confirmed_segments": {
                    "seg-0": {"display_name": "LegacyStep1", "profile_id": None,
                              "basis": ["ep1", "microphone", 0, 3200], "acoustic_revision": 1, "provenance": "manual"},
                },
                "segment_overrides": {
                    "seg-0": {"display_name": "LegacyStep1",
                              "basis": ["ep1", "microphone", 0, 3200], "acoustic_revision": 1, "provenance": "manual"},
                },
                "group_suggestions": {}, "rejection_records": [], "legacy_review_groups": {},
                "legacy_review_segments": {}, **gens,
            }
            ms["confirmed_segments"] = {
                **snap2["confirmed_segments"],
                "seg-1": {"display_name": "LegacyStep2", "profile_id": None,
                          "basis": ["ep1", "microphone", 4000, 7200], "acoustic_revision": 1, "provenance": "manual"},
            }
            ms["segment_overrides"] = {
                **snap2["segment_overrides"],
                "seg-1": {"display_name": "LegacyStep2",
                          "basis": ["ep1", "microphone", 4000, 7200], "acoustic_revision": 1, "provenance": "manual"},
            }
            ms["history"] = [snap1, snap2]
            ms.pop("undo_meta", None)
            self.store._put(db, MEETING_KIND, mid, ms)
            db.execute("DELETE FROM records WHERE kind IN (?, ?)", (UNDO_KIND, LIVE_SEG_KIND))

        # New N SpeakerLocalService opens dirty N-1 DB -> recreates partial indexes cleanly!
        upgraded = SpeakerLocalService(self.wb, now=lambda: self.clock)
        self.wb.speaker_local = upgraded

        # Read-only view MUST see can_undo=True WITHOUT mutating N-1 record!
        v0 = upgraded.meeting_view(self.owner, mid)
        self.assertTrue(v0["can_undo"])
        self.assertEqual(v0["segments"]["seg-0"]["display_name"], "LegacyStep1")
        self.assertEqual(v0["segments"]["seg-1"]["display_name"], "LegacyStep2")
        with self.store.read_transaction() as db:
            self.assertIsNone(raw_get(db, UNDO_KIND, mid))
            self.assertEqual(len(self.store._get(db, MEETING_KIND, mid)["history"]), 2)

        # Undo 1: pops LegacyStep2 cleanly & migrates remaining LegacyStep1 into UNDO_KIND!
        v1 = upgraded.apply_label(self.owner, mid, MeetingLabelAction(action="undo"))
        self.assertTrue(v1["can_undo"])
        self.assertEqual(v1["segments"]["seg-0"]["display_name"], "LegacyStep1")
        self.assertEqual(v1["segments"]["seg-1"]["state"], "anonymous")
        with self.store.read_transaction() as db:
            self.assertEqual(self.store._get(db, MEETING_KIND, mid)["history"], [])
            self.assertEqual(len(self.store._get(db, UNDO_KIND, mid)["entries"]), 1)

        # Apply new delta_v1 label on top of migrated legacy undo stack!
        v2 = upgraded.apply_label(self.owner, mid, MeetingLabelAction(
            action="name_segment", segment_id="seg-2", display_name="NewDeltaV1",
            expected_segment_token=v1["segments"]["seg-2"]["segment_state_token"],
        ))
        self.assertEqual(v2["segments"]["seg-2"]["display_name"], "NewDeltaV1")
        self.assertTrue(v2["can_undo"])

        # Undo delta_v1 -> restores LegacyStep1; undo legacy snap1 -> restores empty clean state!
        v3 = upgraded.apply_label(self.owner, mid, MeetingLabelAction(action="undo"))
        self.assertEqual(v3["segments"]["seg-2"]["state"], "anonymous")
        self.assertEqual(v3["segments"]["seg-0"]["display_name"], "LegacyStep1")
        v4 = upgraded.apply_label(self.owner, mid, MeetingLabelAction(action="undo"))
        self.assertFalse(v4["can_undo"])
        self.assertEqual(v4["segments"]["seg-0"]["state"], "anonymous")
        with self.store.read_transaction() as db:
            self.assertIsNone(raw_get(db, UNDO_KIND, mid))

        # Now apply a label + ingest a live segment, then delete_meeting -> ZERO orphan rows!
        v5 = upgraded.apply_label(self.owner, mid, MeetingLabelAction(
            action="name_segment", segment_id="seg-3", display_name="ToErase",
            expected_segment_token=v4["segments"]["seg-3"]["segment_state_token"],
        ))
        self.assertTrue(v5["can_undo"])
        self.assertTrue(upgraded.ingest_live_segment(self.agent, mid, NativeLiveSegment(
            capture_epoch="ep1", live_session_id=sess_id, source="microphone",
            segment_id="seg-5", revision=1, audio_start_ms=20000, audio_end_ms=23200,
            quality="speech", group="g1", voiced_ms=2500,
        ))["accepted"])
        with self.store.transaction() as db:
            upgraded.delete_meeting(db, mid, self.proj_id)
        with self.store.read_transaction() as db:
            self.assertIsNone(raw_get(db, MEETING_KIND, mid))
            self.assertIsNone(raw_get(db, UNDO_KIND, mid))
            live_left = db.execute(
                "SELECT COUNT(*) FROM records WHERE kind=? AND id>=? AND id<?",
                (LIVE_SEG_KIND, mid + ":", mid + ";"),
            ).fetchone()[0]
            self.assertEqual(live_left, 0)

    # MARK: - Harsh Conditions: Huge Account, Constrained Device, Mid-Flight Disconnect

    def test_harsh_huge_meeting_merged_fallback_20_labels_and_20_undos(self):
        mid = "mtg-harsh-huge"
        n_segs = 1200
        self._create_meeting(mid, state="ended", n_segs=n_segs, merged_fallback=True)
        pids = [self._seed_profile_and_sample(f"SynthP{i}")[0] for i in range(20)]

        # Seed 500 historical meetings + 100 removed samples to exercise partial indexes under load.
        with self.store.transaction() as db:
            for i in range(500):
                hmid = f"mtg-hist-{i}"
                ms = SpeakerLocalService._empty_meeting_state({"id": hmid, "project_id": self.proj_id}, self.owner_id, {})
                ms["enabled"] = True
                self.store._put(db, MEETING_KIND, hmid, ms)
            for i in range(100):
                self.store._put(db, SAMPLE_KIND, secrets.token_hex(16), {
                    "project_id": self.proj_id, "owner_id": self.owner_id,
                    "profile_id": pids[i % len(pids)], "state": "removed", "version": 2,
                })
            ms = self.store._get(db, MEETING_KIND, mid)
            ms["live_gen"] = 1
            ms["segments"] = {
                f"seg-{i}": {
                    "quality": "speech", "group": f"L1_m_g{i % 6}", "voiced_ms": 2800,
                    "source": "microphone" if i % 2 == 0 else "system", "epoch": "ep1",
                    "basis": ["ep1", "microphone" if i % 2 == 0 else "system", i * 4000, i * 4000 + 3200],
                    "acoustic_revision": 1, "audio_start_ms": i * 4000, "audio_end_ms": i * 4000 + 3200,
                }
                for i in range(n_segs)
            }
            ms["group_labels"] = {
                f"L1_m_g{g}": {"display_name": f"Grp_{g}", "confirmed": False, "profile_id": pids[g]}
                for g in range(6)
            }
            # Anchor each group label on a late segment so undo preserves anchored group labels per R04.
            ms["confirmed_segments"] = {
                f"seg-{n_segs - 6 + g}": {
                    "display_name": f"Grp_{g}",
                    "profile_id": pids[g],
                    "basis": ms["segments"][f"seg-{n_segs - 6 + g}"]["basis"],
                    "acoustic_revision": 1,
                    "provenance": "manual",
                }
                for g in range(6)
            }
            ms["rejection_records"] = [
                {
                    "profile_id": pid,
                    "segment_ids": [f"seg-{r * 5}"],
                    "spans": [{"epoch": "ep1", "source": "microphone", "start_ms": (r * 15 + s) * 8000, "end_ms": (r * 15 + s) * 8000 + 2000} for s in range(15)],
                }
                for r, pid in enumerate(pids)
            ]
            self.store._put(db, MEETING_KIND, mid, ms)

        view0 = self.sl.meeting_view(self.owner, mid)
        self.assertEqual(len(view0["segments"]), n_segs)
        self.assertEqual(sum(1 for r in view0["segments"].values() if r["can_enroll"]), n_segs)

        # 20 consecutive labels + 20 consecutive undos MUST restore exact initial confirmed/override state!
        cur = view0
        for i in range(20):
            sid = f"seg-{i}"
            cur = self.sl.apply_label(self.owner, mid, MeetingLabelAction(
                action="name_segment", segment_id=sid, display_name=f"Edit_{i}",
                expected_segment_token=cur["segments"][sid]["segment_state_token"],
            ))
        with self.store.read_transaction() as db:
            undo_bytes = db.execute("SELECT length(data) FROM records WHERE kind=? AND id=?", (UNDO_KIND, mid)).fetchone()[0]
        self.assertLess(undo_bytes, 32_768, "Compact delta undo stack should stay tiny")

        for _ in range(20):
            cur = self.sl.apply_label(self.owner, mid, MeetingLabelAction(action="undo"))
        self.assertFalse(cur["can_undo"])
        for i in range(20):
            self.assertEqual(cur["segments"][f"seg-{i}"]["state"], view0["segments"][f"seg-{i}"]["state"])

    def test_harsh_mid_flight_disconnect_recut_and_recovery(self):
        mid = "mtg-disconnect"
        self._create_meeting(mid, state="active", n_segs=40, sources=("microphone",))
        sess1 = self._start_live_session(mid, sources=("microphone",))

        # Ingest first 20 utterances on sess1
        for i in range(20):
            res = self.sl.ingest_live_segment(self.agent, mid, NativeLiveSegment(
                capture_epoch="ep1", live_session_id=sess1, source="microphone",
                segment_id=f"seg-{i}", revision=1, audio_start_ms=i * 4000, audio_end_ms=i * 4000 + 3200,
                quality="speech", group="g1" if i % 2 == 0 else "g2", voiced_ms=2500,
            ))
            self.assertTrue(res["accepted"])

        # Label seg-0 on sess1
        v1 = self.sl.meeting_view(self.owner, mid)
        v1 = self.sl.apply_label(self.owner, mid, MeetingLabelAction(
            action="name_segment", segment_id="seg-0", display_name="BeforeDrop",
            expected_segment_token=v1["segments"]["seg-0"]["segment_state_token"],
        ))
        self.assertTrue(v1["can_undo"])

        # Simulate mid-flight crash / disconnect -> cold boot recover_in compacts LIVE_SEG_KIND & revokes session!
        with self.store.transaction() as db:
            self.sl.recover_in(db)
        with self.store.read_transaction() as db:
            live_rows = db.execute(
                "SELECT COUNT(*) FROM records WHERE kind=? AND id>=? AND id<?",
                (LIVE_SEG_KIND, mid + ":", mid + ";"),
            ).fetchone()[0]
            self.assertEqual(live_rows, 0)
            self.assertEqual(len(self.store._get(db, MEETING_KIND, mid)["segments"]), 20)

        # Late segment on dropped sess1 MUST be rejected!
        late = self.sl.ingest_live_segment(self.agent, mid, NativeLiveSegment(
            capture_epoch="ep1", live_session_id=sess1, source="microphone",
            segment_id="seg-20", revision=1, audio_start_ms=80000, audio_end_ms=83200,
            quality="speech", group="g1", voiced_ms=2500,
        ))
        self.assertFalse(late["accepted"])

        # Reconnect new session sess2 (live_gen increments -> old undo MUST be invalidated!)
        sess2 = self._start_live_session(mid, sources=("microphone",))
        self.assertFalse(self.sl.meeting_view(self.owner, mid)["can_undo"])
        with self.assertRaises(LiveError):
            self.sl.apply_label(self.owner, mid, MeetingLabelAction(action="undo"))

        # Retract seg-2 directly in SQLite (simulating mid-stream retraction) -> watermark MUST catch it!
        with self.store.transaction() as db:
            seg2 = self.store._get(db, "wb_segment", f"{mid}:seg-2")
            seg2["type"] = "transcript.retracted"
            seg2["retracted"] = True
            self.store._put(db, "wb_segment", f"{mid}:seg-2", seg2)

        # Recut seg-0 via reconcile_changed_audio_in -> seg-0 demotes to legacy_review!
        with self.store.transaction() as db:
            seg0 = self.store._get(db, "wb_segment", f"{mid}:seg-0")
            seg0.update(audio_start_ms=100, revision=2, acoustic_revision=2)
            self.store._put(db, "wb_segment", f"{mid}:seg-0", seg0)
            self.sl.reconcile_changed_audio_in(db, self.store._get(db, "wb_meeting", mid))

        # Resume monotonic live ingestion on sess2 (seg-20..seg-39)
        for i in range(20, 40):
            res = self.sl.ingest_live_segment(self.agent, mid, NativeLiveSegment(
                capture_epoch="ep1", live_session_id=sess2, source="microphone",
                segment_id=f"seg-{i}", revision=1, audio_start_ms=i * 4000, audio_end_ms=i * 4000 + 3200,
                quality="speech", group="g1", voiced_ms=2500,
            ))
            self.assertTrue(res["accepted"])

        final_view = self.sl.meeting_view(self.owner, mid)
        self.assertEqual(final_view["segments"]["seg-0"]["state"], "legacy_review")
        self.assertNotIn("seg-2", final_view["segments"])
        self.assertEqual(final_view["segments"]["seg-39"]["group"], "L2_m_g1")

    def test_harsh_constrained_device_live_ingest_and_complete_analysis_compaction(self):
        mid = "mtg-constrained"
        n_segs = 300
        self._create_meeting(mid, state="active", n_segs=n_segs, sources=("microphone",))
        sess_id = self._start_live_session(mid, sources=("microphone",))

        # Simulate constrained device memory cache (512 KB SQLite page cache)
        with self.store.transaction() as db:
            db.execute("PRAGMA cache_size = -512")

        for i in range(n_segs):
            res = self.sl.ingest_live_segment(self.agent, mid, NativeLiveSegment(
                capture_epoch="ep1", live_session_id=sess_id, source="microphone",
                segment_id=f"seg-{i}", revision=1, audio_start_ms=i * 4000, audio_end_ms=i * 4000 + 3200,
                quality="speech", group=f"g{i % 4}", voiced_ms=2500,
            ))
            self.assertTrue(res["accepted"])

        # During live session, hot MEETING_KIND row stays compact (< 8 KB) instead of bloating to hundreds of KB!
        with self.store.read_transaction() as db:
            hot_bytes = db.execute("SELECT length(data) FROM records WHERE kind=? AND id=?", (MEETING_KIND, mid)).fetchone()[0]
        self.assertLess(hot_bytes, 8192, f"Expected slim meeting row during live ingest, got {hot_bytes} bytes")

        # Complete offline analysis -> compacts everything cleanly and deletes LIVE_SEG_KIND & UNDO_KIND!
        v = self.sl.meeting_view(self.owner, mid)
        self.assertEqual(len(v["segments"]), n_segs)
        v = self.sl.apply_label(self.owner, mid, MeetingLabelAction(
            action="name_segment", segment_id="seg-0", display_name="ConfirmedOne",
            expected_segment_token=v["segments"]["seg-0"]["segment_state_token"],
        ))
        from live.speaker_local import MeetingAnalyzeRequest
        analyzed = self.sl.trigger_analysis(
            self.owner, mid,
            MeetingAnalyzeRequest(include_history=True, expected_consent_token=v["consent_token"]),
        )
        job_id = analyzed["analysis"]["job_id"]
        claimed = self.sl.claim_analysis(self.agent, job_id)
        comp = self.sl.complete_analysis(
            self.agent, job_id,
            NativeAnalyzeComplete(
                ok=True,
                claim_token=claimed["claim_token"],
                segments=[
                    NativeAnalyzedSegment(
                        segment_id=f"seg-{i}", epoch="ep1", source="microphone",
                        quality="speech", group=f"off_{i % 3}", voiced_ms=2800,
                    )
                    for i in range(n_segs)
                ],
            ),
        )
        self.assertEqual(comp["state"], "completed")
        with self.store.read_transaction() as db:
            self.assertEqual(
                db.execute("SELECT COUNT(*) FROM records WHERE kind=? AND id>=? AND id<?", (LIVE_SEG_KIND, mid + ":", mid + ";")).fetchone()[0],
                0,
            )
            self.assertIsNone(raw_get(db, UNDO_KIND, mid))
            ms = self.store._get(db, MEETING_KIND, mid)
            self.assertEqual(len(ms["segments"]), n_segs)
            self.assertEqual(ms["history"], [])
        post_view = self.sl.meeting_view(self.owner, mid)
        self.assertEqual(post_view["segments"]["seg-0"]["display_name"], "ConfirmedOne")
        self.assertFalse(post_view["can_undo"])

    def test_harsh_slow_network_heartbeat_lease_and_retry_storm(self):
        """Simulate high-RTT slow native worker heartbeats, lease expiry, retry, and idempotent complete."""
        from live.speaker_local import MeetingAnalyzeRequest, NativeAnalyzeHeartbeat
        mid = "mtg-slow-net"
        self._create_meeting(mid, state="ended", n_segs=30, sources=("microphone",))
        v = self.sl.meeting_view(self.owner, mid)
        res = self.sl.trigger_analysis(
            self.owner, mid,
            MeetingAnalyzeRequest(include_history=True, expected_consent_token=v["consent_token"]),
        )
        job_id = res["analysis"]["job_id"]
        # Pending poll under slow worker sees queued job
        pend1 = self.sl.pending_jobs(self.agent)
        self.assertEqual(len(pend1["analyses"]), 1)
        self.assertEqual(pend1["analyses"][0]["job_id"], job_id)

        claimed = self.sl.claim_analysis(self.agent, job_id)
        claim_tok = claimed["claim_token"]

        # Simulate high-RTT 35s round trip -> heartbeat via pending_jobs fast-lane renews lease!
        self.clock += 35.0
        pend_hb = self.sl.pending_jobs(self.agent, heartbeat_job_id=job_id, heartbeat_claim_token=claim_tok)
        self.assertEqual(pend_hb["active_analysis_job_id"], job_id)

        # Another 35s passes (70s total > 45s initial lease, but still < 35+45=80s renewed lease!)
        self.clock += 35.0
        hb2 = self.sl.heartbeat_analysis(self.agent, job_id, NativeAnalyzeHeartbeat(claim_token=claim_tok))
        self.assertTrue(hb2["ok"])

        # Complete + simulate dropped HTTP response causing duplicate retry storm with same claim_token!
        comp_req = NativeAnalyzeComplete(
            ok=True,
            claim_token=claim_tok,
            segments=[
                NativeAnalyzedSegment(
                    segment_id=f"seg-{i}", epoch="ep1", source="microphone",
                    quality="speech", group=f"g{i % 2}", voiced_ms=2500,
                )
                for i in range(30)
            ],
        )
        c1 = self.sl.complete_analysis(self.agent, job_id, comp_req)
        self.assertEqual(c1["state"], "completed")
        # Duplicate retry storm (5 retries with same claim_token) MUST stay idempotent 200 without degrading!
        for _ in range(5):
            c_dup = self.sl.complete_analysis(self.agent, job_id, comp_req)
            self.assertEqual(c_dup, {"ok": True, "state": "completed"})

        # Now test lease expiration when slow network stalls past 45s without heartbeat
        v2 = self.sl.meeting_view(self.owner, mid)
        res2 = self.sl.trigger_analysis(
            self.owner, mid,
            MeetingAnalyzeRequest(include_history=True, expected_consent_token=v2["consent_token"]),
        )
        job2 = res2["analysis"]["job_id"]
        claimed2 = self.sl.claim_analysis(self.agent, job2)
        self.clock += 50.0  # > 45s lease -> expired!
        with self.store.read_transaction() as db:
            self.assertFalse(self.sl.has_pending_work(db, self.proj_id))
        with self.assertRaises(LiveError):
            self.sl.complete_analysis(
                self.agent, job2,
                NativeAnalyzeComplete(ok=True, claim_token=claimed2["claim_token"], segments=[]),
            )
        self.assertEqual(self.sl.meeting_view(self.owner, mid)["analysis"]["state"], "failed")


if __name__ == "__main__":
    unittest.main()
