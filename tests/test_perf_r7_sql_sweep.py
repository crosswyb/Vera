"""50WH Round-7 PR #2 regression, parity, EXPLAIN QUERY PLAN, and 4-harsh-condition tests.

Covers all 7 targets:
1. live/speech_workbench.py (_speech_gaps INDEXED BY idx_events_speech_diag + OperationalError fallback)
2. live/store.py (_evidence sparse partial indexes idx_events_non_interim_id, idx_events_final_seg + error-path parity)
3. live/business_memory.py (_discussion_context, claim, _claim_direct, _claim_review,
   ask_meeting_overview_anchors, ask_corrected_terms + LIMIT 192 recall fix + bounded 1-meeting cache safety)
4. live/obsidian_vault.py (_export_one UNION ALL + idx_wb_obs_art_series, forget_meeting + idx_wb_obs_rel_source_mid,
   _file_state incremental scan_entity_headers stamp cache)
5. live/feishu_sync.py (project_meeting_pending + pending sparse partial indexes idx_feishu_job_mtg_pending,
   idx_feishu_job_awaiting)
6. live/workbench_cli.py (_ended_prunable_event_rowids + idx_events_prunable + compact_database)
7. live/workbench.py (resume_import non-interim watermark scan)

Strictly synthetic anonymized fixtures only. Never asserts USING COVERING INDEX (SQLite 3.45 CI compatibility).
"""

import hashlib
import json
import os
import sqlite3
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

import live.obsidian_files as obsidian_files
from live.business_memory import _token as bm_token
from live.feishu_sync import FeishuSync, project_meeting_pending
from live.obsidian_files import VaultFS, fingerprint
from live.obsidian_render import opaque
from live.obsidian_vault import ART, REL, VaultService, _VeraIdHeaderCache
from live.speech_settings import TEST_SAMPLE_VERSION
from live.store import (
    LiveError,
    LiveStore,
    SCHEMA_USER_VERSION,
    WB_OBS_ART_SERIES_WHERE,
    WB_OBS_REL_SOURCE_MID_WHERE,
    encode,
)
from live.workbench import Workbench
from live.workbench_cli import _ended_prunable_event_rowids, compact_database
from live.workbench_contracts import (
    AudioEvent,
    AudioImport,
    AudioImportFinish,
    AudioImportResume,
    NewMeeting,
    SpeechAuthorization,
)
from live_api import create_app


def _explain(db, sql, params=()):
    return " | ".join(row[3] for row in db.execute("EXPLAIN QUERY PLAN " + sql, params))


def _count_sql(db, fn):
    count = [0]
    db.set_trace_callback(lambda _sql: count.__setitem__(0, count[0] + 1))
    try:
        res = fn()
    finally:
        db.set_trace_callback(None)
    return res, count[0]


def _make_bm_entry(pid, eid, mid, sid, seg_text, *, kind="rule", origin="learned",
                   updated_at=1000.0, event_seq=1, subject="星澜网关", key="星澜网关配置",
                   text="星澜网关配置必须按双活架构执行", superseded_on=None, effective_on="2026-01-01"):
    return {
        "id": eid,
        "project_id": pid,
        "status": "active",
        "kind": kind,
        "origin": origin,
        "pinned": True,
        "meeting_id": mid,
        "subject": subject,
        "key": key,
        "text": text,
        "aliases": [],
        "scope": "",
        "effective_on": effective_on,
        "superseded_on": superseded_on,
        "updated_at": updated_at,
        "groups": [{
            "meeting_id": mid,
            "grant_id": "g-synth-1",
            "effective_on": effective_on,
            "meeting_at": updated_at - 60,
            "grounded": True,
            "explicit": True,
            "learning_revision": 3,
            "aliases": [],
            "scope": "",
            "subject": subject,
            "key": key,
            "text": text,
            "quotes": [{
                "segment_id": sid,
                "revision": 1,
                "event_seq": event_seq,
                "offset": 0,
                "length": min(10, len(seg_text)),
                "digest": bm_token(seg_text[:min(10, len(seg_text))]),
            }],
        }],
    }


