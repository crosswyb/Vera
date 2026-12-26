"""50WH Round 2 targeted parity, index-plan, security-fence, and harsh-condition tests.

Covers:
1. SpeakerLocalService.recover_in() sparse partial index routing + v2 migration + live overlay recovery
2. SpeakerAttribution.accept_window() & SpeakerLiveMatchQA._watermark() covering One-Row MAX index
3. SpeakerAttribution._review_in/_review_windows & SpeakerNamedReading.sweep()/generate() fast path
4. SpeakerLocalService.reconcile_changed_audio_in() incremental single-segment path vs full path parity
5. Completed active audio_file import debounced transcript archive + on-demand read flush
6. Four harsh-condition suites (500 meetings/5,000 segments, slow-disk concurrency, 256KB cache, crash/revocation)
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import copy
import hashlib
import json
import os
import random
import secrets
import shutil
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from live.local_files import private_write
from live.speaker_attribution import (
    AttributionPermission,
    AttributionPreview,
    AttributionReference,
    MAX_WINDOWS_PER_PAGE,
    SPEAKER_GRANT,
    SPEAKER_LABEL,
    SPEAKER_WINDOW,
    SpeakerAttribution,
    _display,
)
from live.speaker_confirmed_evidence import EvidenceForget, EvidenceLink
from live.speaker_live_match_qa import FRAMES_PER_MS
from live.speaker_local import (
    LIVE_SEG_KIND,
    MEETING_KIND,
    PROFILE_KIND,
    SAMPLE_KIND,
    SCHEMA_VERSION,
    SETTINGS_KIND,
    UNDO_KIND,
    MeetingLabelAction,
    NativeLiveSegment,
    SpeakerLocalService,
    _get as spk_get,
    _load_live_seg_overlays,
)
from live.speaker_named_reading import NAMED_READING, NamedReadingRequest, NamedReadingView
from live.store import LiveError, LiveStore
from live.transcript_reading_archive import IMPORT_ARCHIVE_DEBOUNCE_SECONDS
from live.workbench import Workbench
from live.workbench_contracts import AudioEvent, AudioImport, AudioImportFinish, NewMeeting, Utterance
from live_api import create_app


def _legacy_review_windows_ref(windows, gaps, segments):
    """Exact reference implementation of the pre-50WH recursive _review_windows logic."""
    min_start = segments[0]["audio_start_ms"]
    max_end = max(s["audio_end_ms"] for s in segments)
    matched = [
        w for w in windows
        if w["end_ms"] > min_start
        and (w["gap_begin_ms"] if w.get("gap_begin_ms") is not None else w["start_ms"]) < max_end
    ]
    if len(matched) <= MAX_WINDOWS_PER_PAGE:
        for seg in segments:
            yield seg, _display(seg, matched, gaps)
    elif len(segments) == 1:
        yield segments[0], {"state": "unavailable"}
    else:
        mid = len(segments) // 2
        yield from _legacy_review_windows_ref(windows, gaps, segments[:mid])
        yield from _legacy_review_windows_ref(windows, gaps, segments[mid:])


def _make_speaker_app_env(prefix: str = "vera-50wh-r2-"):
    parent = Path("/private/tmp") if sys.platform == "darwin" else Path(tempfile.gettempdir()).resolve()
    ws = parent / (prefix + secrets.token_hex(10))
    ws.mkdir(mode=0o700)
    suffix = ws.name.removeprefix(prefix)
    auth = ws.with_name(f"{prefix}auth-{suffix}")
    reading = ws.with_name(f"{prefix}read-{suffix}")
    for leaf in ("state", "meetings"):
        (ws / leaf).mkdir(mode=0o700)
    db_path = ws / "state" / "workbench.sqlite3"
    app = create_app(db_path, {
        "TESTING": True,
        "WORKBENCH_SPEAKER_ATTRIBUTION_TEST": True,
        "WORKBENCH_SPEAKER_MATCH_QA_TEST": True,
        "WORKBENCH_SPEAKER_LIVE_MATCH_QA_TEST": True,
        "WORKBENCH_SPEAKER_AUTHORITY_ROOT": auth,
        "WORKBENCH_SPEAKER_READING_ROOT": reading,
        "WORKBENCH_SPEAKER_BACKUP_ROOT": ws,
        "WORKBENCH_ROOT": ws / "meetings",
        "WORKBENCH_CAPABILITIES": {"audio_enabled": True},
        "WORKBENCH_SPEECH_TOKEN": "synth-speech-tok",
        "WORKBENCH_SPEAKER_TEST_TOKEN": "synth-speaker-tok",
        "WORKBENCH_SPEAKER_VAULT_TEST_TOKEN": "synth-vault-tok",
        "WORKBENCH_SETTINGS_PATH": ws / "state" / "provider_settings.json",
    })
    return app, (ws, auth, reading)


class Test50WHLiveSpeakerNamedArchive(unittest.TestCase):
    # ------------------------------------------------------------------
    # Target 1: SpeakerLocalService.recover_in() sparse partial indexes
    # ------------------------------------------------------------------
    def test_t1_recover_in_index_plans_v2_migration_and_active_parity(self):
        tmp = Path(tempfile.mkdtemp(prefix="vera-50wh-t1-")).resolve()
        self.addCleanup(shutil.rmtree, tmp, True)
        state_dir, out_dir = tmp / "state", tmp / "out"
        state_dir.mkdir(mode=0o700)
        out_dir.mkdir(mode=0o700)

        def _seed_store(db_path: Path):
            store = LiveStore(db_path)
            wb = Workbench(store, out_dir)
            clock = 1_700_000_000.0
            sl = SpeakerLocalService(wb, now=lambda: clock)
            wb.speaker_local = sl
            with store.transaction() as db:
                store._put(db, "project", "p1", {"id": "p1", "name": "Synth"})
                store._put(db, "member", "o1", {"id": "o1", "project_id": "p1", "role": "owner", "enabled": True})
                store._put(db, SETTINGS_KIND, "default", {
                    "enabled": True, "version": 1, "match_auth_generation": 1, "global_consent_gen": 1,
                })
                # 120 idle v3 meetings that should never be touched
                for i in range(120):
                    mid = f"idle-{i:04d}"
                    m = {"id": mid, "project_id": "p1", "title": f"Idle {i}", "state": "ended", "recordings": []}
                    store._put(db, "wb_meeting", mid, m)
                    ms = SpeakerLocalService._empty_meeting_state(m, "o1", {})
                    ms["enabled"] = True
                    ms["version"] = 7
                    store._put(db, MEETING_KIND, mid, ms)

                # Legacy v2 meeting requiring migration
                m_v2 = {"id": "legacy-v2", "project_id": "p1", "title": "Legacy", "state": "ended", "recordings": []}
                store._put(db, "wb_meeting", "legacy-v2", m_v2)
                ms_v2 = SpeakerLocalService._empty_meeting_state(m_v2, "o1", {})
                ms_v2["schema_version"] = 2
                ms_v2["enabled"] = True
                ms_v2["version"] = 3
                store._put(db, MEETING_KIND, "legacy-v2", ms_v2)

                # Running analysis job meeting
                m_run = {"id": "job-run", "project_id": "p1", "title": "Run", "state": "ended", "recordings": []}
                store._put(db, "wb_meeting", "job-run", m_run)
                ms_run = SpeakerLocalService._empty_meeting_state(m_run, "o1", {})
                ms_run["analysis_job"] = {"job_id": "j1", "state": "running", "attempt": 2}
                store._put(db, MEETING_KIND, "job-run", ms_run)

                # Queued analysis job meeting
                m_q = {"id": "job-queued", "project_id": "p1", "title": "Q", "state": "ended", "recordings": []}
                store._put(db, "wb_meeting", "job-queued", m_q)
                ms_q = SpeakerLocalService._empty_meeting_state(m_q, "o1", {})
                ms_q["analysis_job"] = {"job_id": "j2", "state": "queued", "attempt": 1}
                store._put(db, MEETING_KIND, "job-queued", ms_q)

                # Active live session + LIVE_SEG_KIND overlays
                m_live = {"id": "live-active", "project_id": "p1", "title": "Live", "state": "active", "recordings": []}
                store._put(db, "wb_meeting", "live-active", m_live)
                ms_live = SpeakerLocalService._empty_meeting_state(m_live, "o1", {})
                ms_live["enabled"] = True
                ms_live["active_live_session"] = {
                    "session_id": "sess-xyz", "live_gen": 1, "capture_epoch": "ep1",
                    "authorized_start_frames": {"microphone": 0},
                }
                ms_live["last_reconciled_watermark"] = ["sess-xyz", 1, 0, "ep1", 0, 0, 0, 0, 0, 0]
                store._put(db, MEETING_KIND, "live-active", ms_live)
                store._put(db, LIVE_SEG_KIND, "live-active:s1", {
                    "meeting_id": "live-active", "segment_id": "s1",
                    "info": {"quality": "speech", "group": "L1_m_g1", "basis": ["ep1", "microphone", 0, 1500]},
                })

                # Meeting with ONLY live overlays (no active session, idle job)
                m_ov = {"id": "overlay-only", "project_id": "p1", "title": "Ov", "state": "ended", "recordings": []}
                store._put(db, "wb_meeting", "overlay-only", m_ov)
                ms_ov = SpeakerLocalService._empty_meeting_state(m_ov, "o1", {})
                ms_ov["segments"] = {"s-ana": {"quality": "speech", "group": "g_ana", "analysis_gen": 1}}
                store._put(db, MEETING_KIND, "overlay-only", ms_ov)
                store._put(db, LIVE_SEG_KIND, "overlay-only:s-ana", {
                    "meeting_id": "overlay-only", "segment_id": "s-ana",
                    "info": {"quality": "speech", "group": "L1_m_stale"},
                })
                store._put(db, LIVE_SEG_KIND, "overlay-only:s-live", {
                    "meeting_id": "overlay-only", "segment_id": "s-live",
                    "info": {"quality": "speech", "group": "L1_m_g2"},
                })
            return store, sl

        store_opt, sl_opt = _seed_store(state_dir / "opt.sqlite3")
        self.addCleanup(store_opt.close)
        store_ref, sl_ref = _seed_store(state_dir / "ref.sqlite3")
        self.addCleanup(store_ref.close)

        # Verify partial indexes exist & EXPLAIN QUERY PLAN uses them
        with store_opt.read_transaction() as db:
            idx_names = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='index'")}
            self.assertTrue({"idx_spk_active_mtgs", "idx_spk_legacy_schema", "idx_spk_live_seg"} <= idx_names)
            plan_active = " ".join(r[3] for r in db.execute(
                """EXPLAIN QUERY PLAN SELECT id FROM records INDEXED BY idx_spk_active_mtgs
                   WHERE kind='wb_voice_local_meeting'
                     AND (json_extract(data, '$.analysis_job.state') IN ('queued', 'running')
                          OR json_extract(data, '$.active_live_session.session_id') IS NOT NULL)"""
            ))
            plan_legacy = " ".join(r[3] for r in db.execute(
                """EXPLAIN QUERY PLAN SELECT id FROM records INDEXED BY idx_spk_legacy_schema
                   WHERE kind='wb_voice_local_meeting'
                     AND COALESCE(json_extract(data, '$.schema_version'), 0) < 3"""
            ))
            plan_live_seg = " ".join(r[3] for r in db.execute(
                "EXPLAIN QUERY PLAN SELECT id, data FROM records INDEXED BY idx_spk_live_seg WHERE kind='wb_voice_local_live_seg'"
            ))
            self.assertIn("idx_spk_active_mtgs", plan_active)
            self.assertIn("idx_spk_legacy_schema", plan_legacy)
            self.assertIn("idx_spk_live_seg", plan_live_seg)

        # Run optimized recover_in on store_opt
        with store_opt.transaction() as db:
            sl_opt.recover_in(db)

        # Run full-scan reference recovery on store_ref
        with store_ref.transaction() as db:
            now = sl_ref.now()
            for mid, raw in db.execute("SELECT id, data FROM records WHERE kind=?", (MEETING_KIND,)).fetchall():
                mstate = sl_ref._ensure_schema_v3(db, json.loads(raw), persist=True)
                dirty = False
                overlays = _load_live_seg_overlays(db, mid)
                if overlays:
                    segs = mstate.setdefault("segments", {})
                    for sid, info in overlays.items():
                        base_info = segs.get(sid)
                        if base_info is None or base_info.get("analysis_gen") is None:
                            segs[sid] = info
                    db.execute("DELETE FROM records WHERE kind=? AND id>=? AND id<?", (LIVE_SEG_KIND, mid + ":", mid + ";"))
                    mstate.pop("last_reconciled_watermark", None)
                    dirty = True
                job = mstate.get("analysis_job") or {}
                if job.get("state") in {"queued", "running"}:
                    mstate["analysis_job"] = {
                        "job_id": job.get("job_id"), "state": "failed", "updated_at": now,
                        "attempt": int(job.get("attempt", 1)),
                        "error": "上次应用退出导致本机发言人分析中断，请点击重新分析。",
                    }
                    dirty = True
                if mstate.get("active_live_session"):
                    sl_ref._revoke_session(mstate)
                    dirty = True
                if dirty:
                    mstate["version"] = int(mstate.get("version", 0)) + 1
                    store_ref._put(db, MEETING_KIND, mid, mstate)

        # Assert 100% bit-for-bit equality across all meetings and LIVE_SEG_KIND
        with store_opt.read_transaction() as db_opt, store_ref.read_transaction() as db_ref:
            opt_mtgs = {k: json.loads(v) for k, v in db_opt.execute("SELECT id, data FROM records WHERE kind=?", (MEETING_KIND,))}
            ref_mtgs = {k: json.loads(v) for k, v in db_ref.execute("SELECT id, data FROM records WHERE kind=?", (MEETING_KIND,))}
            self.assertEqual(opt_mtgs, ref_mtgs)
            self.assertEqual(opt_mtgs["legacy-v2"]["schema_version"], SCHEMA_VERSION)
            self.assertEqual(opt_mtgs["idle-0000"]["version"], 7)
            self.assertEqual(opt_mtgs["job-run"]["analysis_job"]["state"], "failed")
            self.assertEqual(opt_mtgs["job-queued"]["analysis_job"]["state"], "failed")
            self.assertIsNone(opt_mtgs["live-active"]["active_live_session"])
            self.assertIn("s1", opt_mtgs["live-active"]["segments"])
            # Offline analysis_gen segment must not be overwritten by stale live overlay
            self.assertEqual(opt_mtgs["overlay-only"]["segments"]["s-ana"]["group"], "g_ana")
            self.assertEqual(opt_mtgs["overlay-only"]["segments"]["s-live"]["group"], "L1_m_g2")
            self.assertEqual(db_opt.execute("SELECT COUNT(*) FROM records WHERE kind=?", (LIVE_SEG_KIND,)).fetchone()[0], 0)
            # Legacy partial index must now be completely empty
            self.assertEqual(db_opt.execute(
                "SELECT COUNT(*) FROM records INDEXED BY idx_spk_legacy_schema WHERE kind='wb_voice_local_meeting' AND COALESCE(json_extract(data,'$.schema_version'),0)<3"
            ).fetchone()[0], 0)

    # ------------------------------------------------------------------
    # Target 2: MAX(audio_end_ms) covering One-Row B-Tree index
    # ------------------------------------------------------------------
    def test_preview_stream_index_upgrade_restores_coverage_only_once(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "synthetic.sqlite3"
            LiveStore(path).close()
            with closing(sqlite3.connect(path)) as db:
                name = "idx_wb_seg_stream_audio_end"
                db.execute("DROP INDEX idx_wb_seg_stream_audio_end")
                db.execute("""CREATE INDEX idx_wb_seg_stream_audio_end ON records(
                    kind, json_extract(data,'$.meeting_id'), json_extract(data,'$.capture_epoch'),
                    json_extract(data,'$.stream_id'), json_extract(data,'$.audio_end_ms'),
                    json_extract(data,'$.type'), json_extract(data,'$.transcript_disputed')
                ) WHERE kind='wb_segment' AND json_extract(data,'$.audio_end_ms') IS NOT NULL""")
                db.execute("INSERT INTO records VALUES('wb_segment','m:t:s:1',?)",
                           (json.dumps({"meeting_id": "m", "audio_end_ms": 41}),))
                db.commit()
                LiveStore(path).close()
                fields = db.execute(f"PRAGMA index_info({name})").fetchall()
                self.assertEqual((len(fields), fields[-1][2]), (8, "id"))
                self.assertEqual(db.execute("SELECT id FROM records WHERE kind='wb_segment'").fetchone(), ("m:t:s:1",))
                version = db.execute("PRAGMA schema_version").fetchone()
                LiveStore(path).close()
                self.assertEqual(db.execute("PRAGMA schema_version").fetchone(), version)

    def test_named_reading_dependency_matches_record_keys_and_rebuilds_invalidate(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = LiveStore(Path(tmp) / "synthetic.sqlite3")
            try:
                with store.transaction() as db:
                    def seq(key):
                        return dict(db.execute("SELECT scope,seq FROM wb_speaker_dep_seq")).get(key, 0)
                    before = seq("person:all")
                    self.assertEqual(seq("seg:alpha"), 0)
                    row = {"meeting_id": "beta", "type": "transcript.interim"}
                    key = "alpha:track:mic:s1"
                    store._put(db, "wb_segment", key, row)
                    self.assertEqual(seq("seg:alpha"), 0)
                    row["type"] = "transcript.final"
                    store._put(db, "wb_segment", key, row)
                    self.assertEqual(seq("seg:alpha"), 1)
                    self.assertEqual(seq("seg:beta"), 0)
                    db.execute("UPDATE records SET id='gamma:s1' WHERE kind='wb_segment' AND id=?", (key,))
                    self.assertEqual((seq("seg:alpha"), seq("seg:gamma")), (2, 1))
                    db.execute("DELETE FROM records WHERE kind='wb_segment'")
                    self.assertEqual(seq("seg:gamma"), 2)
                    db.execute("DROP TRIGGER trg_wb_spk_dep_upd_v2")
                    store._init_speaker_dep_seq(db)
                    self.assertGreater(seq("person:all"), before)
                    rebuilt = seq("person:all")
                    store._init_speaker_dep_seq(db)
                    self.assertEqual(seq("person:all"), rebuilt)
            finally:
                store.close()

    def test_t2_max_audio_end_explain_one_row_and_boundaries(self):
        app, dirs = _make_speaker_app_env("vera-50wh-t2-")
        for d in dirs:
            self.addCleanup(shutil.rmtree, d, True)
        wb = app.extensions["workbench"]
        self.addCleanup(wb.store.close)
        creds = wb.store.seed(synthetic=True)
        owner = wb.store.authenticate(creds["members"][0]["token"])
        agent = wb.store.authenticate(creds["members"][-1]["token"])
        attr = wb.speaker_attribution
        live_qa = app.extensions["speaker_live_match_qa"]

        m = wb.create(owner, NewMeeting(title="OneRowMAX验证", data_scope="synthetic"))
        mid = m["id"]
        with wb.store.transaction() as db:
            # Verify index exists
            idxs = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='index'")}
            self.assertIn("idx_wb_seg_stream_audio_end", idxs)

            # Seed multi-epoch, multi-stream, disputed, interim, retracted, and NULL audio_end_ms segments
            rows = [
                ("ep1", "microphone", "microphone-ep1", "s1", "transcript.final", 2000, False),
                ("ep1", "microphone", "microphone-ep1", "s2", "transcript.final", 5000, False),
                ("ep1", "microphone", "microphone-ep1", "s3", "transcript.final", 8000, True),       # disputed
                ("ep1", "microphone", "microphone-ep1", "s4", "transcript.interim", 9000, False),    # interim
                ("ep1", "microphone", "microphone-ep1", "s5", "transcript.retracted", 11000, False), # retracted
                ("ep1", "microphone", "microphone-ep1", "s6", "transcript.final", None, False),      # NULL end
                ("ep1", "system", "system-ep1", "s1", "transcript.final", 25000, False),             # other stream
                ("ep2", "microphone", "microphone-ep2", "s1", "transcript.final", 40000, False),     # other epoch
            ]
            for idx, (ep, src, strm, sid_leaf, typ, end_ms, disputed) in enumerate(rows, start=1):
                sid = f"{ep}:{strm}:{sid_leaf}"
                seg = {
                    "id": sid, "segment_id": sid, "meeting_id": mid,
                    "capture_epoch": ep, "source": src, "stream_id": strm,
                    "type": typ, "revision": 1, "event_seq": idx,
                    "audio_start_ms": 0 if end_ms else None,
                    "audio_end_ms": end_ms,
                    "text": f"合成句段 {idx}", "transcript_disputed": disputed,
                }
                wb.store._put(db, "wb_segment", f"{mid}:{sid}", seg)

        # Verify EXPLAIN QUERY PLAN and EXPLAIN bytecode prove SQLite One-Row MIN/MAX Optimization
        sql_accept = """
            SELECT MAX(json_extract(data,'$.audio_end_ms')) FROM records
            WHERE kind='wb_segment'
              AND json_extract(data,'$.meeting_id')=?
              AND json_extract(data,'$.capture_epoch')=?
              AND json_extract(data,'$.stream_id')=?
              AND json_extract(data,'$.audio_end_ms') IS NOT NULL
              AND json_extract(data,'$.type')='transcript.final'
              AND json_extract(data,'$.transcript_disputed') IS NOT 1
        """
        sql_wm = """
            SELECT MAX(json_extract(data,'$.audio_end_ms')) FROM records
            WHERE kind='wb_segment'
              AND json_extract(data,'$.meeting_id')=?
              AND json_extract(data,'$.capture_epoch')=?
              AND json_extract(data,'$.stream_id')=?
              AND json_extract(data,'$.audio_end_ms') IS NOT NULL
        """
        with wb.store.read_transaction() as db:
            for sql, expected in (
                (sql_accept, 5000),  # ignores disputed(8000), interim(9000), retracted(11000), NULL, other stream/epoch
                (sql_wm, 11000),     # watermark includes ALL observed segments on this exact stream
            ):
                plan = " ".join(r[3] for r in db.execute("EXPLAIN QUERY PLAN " + sql, (mid, "ep1", "microphone-ep1")))
                self.assertNotIn("SCAN", plan)
                self.assertTrue(
                    "SEARCH records USING COVERING INDEX idx_wb_seg_stream_audio_end" in plan
                    or "SEARCH records USING INDEX idx_wb_seg_stream_audio_end" in plan,
                    f"Unexpected query plan: {plan}",
                )
                opcodes = [r[1] for r in db.execute("EXPLAIN " + sql, (mid, "ep1", "microphone-ep1"))]
                self.assertIn("SeekLE", opcodes)
                self.assertNotIn("Next", opcodes)
                val = db.execute(sql, (mid, "ep1", "microphone-ep1")).fetchone()[0]
                self.assertEqual(val, expected)

            # Empty track & other epoch boundaries
            self.assertIsNone(db.execute(sql_accept, (mid, "ep_empty", "microphone-ep_empty")).fetchone()[0])
            self.assertIsNone(db.execute(sql_wm, (mid, "ep_empty", "microphone-ep_empty")).fetchone()[0])
            self.assertEqual(db.execute(sql_accept, (mid, "ep2", "microphone-ep2")).fetchone()[0], 40000)

            # Verify live_qa._watermark() directly against empty & populated tracks
            class _Scope:
                def __init__(self, ep, strm):
                    self.capture_epoch = ep
                    self.stream_id = strm

            self.assertEqual(live_qa._watermark(db, mid, _Scope("ep1", "microphone-ep1"), {"through_ms": 0}), 11000 * FRAMES_PER_MS)
            self.assertEqual(live_qa._watermark(db, mid, _Scope("ep1", "microphone-ep1"), {"through_ms": 12000}), 12000 * FRAMES_PER_MS)
            self.assertEqual(live_qa._watermark(db, mid, _Scope("ep_empty", "microphone-ep_empty"), {"through_ms": 0}), 0)
            self.assertEqual(live_qa._watermark(db, mid, _Scope("ep2", "microphone-ep2"), {"through_ms": 0}), 40000 * FRAMES_PER_MS)

    # ------------------------------------------------------------------
    # Target 3: SpeakerAttribution._review_windows parity + NamedReading sweep/generate
    # ------------------------------------------------------------------
    def test_t3_review_windows_differential_parity_monotonic_and_nonmonotonic(self):
        app, dirs = _make_speaker_app_env("vera-50wh-t3a-")
        for d in dirs:
            self.addCleanup(shutil.rmtree, d, True)
        wb = app.extensions["workbench"]
        self.addCleanup(wb.store.close)
        creds = wb.store.seed(synthetic=True)
        owner = wb.store.authenticate(creds["members"][0]["token"])
        attr = wb.speaker_attribution
        m = wb.create(owner, NewMeeting(title="双指针差分验证", data_scope="synthetic"))
        mid = m["id"]
        pid = m["project_id"]

        for scenario in ("monotonic", "nonmonotonic", "oversize_fail_closed"):
            with self.subTest(scenario=scenario):
                ep = f"ep_{scenario}"
                stream = f"microphone-{ep}"
                prefix = f"{mid}:{ep}:microphone:"
                rng = random.Random(20261226 if scenario == "monotonic" else 20269999)
                windows = []
                segments = []
                gaps = [{"source": "microphone", "start_ms": 50_000, "end_ms": 52_000}]
                if scenario == "monotonic":
                    for w in range(250):
                        s = w * 1000
                        e = s + 1000
                        qual = rng.choice(["speech", "speech", "speech", "silence", "overlap"])
                        iv = {"start_ms": s, "end_ms": e, "quality": qual}
                        if qual == "speech":
                            iv["anonymous_group"] = rng.choice(["g1", "g2"])
                        win = {
                            "project_id": pid, "capture_epoch": ep, "source": "microphone",
                            "stream_id": stream, "authorization_version": 1, "window_number": w + 1,
                            "start_ms": s, "end_ms": e, "intervals": [iv],
                        }
                        if w == 40:
                            win["gap_begin_ms"] = s - 200
                            win["gap_end_ms"] = s
                        windows.append(win)
                    # Include nested, touching, multi-window, and gap-overlapping segments
                    for i in range(180):
                        s = rng.randint(0, 245_000)
                        e = s + rng.choice([500, 1500, 3500, 12_000])
                        segments.append({
                            "segment_id": f"{ep}:{stream}:s{i}", "revision": 1,
                            "source": "microphone", "stream_id": stream,
                            "audio_start_ms": s, "audio_end_ms": e,
                        })
                elif scenario == "nonmonotonic":
                    for w in range(80):
                        s = rng.randint(0, 40_000)
                        e = s + rng.randint(500, 8000)
                        win = {
                            "project_id": pid, "capture_epoch": ep, "source": "microphone",
                            "stream_id": stream, "authorization_version": 1, "window_number": w + 1,
                            "start_ms": s, "end_ms": e,
                            "intervals": [{"start_ms": s, "end_ms": e, "quality": "speech", "anonymous_group": "g1"}],
                        }
                        windows.append(win)
                    for i in range(60):
                        s = rng.randint(0, 45_000)
                        e = s + rng.randint(200, 6000)
                        segments.append({
                            "segment_id": f"{ep}:{stream}:nm{i}", "revision": 1,
                            "source": "microphone", "stream_id": stream,
                            "audio_start_ms": s, "audio_end_ms": e,
                        })
                else:
                    # 650 tiny windows in [0, 65000]:
                    # - distant segments [0, 100] & [64900, 65000] each overlap 1 window -> MUST succeed!
                    # - single huge segment [0, 65000] overlaps 650 > MAX_WINDOWS_PER_PAGE -> MUST fail closed!
                    for w in range(650):
                        s = w * 100
                        e = s + 100
                        windows.append({
                            "project_id": pid, "capture_epoch": ep, "source": "microphone",
                            "stream_id": stream, "authorization_version": 1, "window_number": w + 1,
                            "start_ms": s, "end_ms": e,
                            "intervals": [{"start_ms": s, "end_ms": e, "quality": "speech", "anonymous_group": "g1"}],
                        })
                    segments = [
                        {"segment_id": f"{ep}:{stream}:first", "revision": 1, "source": "microphone", "stream_id": stream, "audio_start_ms": 0, "audio_end_ms": 100},
                        {"segment_id": f"{ep}:{stream}:huge", "revision": 1, "source": "microphone", "stream_id": stream, "audio_start_ms": 0, "audio_end_ms": 65000},
                        {"segment_id": f"{ep}:{stream}:last", "revision": 1, "source": "microphone", "stream_id": stream, "audio_start_ms": 64900, "audio_end_ms": 65000},
                    ]
                    gaps = []

                segments.sort(key=lambda row: (row["audio_start_ms"], row["audio_end_ms"]))
                with wb.store.transaction() as db:
                    for idx, win in enumerate(windows, start=1):
                        wb.store._put(db, SPEAKER_WINDOW, f"{prefix}{idx:06d}", win)

                with wb.store.read_transaction() as db:
                    mrec = wb.store._get(db, "wb_meeting", mid)
                    grant = {"version": 1, "enabled": True, "owner_id": owner["id"]}
                    actual = list(attr._review_windows(db, mrec, grant, prefix, gaps, segments))
                    expected = list(_legacy_review_windows_ref(windows, gaps, segments))
                    self.assertEqual(actual, expected)
                    if scenario == "oversize_fail_closed":
                        by_id = {seg["segment_id"]: st for seg, st in actual}
                        self.assertEqual(by_id[f"{ep}:{stream}:first"]["state"], "anonymous")
                        self.assertEqual(by_id[f"{ep}:{stream}:last"]["state"], "anonymous")
                        self.assertEqual(by_id[f"{ep}:{stream}:huge"], {"state": "unavailable"})

    def test_t3_generate_single_snapshot_and_sweep_security_penetration(self):
        app, dirs = _make_speaker_app_env("vera-50wh-t3b-")
        for d in dirs:
            self.addCleanup(shutil.rmtree, d, True)
        wb = app.extensions["workbench"]
        self.addCleanup(wb.store.close)
        creds = wb.store.seed(synthetic=True)
        owner = wb.store.authenticate(creds["members"][0]["token"])
        named = wb.speaker_named_reading
        attr = wb.speaker_attribution
        evidence = wb.speaker_confirmed_evidence

        def _build_ready_meeting(title: str):
            m = wb.create(owner, NewMeeting(title=title, data_scope="synthetic"))
            mid = m["id"]
            ep, stream = "ep1", "microphone-ep1"
            now = time.time()
            with wb.store.transaction() as db:
                mrec = wb.store._get(db, "wb_meeting", mid)
                mrec["state"] = "ended"
                mrec["ended_at"] = now - 60
                mrec["capture_epochs"] = {ep: {"state": "complete", "sources": ["microphone"], "gaps": []}}
                mrec["transcript_reading"] = {"state": "pending", "generation": 1, "not_before": 0.0, "needs_original_pass": True}
                wb._save(db, mrec)
                wb.store._put(db, SPEAKER_GRANT, mid, {
                    "project_id": mrec["project_id"], "version": 1, "enabled": True,
                    "owner_id": owner["id"], "activated_at": now - 120,
                })
                for i in range(6):
                    sid = f"{ep}:{stream}:s{i}"
                    wb.store._put(db, "wb_segment", f"{mid}:{sid}", {
                        "id": sid, "segment_id": sid, "meeting_id": mid,
                        "capture_epoch": ep, "source": "microphone", "stream_id": stream,
                        "type": "transcript.final", "revision": 1, "event_seq": i + 1,
                        "received_at": now - 90 + i, "audio_start_ms": i * 2000, "audio_end_ms": i * 2000 + 1800,
                        "text": f"合成讨论句子 {i}", "transcript_disputed": False,
                    })
                    wb.store._put(db, SPEAKER_LABEL, f"{mid}:{sid}", {
                        "project_id": mrec["project_id"], "revision": 1, "authorization_version": 1,
                        "version": 1, "display_name": "合成发言人", "manual_group": None,
                        "acoustic_basis": [ep, "microphone", "g1"],
                    })
                wb.store._put(db, SPEAKER_WINDOW, f"{mid}:{ep}:microphone:000001", {
                    "project_id": mrec["project_id"], "capture_epoch": ep, "source": "microphone",
                    "stream_id": stream, "authorization_version": 1, "window_number": 1,
                    "start_ms": 0, "end_ms": 15000,
                    "intervals": [{"start_ms": 0, "end_ms": 15000, "quality": "speech", "anonymous_group": "g1"}],
                })
            wb.archive_meeting(mid)
            wb.publish_due_transcript_readings()
            return mid

        # 1) generate() must compute _snapshot() ONCE, and subsequent sweep() must compute _snapshot() ZERO times!
        mid = _build_ready_meeting("快路径校验场")
        with patch.object(named, "_snapshot", wraps=named._snapshot) as snap_spy:
            gen = named.generate(owner, mid, NamedReadingRequest(expected_authorization_version=1))
            self.assertTrue(gen["ready"])
            self.assertEqual(snap_spy.call_count, 1)
            snap_spy.reset_mock()

            named.sweep(mid)
            named.sweep()
            self.assertEqual(snap_spy.call_count, 0)

            # read_current() MUST still run full _snapshot() verification!
            viewed = named.read_current(owner, mid, NamedReadingView(expected_authorization_version=1, filename=gen["filename"]))
            self.assertEqual(viewed["filename"], gen["filename"])
            self.assertGreaterEqual(snap_spy.call_count, 2)

        # 2) Penetration tests: EVERY dependency change MUST pierce sweep() fast path and retire stale HTML!
        penetration_cases = (
            "label_renamed",
            "segment_edited",
            "window_modified",
            "evidence_linked",
            "person_forgotten",
            "title_renamed",
            "grant_revoked",
            "anonymous_html_tampered",
            "named_html_tampered",
            "legacy_entry_no_fp",
        )
        for case in penetration_cases:
            with self.subTest(case=case):
                cmid = _build_ready_meeting(f"安全穿透-{case}")
                gen = named.generate(owner, cmid, NamedReadingRequest(expected_authorization_version=1))
                named_file = named.path / gen["filename"]
                self.assertTrue(named_file.is_file())
                sid0 = "ep1:microphone-ep1:s0"

                if case == "label_renamed":
                    with wb.store.transaction() as db:
                        lbl = wb.store._get(db, SPEAKER_LABEL, f"{cmid}:{sid0}")
                        lbl["display_name"] = "改名后发言人"
                        lbl["version"] += 1
                        wb.store._put(db, SPEAKER_LABEL, f"{cmid}:{sid0}", lbl)
                elif case == "segment_edited":
                    with wb.store.transaction() as db:
                        seg = wb.store._get(db, "wb_segment", f"{cmid}:{sid0}")
                        seg["text"] = "篡改后的原话内容"
                        seg["revision"] += 1
                        wb.store._put(db, "wb_segment", f"{cmid}:{sid0}", seg)
                elif case == "window_modified":
                    with wb.store.transaction() as db:
                        win = wb.store._get(db, SPEAKER_WINDOW, f"{cmid}:ep1:microphone:000001")
                        win["intervals"] = [{"start_ms": 0, "end_ms": 15000, "quality": "overlap"}]
                        wb.store._put(db, SPEAKER_WINDOW, f"{cmid}:ep1:microphone:000001", win)
                elif case == "evidence_linked":
                    evidence.link(owner, cmid, EvidenceLink(
                        reference=AttributionReference(segment_id=sid0, revision=1),
                        expected_authorization_version=1, expected_attribution_version=1,
                        expected_link_version=0, create_person=True, classification="quote_only", confirmed=True,
                    ))
                elif case == "person_forgotten":
                    # Link person first, regenerate named reading with that linked person, then forget person!
                    linked = evidence.link(owner, cmid, EvidenceLink(
                        reference=AttributionReference(segment_id=sid0, revision=1),
                        expected_authorization_version=1, expected_attribution_version=1,
                        expected_link_version=0, create_person=True, classification="quote_only", confirmed=True,
                    ))
                    gen = named.generate(owner, cmid, NamedReadingRequest(expected_authorization_version=1))
                    named_file = named.path / gen["filename"]
                    self.assertTrue(named_file.is_file())
                    evidence.forget(owner, linked["person_id"], EvidenceForget(expected_version=1, confirmed=True))
                elif case == "title_renamed":
                    wb.rename_meeting(owner, cmid, "标题被修改")
                elif case == "grant_revoked":
                    attr.configure(owner, cmid, AttributionPermission(expected_version=1, enabled=False))
                elif case == "anonymous_html_tampered":
                    with wb.store.read_transaction() as db:
                        mrec = wb.store._get(db, "wb_meeting", cmid)
                    anon_path = wb.writer_for(mrec).path(mrec["directory"]) / mrec["transcript_reading"]["last_saved"]["filename"]
                    anon_path.write_text("外部篡改匿名阅读稿内容", encoding="utf-8")
                elif case == "named_html_tampered":
                    named_file.write_text("用户外部编辑实名稿内容", encoding="utf-8")
                elif case == "legacy_entry_no_fp":
                    with wb.store.transaction() as db:
                        rec = wb.store._get(db, NAMED_READING, f"{cmid}:{gen['filename']}")
                        rec.pop("dep_fingerprint", None)
                        wb.store._put(db, NAMED_READING, f"{cmid}:{gen['filename']}", rec)

                with patch.object(named, "_snapshot", wraps=named._snapshot) as spy:
                    named.sweep(cmid)
                    if case != "grant_revoked":
                        self.assertGreaterEqual(spy.call_count, 1, f"{case} must fall back to full _snapshot()")

                if case == "named_html_tampered":
                    # Still authorized, user-edited copy is preserved and flagged waiting update; read_current refuses
                    self.assertTrue(named_file.is_file())
                    self.assertEqual(named.status(owner, cmid)["state"], "file_waiting_update")
                    with self.assertRaises(LiveError):
                        named.read_current(owner, cmid, NamedReadingView(expected_authorization_version=1, filename=gen["filename"]))
                elif case == "legacy_entry_no_fp":
                    # Legacy record without dep_fingerprint is still valid after full _snapshot fallback
                    self.assertTrue(named_file.is_file())
                    self.assertTrue(named.status(owner, cmid)["ready"])
                else:
                    # Every authorization/data/source tampering MUST retire & remove the managed named HTML!
                    self.assertFalse(named_file.exists(), f"{case} must unlink stale named HTML")
                    self.assertFalse(named.status(owner, cmid)["ready"])

    # ------------------------------------------------------------------
    # Target 4: Incremental vs Full reconcile_changed_audio_in() parity
    # ------------------------------------------------------------------
    def test_t4_reconcile_incremental_vs_full_field_by_field_parity(self):
        scenarios = (
            "recut_multi_member_with_undo_and_anchored_label",
            "retract_last_member_prunes_group_and_overrides",
            "recut_confirmed_demotes_legacy_and_freezes_waiting_vault",
            "recut_with_legacy_review_groups_fallback",
            "recut_untracked_segment_still_bumps_version",
        )
        for scenario in scenarios:
            with self.subTest(scenario=scenario):
                tmp = Path(tempfile.mkdtemp(prefix="vera-50wh-t4-")).resolve()
                self.addCleanup(shutil.rmtree, tmp, True)
                out_dir = tmp / "out"
                out_dir.mkdir(mode=0o700)

                def _setup(name: str):
                    sd = tmp / name
                    sd.mkdir(mode=0o700)
                    store = LiveStore(sd / "wb.sqlite3")
                    wb = Workbench(store, out_dir)
                    sl = SpeakerLocalService(wb, now=lambda: 1_700_000_000.0)
                    wb.speaker_local = sl
                    with store.transaction() as db:
                        store._put(db, "project", "p1", {"id": "p1", "name": "Synth"})
                        store._put(db, "member", "o1", {"id": "o1", "project_id": "p1", "role": "owner", "enabled": True})
                        store._put(db, SETTINGS_KIND, "default", {
                            "enabled": True, "version": 1, "match_auth_generation": 1, "global_consent_gen": 1,
                        })
                        m = {
                            "id": "m1", "project_id": "p1", "title": "M1", "state": "active",
                            "mode": "real", "input_kind": "live", "directory": "m1-dir",
                            "output_root": str(out_dir), "recordings": [], "capture_epochs": {"ep1": {"state": "recording", "sources": ["microphone"]}},
                        }
                        store._put(db, "wb_meeting", "m1", m)
                        ms = SpeakerLocalService._empty_meeting_state(m, "o1", {"live_suggestions_enabled": True})
                        ms["enabled"] = True
                        ms["version"] = 5
                        ms["reconcile_seq"] = 2

                        segs = [
                            ("s0", 0, 2000, "L1_m_g1"),
                            ("s1", 3000, 5000, "L1_m_g1"),
                            ("s2", 6000, 8000, "L1_m_g2"),
                        ]
                        for idx, (sid, st, en, grp) in enumerate(segs, start=1):
                            store._put(db, "wb_segment", f"m1:{sid}", {
                                "id": sid, "segment_id": sid, "meeting_id": "m1",
                                "capture_epoch": "ep1", "source": "microphone", "stream_id": "microphone-ep1",
                                "type": "transcript.final", "revision": 1, "acoustic_revision": 1,
                                "event_seq": idx, "received_at": 1_700_000_000.0 + idx,
                                "audio_start_ms": st, "audio_end_ms": en, "text": f"句 {idx}", "transcript_disputed": False,
                            })
                            if scenario == "recut_untracked_segment_still_bumps_version" and sid == "s0":
                                continue
                            store._put(db, LIVE_SEG_KIND, f"m1:{sid}", {
                                "meeting_id": "m1", "segment_id": sid,
                                "info": {
                                    "quality": "speech", "group": grp, "source": "microphone", "epoch": "ep1",
                                    "basis": ["ep1", "microphone", st, en], "acoustic_revision": 1,
                                    "live_session_id": "sess-1", "revision": 1, "audio_start_ms": st, "audio_end_ms": en,
                                },
                            })

                        if scenario == "recut_multi_member_with_undo_and_anchored_label":
                            ms["confirmed_segments"]["s1"] = {"display_name": "合成甲", "basis": ["ep1", "microphone", 3000, 5000], "acoustic_revision": 1}
                            ms["group_labels"]["L1_m_g1"] = {"display_name": "合成甲"}
                            ms["group_suggestions"]["L1_m_g1"] = {"profile_id": "p" * 32, "confidence_band": "high"}
                            ms["undo_meta"] = {"count": 1, "top_gens": {}}
                            store._put(db, UNDO_KIND, "m1", {
                                "project_id": "p1", "owner_id": "o1", "meeting_id": "m1",
                                "entries": [{"format": "delta_v1", "put": {"group_suggestions": {"L1_m_g1": {"profile_id": "p" * 32}, "L1_m_g2": {"profile_id": "q" * 32}}}}],
                            })
                        elif scenario == "retract_last_member_prunes_group_and_overrides":
                            # s2 is the ONLY member of L1_m_g2; s0 has manual_group -> L1_m_g2
                            ms["segment_overrides"]["s0"] = {"manual_group": "L1_m_g2", "basis": ["ep1", "microphone", 0, 2000], "acoustic_revision": 1}
                            ms["group_labels"]["L1_m_g2"] = {"display_name": "合成乙"}
                            ms["group_suggestions"]["L1_m_g2"] = {"profile_id": "b" * 32}
                        elif scenario == "recut_confirmed_demotes_legacy_and_freezes_waiting_vault":
                            ms["confirmed_segments"]["s0"] = {"display_name": "合成甲", "profile_id": "a" * 32, "basis": ["ep1", "microphone", 0, 2000], "acoustic_revision": 1}
                            ms["segment_overrides"]["s0"] = {"display_name": "合成甲", "profile_id": "a" * 32, "manual_group": "L1_m_g2", "basis": ["ep1", "microphone", 0, 2000], "acoustic_revision": 1}
                            ms["group_labels"]["L1_m_g1"] = {"display_name": "合成甲"}
                            store._put(db, SAMPLE_KIND, "smp" + "0" * 29, {
                                "project_id": "p1", "owner_id": "o1", "meeting_id": "m1", "segment_id": "s0",
                                "state": "waiting_vault", "basis": ["ep1", "microphone", 0, 2000], "acoustic_revision": 1,
                                "version": 1, "physical_version": 1,
                            })
                        elif scenario == "recut_with_legacy_review_groups_fallback":
                            ms["legacy_review_groups"]["L1_m_g2"] = {"display_name": "旧称呼"}

                        store._put(db, MEETING_KIND, "m1", ms)
                    return store, sl

                store_inc, sl_inc = _setup("inc")
                self.addCleanup(store_inc.close)
                store_full, sl_full = _setup("full")
                self.addCleanup(store_full.close)

                target_sid = "s2" if scenario in {"retract_last_member_prunes_group_and_overrides", "recut_with_legacy_review_groups_fallback"} else "s0"

                def _mutate_segment(store):
                    with store.transaction() as db:
                        seg = store._get(db, "wb_segment", f"m1:{target_sid}")
                        if scenario == "retract_last_member_prunes_group_and_overrides":
                            seg["type"] = "transcript.retracted"
                            seg["revision"] = 2
                        else:
                            seg["audio_start_ms"] += 150
                            seg["revision"] = 2
                            seg["acoustic_revision"] = 2
                        store._put(db, "wb_segment", f"m1:{target_sid}", seg)
                        return seg

                seg_inc = _mutate_segment(store_inc)
                _mutate_segment(store_full)

                with store_inc.transaction() as db:
                    sl_inc.reconcile_changed_audio_in(db, store_inc._get(db, "wb_meeting", "m1"), segment_id=target_sid, segment=seg_inc)
                with store_full.transaction() as db:
                    sl_full.reconcile_changed_audio_in(db, store_full._get(db, "wb_meeting", "m1"))

                def _dump(store):
                    with store.read_transaction() as db:
                        ms = spk_get(db, MEETING_KIND, "m1")
                        ms.pop("last_reconciled_watermark", None)
                        ovs = _load_live_seg_overlays(db, "m1")
                        undo = spk_get(db, UNDO_KIND, "m1")
                        samples = {k: json.loads(v) for k, v in db.execute("SELECT id, data FROM records WHERE kind=?", (SAMPLE_KIND,))}
                        return ms, ovs, undo, samples

                self.assertEqual(_dump(store_inc), _dump(store_full))

    # ------------------------------------------------------------------
    # Target 5: Completed active import debounced archive + on-demand flush
    # ------------------------------------------------------------------
    def test_t5_import_notes_debounce_coalescing_and_read_on_demand_flush(self):
        tmp = Path(tempfile.mkdtemp(prefix="vera-50wh-t5-")).resolve()
        self.addCleanup(shutil.rmtree, tmp, True)
        app = create_app(tmp / "state.sqlite3", {
            "TESTING": True,
            "WORKBENCH_ROOT": tmp / "meetings",
            "WORKBENCH_CAPABILITIES": {"audio_enabled": True},
            "WORKBENCH_SPEECH_TOKEN": "synth-speech",
            "WORKBENCH_SETTINGS_PATH": tmp / "settings.json",
        })
        wb = app.extensions["workbench"]
        self.addCleanup(wb.store.close)
        creds = wb.store.seed(fixture=True)
        owner = wb.store.authenticate(creds["members"][0]["token"])
        agent = wb.store.authenticate(creds["members"][-1]["token"])

        m = wb.create(owner, NewMeeting(title="导入补记防抖测试", input_kind="audio_file", data_scope="synthetic"))
        mid = m["id"]
        audio = b"synthetic-audio-bytes-" * 64
        wb.begin_import(agent, mid, AudioImport(
            import_id="imp1", file_name="demo.wav", duration_ms=100_000,
            bytes=len(audio), audio_digest=hashlib.sha256(audio).hexdigest(),
        ))
        with wb.store.transaction() as db:
            mrec = wb.store._get(db, "wb_meeting", mid)
            (tmp / "meetings" / mrec["audio_import"]["original_path"]).write_bytes(audio)
        wb.audio(agent, mid, AudioEvent(
            meeting_id=mid, capture_epoch="imp1", source="file", stream_id="file-imp1",
            seq=1, type="transcript.final", occurred_at="2026-12-26T10:00:00Z",
            segment_id="s1", revision=1, audio_start_ms=0, audio_end_ms=2000, text="原始导入第一句。",
        ))
        wb.audio(agent, mid, AudioEvent(
            meeting_id=mid, capture_epoch="imp1", source="file", stream_id="file-imp1",
            seq=2, type="audio.recording", occurred_at="2026-12-26T10:00:01Z",
            state="saved", frames_received=32000, audio_end_ms=100_000,
        ))
        wb.finish_import(agent, mid, AudioImportFinish(import_id="imp1", state="completed"))
        folder = tmp / "meetings" / wb.snapshot(owner, mid)["meeting"]["directory"]
        orig_md = (folder / "02-全量转录.md").read_bytes()
        self.assertEqual(len(list(folder.glob("02-全量转录*.md"))), 1)
        self.assertEqual(len(list(folder.glob("02-转写阅读版*.html"))), 1)

        # Burst 50 manual notes -> ZERO intermediate disk files written during burst!
        client = app.test_client()
        poll = {"Authorization": "Bearer " + creds["members"][0]["token"], "X-Vera-Snapshot-Poll": "1"}
        for k in range(50):
            wb.utterance(owner, mid, Utterance(text=f"防抖补记 A-{k}"))
            # The UI refreshes the meeting after every note; this must not force publication.
            if k < 6:
                response = client.get(f"/live/v2/meetings/{mid}/snapshot", headers=poll)
                self.assertEqual(response.status_code, 200, response.get_json())
                self.assertEqual(response.get_json()["meeting"]["transcript_reading"]["state"], "pending")
        self.assertEqual(len(list(folder.glob("02-全量转录*.md"))), 1)
        self.assertEqual(len(list(folder.glob("02-转写阅读版*.html"))), 1)
        # Before debounce window expires, publish_due_transcript_readings is a no-op
        self.assertFalse(wb.publish_due_transcript_readings())

        # Path A: meeting_file(..., "transcript") flushes ONCE on demand and serves all 50 notes!
        mf = wb.meeting_file(owner, mid, "transcript")
        self.assertIn("防抖补记 A-0", mf["content"])
        self.assertIn("防抖补记 A-49", mf["content"])
        self.assertEqual((folder / "02-全量转录.md").read_bytes(), orig_md)
        self.assertEqual(len(list(folder.glob("02-全量转录*.md"))), 2)
        self.assertEqual(len(list(folder.glob("02-转写阅读版*.html"))), 2)

        # Path B: Burst 50 more notes -> verify_transcript_reading() flushes ONCE on demand!
        for k in range(50):
            wb.utterance(owner, mid, Utterance(text=f"防抖补记 B-{k}"))
        self.assertEqual(len(list(folder.glob("02-转写阅读版*.html"))), 2)
        ver = wb.verify_transcript_reading(owner, mid)
        self.assertEqual(ver["state"], "ready")
        html_b = (folder / ver["filename"]).read_text(encoding="utf-8")
        self.assertIn("防抖补记 B-49", html_b)
        self.assertEqual(len(list(folder.glob("02-全量转录*.md"))), 3)
        self.assertEqual(len(list(folder.glob("02-转写阅读版*.html"))), 3)

        # Path C: Burst 300 notes (exceeds old 256-version cliff!) -> background debounce flushes ONCE!
        for k in range(300):
            wb.utterance(owner, mid, Utterance(text=f"防抖补记 C-{k}"))
        self.assertEqual(len(list(folder.glob("02-转写阅读版*.html"))), 3)
        with patch("live.transcript_reading_archive.time.time", return_value=time.time() + IMPORT_ARCHIVE_DEBOUNCE_SECONDS + 5.0):
            self.assertTrue(wb.publish_due_transcript_readings())
        self.assertEqual(len(list(folder.glob("02-全量转录*.md"))), 4)
        self.assertEqual(len(list(folder.glob("02-转写阅读版*.html"))), 4)
        ver_c = wb.verify_transcript_reading(owner, mid)
        self.assertEqual(ver_c["state"], "ready")
        self.assertIn("防抖补记 C-299", (folder / ver_c["filename"]).read_text(encoding="utf-8"))

        # Path D: Ended live meeting 5s tail coalesces multiple tail revisions without breaking 5s HTML fence,
        # while meeting_file(..., "transcript") flushes fresh MD on demand without releasing HTML early!
        live_m = wb.create(owner, NewMeeting(title="结束尾窗防抖测试", input_kind="live", data_scope="synthetic"))
        lmid = live_m["id"]
        wb.audio(agent, lmid, AudioEvent(
            meeting_id=lmid, capture_epoch="ep1", source="microphone", stream_id="microphone-ep1",
            seq=1, type="transcript.final", occurred_at="2026-12-26T10:00:00Z",
            segment_id="t1", revision=1, audio_start_ms=0, audio_end_ms=1000, text="初始尾句一。",
        ))
        wb.audio(agent, lmid, AudioEvent(
            meeting_id=lmid, capture_epoch="ep1", source="microphone", stream_id="microphone-ep1",
            seq=2, type="transcript.final", occurred_at="2026-12-26T10:00:01Z",
            segment_id="t2", revision=1, audio_start_ms=1000, audio_end_ms=2000, text="初始尾句二。",
        ))
        wb.control(owner, lmid, "end")
        lfolder = tmp / "meetings" / wb.snapshot(owner, lmid)["meeting"]["directory"]
        self.assertEqual(len(list(lfolder.glob("02-全量转录*.md"))), 1)
        self.assertEqual(list(lfolder.glob("*.html")), [])
        # Two late tail revisions within 5s window -> deferred, 0 extra MD files yet
        wb.audio(agent, lmid, AudioEvent(
            meeting_id=lmid, capture_epoch="ep1", source="microphone", stream_id="microphone-ep1",
            seq=3, type="transcript.final", occurred_at="2026-12-26T10:00:02Z",
            segment_id="t1", revision=2, audio_start_ms=0, audio_end_ms=1000, text="尾窗修订句一。",
        ))
        wb.audio(agent, lmid, AudioEvent(
            meeting_id=lmid, capture_epoch="ep1", source="microphone", stream_id="microphone-ep1",
            seq=4, type="transcript.retracted", occurred_at="2026-12-26T10:00:03Z",
            segment_id="t2", revision=2, audio_start_ms=1000, audio_end_ms=2000, text="",
        ))
        self.assertEqual(len(list(lfolder.glob("02-全量转录*.md"))), 1)
        # On-demand read of transcript flushes ONE coalesced -v2.md while HTML still respects 5s fence!
        tail_md = wb.meeting_file(owner, lmid, "transcript")["content"]
        self.assertIn("尾窗修订句一。", tail_md)
        self.assertNotIn("初始尾句二。", tail_md)
        self.assertEqual(len(list(lfolder.glob("02-全量转录*.md"))), 2)
        self.assertEqual(list(lfolder.glob("*.html")), [])
        # Once 5s tail window elapses, publish_due_transcript_readings publishes HTML cleanly
        ended_at = wb.snapshot(owner, lmid)["meeting"]["ended_at"]
        with patch("live.transcript_reading_archive.time.time", return_value=ended_at + 6.0):
            self.assertTrue(wb.publish_due_transcript_readings())
        self.assertEqual(len(list(lfolder.glob("02-转写阅读版*.html"))), 1)
        self.assertIn("尾窗修订句一。", wb.verify_transcript_reading(owner, lmid)["filename"] and (lfolder / wb.verify_transcript_reading(owner, lmid)["filename"]).read_text(encoding="utf-8"))

    def test_t4_audio_pass2_recut_keeps_ingest_live_segment_fast_watermark(self):
        tmp = Path(tempfile.mkdtemp(prefix="vera-50wh-t4wm-")).resolve()
        self.addCleanup(shutil.rmtree, tmp, True)
        state_dir, out_dir = tmp / "state", tmp / "out"
        state_dir.mkdir(mode=0o700)
        out_dir.mkdir(mode=0o700)
        store = LiveStore(state_dir / "wb.sqlite3")
        self.addCleanup(store.close)
        wb = Workbench(store, out_dir)
        sl = SpeakerLocalService(wb, now=lambda: 1_700_000_000.0)
        wb.speaker_local = sl
        creds = store.seed(synthetic=True)
        owner = store.authenticate(creds["members"][0]["token"])
        agent = store.authenticate(creds["members"][-1]["token"])
        m = wb.create(owner, NewMeeting(title="水印透传测试", data_scope="synthetic"))
        mid = m["id"]
        with store.transaction() as db:
            mrec = store._get(db, "wb_meeting", mid)
            mrec["capture_epochs"] = {"ep1": {"state": "recording", "sources": ["microphone"], "gaps": []}}
            mrec["recordings"] = [{"id": "ep1:microphone", "epoch": "ep1", "source": "microphone", "state": "recording", "path": f"{mid}/mic.caf"}]
            wb._save(db, mrec)
            store._put(db, SETTINGS_KIND, "default", {
                "enabled": True, "auto_enable_new_meetings": True, "live_suggestions_enabled": True,
                "version": 1, "match_auth_generation": 1, "global_consent_gen": 1,
            })
            ms = SpeakerLocalService._empty_meeting_state(mrec, owner["id"], {"live_suggestions_enabled": True})
            ms["enabled"] = True
            store._put(db, MEETING_KIND, mid, ms)
        cfg = sl.live_config(agent, mid, allocate_session=True, capture_epoch="ep1")
        sess_id = cfg["live_session_id"]
        with store.transaction() as db:
            ms = store._get(db, MEETING_KIND, mid)
            ms["active_live_session"]["authorized_start_frames"] = {"microphone": 0}
            store._put(db, MEETING_KIND, mid, ms)

        # Ingest initial segment + classify it -> populates last_reconciled_watermark
        wb.audio(agent, mid, AudioEvent(
            meeting_id=mid, capture_epoch="ep1", source="microphone", stream_id="microphone-ep1",
            seq=1, type="transcript.final", occurred_at="2026-12-26T10:00:00Z",
            segment_id="s1", revision=1, audio_start_ms=0, audio_end_ms=2000, text="第一句。",
        ))
        wb.audio(agent, mid, AudioEvent(
            meeting_id=mid, capture_epoch="ep1", source="microphone", stream_id="microphone-ep1",
            seq=2, type="transcript.final", occurred_at="2026-12-26T10:00:02Z",
            segment_id="s2", revision=1, audio_start_ms=2000, audio_end_ms=4000, text="第二句。",
        ))
        sid1 = "ep1:microphone-ep1:s1"
        sid2 = "ep1:microphone-ep1:s2"
        self.assertTrue(sl.ingest_live_segment(agent, mid, NativeLiveSegment(
            live_session_id=sess_id, capture_epoch="ep1", source="microphone",
            segment_id=sid1, revision=1, audio_start_ms=0, audio_end_ms=2000,
            quality="speech", group="g1", voiced_ms=1600,
        ))["accepted"])
        # Pass-2 recut of s1 via wb.audio() -> calls incremental reconcile_changed_audio_in
        wb.audio(agent, mid, AudioEvent(
            meeting_id=mid, capture_epoch="ep1", source="microphone", stream_id="microphone-ep1",
            seq=3, type="transcript.final", occurred_at="2026-12-26T10:00:03Z",
            segment_id="s1", revision=2, audio_start_ms=100, audio_end_ms=2100, text="第一句精修。",
        ))
        # Next ingest_live_segment for s2 MUST NOT trigger full _meeting_segments scan!
        with patch.object(sl, "_meeting_segments", side_effect=AssertionError("must not fall back to full scan")):
            res = sl.ingest_live_segment(agent, mid, NativeLiveSegment(
                live_session_id=sess_id, capture_epoch="ep1", source="microphone",
                segment_id=sid2, revision=1, audio_start_ms=2000, audio_end_ms=4000,
                quality="speech", group="g1", voiced_ms=1600,
            ))
            self.assertTrue(res["accepted"])

    # ------------------------------------------------------------------
    # Harsh Condition 1: 500 meetings / 5,000 segments large account
    # ------------------------------------------------------------------
    def test_harsh_1_huge_account_500_meetings_5000_segments(self):
        tmp = Path(tempfile.mkdtemp(prefix="vera-50wh-h1-")).resolve()
        self.addCleanup(shutil.rmtree, tmp, True)
        state_dir, out_dir = tmp / "state", tmp / "out"
        state_dir.mkdir(mode=0o700)
        out_dir.mkdir(mode=0o700)
        store = LiveStore(state_dir / "wb.sqlite3")
        self.addCleanup(store.close)
        wb = Workbench(store, out_dir)
        sl = SpeakerLocalService(wb)
        wb.speaker_local = sl
        now = time.time()

        with store.transaction() as db:
            store._put(db, "project", "p1", {"id": "p1", "name": "Large"})
            store._put(db, "member", "o1", {"id": "o1", "project_id": "p1", "role": "owner", "enabled": True})
            store._put(db, SETTINGS_KIND, "default", {"enabled": True, "version": 1, "match_auth_generation": 1, "global_consent_gen": 1})
            mtg_rows, spk_rows = [], []
            for i in range(500):
                mid = f"large-{i:04d}"
                m = {
                    "id": mid, "project_id": "p1", "title": f"L{i}", "state": "ended", "mode": "real",
                    "input_kind": "live", "directory": f"d-{mid[-8:]}", "output_root": str(out_dir),
                    "created_at": now, "updated_at": now, "ended_at": now, "generation": 1, "seq": 10,
                    "semantic_seq": 10, "coordinator_cursor": 10, "coordinator_state": "idle",
                    "research_paused": True, "capture": {"status": "stopped"}, "recordings": [], "capture_epochs": {},
                }
                ms = SpeakerLocalService._empty_meeting_state(m, "o1", {})
                ms["enabled"] = True
                mtg_rows.append(("wb_meeting", mid, json.dumps(m, ensure_ascii=False, separators=(",", ":"))))
                spk_rows.append((MEETING_KIND, mid, json.dumps(ms, ensure_ascii=False, separators=(",", ":"))))
            db.executemany("INSERT INTO records(kind,id,data) VALUES(?,?,?)", mtg_rows + spk_rows)

            big_mid = "large-0000"
            seg_rows, ov_rows = [], []
            for i in range(5000):
                sid = f"ep1:microphone-ep1:s{i:05d}"
                s_ms, e_ms = i * 2000, i * 2000 + 1800
                seg_rows.append(("wb_segment", f"{big_mid}:{sid}", json.dumps({
                    "id": sid, "segment_id": sid, "meeting_id": big_mid,
                    "capture_epoch": "ep1", "source": "microphone", "stream_id": "microphone-ep1",
                    "type": "transcript.final", "revision": 1, "acoustic_revision": 1,
                    "event_seq": i + 1, "received_at": now + i,
                    "audio_start_ms": s_ms, "audio_end_ms": e_ms, "text": f"长会句段 {i}", "transcript_disputed": False,
                }, ensure_ascii=False, separators=(",", ":"))))
                ov_rows.append((LIVE_SEG_KIND, f"{big_mid}:{sid}", json.dumps({
                    "meeting_id": big_mid, "segment_id": sid,
                    "info": {
                        "quality": "speech", "group": f"L1_m_g{(i % 4) + 1}",
                        "source": "microphone", "epoch": "ep1", "basis": ["ep1", "microphone", s_ms, e_ms],
                        "acoustic_revision": 1, "live_session_id": "sess-big", "revision": 1,
                        "audio_start_ms": s_ms, "audio_end_ms": e_ms,
                    },
                }, ensure_ascii=False, separators=(",", ":"))))
            db.executemany("INSERT INTO records(kind,id,data) VALUES(?,?,?)", seg_rows + ov_rows)

        # 1) One-Row MAX on 5,000 segments in 500-meeting DB must stay < 10ms
        with store.read_transaction() as db:
            t0 = time.perf_counter()
            val = db.execute("""
                SELECT MAX(json_extract(data,'$.audio_end_ms')) FROM records
                WHERE kind='wb_segment'
                  AND json_extract(data,'$.meeting_id')=?
                  AND json_extract(data,'$.capture_epoch')=?
                  AND json_extract(data,'$.stream_id')=?
                  AND json_extract(data,'$.audio_end_ms') IS NOT NULL
                  AND json_extract(data,'$.type')='transcript.final'
                  AND json_extract(data,'$.transcript_disputed') IS NOT 1
            """, (big_mid, "ep1", "microphone-ep1")).fetchone()[0]
            dt_max = (time.perf_counter() - t0) * 1000
            self.assertEqual(val, 4999 * 2000 + 1800)
            self.assertLess(dt_max, 10.0)

        # 2) Incremental reconcile_changed_audio_in on 5,000 overlays must stay < 20ms
        with store.transaction() as db:
            mrec = store._get(db, "wb_meeting", big_mid)
            sid0 = "ep1:microphone-ep1:s00000"
            seg0 = store._get(db, "wb_segment", f"{big_mid}:{sid0}")
            seg0["audio_start_ms"] = 100
            seg0["revision"] = 2
            seg0["acoustic_revision"] = 2
            store._put(db, "wb_segment", f"{big_mid}:{sid0}", seg0)
            t0 = time.perf_counter()
            sl.reconcile_changed_audio_in(db, mrec, segment_id=sid0, segment=seg0)
            dt_rec = (time.perf_counter() - t0) * 1000
            self.assertLess(dt_rec, 20.0)

        # 3) Clear overlays and verify recover_in across 500 idle meetings stays < 25ms
        with store.transaction() as db:
            db.execute("DELETE FROM records WHERE kind=?", (LIVE_SEG_KIND,))
        with store.transaction() as db:
            t0 = time.perf_counter()
            sl.recover_in(db)
            dt_rcv = (time.perf_counter() - t0) * 1000
            self.assertLess(dt_rcv, 25.0)

    # ------------------------------------------------------------------
    # Harsh Condition 2: Slow disk + concurrent burst writes & read flushes
    # ------------------------------------------------------------------
    def test_harsh_2_slow_disk_and_concurrent_notes_flush(self):
        tmp = Path(tempfile.mkdtemp(prefix="vera-50wh-h2-")).resolve()
        self.addCleanup(shutil.rmtree, tmp, True)
        app = create_app(tmp / "state.sqlite3", {
            "TESTING": True,
            "WORKBENCH_ROOT": tmp / "meetings",
            "WORKBENCH_CAPABILITIES": {"audio_enabled": True},
            "WORKBENCH_SPEECH_TOKEN": "synth-speech",
            "WORKBENCH_SETTINGS_PATH": tmp / "settings.json",
        })
        wb = app.extensions["workbench"]
        self.addCleanup(wb.store.close)
        creds = wb.store.seed(fixture=True)
        owner = wb.store.authenticate(creds["members"][0]["token"])
        agent = wb.store.authenticate(creds["members"][-1]["token"])

        m = wb.create(owner, NewMeeting(title="慢盘并发压测", input_kind="audio_file", data_scope="synthetic"))
        mid = m["id"]
        audio = b"slow-disk-synth-" * 32
        wb.begin_import(agent, mid, AudioImport(
            import_id="imp-slow", file_name="slow.wav", duration_ms=30_000,
            bytes=len(audio), audio_digest=hashlib.sha256(audio).hexdigest(),
        ))
        with wb.store.transaction() as db:
            mrec = wb.store._get(db, "wb_meeting", mid)
            (tmp / "meetings" / mrec["audio_import"]["original_path"]).write_bytes(audio)
        wb.audio(agent, mid, AudioEvent(
            meeting_id=mid, capture_epoch="imp-slow", source="file", stream_id="file-imp-slow",
            seq=1, type="transcript.final", occurred_at="2026-12-26T10:00:00Z",
            segment_id="s1", revision=1, audio_start_ms=0, audio_end_ms=2000, text="慢盘初始句。",
        ))
        wb.audio(agent, mid, AudioEvent(
            meeting_id=mid, capture_epoch="imp-slow", source="file", stream_id="file-imp-slow",
            seq=2, type="audio.recording", occurred_at="2026-12-26T10:00:01Z",
            state="saved", frames_received=32000, audio_end_ms=30_000,
        ))
        wb.finish_import(agent, mid, AudioImportFinish(import_id="imp-slow", state="completed"))

        orig_write = wb.writer.write

        def _slow_write(rel_path, content):
            time.sleep(0.015)
            return orig_write(rel_path, content)

        errors = []

        def _writer_worker():
            try:
                for i in range(25):
                    wb.utterance(owner, mid, Utterance(text=f"慢盘并发补记-{i}"))
            except Exception as exc:
                errors.append(exc)

        def _reader_worker():
            try:
                for _ in range(4):
                    time.sleep(0.01)
                    wb.meeting_file(owner, mid, "transcript")
                    wb.snapshot(owner, mid)
            except Exception as exc:
                errors.append(exc)

        with patch.object(wb.writer, "write", side_effect=_slow_write):
            with ThreadPoolExecutor(max_workers=2) as pool:
                f1 = pool.submit(_writer_worker)
                f2 = pool.submit(_reader_worker)
                f1.result()
                f2.result()

        self.assertEqual(errors, [])
        final_md = wb.meeting_file(owner, mid, "transcript")["content"]
        for i in range(25):
            self.assertIn(f"慢盘并发补记-{i}", final_md)
        ver = wb.verify_transcript_reading(owner, mid)
        self.assertEqual(ver["state"], "ready")

    # ------------------------------------------------------------------
    # Harsh Condition 3: 256KB low page-cache legacy hardware
    # ------------------------------------------------------------------
    def test_harsh_3_low_cache_256kb_legacy_device(self):
        tmp = Path(tempfile.mkdtemp(prefix="vera-50wh-h3-")).resolve()
        self.addCleanup(shutil.rmtree, tmp, True)
        state_dir, out_dir = tmp / "state", tmp / "out"
        state_dir.mkdir(mode=0o700)
        out_dir.mkdir(mode=0o700)
        store = LiveStore(state_dir / "wb.sqlite3")
        self.addCleanup(store.close)
        wb = Workbench(store, out_dir)
        sl = SpeakerLocalService(wb)
        wb.speaker_local = sl
        now = time.time()

        with store.transaction() as db:
            db.execute("PRAGMA cache_size = -256")
            store._put(db, "project", "p1", {"id": "p1", "name": "LowRAM"})
            store._put(db, "member", "o1", {"id": "o1", "project_id": "p1", "role": "owner", "enabled": True})
            m = {"id": "m-low", "project_id": "p1", "title": "LowRAM", "state": "active", "recordings": []}
            store._put(db, "wb_meeting", "m-low", m)
            ms = SpeakerLocalService._empty_meeting_state(m, "o1", {})
            ms["enabled"] = True
            store._put(db, MEETING_KIND, "m-low", ms)
            rows = []
            for i in range(2000):
                sid = f"ep1:microphone-ep1:s{i:05d}"
                rows.append(("wb_segment", f"m-low:{sid}", json.dumps({
                    "id": sid, "segment_id": sid, "meeting_id": "m-low",
                    "capture_epoch": "ep1", "source": "microphone", "stream_id": "microphone-ep1",
                    "type": "transcript.final", "revision": 1, "acoustic_revision": 1,
                    "event_seq": i + 1, "received_at": now + i,
                    "audio_start_ms": i * 1000, "audio_end_ms": (i + 1) * 1000,
                    "text": "低内存设备句段测试" * 4, "transcript_disputed": False,
                }, ensure_ascii=False, separators=(",", ":"))))
            db.executemany("INSERT INTO records(kind,id,data) VALUES(?,?,?)", rows)

        with store.transaction() as db:
            db.execute("PRAGMA cache_size = -256")
            self.assertEqual(db.execute("PRAGMA cache_size").fetchone()[0], -256)
            sl.recover_in(db)
            val = db.execute("""
                SELECT MAX(json_extract(data,'$.audio_end_ms')) FROM records
                WHERE kind='wb_segment'
                  AND json_extract(data,'$.meeting_id')='m-low'
                  AND json_extract(data,'$.capture_epoch')='ep1'
                  AND json_extract(data,'$.stream_id')='microphone-ep1'
                  AND json_extract(data,'$.audio_end_ms') IS NOT NULL
                  AND json_extract(data,'$.type')='transcript.final'
                  AND json_extract(data,'$.transcript_disputed') IS NOT 1
            """).fetchone()[0]
            self.assertEqual(val, 2_000_000)
            mrec = store._get(db, "wb_meeting", "m-low")
            sid0 = "ep1:microphone-ep1:s00000"
            seg0 = store._get(db, "wb_segment", f"m-low:{sid0}")
            seg0["audio_start_ms"] = 50
            seg0["acoustic_revision"] = 2
            store._put(db, "wb_segment", f"m-low:{sid0}", seg0)
            sl.reconcile_changed_audio_in(db, mrec, segment_id=sid0, segment=seg0)

    # ------------------------------------------------------------------
    # Harsh Condition 4: Mid-flight revocation & crash recovery
    # ------------------------------------------------------------------
    def test_harsh_4_midflight_revocation_and_crash_recovery(self):
        app, dirs = _make_speaker_app_env("vera-50wh-h4-")
        for d in dirs:
            self.addCleanup(shutil.rmtree, d, True)
        wb = app.extensions["workbench"]
        self.addCleanup(wb.store.close)
        creds = wb.store.seed(synthetic=True)
        owner = wb.store.authenticate(creds["members"][0]["token"])
        agent = wb.store.authenticate(creds["members"][-1]["token"])
        named = wb.speaker_named_reading
        attr = wb.speaker_attribution

        # 4A) Crash while completed active import has 20 debounced pending notes:
        #     recover(publish=False) must NOT touch disk; cold boot recover(publish=True) flushes ONCE via reading_refresh!
        imp = wb.create(owner, NewMeeting(title="崩溃恢复防抖补记", input_kind="audio_file", data_scope="synthetic"))
        imp_id = imp["id"]
        audio = b"crash-recovery-audio-" * 32
        wb.begin_import(agent, imp_id, AudioImport(
            import_id="imp-cr", file_name="crash.wav", duration_ms=10_000,
            bytes=len(audio), audio_digest=hashlib.sha256(audio).hexdigest(),
        ))
        with wb.store.transaction() as db:
            mrec = wb.store._get(db, "wb_meeting", imp_id)
            (dirs[0] / "meetings" / mrec["audio_import"]["original_path"]).write_bytes(audio)
        wb.audio(agent, imp_id, AudioEvent(
            meeting_id=imp_id, capture_epoch="imp-cr", source="file", stream_id="file-imp-cr",
            seq=1, type="transcript.final", occurred_at="2026-12-26T10:00:00Z",
            segment_id="s1", revision=1, audio_start_ms=0, audio_end_ms=2000, text="崩溃前原话。",
        ))
        wb.audio(agent, imp_id, AudioEvent(
            meeting_id=imp_id, capture_epoch="imp-cr", source="file", stream_id="file-imp-cr",
            seq=2, type="audio.recording", occurred_at="2026-12-26T10:00:01Z",
            state="saved", frames_received=32000, audio_end_ms=10_000,
        ))
        wb.finish_import(agent, imp_id, AudioImportFinish(import_id="imp-cr", state="completed"))
        folder = dirs[0] / "meetings" / wb.snapshot(owner, imp_id)["meeting"]["directory"]
        for i in range(20):
            wb.utterance(owner, imp_id, Utterance(text=f"断电前补记-{i}"))
        self.assertEqual(len(list(folder.glob("02-全量转录*.md"))), 1)

        # Shutdown recover(publish=False) must NOT publish files
        wb.recover(publish=False)
        self.assertEqual(len(list(folder.glob("02-全量转录*.md"))), 1)

        # Cold-boot recover(publish=True) flushes debounced notes ONCE without scheduling summary/memory
        with patch.object(wb, "_queue_summary", side_effect=AssertionError("must not queue summary")), \
             patch.object(wb.business_memory, "schedule", side_effect=AssertionError("must not schedule memory")):
            wb.recover(publish=True)
        self.assertEqual(len(list(folder.glob("02-全量转录*.md"))), 2)
        self.assertIn("断电前补记-19", wb.meeting_file(owner, imp_id, "transcript")["content"])

        # 4B) Mid-flight revocation during NamedReading.generate() right before final commit
        live_m = wb.create(owner, NewMeeting(title="中途撤权实名稿", data_scope="synthetic"))
        lmid = live_m["id"]
        now = time.time()
        with wb.store.transaction() as db:
            mrec = wb.store._get(db, "wb_meeting", lmid)
            mrec["state"] = "ended"
            mrec["ended_at"] = now - 60
            mrec["capture_epochs"] = {"ep1": {"state": "complete", "sources": ["microphone"], "gaps": []}}
            mrec["transcript_reading"] = {"state": "pending", "generation": 1, "not_before": 0.0, "needs_original_pass": True}
            wb._save(db, mrec)
            wb.store._put(db, SPEAKER_GRANT, lmid, {
                "project_id": mrec["project_id"], "version": 1, "enabled": True,
                "owner_id": owner["id"], "activated_at": now - 120,
            })
            sid = "ep1:microphone-ep1:s0"
            wb.store._put(db, "wb_segment", f"{lmid}:{sid}", {
                "id": sid, "segment_id": sid, "meeting_id": lmid,
                "capture_epoch": "ep1", "source": "microphone", "stream_id": "microphone-ep1",
                "type": "transcript.final", "revision": 1, "event_seq": 1,
                "received_at": now - 90, "audio_start_ms": 0, "audio_end_ms": 1800,
                "text": "撤权验证原话。", "transcript_disputed": False,
            })
            wb.store._put(db, SPEAKER_LABEL, f"{lmid}:{sid}", {
                "project_id": mrec["project_id"], "revision": 1, "authorization_version": 1,
                "version": 1, "display_name": "合成撤权人", "manual_group": None,
                "acoustic_basis": ["ep1", "microphone", "g1"],
            })
            wb.store._put(db, SPEAKER_WINDOW, f"{lmid}:ep1:microphone:000001", {
                "project_id": mrec["project_id"], "capture_epoch": "ep1", "source": "microphone",
                "stream_id": "microphone-ep1", "authorization_version": 1, "window_number": 1,
                "start_ms": 0, "end_ms": 5000,
                "intervals": [{"start_ms": 0, "end_ms": 5000, "quality": "speech", "anonymous_group": "g1"}],
            })
        wb.archive_meeting(lmid)
        wb.publish_due_transcript_readings()

        orig_verify = named._verify
        revoked = []

        def _revoke_midflight(folder_fd, record, **kwargs):
            res = orig_verify(folder_fd, record, **kwargs)
            if kwargs.get("stage") and not revoked:
                revoked.append(True)
                attr.configure(owner, lmid, AttributionPermission(expected_version=1, enabled=False))
            return res

        with patch.object(named, "_verify", side_effect=_revoke_midflight):
            with self.assertRaises(LiveError) as ctx:
                named.generate(owner, lmid, NamedReadingRequest(expected_authorization_version=1))
            self.assertEqual(ctx.exception.status, 404)
        self.assertEqual(revoked, [True])
        self.assertEqual(list(named.path.glob("*.html")), [])
        self.assertEqual(list(named.path.glob(".*.part")), [])


if __name__ == "__main__":
    unittest.main()
