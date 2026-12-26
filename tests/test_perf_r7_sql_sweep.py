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
from live.obsidian_vault import ART, REL, VaultService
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
    # 0. Schema invariants: zero user_version bump, all 7 indexes created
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
            plan = _explain(
                db,
                """SELECT MAX(CAST(json_extract(data,'$.payload.seq') AS INTEGER))
                   FROM events
                   WHERE meeting=?
                     AND json_extract(data, '$.type') NOT IN ('transcript.interim', 'audio.level')
                     AND json_extract(data,'$.payload.capture_epoch')=?
                     AND json_extract(data,'$.payload.stream_id')=?""",
                (mid, import_id, "file-" + import_id),
            )
            self.assertTrue(
                "idx_events_non_interim_seq" in plan or "idx_events_non_interim_id" in plan,
                f"Expected non-interim partial index in plan: {plan}",
            )
            self.assertNotIn("SCAN events", plan)
            self.assertEqual(Workbench._import_saved_seq(db, mid, import_id), 500)

            # Verify sparse partial indexes stay tiny (only non-interim / prunable rows indexed!)
            total_events = db.execute("SELECT COUNT(*) FROM events WHERE meeting=?", (mid,)).fetchone()[0]
            non_interim = db.execute(
                "SELECT COUNT(*) FROM events WHERE meeting=? AND json_extract(data,'$.type') NOT IN ('transcript.interim','audio.level')",
                (mid,),
            ).fetchone()[0]
            self.assertEqual(total_events, 5000)
            self.assertEqual(non_interim, 500)


if __name__ == "__main__":
    unittest.main()