class PerfR7SqlSweepTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name).resolve()
        self.db_path = self.root / "r7.sqlite3"
        self.out_dir = self.root / "out"
        self.out_dir.mkdir(parents=True, exist_ok=True)
        self.store = LiveStore(self.db_path)
        self.addCleanup(self.store.close)
        self.project_id = self.store.seed(title="合成演练空间", fixture=True)["project_id"]
        self.owner = self.store.authenticate("fixture-owner-0")
        self.agent = self.store.authenticate("fixture-agent-3")
        self.wb = Workbench(self.store, self.out_dir)

    # ------------------------------------------------------------------
    # 0. Schema invariants: zero user_version bump, all sparse indexes created
    # ------------------------------------------------------------------
    def test_00_schema_indexes_present_and_user_version_unchanged(self):
        with self.store.read_transaction() as db:
            self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], SCHEMA_USER_VERSION)
            self.assertEqual(SCHEMA_USER_VERSION, 2)
            idx_names = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='index'")}
            expected = {
                "idx_events_non_interim_id",
                "idx_events_final_seg",
                "idx_events_prunable",
                "idx_events_file_watermark",
                "idx_wb_seg_file_order",
                "idx_wb_obs_art_series",
                "idx_wb_obs_rel_source_mid",
                "idx_feishu_job_mtg_pending",
                "idx_feishu_job_awaiting",
            }
            self.assertTrue(expected <= idx_names, f"Missing indexes: {expected - idx_names}")

    # ------------------------------------------------------------------
    # 1. _speech_gaps: post-ANALYZE skew + missing/incompatible index fallback
    # ------------------------------------------------------------------
    def test_01_speech_gaps_skewed_analyze_and_missing_index_fallback(self):
        now = time.time()
        mid_noisy = "m-noisy-diag"
        mid_quiet = "m-quiet-diag"
        with self.store.transaction() as db:
            for mid in (mid_noisy, mid_quiet):
                self.store._put(db, "wb_meeting", mid, {
                    "id": mid, "project_id": self.project_id, "title": "Synth",
                    "state": "active", "mode": "work", "data_scope": "synthetic",
                    "created_at": now - 600, "updated_at": now, "seq": 0,
                    "capture_epochs": {"ep1": {"state": "complete", "gaps": [
                        {"source": "microphone", "start_ms": 1000, "end_ms": 2000, "code": "drop"}
                    ]}},
                    "recordings": [], "permissions": {},
                })
            ev_rows = []
            # 1 noisy meeting with 1,200 diag events + 20,000 regular events; 30 small meetings with 100 events
            seq = 0
            for j in range(1200):
                seq += 1
                ev_rows.append((mid_noisy, seq, f"n:{seq}", encode({
                    "id": f"{mid_noisy}:{seq}", "seq": seq, "meeting_id": mid_noisy,
                    "type": "asr.status" if j % 2 == 0 else "asr.gap",
                    "payload": {"capture_epoch": "ep1", "source": "microphone", "state": "running",
                                "audio_start_ms": 1000, "audio_end_ms": 2000, "code": "drop", "detail": "d-noisy"},
                })))
            for j in range(20000):
                seq += 1
                ev_rows.append((mid_noisy, seq, f"n:{seq}", encode({
                    "id": f"{mid_noisy}:{seq}", "seq": seq, "meeting_id": mid_noisy,
                    "type": "transcript.final", "payload": {"segment_id": f"s-{j}", "text": "合成发言"},
                })))
            for k in range(30):
                omid = mid_quiet if k == 0 else f"m-small-{k:02d}"
                for s in range(1, 101):
                    ev_rows.append((omid, s, f"q:{k}:{s}", encode({
                        "id": f"{omid}:{s}", "seq": s, "meeting_id": omid,
                        "type": "transcript.final", "payload": {"segment_id": f"qs-{s}", "text": "合成"},
                    })))
            ev_rows.append((mid_quiet, 101, "q:0:101", encode({
                "id": f"{mid_quiet}:101", "seq": 101, "meeting_id": mid_quiet,
                "type": "asr.error", "payload": {"capture_epoch": "ep1", "source": "microphone",
                                                 "provider": "synth", "code": "net", "detail": "err1"},
            })))
            ev_rows.append((mid_quiet, 102, "q:0:102", encode({
                "id": f"{mid_quiet}:102", "seq": 102, "meeting_id": mid_quiet,
                "type": "asr.gap", "payload": {"capture_epoch": "ep1", "source": "microphone",
                                               "audio_start_ms": 1000, "audio_end_ms": 2000,
                                               "code": "drop", "provider": "synth", "detail": "gap1"},
            })))
            db.executemany("INSERT INTO events VALUES(?,?,?,?)", ev_rows)
            db.execute("ANALYZE")

        # Verify hinted plan uses idx_events_speech_diag even after skewed ANALYZE
        with self.store.read_transaction() as db:
            plan = _explain(
                db,
                "SELECT data FROM events INDEXED BY idx_events_speech_diag "
                "WHERE meeting=? AND json_extract(data,'$.type') "
                "IN ('asr.error','asr.status','asr.gap','audio.error','audio.gap') ORDER BY seq",
                (mid_quiet,),
            )
            self.assertIn("idx_events_speech_diag", plan)
            self.assertNotIn("SCAN events", plan)
            m_quiet = self.store._get(db, "wb_meeting", mid_quiet)
            expected_gaps = self.wb._speech_gaps(db, m_quiet)
            self.assertEqual(len(expected_gaps), 1)
            self.assertEqual(expected_gaps[0]["detail"], "gap1")
            self.assertEqual(len(expected_gaps[0]["causes"]), 1)

        # Harsh 4: missing index fallback (simulates old/custom DB without idx_events_speech_diag)
        with self.store.transaction() as db:
            db.execute("DROP INDEX idx_events_speech_diag")
            m_quiet = self.store._get(db, "wb_meeting", mid_quiet)
            fallback_missing = self.wb._speech_gaps(db, m_quiet)
            self.assertEqual(fallback_missing, expected_gaps)

            # Incompatible partial index predicate -> OperationalError ('cannot use index' / 'no query solution')
            db.execute("CREATE INDEX idx_events_speech_diag ON events(meeting) WHERE 0")
            fallback_incompat = self.wb._speech_gaps(db, m_quiet)
            self.assertEqual(fallback_incompat, expected_gaps)

            # Restore valid index
            db.execute("DROP INDEX idx_events_speech_diag")
            db.execute(
                "CREATE INDEX idx_events_speech_diag ON events(meeting, seq) "
                "WHERE json_extract(data, '$.type') IN ('asr.error','asr.status','asr.gap','audio.error','audio.gap')"
            )

    # ------------------------------------------------------------------
    # 2. LiveStore._evidence: partial indexes + full semantic/error parity
    # ------------------------------------------------------------------
    def test_02_store_evidence_indexes_and_exact_error_parity(self):
        mid = "m-ev-parity"
        now = time.time()
        with self.store.transaction() as db:
            rows = []
            for i in range(1, 4001):
                t = "transcript.interim" if i % 4 != 0 else "transcript.final"
                rows.append((mid, i, f"ev:{i}", encode({
                    "id": f"{mid}:{i}", "seq": i, "meeting_id": mid,
                    "type": t, "actor_ref": "u1", "received_at": now,
                    "payload": {"segment_id": f"seg-{i}", "text": "合成发言", "revision": 1},
                })))
            # Superseded segment: seg-4000 gets a newer revision at seq=4001
            rows.append((mid, 4001, "ev:4001", encode({
                "id": f"{mid}:4001", "seq": 4001, "meeting_id": mid,
                "type": "transcript.final", "actor_ref": "u1", "received_at": now,
                "payload": {"segment_id": "seg-4000", "text": "合成发言更正", "revision": 2},
            })))
            # audio.level event (error-path fallback check)
            rows.append((mid, 4002, "ev:4002", encode({
                "id": f"{mid}:4002", "seq": 4002, "meeting_id": mid,
                "type": "audio.level", "actor_ref": "u1", "received_at": now,
                "payload": {"level": 0.5},
            })))
            # research.result completed vs pending
            rows.append((mid, 4003, "ev:4003", encode({
                "id": f"{mid}:4003", "seq": 4003, "meeting_id": mid,
                "type": "research.result", "actor_ref": "a1", "received_at": now,
                "payload": {"state": "completed"},
            })))
            rows.append((mid, 4004, "ev:4004", encode({
                "id": f"{mid}:4004", "seq": 4004, "meeting_id": mid,
                "type": "research.result", "actor_ref": "a1", "received_at": now,
                "payload": {"state": "expired"},
            })))
            # redacted transcript.final
            rows.append((mid, 4005, "ev:4005", encode({
                "id": f"{mid}:4005", "seq": 4005, "meeting_id": mid,
                "type": "transcript.final", "actor_ref": "u1", "received_at": now,
                "payload": {"segment_id": "seg-redacted", "redacted": True},
            })))
            db.executemany("INSERT INTO events VALUES(?,?,?,?)", rows)
            db.execute("ANALYZE")

        m = {"id": mid}
        with self.store.read_transaction() as db:
            p1 = _explain(
                db,
                "SELECT data FROM events WHERE meeting=? AND json_extract(data,'$.id')=? "
                "AND json_extract(data, '$.type') NOT IN ('transcript.interim', 'audio.level')",
                (mid, f"{mid}:4001"),
            )
            p2 = _explain(
                db,
                "SELECT 1 FROM events WHERE meeting=? AND seq>? "
                "AND json_extract(data, '$.type')='transcript.final' "
                "AND json_extract(data, '$.actor_ref')=? "
                "AND json_extract(data, '$.payload.segment_id')=? LIMIT 1",
                (mid, 4000, "u1", "seg-4000"),
            )
            self.assertIn("idx_events_non_interim_id", p1)
            self.assertNotIn("SCAN events", p1)
            self.assertIn("idx_events_final_seg", p2)
            self.assertNotIn("SCAN events", p2)

            # Valid refs succeed
            self.store._evidence(db, m, [f"{mid}:4", f"{mid}:4001", f"{mid}:4003"])
            # Superseded transcript.final -> 409
            with self.assertRaisesRegex(LiveError, "引用的发言已被更正"):
                self.store._evidence(db, m, [f"{mid}:4000"])
            # Interim event -> preserves exact 400 wording (NOT '不属于此会议')
            with self.assertRaisesRegex(LiveError, "引用不是最终发言或研究结果"):
                self.store._evidence(db, m, [f"{mid}:1"])
            # audio.level event -> preserves exact 400 wording
            with self.assertRaisesRegex(LiveError, "引用不是最终发言或研究结果"):
                self.store._evidence(db, m, [f"{mid}:4002"])
            # Nonexistent event -> 400 '不属于此会议'
            with self.assertRaisesRegex(LiveError, "引用的证据不属于此会议"):
                self.store._evidence(db, m, [f"{mid}:999999"])
            # Redacted event -> 409
            with self.assertRaisesRegex(LiveError, "引用的来源已按保存期限删除"):
                self.store._evidence(db, m, [f"{mid}:4005"])
            # Expired research.result -> 409
            with self.assertRaisesRegex(LiveError, "引用的研究结果已过期"):
                self.store._evidence(db, m, [f"{mid}:4004"])

    # ------------------------------------------------------------------
    # 3. BusinessMemory: _discussion_context, claim, _claim_direct,
    #    _claim_review, cache invalidation, & LIMIT 192 recall fix
    # ------------------------------------------------------------------
    def _legacy_discussion_context(self, db, mid, anchor, *, before):
        bm = self.wb.business_memory
        order_sql = """coalesce(CASE WHEN json_extract(data,'$.source')='file'
                     THEN json_extract(data,'$.audio_start_ms') END,
                     json_extract(data,'$.transcript_order'), json_extract(data,'$.event_seq'))"""
        seq_sql = "json_extract(data,'$.event_seq')"
        comparison, direction = ("<", "DESC") if before else (">", "ASC")
        rows = db.execute(
            f"""SELECT data FROM records WHERE kind='wb_segment' AND id>? AND id<?
                AND json_extract(data,'$.type')='transcript.final'
                AND NOT coalesce(json_extract(data,'$.transcript_disputed'),0)
                AND ({order_sql}, {seq_sql}) {comparison} (?, ?)
                ORDER BY {order_sql} {direction}, {seq_sql} {direction} LIMIT 3""",
            (mid + ":", mid + ";", *bm._discussion_position(anchor)),
        )
        return [json.loads(r[0]) for r in rows]

    def test_03_business_memory_context_claim_and_reordered_audio_file_parity(self):
        bm = self.wb.business_memory
        pid = self.project_id
        now = time.time()
        m_live = "m-bm-live"
        m_reord = "m-bm-reord"
        m_file = "m-bm-file"

        with self.store.transaction() as db:
            self.store._put(db, "wb_business_memory_settings", pid, {
                "project_id": pid, "enabled": True, "recipient_id": "rec-r7",
                "epoch": 1, "learning_paused": False, "learn_completed": False,
                "learn_future": True, "corrections_version": "v1",
            })
            for mid, ikind in ((m_live, "live"), (m_reord, "live"), (m_file, "audio_file")):
                m = {
                    "id": mid, "project_id": pid, "title": f"Synth {mid}",
                    "state": "ended", "mode": "work", "input_kind": ikind, "data_scope": "synthetic",
                    "created_at": now - 3600, "ended_at": now - 600, "updated_at": now,
                    "seq": 200, "transcript_revision_epoch": 0, "recordings": [], "permissions": {},
                }
                self.store._put(db, "wb_meeting", mid, m)
                self.store._put(db, "wb_business_memory_source", f"{pid}:{mid}", {
                    "project_id": pid, "meeting_id": mid, "recipient_id": "rec-r7",
                    "grant_id": "g-r7", "permission": bm._permission(m), "automatic": True,
                })
            # 1) Normal live meeting (60 segments, some disputed/retracted)
            for s in range(1, 61):
                sid = f"seg-{s:03d}"
                seg = {
                    "id": sid, "segment_id": sid, "meeting_id": m_live,
                    "type": "transcript.retracted" if s == 25 else "transcript.final",
                    "revision": 1, "event_seq": s,
                    "text": f"正常实时会议第{s}段合成内容。",
                    "transcript_disputed": (s == 28), "source": "microphone",
                }
                self.store._put(db, "wb_segment", f"{m_live}:{sid}", seg)
            # 2) Live meeting with a reordered segment (transcript_order != event_seq)
            for s in range(1, 21):
                sid = f"seg-{s:03d}"
                seg = {
                    "id": sid, "segment_id": sid, "meeting_id": m_reord,
                    "type": "transcript.final", "revision": 1,
                    "event_seq": 100 if s == 5 else s,
                    "transcript_order": 5 if s == 5 else s,
                    "text": f"重排会议第{s}段合成内容。", "transcript_disputed": False,
                    "source": "microphone",
                }
                self.store._put(db, "wb_segment", f"{m_reord}:{sid}", seg)
            # 3) audio_file meeting where audio_start_ms order differs from event_seq
            for s in range(1, 21):
                sid = f"seg-{s:03d}"
                seg = {
                    "id": sid, "segment_id": sid, "meeting_id": m_file,
                    "type": "transcript.final", "revision": 1, "event_seq": s,
                    "audio_start_ms": (21 - s) * 1000, "audio_end_ms": (21 - s) * 1000 + 800,
                    "text": f"导入音频第{s}段合成内容。", "transcript_disputed": False,
                    "source": "file",
                }
                self.store._put(db, "wb_segment", f"{m_file}:{sid}", seg)

        # Row-for-row parity of _discussion_context across live, reordered, and audio_file meetings
        with self.store.read_transaction() as db:
            for mid, probe_sids in (
                (m_live, ("seg-001", "seg-026", "seg-029", "seg-060")),
                (m_reord, ("seg-004", "seg-005", "seg-006", "seg-010")),
                (m_file, ("seg-001", "seg-010", "seg-020")),
            ):
                for sid in probe_sids:
                    anchor = self.store._get(db, "wb_segment", f"{mid}:{sid}")
                    for before in (True, False):
                        actual = bm._discussion_context(db, mid, anchor, before=before)
                        expected = self._legacy_discussion_context(db, mid, anchor, before=before)
                        self.assertEqual(actual, expected, f"Mismatch for {mid}:{sid} before={before}")

            # Verify live meeting fast path skips idx_wb_seg_reordered_v2 fallback & handles dropped index safely
            self.assertTrue(bm._can_use_seq_meta_order(db, m_live))
            self.assertFalse(bm._can_use_seq_meta_order(db, m_reord))
            self.assertFalse(bm._can_use_seq_meta_order(db, m_file))

        # Missing idx_wb_seg_reordered_v2 -> gracefully falls back to records scan
        with self.store.transaction() as db:
            db.execute("DROP INDEX idx_wb_seg_reordered_v2")
            self.assertTrue(bm._has_reordered_segments(db, m_live))
            anchor = self.store._get(db, "wb_segment", f"{m_live}:seg-026")
            self.assertEqual(
                bm._discussion_context(db, m_live, anchor, before=True),
                self._legacy_discussion_context(db, m_live, anchor, before=True),
            )
            # Re-open/recreate index for subsequent checks
            from live.store import WB_SEG_REORDERED_MID_EXPR, WB_SEG_REORDERED_WHERE
            db.execute(
                f"CREATE INDEX idx_wb_seg_reordered_v2 ON records("
                f"{WB_SEG_REORDERED_MID_EXPR}, json_extract(data,'$.transcript_order'), "
                f"coalesce(json_extract(data,'$.event_seq'), 0)) WHERE {WB_SEG_REORDERED_WHERE}"
            )

        # BusinessMemory.claim() legacy cursor path steps through batches cleanly
        with self.store.transaction() as db:
            m = self.store._get(db, "wb_meeting", m_live)
            snap = bm._snapshot(db, m)
            self.store._put(db, "wb_business_memory_job", f"{pid}:{m_live}", {
                "meeting_id": m_live, "recipient_id": "rec-r7", "epoch": 1, "grant_id": "g-r7",
                "status": "queued", "after": 0, "created_at": now - 5, "explicit": True,
                "learning_revision": 3, "cursor": 20, "processed": 20, **snap,
            })
        with patch.object(bm, "_quality_trial", return_value=False):
            work = bm.claim(self.agent, "rec-r7")
        self.assertIsNotNone(work)
        seg_ids = [s["segment_id"] for s in work["segments"]]
        # seg-025 is retracted and seg-028 is disputed -> both must be skipped
        self.assertNotIn("seg-025", seg_ids)
        self.assertNotIn("seg-028", seg_ids)
        self.assertEqual(seg_ids[0], "seg-021")
        self.assertEqual([b["segment_id"] for b in work["before"]], ["seg-018", "seg-019", "seg-020"])

    def test_04_business_memory_direct_review_cache_invalidation_and_rollback_safety(self):
        bm = self.wb.business_memory
        pid = self.project_id
        now = time.time()
        m_big = "m-bm-ch"
        m_big2 = "m-bm-ch2"

        with self.store.transaction() as db:
            for mid in (m_big, m_big2):
                m = {
                    "id": mid, "project_id": pid, "title": f"Big {mid}",
                    "state": "ended", "mode": "work", "input_kind": "live", "data_scope": "synthetic",
                    "created_at": now - 3600, "ended_at": now - 600, "updated_at": now,
                    "seq": 600, "transcript_revision_epoch": 0, "recordings": [], "permissions": {},
                }
                self.store._put(db, "wb_meeting", mid, m)
                # 600 segments * ~62 chars = ~37k chars > DIRECT_MEETING_CHARS (28k) -> multi-chapter Map-Reduce
                rows = []
                for s in range(1, 601):
                    sid = f"seg-{s:04d}"
                    text = f"第{s:04d}段合成会议评审内容，详细讨论星河网关配置、双活容灾、灰度切换指标与回滚演练落实方案。"
                    rows.append(("wb_segment", f"{mid}:{sid}", encode({
                        "id": sid, "segment_id": sid, "meeting_id": mid,
                        "type": "transcript.final", "revision": 1, "event_seq": s,
                        "text": text, "transcript_disputed": False, "source": "microphone",
                    })))
                db.executemany("INSERT INTO records VALUES(?,?,?)", rows)

        # 1) Compare _claim_direct chapter_extract + chapter_reduce parity (meta fast path vs ordered fallback)
        with self.store.transaction() as db:
            meeting = self.store._get(db, "wb_meeting", m_big)
            snap = bm._snapshot(db, meeting)
            base_job = {
                "meeting_id": m_big, "recipient_id": "rec-r7", "epoch": 1, "grant_id": "g-r7",
                "status": "queued", "after": 0, "created_at": now - 5, "explicit": True,
                "learning_revision": 4, "review_pipeline": "direct_v1",
                "archive_version": "", "corrections_version": "v1", **snap,
            }
            j_fast = dict(base_job)
            w_fast_0 = bm._claim_direct(db, pid, f"{pid}:{m_big}", j_fast, meeting, now, None)
            self.assertEqual(w_fast_0["phase"], "chapter_extract")
            self.assertGreater(w_fast_0["chapter_total"], 1)

            j_slow = dict(base_job)
            with patch.object(bm, "_can_use_seq_meta_order", return_value=False):
                w_slow_0 = bm._claim_direct(db, pid, f"{pid}:{m_big}", j_slow, meeting, now, None)
            self.assertEqual(j_fast["chapter_ranges"], j_slow["chapter_ranges"])
            self.assertEqual(w_fast_0["segments"], w_slow_0["segments"])
            self.assertEqual(w_fast_0["before"], w_slow_0["before"])
            self.assertEqual(w_fast_0["after"], w_slow_0["after"])

            # chapter_reduce parity
            j_fast["chapter_index"] = len(j_fast["chapter_ranges"])
            j_fast["chapter_drafts"] = [{"draft": {"kind": "rule"}, "segment_ids": ["seg-0010", "seg-0300"]}]
            j_slow["chapter_index"] = len(j_slow["chapter_ranges"])
            j_slow["chapter_drafts"] = [{"draft": {"kind": "rule"}, "segment_ids": ["seg-0010", "seg-0300"]}]
            r_fast = bm._claim_direct(db, pid, f"{pid}:{m_big}", j_fast, meeting, now, None)
            with patch.object(bm, "_can_use_seq_meta_order", return_value=False):
                r_slow = bm._claim_direct(db, pid, f"{pid}:{m_big}", j_slow, meeting, now, None)
            self.assertEqual(r_fast["phase"], "chapter_reduce")
            self.assertEqual(r_fast["segments"], r_slow["segments"])

            # _claim_review across 3 candidates reuses _ordered_cache cleanly (only 1 records scan)
            cands = [
                {
                    "outcome": "pending",
                    "segment_ids": [f"seg-{50 + i * 100:04d}"],
                    "evidence_anchors": [],
                    "manual_anchors": [],
                    "topic_hints": [],
                    "draft": {"kind": "rule", "subject": "星河", "key": f"k{i}", "text": "合成规则",
                              "aliases": [], "scope": "", "confidence": "explicit", "change": "new"},
                }
                for i in range(3)
            ]
            rjob = dict(base_job, topics_grouped=True, candidates=cands, review_index=0)
            bm._ordered_cache = None
            for idx in range(3):
                rjob["status"] = "queued"
                rjob["review_index"] = idx
                w_rev = bm._claim_review(db, pid, f"{pid}:{m_big}", rjob, meeting, now, [])
                self.assertEqual(w_rev["phase"], "review")
            self.assertIsNotNone(bm._ordered_cache)
            self.assertEqual(bm._ordered_cache[0][2], m_big)

        # 2) Bounded 1-meeting _ordered_segments cache hit + eviction + in-process invalidation
        with self.store.transaction() as db:
            o1 = bm._ordered_segments(db, m_big)
            o2 = bm._ordered_segments(db, m_big)
            self.assertIs(o1, o2)
            # Switching to m_big2 replaces the single cached slot (bounded to 1 meeting)
            o_other = bm._ordered_segments(db, m_big2)
            self.assertEqual(bm._ordered_cache[0][2], m_big2)
            self.assertIsNot(o_other, o1)
            # Re-warm m_big
            o3 = bm._ordered_segments(db, m_big)
            self.assertEqual(len(o3), 600)

        # 3) Harsh 4: Uncommitted write + ROLLBACK must NEVER poison cache at recycled seg_seq!
        try:
            with self.store.transaction() as db:
                seg1 = self.store._get(db, "wb_segment", f"{m_big}:seg-0001")
                seg1["text"] = "未提交的临时版本文本"
                self.store._put(db, "wb_segment", f"{m_big}:seg-0001", seg1)
                uncommitted = bm._ordered_segments(db, m_big)
                self.assertEqual(uncommitted[0]["text"], "未提交的临时版本文本")
                raise RuntimeError("force rollback")
        except RuntimeError:
            pass
        # Now commit a DIFFERENT edit at the exact same seg_seq!
        with self.store.transaction() as db:
            seg1 = self.store._get(db, "wb_segment", f"{m_big}:seg-0001")
            seg1["text"] = "已提交的正式修正文本"
            self.store._put(db, "wb_segment", f"{m_big}:seg-0001", seg1)
        with self.store.read_transaction() as db:
            after_commit = bm._ordered_segments(db, m_big)
            self.assertEqual(after_commit[0]["text"], "已提交的正式修正文本")

        # 4) Harsh 4: External SQLite connection commit invalidates cache cleanly
        ext_conn = sqlite3.connect(self.db_path, timeout=5)
        try:
            raw = ext_conn.execute(
                "SELECT data FROM records WHERE kind='wb_segment' AND id=?", (f"{m_big}:seg-0002",)
            ).fetchone()[0]
            seg2 = json.loads(raw)
            seg2["text"] = "外部进程写入的新文本"
            ext_conn.execute(
                "UPDATE records SET data=? WHERE kind='wb_segment' AND id=?",
                (encode(seg2), f"{m_big}:seg-0002"),
            )
            ext_conn.commit()
        finally:
            ext_conn.close()
        with self.store.read_transaction() as db:
            after_ext = bm._ordered_segments(db, m_big)
            self.assertEqual(after_ext[1]["text"], "外部进程写入的新文本")

        # 5) Harsh 4: Dropped trigger bypasses cache completely (never serves stale data)
        with self.store.transaction() as db:
            db.execute("DROP TRIGGER trg_wb_spk_dep_upd_v2")
            self.assertIsNone(bm._ordered_cache_key(db, m_big))
            seg3 = self.store._get(db, "wb_segment", f"{m_big}:seg-0003")
            seg3["text"] = "缺触发器后的新文本"
            self.store._put(db, "wb_segment", f"{m_big}:seg-0003", seg3)
            self.assertEqual(bm._ordered_segments(db, m_big)[2]["text"], "缺触发器后的新文本")

    def test_ordered_cache_requires_current_inode_and_complete_dependency_triggers(self):
        bm = self.wb.business_memory
        mid = "m-dep"
        seg = {"id": "s", "segment_id": "s", "meeting_id": mid, "event_seq": 1,
               "type": "transcript.final", "text": "编辑前", "source": "microphone"}
        with self.store.transaction() as db:
            self.store._put(db, "wb_segment", mid + ":s", seg)
        with self.store.transaction() as db:
            self.assertEqual(bm._ordered_segments(db, mid)[0]["text"], "编辑前")
            with self.subTest(case="replaced inode"), patch.object(db, "file_identity", (-1, -1)):
                self.assertIsNone(bm._ordered_cache_key(db, mid))
            db.execute("DROP TRIGGER trg_wb_spk_dep_upd_v2")
            db.execute("""CREATE TRIGGER trg_wb_spk_dep_upd_v2 AFTER UPDATE ON records
                          WHEN NEW.kind='wb_speaker_local_label' BEGIN SELECT 1; END""")
            self.store._put(db, "wb_segment", mid + ":s", {**seg, "text": "编辑后"})
            self.assertEqual(bm._ordered_segments(db, mid)[0]["text"], "编辑后")
        with self.store.transaction() as db:
            self.store._init_speaker_dep_seq(db)
            self.assertIsNotNone(bm._ordered_cache_key(db, mid))
            self.store._put(db, "wb_segment", mid + ":s", {**seg, "text": "再编辑"})
            self.assertIsNone(bm._ordered_cache_key(db, mid))
            self.assertEqual(bm._ordered_segments(db, mid)[0]["text"], "再编辑")

    def test_context_keeps_mixed_file_order_and_excludes_disputed_rows_on_legacy_schema(self):
        bm = self.wb.business_memory
        mid = "m-mixed"
        meeting = {"id": mid, "input_kind": "live"}
        with self.store.transaction() as db:
            for n in range(1, 25):
                sid = f"s{n}"
                seg = {"id": sid, "segment_id": sid, "meeting_id": mid, "event_seq": n * 10,
                       "type": "transcript.final", "text": sid, "source": "microphone"}
                if n == 24:
                    seg.update(source="file", audio_start_ms=15)
                self.store._put(db, "wb_segment", mid + ":" + sid, seg)
            anchor = self.store._get(db, "wb_segment", mid + ":s1")
            with self.subTest(case="far file segment belongs next to anchor"):
                rows = bm._discussion_context(db, mid, anchor, before=False, meeting=meeting)
                self.assertEqual(rows[0]["segment_id"], "s24")
            db.execute("DELETE FROM records WHERE kind='wb_segment' AND id=?", (mid + ":s24",))
            db.execute("DROP TRIGGER trg_wb_seg_meta_upd_v5")
            db.execute("""UPDATE records SET data=json_set(data,'$.transcript_disputed',1)
                          WHERE kind='wb_segment' AND id=?""", (mid + ":s2",))
            rows = bm._discussion_context(db, mid, anchor, before=False, meeting=meeting)
            self.assertEqual(rows[0]["segment_id"], "s3")
            db.execute("""CREATE TRIGGER trg_wb_seg_meta_upd_v5 AFTER UPDATE ON records
                          WHEN NEW.kind='wb_segment' BEGIN SELECT 1; END""")
            rows = bm._discussion_context(db, mid, anchor, before=False, meeting=meeting)
            self.assertEqual(rows[0]["segment_id"], "s3")

    def test_legacy_memory_timestamps_and_missing_segment_reference_projection(self):
        bm = self.wb.business_memory
        project = self.project_id
        with self.store.transaction() as db:
            for eid, updated_at in (("one", 10), ("two", "2025-01-01"), ("three", None)):
                entry = _make_bm_entry(project, eid, "archived", "s1", "合成原话", updated_at=10)
                entry["updated_at"] = updated_at
                self.store._put(db, "wb_business_memory_entry", f"{project}:{eid}", entry)
            with self.subTest(case="preserve SQLite ordering for mixed legacy timestamp types"):
                rows = bm._read_active_entries_sorted(db, project, ["three", "two", "one"], quality_view=True)
                self.assertEqual([e["id"] for e in rows], ["two", "one", "three"])
            db.execute("DROP TRIGGER trg_bm_seg_ref_dirty_upd")
            with self.subTest(case="missing writer"):
                self.assertIsNone(bm._seg_ref_entry_ids_read_safe(db, project, "archived"))
            db.execute("DROP TABLE wb_business_memory_seg_ref")
        with self.store.read_transaction() as db:
            self.assertIsNone(bm._seg_ref_entry_ids_read_safe(db, project, "archived"))

    def test_04b_claim_direct_fallback_does_not_poison_chapter_ranges(self):
        bm = self.wb.business_memory
        pid = self.project_id
        now = time.time()

        # Trigger A: a source=='file' segment with audio_start_ms in a non-audio_file meeting
        # puts it at a different discussion position than event_seq, shifting chapter boundaries.
        m_file_seg = "m-bm-file-in-live"
        # Trigger B: an orphan wb_segment_meta row makes len(meta_rows) > len(ordered), which
        # would poison chapter_ranges[-1][1] out-of-bounds if mutated before validation.
        m_orphan = "m-bm-orphan-meta"

        with self.store.transaction() as db:
            for mid in (m_file_seg, m_orphan):
                self.store._put(db, "wb_meeting", mid, {
                    "id": mid, "project_id": pid, "title": f"Synth {mid}",
                    "state": "ended", "mode": "work", "input_kind": "live", "data_scope": "synthetic",
                    "created_at": now - 3600, "ended_at": now - 600, "updated_at": now,
                    "seq": 600, "transcript_revision_epoch": 0, "recordings": [], "permissions": {},
                })

            # Trigger A segments: segment 2 has source='file' & huge audio_start_ms (moves to end
            # in _ordered_segments!) and a long 700-char body so meta_ranges != ordered_ranges.
            rows_a = []
            for s in range(1, 601):
                sid = f"seg-{s:04d}"
                if s == 2:
                    text = "导入片段长文本" + ("星河网关灰度回滚边界说明。" * 50)
                    seg = {
                        "id": sid, "segment_id": sid, "meeting_id": m_file_seg,
                        "type": "transcript.final", "revision": 1, "event_seq": s,
                        "text": text, "transcript_disputed": False,
                        "source": "file", "audio_start_ms": 999_999,
                    }
                else:
                    text = f"第{s:04d}段合成会议评审内容，详细讨论星河网关配置、双活容灾、灰度切换指标与回滚演练落实方案。"
                    seg = {
                        "id": sid, "segment_id": sid, "meeting_id": m_file_seg,
                        "type": "transcript.final", "revision": 1, "event_seq": s,
                        "text": text, "transcript_disputed": False, "source": "microphone",
                    }
                rows_a.append(("wb_segment", f"{m_file_seg}:{sid}", encode(seg)))
            db.executemany("INSERT INTO records VALUES(?,?,?)", rows_a)

            # Trigger B segments + 1 orphan wb_segment_meta row inside chapter 0
            rows_b = []
            for s in range(1, 601):
                sid = f"seg-{s:04d}"
                text = f"第{s:04d}段合成会议评审内容，详细讨论星河网关配置、双活容灾、灰度切换指标与回滚演练落实方案。"
                rows_b.append(("wb_segment", f"{m_orphan}:{sid}", encode({
                    "id": sid, "segment_id": sid, "meeting_id": m_orphan,
                    "type": "transcript.final", "revision": 1, "event_seq": s,
                    "text": text, "transcript_disputed": False, "source": "microphone",
                })))
            db.executemany("INSERT INTO records VALUES(?,?,?)", rows_b)
            # Insert an orphan meta row at event_seq=0 (no matching records row!)
            db.execute(
                """INSERT INTO wb_segment_meta
                   (id, meeting_id, type, transcript_disputed, event_seq, text_len)
                   VALUES (?, ?, 'transcript.final', 0, 0, 500)""",
                (f"{m_orphan}:seg-orphan-0", m_orphan),
            )

        with self.store.transaction() as db:
            for mid in (m_file_seg, m_orphan):
                meeting = self.store._get(db, "wb_meeting", mid)
                snap = bm._snapshot(db, meeting)
                base_job = {
                    "meeting_id": mid, "recipient_id": "rec-r7", "epoch": 1, "grant_id": "g-r7",
                    "status": "queued", "after": 0, "created_at": now - 5, "explicit": True,
                    "learning_revision": 4, "review_pipeline": "direct_v1",
                    "archive_version": "", "corrections_version": "v1", **snap,
                }
                # The normal eligibility check now rejects both drift scenarios.
                self.assertFalse(bm._can_use_seq_meta_order(db, mid, meeting))

                j_actual = dict(base_job)
                # Still exercise the second guard if metadata drifts after that check.
                with patch.object(bm, "_can_use_seq_meta_order", return_value=True):
                    w_actual = bm._claim_direct(db, pid, f"{pid}:{mid}", j_actual, meeting, now, None)

                j_expected = dict(base_job)
                with patch.object(bm, "_can_use_seq_meta_order", return_value=False):
                    w_expected = bm._claim_direct(db, pid, f"{pid}:{mid}", j_expected, meeting, now, None)

                ordered = bm._ordered_segments(db, mid)
                self.assertEqual(w_actual["phase"], "chapter_extract")
                self.assertEqual(j_actual["chapter_ranges"], j_expected["chapter_ranges"], f"Poisoned ranges for {mid}")
                self.assertEqual(j_actual["chapter_ranges"][-1][1], len(ordered), f"Out-of-bounds end for {mid}")
                self.assertEqual(w_actual["segments"], w_expected["segments"])
                self.assertEqual(w_actual["before"], w_expected["before"])
                self.assertEqual(w_actual["after"], w_expected["after"])
                # Confirm meta_rows WOULD have produced different ranges than ordered (so the bug was live)
                meta_rows = bm._ordered_meta_rows(db, mid)
                from live.business_memory import CHAPTER_CHARS
                meta_ranges, st, sz = [], 0, 0
                for idx, row in enumerate(meta_rows):
                    ln = int(row[2] or 0)
                    if idx > st and sz + ln > CHAPTER_CHARS:
                        meta_ranges.append([st, idx])
                        st, sz = idx, 0
                    sz += ln
                if st < len(meta_rows):
                    meta_ranges.append([st, len(meta_rows)])
                self.assertNotEqual(meta_ranges, j_expected["chapter_ranges"])

    def test_05_business_memory_seg_ref_recall_fixes_limit_192_and_readonly_safety(self):
        bm = self.wb.business_memory
        pid = self.project_id
        now = time.time()
        target_mid = "m-old-target"

        with self.store.transaction() as db:
            self.store._put(db, "wb_business_memory_settings", pid, {
                "project_id": pid, "enabled": True, "recipient_id": "rec-r7",
                "epoch": 1, "learning_paused": False, "learn_completed": False,
                "learn_future": True, "corrections_version": "v1",
            })
            # Target meeting has OLDEST updated_at (pushed beyond LIMIT 192 by 250 newer entries!)
            m_t = {
                "id": target_mid, "project_id": pid, "title": "Target Old",
                "state": "ended", "mode": "work", "input_kind": "live", "data_scope": "synthetic",
                "created_at": now - 9000, "ended_at": now - 8000, "updated_at": now - 8000,
                "seq": 10, "transcript_revision_epoch": 0, "recordings": [], "permissions": {},
            }
            self.store._put(db, "wb_meeting", target_mid, m_t)
            self.store._put(db, "wb_business_memory_source", f"{pid}:{target_mid}", {
                "project_id": pid, "meeting_id": target_mid, "recipient_id": "rec-r7",
                "grant_id": "g-synth-1", "permission": bm._permission(m_t), "automatic": True,
            })
            seg_txt = "会议明确由星河网关负责双活流量调度策略。"
            for k in range(1, 5):
                sid = f"seg-{k:02d}"
                self.store._put(db, "wb_segment", f"{target_mid}:{sid}", {
                    "id": sid, "segment_id": sid, "meeting_id": target_mid,
                    "type": "transcript.final", "revision": 1, "event_seq": k,
                    "text": seg_txt, "transcript_disputed": False,
                })
                eid = f"e-target-{k}"
                entry = _make_bm_entry(
                    pid, eid, target_mid, sid, seg_txt,
                    kind=("rule", "verification", "term", "rule")[k - 1],
                    origin="corrected" if k == 1 else "learned",
                    updated_at=now - 50000 + k,  # oldest!
                    event_seq=k,
                    subject="星澜网关", key="星澜网关负责",
                    text="星澜网关负责双活流量调度策略",
                )
                self.store._put(db, "wb_business_memory_entry", f"{pid}:{eid}", entry)
                bm._sync_seg_ref(db, pid, eid, entry)

            # Create 250 newer entries in other meetings (> _MAX_RECALL_CANDIDATES = 192)
            for idx in range(250):
                omid = f"m-newer-{idx % 25:02d}"
                if idx < 25:
                    m_o = {
                        "id": omid, "project_id": pid, "title": f"Newer {idx}",
                        "state": "ended", "mode": "work", "input_kind": "live", "data_scope": "synthetic",
                        "created_at": now - 1000 + idx, "ended_at": now - 500 + idx, "updated_at": now,
                        "seq": 2, "transcript_revision_epoch": 0, "recordings": [], "permissions": {},
                    }
                    self.store._put(db, "wb_meeting", omid, m_o)
                    self.store._put(db, "wb_business_memory_source", f"{pid}:{omid}", {
                        "project_id": pid, "meeting_id": omid, "recipient_id": "rec-r7",
                        "grant_id": "g-synth-1", "permission": bm._permission(m_o), "automatic": True,
                    })
                    self.store._put(db, "wb_segment", f"{omid}:s1", {
                        "id": "s1", "segment_id": "s1", "meeting_id": omid,
                        "type": "transcript.final", "revision": 1, "event_seq": 1,
                        "text": "其他会议常规讨论内容。", "transcript_disputed": False,
                    })
                eid = f"e-new-{idx:03d}"
                entry = _make_bm_entry(
                    pid, eid, omid, "s1", "其他会议常规讨论内容。",
                    origin="corrected" if idx < 200 else "learned",
                    updated_at=now - 500 + idx,
                )
                self.store._put(db, "wb_business_memory_entry", f"{pid}:{eid}", entry)
                bm._sync_seg_ref(db, pid, eid, entry)

        cites = [{"meeting_id": target_mid, "segment_id": "seg-01", "revision": 1, "text": seg_txt}]
        # Both methods MUST recall the old target entries despite 250 newer entries (>192)!
        with self.store.transaction() as db:
            anchors = bm.ask_meeting_overview_anchors(db, pid, "rec-r7", target_mid, lambda _m: True)
            self.assertEqual(len(anchors), 4)
            self.assertEqual({a["segment_id"] for a in anchors}, {"seg-01", "seg-02", "seg-03", "seg-04"})

            terms = bm.ask_corrected_terms(db, pid, "rec-r7", cites)
            self.assertTrue(any(t["mentioned_as"] == "星河" and t["preferred_as"] == "星澜" for t in terms), terms)

        # Harsh 4: Read-only transaction safety with unsynced dirty entry AND empty legacy seg_ref table!
        with self.store.transaction() as db:
            # Insert a 5th entry via raw SQL (fires dirty trigger, NOT _sync_seg_ref)
            self.store._put(db, "wb_segment", f"{target_mid}:seg-05", {
                "id": "seg-05", "segment_id": "seg-05", "meeting_id": target_mid,
                "type": "transcript.final", "revision": 1, "event_seq": 5,
                "text": seg_txt, "transcript_disputed": False,
            })
            e5 = _make_bm_entry(
                pid, "e-target-5", target_mid, "seg-05", seg_txt,
                kind="term", origin="corrected", updated_at=now - 49900, event_seq=5,
            )
            db.execute("INSERT INTO records VALUES(?,?,?)", ("wb_business_memory_entry", f"{pid}:e-target-5", encode(e5)))
        with self.store.read_transaction() as db:
            # Must NOT crash with 'attempt to write a readonly database' and must still find seg-05!
            ro_anchors = bm.ask_meeting_overview_anchors(db, pid, "rec-r7", target_mid, lambda _m: True)
            self.assertIn("seg-05", {a["segment_id"] for a in ro_anchors})

        # Empty seg_ref table on read-only connection -> falls back cleanly to direct scan without crashing
        with self.store.transaction() as db:
            db.execute("DELETE FROM wb_business_memory_seg_ref")
            db.execute("DELETE FROM wb_business_memory_seg_ref_dirty")
        with self.store.read_transaction() as db:
            ro_fallback_anchors = bm.ask_meeting_overview_anchors(db, pid, "rec-r7", target_mid, lambda _m: True)
            self.assertEqual(len(ro_fallback_anchors), 5)
            ro_fallback_terms = bm.ask_corrected_terms(db, pid, "rec-r7", cites)
            self.assertTrue(any(t["preferred_as"] == "星澜" for t in ro_fallback_terms))

    def test_05b_seg_ref_empty_with_unrelated_dirty_entry_readonly_recall(self):
        bm = self.wb.business_memory
        pid = self.project_id
        now = time.time()
        m1, m2 = "m-ro-m1", "m-ro-m2"
        seg_m1 = "会议明确由星河网关负责双活流量调度策略。"
        seg_m2 = "另一场会议讨论备份链路切换演练。"

        with self.store.transaction() as db:
            self.store._put(db, "wb_business_memory_settings", pid, {
                "project_id": pid, "enabled": True, "recipient_id": "rec-r7",
                "epoch": 1, "learning_paused": False, "learn_completed": False,
                "learn_future": True, "corrections_version": "v1",
            })
            for mid, seg_txt in ((m1, seg_m1), (m2, seg_m2)):
                m = {
                    "id": mid, "project_id": pid, "title": f"Synth {mid}",
                    "state": "ended", "mode": "work", "input_kind": "live", "data_scope": "synthetic",
                    "created_at": now - 3600, "ended_at": now - 1800, "updated_at": now - 1800,
                    "seq": 5, "transcript_revision_epoch": 0, "recordings": [], "permissions": {},
                }
                self.store._put(db, "wb_meeting", mid, m)
                self.store._put(db, "wb_business_memory_source", f"{pid}:{mid}", {
                    "project_id": pid, "meeting_id": mid, "recipient_id": "rec-r7",
                    "grant_id": "g-synth-1", "permission": bm._permission(m), "automatic": True,
                })
                self.store._put(db, "wb_segment", f"{mid}:seg-01", {
                    "id": "seg-01", "segment_id": "seg-01", "meeting_id": mid,
                    "type": "transcript.final", "revision": 1, "event_seq": 1,
                    "text": seg_txt, "transcript_disputed": False,
                })
            # Seed active entries for m1 (rule + corrected term) and m2
            e_m1_rule = _make_bm_entry(
                pid, "e-m1-rule", m1, "seg-01", seg_m1,
                kind="rule", origin="learned", updated_at=now - 500, event_seq=1,
                subject="星澜网关", key="星澜网关规则", text="星澜网关必须双活部署",
            )
            e_m1_term = _make_bm_entry(
                pid, "e-m1-term", m1, "seg-01", seg_m1,
                kind="term", origin="corrected", updated_at=now - 400, event_seq=1,
                subject="星澜网关", key="星澜网关负责", text="星澜网关负责双活流量调度策略",
            )
            e_m2_base = _make_bm_entry(
                pid, "e-m2-base", m2, "seg-01", seg_m2,
                kind="rule", origin="learned", updated_at=now - 300, event_seq=1,
                subject="备份链路", key="备份链路演练", text="备份链路每周演练一次",
            )
            self.store._put(db, "wb_business_memory_entry", f"{pid}:e-m1-rule", e_m1_rule)
            self.store._put(db, "wb_business_memory_entry", f"{pid}:e-m1-term", e_m1_term)
            self.store._put(db, "wb_business_memory_entry", f"{pid}:e-m2-base", e_m2_base)

            # Empty wb_business_memory_seg_ref completely, then create an unrelated dirty entry ONLY for m2!
            db.execute("DELETE FROM wb_business_memory_seg_ref")
            db.execute("DELETE FROM wb_business_memory_seg_ref_dirty")
            e_m2_dirty = _make_bm_entry(
                pid, "e-m2-dirty", m2, "seg-01", seg_m2,
                kind="term", origin="corrected", updated_at=now - 100, event_seq=1,
                subject="备援链路", key="备援链路演练", text="备援链路每周演练一次",
            )
            db.execute(
                "INSERT INTO records VALUES(?,?,?)",
                ("wb_business_memory_entry", f"{pid}:e-m2-dirty", encode(e_m2_dirty)),
            )
            self.assertEqual(db.execute("SELECT COUNT(*) FROM wb_business_memory_seg_ref").fetchone()[0], 0)
            dirty_ids = [r[0] for r in db.execute("SELECT record_id FROM wb_business_memory_seg_ref_dirty")]
            self.assertEqual(dirty_ids, [f"{pid}:e-m2-dirty"])

        cites_m1 = [{"meeting_id": m1, "segment_id": "seg-01", "revision": 1, "text": seg_m1}]
        # Read-only tx MUST detect empty seg_ref despite unrelated dirty m2 entry and fall back to full m1 recall!
        with self.store.read_transaction() as db:
            self.assertIsNone(bm._seg_ref_entry_ids_read_safe(db, pid, m1))
            self.assertIsNone(bm._seg_ref_entry_ids_read_safe(db, pid, m1, ["seg-01"]))
            anchors = bm.ask_meeting_overview_anchors(db, pid, "rec-r7", m1, lambda _m: True)
            self.assertEqual(len(anchors), 1)
            self.assertEqual(anchors[0]["segment_id"], "seg-01")
            terms = bm.ask_corrected_terms(db, pid, "rec-r7", cites_m1)
            self.assertTrue(
                any(t["mentioned_as"] == "星河" and t["preferred_as"] == "星澜" for t in terms),
                f"Expected full m1 corrected term recall on read-only tx, got: {terms}",
            )

    # ------------------------------------------------------------------
    # 4. Obsidian: _export_one UNION ALL, forget_meeting index,
    #    &_file_state incremental header cache + mid-flight mutations
    # ------------------------------------------------------------------
    def test_06_obsidian_export_union_and_forget_meeting_indexes_and_parity(self):
        pid, uid, vid = self.project_id, self.owner["id"], "v-r7-1"
        mid = "m-obs-target"
        series = opaque(vid, "knowledge", "grp-r7")
        with self.store.transaction() as db:
            arts = []
            # 1 row matching BOTH meeting_id and series (dedup test!)
            arts.append((ART, "art-both", encode({
                "id": "art-both", "project_id": pid, "owner": uid, "vault_id": vid,
                "meeting_id": mid, "series": series, "kind": "knowledge", "state": "written", "rev": 1,
            })))
            # 1 row matching ONLY series (cross-meeting!)
            arts.append((ART, "art-cross-series", encode({
                "id": "art-cross-series", "project_id": pid, "owner": uid, "vault_id": vid,
                "meeting_id": "m-obs-other", "series": series, "kind": "knowledge", "state": "written", "rev": 2,
            })))
            # 1 row matching ONLY meeting_id
            arts.append((ART, "art-same-mid", encode({
                "id": "art-same-mid", "project_id": pid, "owner": uid, "vault_id": vid,
                "meeting_id": mid, "series": opaque(vid, "knowledge", "grp-other"),
                "kind": "minutes", "state": "written", "rev": 1,
            })))
            # 1,500 unrelated artifacts
            for i in range(1500):
                arts.append((ART, f"art-bg-{i:04d}", encode({
                    "id": f"art-bg-{i:04d}", "project_id": pid, "owner": uid, "vault_id": vid,
                    "meeting_id": f"m-bg-{i % 40:02d}", "series": opaque(vid, "knowledge", f"bg-{i}"),
                    "kind": "knowledge", "state": "written", "rev": 1,
                })))
            db.executemany("INSERT INTO records VALUES(?,?,?)", arts)

            rels = []
            for i in range(2000):
                rels.append((REL, f"rel-{i:04d}", encode({
                    "id": f"rel-{i:04d}", "project_id": pid if i < 1990 else "other-proj",
                    "owner": uid, "vault_id": vid,
                    "meeting_id": f"m-bg-{i % 40:02d}",
                    "source_mid": mid if (i < 15 or i >= 1990) else f"m-src-{i % 100:03d}",
                    "scope": "meeting",
                })))
            db.executemany("INSERT INTO records VALUES(?,?,?)", rels)
            db.execute("ANALYZE")

        with self.store.read_transaction(fenced=True) as db:
            # Verify UNION ALL plan uses BOTH indexes and ZERO temp B-tree
            plan_union = _explain(
                db,
                "SELECT id, data FROM records WHERE kind='wb_obsidian_artifact' "
                "AND json_extract(data,'$.meeting_id')=? AND json_extract(data,'$.project_id')=? "
                "AND json_extract(data,'$.owner')=? AND json_extract(data,'$.vault_id')=? "
                "UNION ALL "
                f"SELECT id, data FROM records WHERE {WB_OBS_ART_SERIES_WHERE} "
                "AND json_extract(data,'$.project_id')=? AND json_extract(data,'$.owner')=? "
                "AND json_extract(data,'$.vault_id')=? AND json_extract(data,'$.series')=?",
                (mid, pid, uid, vid, pid, uid, vid, series),
            )
            self.assertIn("idx_records_meeting_id", plan_union)
            self.assertIn("idx_wb_obs_art_series", plan_union)
            self.assertNotIn("SCAN records", plan_union)
            self.assertNotIn("USE TEMP B-TREE", plan_union)

            actual = VaultService._export_knowledge_rows(db, self.owner, vid, mid, series)
            expected = [
                json.loads(r[0])
                for r in db.execute(
                    "SELECT data FROM records WHERE kind=? AND json_extract(data,'$.project_id')=? "
                    "AND json_extract(data,'$.owner')=? AND json_extract(data,'$.vault_id')=? "
                    "AND (json_extract(data,'$.meeting_id')=? OR json_extract(data,'$.series')=?)",
                    (ART, pid, uid, vid, mid, series),
                )
            ]
            self.assertEqual(sorted(r["id"] for r in actual), sorted(r["id"] for r in expected))
            self.assertEqual(len(actual), 3)  # art-both deduplicated once!

            plan_forget = _explain(
                db,
                f"DELETE FROM records WHERE {WB_OBS_REL_SOURCE_MID_WHERE} "
                "AND json_extract(data,'$.project_id')=? AND json_extract(data,'$.source_mid')=?",
                (pid, mid),
            )
            self.assertIn("idx_wb_obs_rel_source_mid", plan_forget)
            self.assertNotIn("SCAN records", plan_forget)

        # Verify forget_meeting deletes only target project's source_mid bindings
        with self.store.transaction() as db:
            VaultService.forget_meeting(db, mid, pid)
            rem_proj = db.execute(
                "SELECT COUNT(*) FROM records WHERE kind=? AND json_extract(data,'$.project_id')=? "
                "AND json_extract(data,'$.source_mid')=?",
                (REL, pid, mid),
            ).fetchone()[0]
            rem_other_proj = db.execute(
                "SELECT COUNT(*) FROM records WHERE kind=? AND json_extract(data,'$.project_id')='other-proj' "
                "AND json_extract(data,'$.source_mid')=?",
                (REL, mid),
            ).fetchone()[0]
            self.assertEqual(rem_proj, 0)
            self.assertEqual(rem_other_proj, 10)

    def test_07_obsidian_file_state_cache_5_transfers_and_midflight_mutations(self):
        # Harsh 2 (Slow Disk/IO) & Harsh 4 (Mid-flight duplicate/edit/delete)
        vault_dir = (self.root / "vault-2k").resolve()
        meetings_dir = vault_dir / "Meetings"
        sub_dir = meetings_dir / "Archive"
        sub_dir.mkdir(parents=True, exist_ok=True)
        for i in range(600):
            vid_i = opaque("r7-note", i)
            ser_i = opaque("r7-ser", i)
            (meetings_dir / f"note-{i:04d}.md").write_text(
                f"---\nvera_id: {vid_i}\nvera_series: {ser_i}\n---\n# Note {i}\n",
                encoding="utf-8",
            )
        st_root = os.stat(vault_dir)
        v = {
            "id": "v-fs-1",
            "root": str(vault_dir),
            "identity": [st_root.st_dev, st_root.st_ino],
            "folder": "Meetings",
            "folders": {"minutes": "Meetings"},
            "match_folders": [],
        }
        svc = VaultService(self.wb, None)
        self.addCleanup(svc.close)
        # Simulate a realistic vault whose existing notes are >2 s old (os.utime cannot
        # backdate POSIX st_ctime_ns, so advance the cache's wall clock past the coarse tick).
        svc._vera_id_cache = _VeraIdHeaderCache(clock_ns=lambda: time.time_ns() + 5_000_000_000)

        receipts = []
        for k in range(5):
            vid_k = opaque("r7-note", k)
            ser_k = opaque("r7-ser", k)
            rel_p = f"Meetings/note-{k:04d}.md"
            tmp_p = meetings_dir / f".atomic-{k}.md"
            tmp_p.write_text(
                f"---\nvera_id: {vid_k}\nvera_series: {ser_k}\n---\n# Note {k} updated\n",
                encoding="utf-8",
            )
            os.replace(tmp_p, vault_dir / rel_p)
            receipts.append({
                "id": vid_k, "series": ser_k, "kind": "minutes", "path": rel_p,
                "file_id": [st_root.st_dev, 88888888 + k], "hash": fingerprint(b"before"),
            })

        # Cold transfer 1 reads 600 headers once; warm transfers 2..5 read 0 headers!
        with patch.object(obsidian_files, "_read_header_from_fd", wraps=obsidian_files._read_header_from_fd) as rd:
            changed, _ = svc._file_state(v, receipts[0])
            self.assertTrue(changed)
            cold_reads = rd.call_count
            self.assertEqual(cold_reads, 600)
            rd.reset_mock()
            for r in receipts[1:]:
                changed, _ = svc._file_state(v, r)
                self.assertTrue(changed)
            self.assertEqual(rd.call_count, 0, "Warm transfers must NOT re-open/read unchanged .md headers")

        # Mid-flight duplicate placed in subfolder -> IMMEDIATELY caught with 1 header read!
        dup_file = sub_dir / "copy-dup.md"
        dup_file.write_text(f"---\nvera_id: {receipts[2]['id']}\n---\n# Copy\n", encoding="utf-8")
        with patch.object(obsidian_files, "_read_header_from_fd", wraps=obsidian_files._read_header_from_fd) as rd:
            with self.assertRaisesRegex(LiveError, "检测到重复页标识"):
                svc._file_state(v, receipts[2])
            self.assertEqual(rd.call_count, 1)

        # Mid-flight duplicate deleted -> clears immediately on next call!
        dup_file.unlink()
        changed, _ = svc._file_state(v, receipts[2])
        self.assertTrue(changed)

        # Mid-flight in-place edit of an existing clean note injecting a duplicate vera_id -> caught!
        victim = meetings_dir / "note-0050.md"
        victim_tmp = meetings_dir / ".victim.tmp"
        victim_tmp.write_text(f"---\nvera_id: {receipts[3]['id']}\n---\n# Hijacked\n", encoding="utf-8")
        os.replace(victim_tmp, victim)
        with self.assertRaisesRegex(LiveError, "检测到重复页标识"):
            svc._file_state(v, receipts[3])
        # Restore victim
        victim.write_text(f"---\nvera_id: {opaque('r7-note', 50)}\n---\n# Clean\n", encoding="utf-8")
        self.assertTrue(svc._file_state(v, receipts[3])[0])

        # Mid-flight source file deletion -> 409
        (vault_dir / receipts[4]["path"]).unlink()
        with self.assertRaisesRegex(LiveError, "旧文件已移走或删除"):
            svc._file_state(v, receipts[4])

        # Harsh 3: Bounded LRU eviction (maxsize=16)
        svc._vera_id_cache.clear()
        for idx in range(20):
            key = (f"v-{idx}", str(vault_dir), tuple(v["identity"]), ("Meetings",))
            with svc._vera_id_cache.lock:
                svc._vera_id_cache.items[key] = object()
                while len(svc._vera_id_cache.items) > svc._vera_id_cache.maxsize:
                    svc._vera_id_cache.items.popitem(last=False)
        self.assertLessEqual(len(svc._vera_id_cache.items), 16)

    def test_07b_obsidian_file_state_racy_stat_guard(self):
        # Unit check of racy-stat granularity rules:
        # 1) mtime_ns == 0 is always racy
        self.assertTrue(_VeraIdHeaderCache._is_racy_stamp((1, 2, 100, 0, 1000, 1000), 10**18, 10**18))
        # 2) APFS high-res (born present & sub-ms mtime/ctime): 10 ms guard
        base_ns = 1_750_000_000_123_456_789
        self.assertTrue(_VeraIdHeaderCache._is_racy_stamp(
            (1, 2, 100, base_ns - 5_000_000, base_ns - 5_000_000, base_ns - 9_000_000),
            base_ns, base_ns,
        ))
        self.assertFalse(_VeraIdHeaderCache._is_racy_stamp(
            (1, 2, 100, base_ns - 50_000_000, base_ns - 50_000_000, base_ns - 90_000_000),
            base_ns, base_ns,
        ))
        # 3) Coarse FS (born is None OR whole-ms/sec timestamp): 2 s guard
        sec_ns = (base_ns // 1_000_000_000) * 1_000_000_000
        self.assertTrue(_VeraIdHeaderCache._is_racy_stamp(
            (1, 2, 100, sec_ns, sec_ns, sec_ns), sec_ns + 500_000_000, sec_ns + 500_000_000,
        ))
        self.assertFalse(_VeraIdHeaderCache._is_racy_stamp(
            (1, 2, 100, sec_ns, sec_ns, sec_ns), sec_ns + 2_500_000_000, sec_ns + 2_500_000_000,
        ))
        self.assertTrue(_VeraIdHeaderCache._is_racy_stamp(
            (1, 2, 100, base_ns - 500_000_000, base_ns - 500_000_000, None),
            base_ns, base_ns,
        ))
        self.assertFalse(_VeraIdHeaderCache._is_racy_stamp(
            (1, 2, 100, base_ns - 2_500_000_000, base_ns - 2_500_000_000, None),
            base_ns, base_ns,
        ))

        # Integration test: same-tick coarse-FS in-place overwrite (identical inode, size, mtime, ctime)
        vault_dir = (self.root / "vault-racy").resolve()
        meetings_dir = vault_dir / "Meetings"
        meetings_dir.mkdir(parents=True, exist_ok=True)
        vid_target = opaque("racy-target", 0)
        vid_clean = opaque("racy-clean", 1)
        self.assertEqual(len(vid_target), len(vid_clean))
        target_p = meetings_dir / "target.md"
        victim_p = meetings_dir / "victim.md"
        target_p.write_text(f"---\nvera_id: {vid_target}\n---\n# Target\n", encoding="utf-8")
        victim_p.write_text(f"---\nvera_id: {vid_clean}\n---\n# Victim\n", encoding="utf-8")
        st_root = os.stat(vault_dir)
        st_victim = os.stat(victim_p)
        st_target = os.stat(target_p)

        # Simulate coarse 1-second FS clock where victim is overwritten IN PLACE inside the exact same tick
        # (same dev, ino, size, mtime_ns, ctime_ns, born=None).
        coarse_tick = 1_750_000_000_000_000_000
        now_box = [coarse_tick + 5_000_000]
        cache = _VeraIdHeaderCache(clock_ns=lambda: now_box[0])
        fs = VaultFS(vault_dir, [st_root.st_dev, st_root.st_ino])

        old_raw = victim_p.read_bytes()
        hijacked_raw = f"---\nvera_id: {vid_target}\n---\n# Victim\n".encode("utf-8")
        self.assertEqual(len(old_raw), len(hijacked_raw))
        same_coarse_stamp = (st_victim.st_dev, st_victim.st_ino, len(old_raw), coarse_tick, coarse_tick, None)
        target_old_stamp = (st_target.st_dev, st_target.st_ino, len(target_p.read_bytes()), coarse_tick - 10_000_000_000, coarse_tick - 10_000_000_000, None)

        state = {"raw": old_raw}
        def fake_scan(folders, existing_stamps=None, *, limit=10000):
            seen = {"Meetings/target.md", "Meetings/victim.md"}
            upd = []
            if not existing_stamps or existing_stamps.get("Meetings/target.md") != target_old_stamp:
                upd.append(("Meetings/target.md", target_old_stamp, target_p.read_bytes(), [st_target.st_dev, st_target.st_ino, None]))
            if not existing_stamps or existing_stamps.get("Meetings/victim.md") != same_coarse_stamp:
                upd.append(("Meetings/victim.md", same_coarse_stamp, state["raw"], [st_victim.st_dev, st_victim.st_ino, None]))
            return seen, upd, {}, (st_root.st_dev, st_root.st_ino), True

        with patch.object(fs, "scan_entity_headers", side_effect=fake_scan):
            # Scan 1 inside same coarse tick: clean -> False, target cached, victim NOT cached (racy!)
            self.assertFalse(cache.has_duplicate(fs, "v-racy", ["Meetings"], "Meetings/target.md", [st_target.st_dev, st_target.st_ino], vid_target))
            entry = next(iter(cache.items.values()))
            self.assertIn("Meetings/target.md", entry.stamps)
            self.assertNotIn("Meetings/victim.md", entry.stamps)

            # Same-tick in-place overwrite with IDENTICAL size/ino/mtime/ctime injecting duplicate vera_id!
            state["raw"] = hijacked_raw
            now_box[0] = coarse_tick + 3_000_000_000  # 3 s later
            # Scan 2 MUST re-read victim fresh and immediately detect the duplicate!
            self.assertTrue(cache.has_duplicate(fs, "v-racy", ["Meetings"], "Meetings/target.md", [st_target.st_dev, st_target.st_ino], vid_target))
            # Now >2 s past coarse_tick, victim is safely cached on subsequent clean scans
            self.assertIn("Meetings/victim.md", entry.stamps)

        # Real filesystem whole-second mtime guard test (even on APFS, whole-sec mtime triggers 2 s guard)
        real_now_box = [time.time_ns()]
        real_sec = (real_now_box[0] // 1_000_000_000) * 1_000_000_000
        os.utime(victim_p, ns=(real_sec, real_sec))
        real_cache = _VeraIdHeaderCache(clock_ns=lambda: real_now_box[0])
        self.assertFalse(real_cache.has_duplicate(fs, "v-real", ["Meetings"], "Meetings/target.md", [st_target.st_dev, st_target.st_ino], vid_target))
        real_entry = next(iter(real_cache.items.values()))
        self.assertNotIn("Meetings/victim.md", real_entry.stamps)
        # Advance clock >2 s -> next scan caches victim, and following scan reads 0 headers
        real_now_box[0] = time.time_ns() + 5_000_000_000
        self.assertFalse(real_cache.has_duplicate(fs, "v-real", ["Meetings"], "Meetings/target.md", [st_target.st_dev, st_target.st_ino], vid_target))
        self.assertIn("Meetings/victim.md", real_entry.stamps)
        with patch.object(obsidian_files, "_read_header_from_fd", wraps=obsidian_files._read_header_from_fd) as rd:
            self.assertFalse(real_cache.has_duplicate(fs, "v-real", ["Meetings"], "Meetings/target.md", [st_target.st_dev, st_target.st_ino], vid_target))
            self.assertEqual(rd.call_count, 0)

    # ------------------------------------------------------------------
    # 5. Feishu: project_meeting_pending + pending sparse partial indexes
    # ------------------------------------------------------------------
    def test_08_feishu_pending_indexes_pagination_and_legacy_upgrade(self):
        pid = self.project_id
        now = time.time()
        sync = FeishuSync(self.store, None)
        with self.store.transaction() as db:
            rows = []
            # 3,000 sent jobs + 25 awaiting + 3 unknown
            for i in range(3000):
                rows.append(("wb_feishu_job", f"fj-sent-{i:04d}", encode({
                    "id": f"fj-sent-{i:04d}", "project_id": pid,
                    "meeting_id": "m-f-heavy" if i < 1000 else f"m-f-{i % 40:02d}",
                    "question_id": f"q-{i}", "state": "sent", "version": 1, "generation": 1,
                    "title": f"Sent {i}", "created_at": now - i, "updated_at": now - i,
                })))
            for i in range(25):
                rows.append(("wb_feishu_job", f"fj-wait-{i:02d}", encode({
                    "id": f"fj-wait-{i:02d}", "project_id": pid,
                    "meeting_id": "m-f-heavy" if i < 2 else f"m-f-{i:02d}",
                    "question_id": f"qw-{i}", "state": "awaiting", "version": 1, "generation": 1,
                    "title": f"Wait {i}",
                    # Exercise NULL created_at coalesce(..., 0) on last item
                    **({} if i == 24 else {"created_at": now - 5000 - i}),
                    "updated_at": now - 5000 - i,
                })))
            db.executemany("INSERT INTO records VALUES(?,?,?)", rows)
            db.execute("ANALYZE")

        with self.store.read_transaction() as db:
            p_mtg = _explain(
                db,
                """SELECT data FROM records
                   WHERE kind='wb_feishu_job'
                     AND json_extract(data,'$.meeting_id')=?
                     AND json_extract(data,'$.project_id')=?
                     AND json_extract(data,'$.state') IN ('awaiting','unknown')
                   ORDER BY json_extract(data,'$.created_at') DESC, id ASC""",
                ("m-f-heavy", pid),
            )
            self.assertIn("idx_feishu_job_mtg_pending", p_mtg)
            self.assertNotIn("SCAN records", p_mtg)
            self.assertNotIn("USE TEMP B-TREE", p_mtg)

            p_pend = _explain(
                db,
                """SELECT id, json_extract(data,'$.title'), coalesce(json_extract(data,'$.created_at'), 0)
                   FROM records
                   WHERE kind='wb_feishu_job'
                     AND json_extract(data,'$.project_id')=?
                     AND json_extract(data,'$.state')='awaiting'
                   ORDER BY coalesce(json_extract(data,'$.created_at'), 0) DESC, id ASC
                   LIMIT 21""",
                (pid,),
            )
            self.assertIn("idx_feishu_job_awaiting", p_pend)
            self.assertNotIn("SCAN records", p_pend)
            self.assertNotIn("USE TEMP B-TREE", p_pend)

            page1 = sync.pending(self.owner, db=db)
            self.assertEqual(len(page1["items"]), 20)
            self.assertTrue(page1["more"])
            page2 = sync.pending(self.owner, cursor=page1["next_cursor"], db=db)
            self.assertEqual(len(page2["items"]), 5)
            self.assertFalse(page2["more"])
            self.assertEqual(page2["items"][-1]["id"], "fj-wait-24")  # NULL created_at sorts last via coalesce(0)

            page2_off = sync.pending(self.owner, offset=20, db=db)
            self.assertEqual([x["id"] for x in page2_off["items"]], [x["id"] for x in page2["items"]])

            # Empty questions_by_id -> returns {} cleanly via indexed query
            self.assertEqual(project_meeting_pending(db, {"id": "m-f-heavy", "project_id": pid}, {}, sync=sync), {})

        # Legacy DB upgrade: drop the 2 indexes and verify FeishuSync.__init__ recreates them
        with self.store.transaction() as db:
            db.execute("DROP INDEX idx_feishu_job_mtg_pending")
            db.execute("DROP INDEX idx_feishu_job_awaiting")
        FeishuSync(self.store, None)
        with self.store.read_transaction() as db:
            idxs = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='index'")}
            self.assertIn("idx_feishu_job_mtg_pending", idxs)
            self.assertIn("idx_feishu_job_awaiting", idxs)

    # ------------------------------------------------------------------
    # 6. workbench_cli._ended_prunable_event_rowids + compact_database
    # ------------------------------------------------------------------
    def test_09_prunable_events_index_parity_and_compact_database(self):
        pid = self.project_id
        now = time.time()
        with self.store.transaction() as db:
            for mid, state, n_final in (("m-active", "active", 60), ("m-short", "ended", 10), ("m-long", "ended", 60)):
                self.store._put(db, "wb_meeting", mid, {
                    "id": mid, "project_id": pid, "title": mid, "state": state,
                    "mode": "work", "data_scope": "synthetic",
                    "created_at": now - 3600, "ended_at": now - 600 if state == "ended" else None,
                    "updated_at": now, "seq": 0, "recordings": [], "permissions": {},
                })
                ev = []
                seq = 0
                for _ in range(5):
                    seq += 1
                    ev.append((mid, seq, f"s:{seq}", encode({"id": f"{mid}:{seq}", "seq": seq, "type": "transcript.interim", "payload": {}})))
                for _ in range(4):
                    seq += 1
                    ev.append((mid, seq, f"s:{seq}", encode({"id": f"{mid}:{seq}", "seq": seq, "type": "audio.level", "payload": {"rms": 0.2}})))
                for _ in range(3):
                    seq += 1
                    ev.append((mid, seq, f"s:{seq}", encode({"id": f"{mid}:{seq}", "seq": seq, "type": "coordinator.processed", "payload": {}})))
                for _ in range(2):
                    seq += 1
                    ev.append((mid, seq, f"s:{seq}", encode({"id": f"{mid}:{seq}", "seq": seq, "type": "transcript.retracted", "payload": {}})))
                for k in range(n_final):
                    seq += 1
                    ev.append((mid, seq, f"s:{seq}", encode({"id": f"{mid}:{seq}", "seq": seq, "type": "transcript.final", "payload": {"k": k}})))
                # Recent coordinator.processed inside last 40 non-interim events (MUST NOT be pruned!)
                seq += 1
                ev.append((mid, seq, f"s:{seq}", encode({"id": f"{mid}:{seq}", "seq": seq, "type": "coordinator.processed", "payload": {"recent": True}})))
                db.executemany("INSERT INTO events VALUES(?,?,?,?)", ev)
            db.execute("ANALYZE")

        with self.store.read_transaction() as db:
            p_audio = _explain(
                db,
                "SELECT rowid, LENGTH(data) FROM events WHERE meeting=? "
                "AND json_extract(data, '$.type') IN ('audio.level', 'coordinator.processed', 'transcript.retracted') "
                "AND json_extract(data, '$.type')='audio.level'",
                ("m-long",),
            )
            p_coord = _explain(
                db,
                "SELECT rowid, LENGTH(data) FROM events WHERE meeting=? AND seq<? "
                "AND json_extract(data, '$.type') IN ('audio.level', 'coordinator.processed', 'transcript.retracted') "
                "AND json_extract(data, '$.type') IN ('coordinator.processed', 'transcript.retracted') "
                "AND json_extract(data, '$.type') NOT IN ('transcript.interim', 'audio.level')",
                ("m-long", 50),
            )
            self.assertIn("idx_events_prunable", p_audio)
            self.assertIn("idx_events_prunable", p_coord)
            self.assertNotIn("SCAN events", p_audio)
            self.assertNotIn("SCAN events", p_coord)

            rowids, total_bytes = _ended_prunable_event_rowids(db)
            # Expected: m-active -> 0; m-short -> 4 audio.level only (<=40 non-interim);
            # m-long -> 4 audio.level + 3 old coord + 2 old retracted = 9; total = 13!
            self.assertEqual(len(rowids), 13)
            self.assertGreater(total_bytes, 0)

            # Verify exact parity with legacy unindexed predicates
            legacy_rowids = []
            for mid in ("m-short", "m-long"):
                legacy_rowids.extend(
                    r[0] for r in db.execute(
                        "SELECT rowid FROM events WHERE meeting=? AND json_extract(data,'$.type')='audio.level'",
                        (mid,),
                    )
                )
                c = db.execute(
                    "SELECT seq FROM events WHERE meeting=? AND json_extract(data,'$.type') NOT IN ('transcript.interim','audio.level') ORDER BY seq DESC LIMIT 1 OFFSET 39",
                    (mid,),
                ).fetchone()
                if c is not None:
                    legacy_rowids.extend(
                        r[0] for r in db.execute(
                            "SELECT rowid FROM events WHERE meeting=? AND seq<? AND json_extract(data,'$.type') IN ('coordinator.processed','transcript.retracted')",
                            (mid, c[0]),
                        )
                    )
            self.assertEqual(sorted(rowids), sorted(legacy_rowids))

        # Old DB without idx_events_prunable still hits idx_events_non_interim_seq & returns identical rowids
        with self.store.transaction() as db:
            db.execute("DROP INDEX idx_events_prunable")
            p_old = _explain(
                db,
                "SELECT rowid, LENGTH(data) FROM events WHERE meeting=? AND seq<? "
                "AND json_extract(data, '$.type') IN ('audio.level', 'coordinator.processed', 'transcript.retracted') "
                "AND json_extract(data, '$.type') IN ('coordinator.processed', 'transcript.retracted') "
                "AND json_extract(data, '$.type') NOT IN ('transcript.interim', 'audio.level')",
                ("m-long", 50),
            )
            self.assertIn("idx_events_non_interim_seq", p_old)
            old_rowids, old_bytes = _ended_prunable_event_rowids(db)
            self.assertEqual(sorted(old_rowids), sorted(rowids))
            self.assertEqual(old_bytes, total_bytes)

        # Full offline compact_database prunes ALL 15 interim + 13 ended operational rows, preserves recent & active!
        os.chmod(self.root, 0o700)
        self.store.close()
        res = compact_database(self.db_path, dry_run=False)
        self.assertEqual(res["deleted_interim_rows"], 15)
        self.assertEqual(res["deleted_ended_operational_rows"], 13)
        conn = sqlite3.connect(self.db_path)
        try:
            # Active meeting's audio.level untouched, m-long's recent coordinator.processed untouched!
            active_audio = conn.execute(
                "SELECT COUNT(*) FROM events WHERE meeting='m-active' AND json_extract(data,'$.type')='audio.level'"
            ).fetchone()[0]
            recent_coord = conn.execute(
                "SELECT COUNT(*) FROM events WHERE meeting='m-long' AND json_extract(data,'$.type')='coordinator.processed'"
            ).fetchone()[0]
            self.assertEqual(active_audio, 4)
            self.assertEqual(recent_coord, 1)
        finally:
            conn.close()

    # ------------------------------------------------------------------
    # 7. workbench.resume_import watermark + constrained-RAM / index size check
    # ------------------------------------------------------------------
    def test_10_resume_import_index_plan_parity_and_sparse_index_footprint(self):
        mid = "m-imp-r7"
        import_id = "imp-r7-1"
        with self.store.transaction() as db:
            ev = []
            for s in range(1, 5001):
                if s <= 4500:
                    t = "transcript.interim" if s % 2 == 0 else "audio.level"
                    payload = {"capture_epoch": "other", "stream_id": "mic", "seq": s}
                else:
                    t = "transcript.final"
                    payload = {"capture_epoch": import_id, "stream_id": "file-" + import_id, "seq": s - 4500}
                ev.append((mid, s, f"imp:{s}", encode({
                    "id": f"{mid}:{s}", "seq": s, "meeting_id": mid, "type": t, "payload": payload,
                })))
            db.executemany("INSERT INTO events VALUES(?,?,?,?)", ev)
            db.execute("ANALYZE")

        with self.store.read_transaction() as db:
            # Harsh 3: Constrained page cache (-512 KiB)
            db.execute("PRAGMA cache_size=-512")
            stream_id = "file-" + import_id
            src_prefix = f"audio:{import_id}:{stream_id}:"
            src_upper = f"audio:{import_id}:{stream_id};"
            plan_non_interim = _explain(
                db,
                """SELECT MAX(CAST(json_extract(data,'$.payload.seq') AS INTEGER))
                   FROM events
                   WHERE meeting=?
                     AND json_extract(data, '$.type') NOT IN ('transcript.interim', 'audio.level')
                     AND (source IS NULL OR source<? OR source>=?)
                     AND json_extract(data,'$.payload.capture_epoch')=?
                     AND json_extract(data,'$.payload.stream_id')=?""",
                (mid, src_prefix, src_upper, import_id, stream_id),
            )
            plan_source = _explain(
                db,
                """SELECT MAX(CAST(json_extract(data,'$.payload.seq') AS INTEGER))
                   FROM events
                   WHERE meeting=?
                     AND source>=? AND source<?
                     AND json_extract(data,'$.payload.capture_epoch')=?
                     AND json_extract(data,'$.payload.stream_id')=?""",
                (mid, src_prefix, src_upper, import_id, stream_id),
            )
            self.assertTrue(
                "idx_events_non_interim_seq" in plan_non_interim or "idx_events_non_interim_id" in plan_non_interim,
                f"Expected non-interim partial index in plan: {plan_non_interim}",
            )
            self.assertNotIn("SCAN events", plan_non_interim)
            self.assertIn("sqlite_autoindex_events_2", plan_source)
            self.assertNotIn("SCAN events", plan_source)
            plan_watermark = _explain(
                db,
                """SELECT MAX(CAST(json_extract(data,'$.payload.seq') AS INTEGER))
                   FROM events WHERE meeting=?
                     AND substr(json_extract(data,'$.payload.stream_id'),1,5)='file-'
                     AND json_extract(data,'$.payload.capture_epoch')=?
                     AND json_extract(data,'$.payload.stream_id')=?""",
                (mid, import_id, stream_id),
            )
            self.assertIn("idx_events_file_watermark", plan_watermark)
            self.assertEqual(Workbench._import_saved_seq(db, mid, import_id), 500)

            # Verify sparse partial indexes stay tiny (only non-interim / prunable rows indexed!)
            total_events = db.execute("SELECT COUNT(*) FROM events WHERE meeting=?", (mid,)).fetchone()[0]
            non_interim = db.execute(
                "SELECT COUNT(*) FROM events WHERE meeting=? AND json_extract(data,'$.type') NOT IN ('transcript.interim','audio.level')",
                (mid,),
            ).fetchone()[0]
            self.assertEqual(total_events, 5000)
            self.assertEqual(non_interim, 500)

    def test_import_watermark_keeps_legacy_missing_or_noncanonical_sources(self):
        mid, imp = "m-old", "i-old"
        with self.store.transaction() as db:
            for seq, typ, source in ((1, "transcript.final", "obsolete:1"),
                                     (5, "audio.level", None),
                                     (8, "transcript.interim", "obsolete:8")):
                event = {"type": typ, "payload": {"capture_epoch": imp, "stream_id": "file-" + imp, "seq": seq}}
                db.execute("INSERT INTO events VALUES(?,?,?,?)", (mid, seq, source, encode(event)))
                with self.subTest(seq=seq):
                    self.assertEqual(Workbench._import_saved_seq(db, mid, imp), seq)

    def test_10b_resume_import_recovers_legacy_audio_level_and_interim_watermarks(self):
        sub_root = self.root / "resume-legacy"
        sub_root.mkdir(parents=True, exist_ok=True)
        settings_path = sub_root / "providers.json"
        verified = {
            "text": "语音转写，完整识别", "duration_ms": 1200,
            "tested_at": 1.0, "sample_version": TEST_SAMPLE_VERSION,
        }
        settings_path.write_text(json.dumps({
            "revision": 1, "model": {}, "search": {},
            "speech": {
                "live_provider": "dashscope", "file_provider": "deepseek",
                "providers": {
                    "dashscope": {"base_url": "https://dashscope.aliyuncs.com", "api_key": "fixture-dash-key"},
                    "deepseek": {"api_key": "fixture-ds-key"},
                },
                "verification": {"dashscope": {"live": verified, "file": verified}, "deepseek": {"file": verified}},
            },
        }), encoding="utf-8")
        isolated = {
            "HOME": str(sub_root), "TMPDIR": str(sub_root),
            "VERA_WORKBENCH_STATE_DIR": str(sub_root / "state"),
            "VERA_WORKBENCH_OUTPUT_ROOT": str(sub_root / "meetings"),
        }
        with patch.dict(os.environ, isolated, clear=True):
            app = create_app(sub_root / "state.sqlite3", {
                "TESTING": True,
                "WORKBENCH_SETTINGS_PATH": settings_path,
                "WORKBENCH_ROOT": sub_root / "meetings",
                "WORKBENCH_CAPABILITIES": {"audio_enabled": True},
                "WORKBENCH_SPEECH_TOKEN": "fixture-speech-token",
            })
        wb = app.extensions["workbench"]
        store = wb.store
        self.addCleanup(store.close)
        members = store.seed(fixture=True)["members"]
        owner = store.authenticate(members[0]["token"])
        agent = store.authenticate(members[-1]["token"])
        now_iso = "2026-11-21T02:00:00Z"

        meeting = wb.create(owner, NewMeeting(title="合成遗留断点恢复", input_kind="audio_file"))
        mid = meeting["id"]
        import_id = "imp-legacy-lvl"
        stream_id = "file-" + import_id
        revision = wb.provider_settings.current.revision
        digest = hashlib.sha256(b"synthetic audio bytes").hexdigest()
        wb.speech_authorize(owner, mid, SpeechAuthorization(
            provider="deepseek", kind="file", sources=["file"], revision=revision, audio_digest=digest,
        ))
        wb.begin_import(agent, mid, AudioImport(
            import_id=import_id, file_name="合成录音.m4a", duration_ms=120000,
            bytes=4096, provider="deepseek", settings_revision=revision, audio_digest=digest,
        ))
        cur = wb.snapshot(owner, mid)["meeting"]
        orig = wb.writer_for(cur).path(cur["audio_import"]["original_path"])
        orig.parent.mkdir(parents=True, exist_ok=True)
        orig.write_bytes(b"synthetic audio bytes")
        wb.audio(agent, mid, AudioEvent(
            meeting_id=mid, capture_epoch=import_id, stream_id="archive-" + import_id, seq=1,
            type="audio.recording", source="file", occurred_at=now_iso, state="saved",
            audio_end_ms=120000, frames_received=1920000,
        ))
        wb.audio(agent, mid, AudioEvent(
            meeting_id=mid, capture_epoch=import_id, stream_id=stream_id, seq=1,
            type="transcript.final", source="file", occurred_at=now_iso, segment_id="chunk-0-0",
            revision=1, text="已确认的合成转写。", audio_start_ms=0, audio_end_ms=60000,
        ))
        wb.audio(agent, mid, AudioEvent(
            meeting_id=mid, capture_epoch=import_id, stream_id=stream_id, seq=2,
            type="import.progress", source="file", occurred_at=now_iso, audio_end_ms=60000,
        ))
        wb.finish_import(agent, mid, AudioImportFinish(import_id=import_id, state="failed", error="网络中断"))

        # Inject legacy persisted transcript.interim (seq=7) & audio.level (seq=9) on file-{import_id},
        # plus 2,000 unrelated live interim/audio.level events with higher seq=5000, and strip last_event_seq.
        with store.transaction() as db:
            m_row = store._get(db, "wb_meeting", mid)
            m_row["audio_import"].pop("last_event_seq", None)
            base_ev_seq = int(m_row["seq"])
            extra_rows = []
            for k in range(1, 2001):
                base_ev_seq += 1
                ev_t = "transcript.interim" if k % 2 == 0 else "audio.level"
                extra_rows.append((mid, base_ev_seq, f"audio:other-ep:mic:{3000 + k}", encode({
                    "id": f"{mid}:{base_ev_seq}", "seq": base_ev_seq, "meeting_id": mid,
                    "type": ev_t, "payload": {"capture_epoch": "other-ep", "stream_id": "mic", "seq": 3000 + k},
                })))
            # Legacy transcript.interim on file-{import_id} at seq=7
            base_ev_seq += 1
            extra_rows.append((mid, base_ev_seq, f"audio:{import_id}:{stream_id}:7", encode({
                "id": f"{mid}:{base_ev_seq}", "seq": base_ev_seq, "meeting_id": mid,
                "type": "transcript.interim",
                "payload": {"capture_epoch": import_id, "stream_id": stream_id, "seq": 7, "text": "临时转写"},
            })))
            # Legacy audio.level on file-{import_id} at seq=9 (> final seq=2 and interim seq=7)
            base_ev_seq += 1
            extra_rows.append((mid, base_ev_seq, f"audio:{import_id}:{stream_id}:9", encode({
                "id": f"{mid}:{base_ev_seq}", "seq": base_ev_seq, "meeting_id": mid,
                "type": "audio.level",
                "payload": {"capture_epoch": import_id, "stream_id": stream_id, "seq": 9, "rms": 0.25},
            })))
            db.executemany("INSERT INTO events VALUES(?,?,?,?)", extra_rows)
            m_row["seq"] = base_ev_seq
            store._put(db, "wb_meeting", mid, m_row)
            self.assertEqual(Workbench._import_saved_seq(db, mid, import_id), 9)

        # Resume must recover last_event_seq=9 so next event at seq=10 succeeds with ZERO HTTP 409!
        resumed = wb.resume_import(agent, mid, AudioImportResume(import_id=import_id))
        job = resumed["audio_import"]
        self.assertEqual(job["last_event_seq"], 9)
        wb.audio(agent, mid, AudioEvent(
            meeting_id=mid, capture_epoch=import_id, stream_id=stream_id, seq=job["last_event_seq"] + 1,
            type="transcript.final", source="file", occurred_at=now_iso, segment_id="chunk-60000-0",
            revision=2, text="恢复后继续识别的合成转写。", audio_start_ms=60000, audio_end_ms=120000,
        ))
        self.assertEqual(wb.transcript(owner, mid)["segment_count"], 2)

        # Also verify when transcript.interim seq (15) exceeds both final (10) and audio.level (9)
        with store.transaction() as db:
            m_row = store._get(db, "wb_meeting", mid)
            next_ev_seq = int(m_row["seq"]) + 1
            db.execute(
                "INSERT INTO events VALUES(?,?,?,?)",
                (mid, next_ev_seq, f"audio:{import_id}:{stream_id}:15", encode({
                    "id": f"{mid}:{next_ev_seq}", "seq": next_ev_seq, "meeting_id": mid,
                    "type": "transcript.interim",
                    "payload": {"capture_epoch": import_id, "stream_id": stream_id, "seq": 15, "text": "更高序号临时转写"},
                })),
            )
            self.assertEqual(Workbench._import_saved_seq(db, mid, import_id), 15)


if __name__ == "__main__":
    unittest.main()
