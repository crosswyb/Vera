"""50WH (50x Win Hunt) R5-B regressions & 4 harsh-condition tests.

Covers:
1. SpeakerLocalService.needs_replay_in covering index + content-addressed replay cache parity.
2. Workbench._refresh_transcript_dependents lazy reverse index parity & invalidation.
3. Single INSERT INTO events (eliminating redundant UPDATE events SET data=?) on transcript.final.
4. SpeakerLocalService._meeting_view_cache same-scope eviction + max_bytes bound +
   _sample_cohort_cache weakref/monotonic-token connection GC fix.
5. LoopbackWSGIServer HTTP/1.1 keep-alive, TCP_NODELAY, framing safety, bounded pool, and clean shutdown.
"""

from __future__ import annotations

import gc
import json
import logging
import shutil
import socket
import sqlite3
import tempfile
import threading
import time
import unittest
import weakref
from pathlib import Path
from unittest.mock import patch

import requests

from live.speaker_local import (
    DEFAULT_MODEL_GENERATION,
    LIVE_SEG_KIND,
    MEETING_KIND,
    PROFILE_KIND,
    SAMPLE_KIND,
    SCHEMA_VERSION,
    SETTINGS_KIND,
    SpeakerLocalService,
)
from live.store import LiveStore
from live.workbench import Workbench
from live.workbench_cli import make_loopback_server
from live.workbench_contracts import AudioEvent


def _make_meeting_doc(mid: str, proj: str, out_dir: Path, *, seq: int = 0) -> dict:
    now = time.time()
    return {
        "id": mid,
        "project_id": proj,
        "title": f"合成测试会议-{mid}",
        "data_scope": "synthetic",
        "input_kind": "live",
        "state": "active",
        "mode": "real",
        "generation": 1,
        "seq": seq,
        "semantic_seq": seq,
        "coordinator_cursor": 0,
        "coordinator_state": "idle",
        "research_paused": False,
        "ended_at": None,
        "directory": mid,
        "output_root": str(out_dir),
        "capture_epochs": {
            "ep1": {"epoch": "ep1", "sources": ["microphone", "system"], "gaps": [], "state": "recording"}
        },
        "recordings": [],
        "permissions": {"model": False, "search": False, "auto_search": False},
        "base_files": {},
        "created_at": now,
        "updated_at": now,
    }


def _make_speaker_meeting_state(
    mid: str,
    proj: str,
    owner_id: str,
    *,
    n_segs: int = 0,
    active_session: dict | None = None,
    enabled: bool = True,
) -> dict:
    segs = {
        f"ep1:mic:old-{i:04d}": {
            "quality": "speech",
            "group": f"G{i % 8}",
            "voiced_ms": 2200,
            "basis": ["ep1", "microphone", i * 4000, i * 4000 + 3200],
            "acoustic_revision": 1,
            "analysis_gen": 1,
            "audio_start_ms": i * 4000,
            "audio_end_ms": i * 4000 + 3200,
            "source": "microphone",
            "epoch": "ep1",
        }
        for i in range(n_segs)
    }
    return {
        "project_id": proj,
        "owner_id": owner_id,
        "meeting_id": mid,
        "schema_version": SCHEMA_VERSION,
        "enabled": enabled,
        "match_enabled": True,
        "version": 1,
        "consent_gen": 1,
        "live_gen": 1,
        "analysis_gen": 1,
        "match_gen": 1,
        "analysis_job": {"state": "completed"},
        "active_live_session": active_session,
        "segments": segs,
        "confirmed_segments": {},
        "segment_overrides": {},
        "group_labels": {},
        "group_suggestions": {},
        "legacy_groups": {},
        "legacy_review_segments": {},
        "legacy_review_groups": {},
        "rejection_records": [],
        "capture_grants": {},
        "undo_meta": {"count": 0, "top_gens": None},
    }


class Test50WHR5WriteLockSpeakerMem(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="test_50wh_r5b_")).resolve()
        self.db_path = self.tmp / "wb.sqlite3"
        self.out_dir = (self.tmp / "out").resolve()
        self.out_dir.mkdir(parents=True, exist_ok=True)
        self.store = LiveStore(self.db_path)
        seed = self.store.seed(title="50WH-R5-B 合成验证", synthetic=True)
        self.owner = next(m for m in seed["members"] if m["role"] == "owner")
        self.agent = next(m for m in seed["members"] if m["role"] == "agent")
        self.proj_id = self.owner["project_id"]
        self.wb = Workbench(self.store, self.out_dir)
        self.sl = SpeakerLocalService(self.wb)
        self.wb.speaker_local = self.sl

    def tearDown(self):
        self.store.close()
        shutil.rmtree(self.tmp, ignore_errors=True)

    # ------------------------------------------------------------------
    # 1. needs_replay_in: 1 MB speaker record + external process + rollback
    # ------------------------------------------------------------------
    def test_needs_replay_in_fastpath_parity_external_write_and_rollback(self):
        mid = "m-replay-1mb"
        with self.store.transaction() as db:
            self.store._put(db, SETTINGS_KIND, "default", {
                "enabled": True,
                "auto_enable_new_meetings": True,
                "live_suggestions_enabled": True,
                "version": 1,
                "match_auth_generation": 1,
                "global_consent_gen": 1,
            })
            self.store._put(db, "wb_meeting", mid, _make_meeting_doc(mid, self.proj_id, self.out_dir))
            self.store._put(
                db,
                MEETING_KIND,
                mid,
                _make_speaker_meeting_state(mid, self.proj_id, self.owner["id"], n_segs=4200, active_session=None),
            )
            raw_bytes = db.execute(
                "SELECT LENGTH(data) FROM records WHERE kind=? AND id=?", (MEETING_KIND, mid)
            ).fetchone()[0]
            self.assertGreater(raw_bytes, 900_000)

        with self.store.read_transaction() as db:
            m_row = self.store._get(db, "wb_meeting", mid)

        seg_known = {
            "id": "ep1:mic:old-0010",
            "segment_id": "ep1:mic:old-0010",
            "meeting_id": mid,
            "type": "transcript.final",
            "capture_epoch": "ep1",
            "source": "microphone",
            "audio_start_ms": 40_000,
            "audio_end_ms": 43_200,
            "acoustic_revision": 1,
        }
        seg_new = {
            "id": "ep1:mic:new-0001",
            "segment_id": "ep1:mic:new-0001",
            "meeting_id": mid,
            "type": "transcript.final",
            "capture_epoch": "ep1",
            "source": "microphone",
            "audio_start_ms": 2000,
            "audio_end_ms": 5000,
            "acoustic_revision": 1,
        }

        # 1a) Idle (active_live_session=None): covering index short-circuits WITHOUT calling json.loads!
        with self.store.transaction() as db:
            with patch("live.speaker_local.json.loads", side_effect=AssertionError("must not json.loads idle 1MB row")):
                self.assertFalse(self.sl.needs_replay_in(db, m_row, seg_known))
                self.assertFalse(self.sl.needs_replay_in(db, m_row, seg_new))

        # 1b) External process activates active_live_session -> MUST be seen immediately!
        ext = sqlite3.connect(str(self.db_path))
        try:
            ms = json.loads(
                ext.execute("SELECT data FROM records WHERE kind=? AND id=?", (MEETING_KIND, mid)).fetchone()[0]
            )
            ms["active_live_session"] = {
                "session_id": "ls_1_ext",
                "capture_epoch": "ep1",
                "live_gen": 1,
                "global_consent_gen": 1,
                "consent_gen": 1,
                "sources": ["microphone"],
                "authorized_start_frames": {"microphone": 16_000},  # 1000 ms floor
            }
            ext.execute(
                "UPDATE records SET data=? WHERE kind=? AND id=?",
                (json.dumps(ms, ensure_ascii=False, separators=(",", ":")), MEETING_KIND, mid),
            )
            ext.commit()
        finally:
            ext.close()

        with self.store.transaction() as db:
            # First call populates content-addressed cache; seg_known matches stamp -> False, seg_new misses -> True
            self.assertFalse(self.sl.needs_replay_in(db, m_row, seg_known))
            self.assertTrue(self.sl.needs_replay_in(db, m_row, seg_new))

            # Second calls hit _replay_state_cache -> ZERO json.loads on 1MB MEETING_KIND!
            orig_loads = json.loads
            loaded_lens = []

            def _spy_loads(s, *a, **kw):
                loaded_lens.append(len(s))
                return orig_loads(s, *a, **kw)

            with patch("live.speaker_local.json.loads", side_effect=_spy_loads):
                self.assertFalse(self.sl.needs_replay_in(db, m_row, seg_known))
                # Changed acoustic_revision -> True
                self.assertTrue(self.sl.needs_replay_in(db, m_row, {**seg_known, "acoustic_revision": 2}))
                # Below authorized_start_frames floor (500ms * 16 = 8000 < 16000) -> False
                self.assertFalse(
                    self.sl.needs_replay_in(db, m_row, {**seg_new, "audio_start_ms": 500, "audio_end_ms": 1500})
                )
            self.assertTrue(all(n < 10_000 for n in loaded_lens), f"unexpected 1MB parse: {loaded_lens}")

            # LIVE_SEG_KIND overlay satisfies seg_new -> False
            self.store._put(db, LIVE_SEG_KIND, f"{mid}:{seg_new['segment_id']}", {
                "meeting_id": mid,
                "segment_id": seg_new["segment_id"],
                "info": {
                    "basis": ["ep1", "microphone", 2000, 5000],
                    "acoustic_revision": 1,
                    "quality": "speech",
                    "group": "L1_m_1",
                },
            })
            self.assertFalse(self.sl.needs_replay_in(db, m_row, seg_new))
            self.assertTrue(self.sl.needs_replay_in(db, m_row, {**seg_new, "acoustic_revision": 2}))

        # 1c) Rolled-back mutation to MEETING_KIND must never poison _replay_state_cache!
        with self.assertRaisesRegex(RuntimeError, "force_rollback"):
            with self.store.transaction() as db:
                ms = self.store._get(db, MEETING_KIND, mid)
                ms["active_live_session"]["drain_until"] = time.time() + 10.0
                self.store._put(db, MEETING_KIND, mid, ms)
                # Inside uncommitted tx, sees drain_until -> False
                self.assertFalse(self.sl.needs_replay_in(db, m_row, {**seg_known, "acoustic_revision": 2}))
                raise RuntimeError("force_rollback")
        # After rollback, drain_until is gone -> True again!
        with self.store.transaction() as db:
            self.assertTrue(self.sl.needs_replay_in(db, m_row, {**seg_known, "acoustic_revision": 2}))

        # 1d) External process revokes active_live_session -> immediately False & cache evicted!
        ext = sqlite3.connect(str(self.db_path))
        try:
            ms = json.loads(
                ext.execute("SELECT data FROM records WHERE kind=? AND id=?", (MEETING_KIND, mid)).fetchone()[0]
            )
            ms["active_live_session"] = None
            ext.execute(
                "UPDATE records SET data=? WHERE kind=? AND id=?",
                (json.dumps(ms, ensure_ascii=False, separators=(",", ":")), MEETING_KIND, mid),
            )
            ext.commit()
        finally:
            ext.close()

        with self.store.transaction() as db:
            self.assertFalse(self.sl.needs_replay_in(db, m_row, {**seg_known, "acoustic_revision": 2}))
            self.assertNotIn(mid, self.sl._replay_state_cache)

        # 1e) Fallback when idx_spk_active_mtgs is dropped -> still accurate!
        with self.store.transaction() as db:
            db.execute("DROP INDEX IF EXISTS idx_spk_active_mtgs")
            self.assertFalse(self.sl.needs_replay_in(db, m_row, seg_known))

    # ------------------------------------------------------------------
    # 2. _refresh_transcript_dependents reverse index + harsh conditions
    # ------------------------------------------------------------------
    def test_refresh_dependents_reverse_index_parity_external_write_and_concurrency(self):
        mid = "m-q-400"
        empty_mid = "m-q-empty"
        now = time.time()
        pad = "合成测试查证报告内容。" * 180

        with self.store.transaction() as db:
            self.store._put(db, "wb_meeting", mid, _make_meeting_doc(mid, self.proj_id, self.out_dir))
            self.store._put(db, "wb_meeting", empty_mid, _make_meeting_doc(empty_mid, self.proj_id, self.out_dir))
            for qi in range(400):
                if qi == 0:
                    # Question referencing MULTIPLE segments (source_refs + meeting_evidence + transcript_dependencies)
                    src_refs = [
                        {"segment_id": "ep1:mic:seg-0000", "revision": 1},
                        {"segment_id": "ep1:mic:seg-0001", "revision": 1},
                    ]
                    me_refs = [{"segment_id": "ep1:mic:seg-0002", "revision": 1}]
                    dep_refs = [{"segment_id": "ep1:mic:seg-0003", "revision": 1}]
                elif qi < 10:
                    src_refs = [{"segment_id": f"ep1:mic:seg-{qi:04d}", "revision": 1}]
                    me_refs = []
                    dep_refs = []
                else:
                    src_refs = [{"segment_id": f"ep1:mic:other-{qi:04d}", "revision": 1}]
                    me_refs = []
                    dep_refs = []
                self.store._put(db, "wb_question", f"q-{qi:04d}", {
                    "id": f"q-{qi:04d}",
                    "meeting_id": mid,
                    "title": f"合成问题 {qi}",
                    "state": "completed",
                    "origin": "auto",
                    "manual_requested": False,
                    "version": 1,
                    "generation": 1,
                    "basis_stale": False,
                    "source_refs": src_refs,
                    "transcript_dependencies": dep_refs,
                    "result": {"summary": pad, "evidence_status": "sufficient", "meeting_evidence": me_refs},
                    "created_at": now + qi * 0.001,
                    "updated_at": now + qi * 0.001,
                })

        # Seed Pass-1 finals
        seq = 0
        for i in range(30):
            seq += 1
            self.wb.audio(self.agent, mid, AudioEvent(
                meeting_id=mid, capture_epoch="ep1", stream_id="mic", seq=seq,
                type="transcript.final", source="microphone", segment_id=f"seg-{i:04d}",
                revision=1, audio_start_ms=i * 4000, audio_end_ms=i * 4000 + 3000,
                occurred_at="2026-12-26T08:00:00Z", text=f"初稿第{i}句",
                code="pending_refinement", provider="apple_local",
            ))

        # First Pass-2 refinement warms reverse index (seg-0000 matches q-0000)
        seq += 1
        self.wb.audio(self.agent, mid, AudioEvent(
            meeting_id=mid, capture_epoch="ep1", stream_id="mic", seq=seq,
            type="transcript.final", source="microphone", segment_id="seg-0000",
            revision=2, supersedes_revision=1, audio_start_ms=0, audio_end_ms=3000,
            occurred_at="2026-12-26T08:00:02Z", text="精修第0句",
            code="refined", provider="qwen_local",
        ))
        with self.store.read_transaction() as db:
            q0 = self.store._get(db, "wb_question", "q-0000")
            self.assertTrue(q0.get("feishu_review_required"))
            self.assertEqual(q0["source_refs"][0]["revision"], 2)
            self.assertEqual(q0["source_refs"][1]["revision"], 1)

        # Subsequent Pass-2 refinements on non-matching & matching segments MUST NOT call _items("wb_question")!
        orig_items = self.wb._items

        def _forbid_q_scan(db, kind, m_id):
            if kind == "wb_question":
                raise AssertionError("reverse index should avoid full wb_question scan")
            return orig_items(db, kind, m_id)

        with patch.object(self.wb, "_items", side_effect=_forbid_q_scan):
            # seg-0002 matches q-0000 via result.meeting_evidence
            seq += 1
            self.wb.audio(self.agent, mid, AudioEvent(
                meeting_id=mid, capture_epoch="ep1", stream_id="mic", seq=seq,
                type="transcript.final", source="microphone", segment_id="seg-0002",
                revision=2, supersedes_revision=1, audio_start_ms=8000, audio_end_ms=11000,
                occurred_at="2026-12-26T08:00:02Z", text="精修第2句",
                code="refined", provider="qwen_local",
            ))
            # seg-0003 matches q-0000 via transcript_dependencies -> updates revision to 2!
            seq += 1
            self.wb.audio(self.agent, mid, AudioEvent(
                meeting_id=mid, capture_epoch="ep1", stream_id="mic", seq=seq,
                type="transcript.final", source="microphone", segment_id="seg-0003",
                revision=2, supersedes_revision=1, audio_start_ms=12000, audio_end_ms=15000,
                occurred_at="2026-12-26T08:00:02Z", text="精修第3句",
                code="refined", provider="qwen_local",
            ))
            # seg-0020 matches 0 questions -> pure O(1) miss!
            seq += 1
            self.wb.audio(self.agent, mid, AudioEvent(
                meeting_id=mid, capture_epoch="ep1", stream_id="mic", seq=seq,
                type="transcript.final", source="microphone", segment_id="seg-0020",
                revision=2, supersedes_revision=1, audio_start_ms=80000, audio_end_ms=83000,
                occurred_at="2026-12-26T08:00:02Z", text="精修第20句",
                code="refined", provider="qwen_local",
            ))
        with self.store.read_transaction() as db:
            q0 = self.store._get(db, "wb_question", "q-0000")
            self.assertEqual(q0["transcript_dependencies"][0]["revision"], 2)

        # Newly created question in separate tx MUST invalidate index and be caught!
        with self.store.transaction() as db:
            self.store._put(db, "wb_question", "q-brand-new", {
                "id": "q-brand-new",
                "meeting_id": mid,
                "title": "新建问题",
                "state": "completed",
                "origin": "manual",
                "manual_requested": True,
                "version": 1,
                "generation": 1,
                "basis_stale": False,
                "source_refs": [{"segment_id": "ep1:mic:seg-0021", "revision": 1}],
                "transcript_dependencies": [],
                "result": {"summary": "s", "evidence_status": "sufficient", "meeting_evidence": []},
                "created_at": now,
                "updated_at": now,
            })
        seq += 1
        self.wb.audio(self.agent, mid, AudioEvent(
            meeting_id=mid, capture_epoch="ep1", stream_id="mic", seq=seq,
            type="transcript.final", source="microphone", segment_id="seg-0021",
            revision=2, supersedes_revision=1, audio_start_ms=84000, audio_end_ms=87000,
            occurred_at="2026-12-26T08:00:02Z", text="精修第21句",
            code="refined", provider="qwen_local",
        ))
        with self.store.read_transaction() as db:
            self.assertTrue(self.store._get(db, "wb_question", "q-brand-new").get("feishu_review_required"))

        # External process adds a question referencing seg-0022 -> MUST be caught immediately!
        ext = sqlite3.connect(str(self.db_path))
        try:
            q_ext = {
                "id": "q-ext-proc",
                "meeting_id": mid,
                "title": "外部进程新建问题",
                "state": "completed",
                "origin": "auto",
                "manual_requested": False,
                "version": 1,
                "generation": 1,
                "basis_stale": False,
                "source_refs": [{"segment_id": "ep1:mic:seg-0022", "revision": 1}],
                "transcript_dependencies": [],
                "result": {"summary": "ext", "evidence_status": "sufficient", "meeting_evidence": []},
                "created_at": now,
                "updated_at": now,
            }
            ext.execute(
                "INSERT INTO records VALUES('wb_question', ?, ?)",
                ("q-ext-proc", json.dumps(q_ext, ensure_ascii=False, separators=(",", ":"))),
            )
            ext.commit()
        finally:
            ext.close()

        seq += 1
        self.wb.audio(self.agent, mid, AudioEvent(
            meeting_id=mid, capture_epoch="ep1", stream_id="mic", seq=seq,
            type="transcript.final", source="microphone", segment_id="seg-0022",
            revision=2, supersedes_revision=1, audio_start_ms=88000, audio_end_ms=91000,
            occurred_at="2026-12-26T08:00:02Z", text="精修第22句",
            code="refined", provider="qwen_local",
        ))
        with self.store.read_transaction() as db:
            self.assertTrue(self.store._get(db, "wb_question", "q-ext-proc").get("feishu_review_required"))

        # Deleted question MUST not cause 404/crash on next refinement!
        with self.store.transaction() as db:
            db.execute("DELETE FROM records WHERE kind='wb_question' AND id='q-ext-proc'")
        seq += 1
        self.wb.audio(self.agent, mid, AudioEvent(
            meeting_id=mid, capture_epoch="ep1", stream_id="mic", seq=seq,
            type="transcript.retracted", source="microphone", segment_id="seg-0022",
            revision=3, audio_start_ms=88000, audio_end_ms=91000,
            occurred_at="2026-12-26T08:00:03Z", text="",
        ))

        # Retracted segment referenced by q-0004 marks q-0004 as needs_review & basis_stale!
        seq += 1
        self.wb.audio(self.agent, mid, AudioEvent(
            meeting_id=mid, capture_epoch="ep1", stream_id="mic", seq=seq,
            type="transcript.retracted", source="microphone", segment_id="seg-0004",
            revision=2, audio_start_ms=16000, audio_end_ms=19000,
            occurred_at="2026-12-26T08:00:03Z", text="",
        ))
        with self.store.read_transaction() as db:
            q4 = self.store._get(db, "wb_question", "q-0004")
            self.assertEqual(q4["state"], "needs_review")
            self.assertTrue(q4["basis_stale"])

        # Same-transaction uncommitted wb_question write before direct _refresh_transcript_dependents MUST be seen!
        with self.store.transaction() as db:
            m_cur = self.store._get(db, "wb_meeting", mid)
            seg23 = self.store._get(db, "wb_segment", f"{mid}:ep1:mic:seg-0023")
            self.store._put(db, "wb_question", "q-same-tx", {
                "id": "q-same-tx",
                "meeting_id": mid,
                "title": "同事务未提交问题",
                "state": "completed",
                "origin": "auto",
                "manual_requested": False,
                "version": 1,
                "generation": 1,
                "basis_stale": False,
                "source_refs": [{"segment_id": "ep1:mic:seg-0023", "revision": 1}],
                "transcript_dependencies": [],
                "result": {"summary": "same", "evidence_status": "sufficient", "meeting_evidence": []},
                "created_at": now,
                "updated_at": now,
            })
            self.wb._refresh_transcript_dependents(db, m_cur, [seg23], automatic=True)
            self.assertTrue(self.store._get(db, "wb_question", "q-same-tx").get("feishu_review_required"))

        # Empty meeting (0 questions) works cleanly
        self.wb.audio(self.agent, empty_mid, AudioEvent(
            meeting_id=empty_mid, capture_epoch="ep1", stream_id="mic", seq=1,
            type="transcript.final", source="microphone", segment_id="e0",
            revision=1, audio_start_ms=0, audio_end_ms=2000,
            occurred_at="2026-12-26T08:00:00Z", text="空会议初稿",
            code="pending_refinement", provider="apple_local",
        ))
        self.wb.audio(self.agent, empty_mid, AudioEvent(
            meeting_id=empty_mid, capture_epoch="ep1", stream_id="mic", seq=2,
            type="transcript.final", source="microphone", segment_id="e0",
            revision=2, supersedes_revision=1, audio_start_ms=0, audio_end_ms=2000,
            occurred_at="2026-12-26T08:00:01Z", text="空会议精修",
            code="refined", provider="qwen_local",
        ))

        # Concurrent multi-thread Pass-2 writers + question creators + snapshot readers -> zero errors
        errors: list[BaseException] = []

        def _refiner_worker():
            try:
                for i in range(10, 20):
                    self.wb.audio(self.agent, mid, AudioEvent(
                        meeting_id=mid, capture_epoch="ep1", stream_id="mic", seq=100 + i,
                        type="transcript.final", source="microphone", segment_id=f"seg-{i:04d}",
                        revision=2, supersedes_revision=1, audio_start_ms=i * 4000, audio_end_ms=i * 4000 + 3000,
                        occurred_at="2026-12-26T08:00:02Z", text=f"并发精修第{i}句",
                        code="refined", provider="qwen_local",
                    ))
            except BaseException as exc:
                errors.append(exc)

        def _question_writer():
            try:
                for j in range(5):
                    with self.store.transaction() as db:
                        self.store._put(db, "wb_question", f"q-conc-{j}", {
                            "id": f"q-conc-{j}",
                            "meeting_id": mid,
                            "title": f"并发问题 {j}",
                            "state": "completed",
                            "origin": "auto",
                            "manual_requested": False,
                            "version": 1,
                            "generation": 1,
                            "basis_stale": False,
                            "source_refs": [{"segment_id": f"ep1:mic:seg-{24 + j:04d}", "revision": 1}],
                            "transcript_dependencies": [],
                            "result": {"summary": "c", "evidence_status": "sufficient", "meeting_evidence": []},
                            "created_at": now,
                            "updated_at": now,
                        })
            except BaseException as exc:
                errors.append(exc)

        def _reader_worker():
            try:
                for _ in range(10):
                    self.wb.snapshot(self.owner, mid)
            except BaseException as exc:
                errors.append(exc)

        threads = [
            threading.Thread(target=_refiner_worker),
            threading.Thread(target=_question_writer),
            threading.Thread(target=_reader_worker),
        ]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=15)
        self.assertEqual(errors, [])

    # ------------------------------------------------------------------
    # 3. Single INSERT INTO events (zero redundant UPDATE events)
    # ------------------------------------------------------------------
    def test_transcript_final_single_insert_no_redundant_event_update(self):
        mid = "m-single-ins"
        with self.store.transaction() as db:
            self.store._put(db, "wb_meeting", mid, _make_meeting_doc(mid, self.proj_id, self.out_dir))

        sql_log: list[str] = []
        orig_acquire = self.store._acquire_conn

        def _traced_acquire(*args, **kwargs):
            conn, poolable = orig_acquire(*args, **kwargs)
            if kwargs.get("write"):
                conn.set_trace_callback(sql_log.append)
            return conn, poolable

        ev = AudioEvent(
            meeting_id=mid, capture_epoch="ep1", stream_id="mic", seq=1,
            type="transcript.final", source="microphone", segment_id="s1",
            revision=1, audio_start_ms=0, audio_end_ms=2500,
            occurred_at="2026-12-26T08:00:00Z", text="单次写入验证发言",
        )
        with patch.object(self.store, "_acquire_conn", side_effect=_traced_acquire):
            resp = self.wb.audio(self.agent, mid, ev)
        # Clear trace callback on pooled write connection
        with self.store.transaction() as db:
            db.set_trace_callback(None)

        inserts = [s for s in sql_log if s.lstrip().upper().startswith("INSERT INTO EVENTS")]
        updates = [s for s in sql_log if s.lstrip().upper().startswith("UPDATE EVENTS")]
        self.assertEqual(len(inserts), 1, f"expected 1 INSERT INTO events, got: {inserts}")
        self.assertEqual(len(updates), 0, f"expected 0 UPDATE events, got: {updates}")

        self.assertEqual(resp["canonical_segment_id"], "ep1:mic:s1")
        self.assertEqual(resp["current_revision"], 1)
        self.assertEqual(resp["current_type"], "transcript.final")
        self.assertEqual(resp["acoustic_revision"], 1)
        self.assertFalse(resp["needs_acoustic_classification"])

        # Stored row in SQLite matches returned response + idempotent replay returns same metadata
        with self.store.read_transaction() as db:
            stored = json.loads(
                db.execute("SELECT data FROM events WHERE meeting=? AND seq=?", (mid, resp["seq"])).fetchone()[0]
            )
            self.assertEqual(stored["canonical_segment_id"], "ep1:mic:s1")
            self.assertEqual(stored["current_revision"], 1)
            self.assertIn("needs_acoustic_classification", stored)
        replay = self.wb.audio(self.agent, mid, ev)
        self.assertEqual(replay["seq"], resp["seq"])
        self.assertEqual(replay["canonical_segment_id"], resp["canonical_segment_id"])

    # ------------------------------------------------------------------
    # 4. _meeting_view_cache zero-zombie + max_bytes + _sample_cohort_cache GC
    # ------------------------------------------------------------------
    def test_meeting_view_cache_zero_zombies_max_bytes_and_cohort_conn_gc(self):
        with self.store.transaction() as db:
            self.store._put(db, SETTINGS_KIND, "default", {
                "enabled": True,
                "auto_enable_new_meetings": True,
                "live_suggestions_enabled": True,
                "version": 1,
                "match_auth_generation": 1,
                "global_consent_gen": 1,
            })

        # Create 3 meetings (m0 with 1200 segs, m1 & m2 with 600 segs each)
        for mid, n_segs in (("m-mem-0", 1200), ("m-mem-1", 600), ("m-mem-2", 600)):
            with self.store.transaction() as db:
                self.store._put(db, "wb_meeting", mid, _make_meeting_doc(mid, self.proj_id, self.out_dir, seq=n_segs))
                ms = _make_speaker_meeting_state(mid, self.proj_id, self.owner["id"], n_segs=0)
                for i in range(n_segs):
                    sid = f"ep1:mic:seg-{i:04d}"
                    self.store._put(db, "wb_segment", f"{mid}:{sid}", {
                        "id": sid, "segment_id": sid, "meeting_id": mid,
                        "type": "transcript.final", "revision": 1, "acoustic_revision": 1,
                        "capture_epoch": "ep1", "source": "microphone",
                        "audio_start_ms": i * 2000, "audio_end_ms": i * 2000 + 1800,
                        "event_seq": i + 1, "text": f"测试发言{i}",
                    })
                    ms["segments"][sid] = {
                        "quality": "speech", "group": f"G{i % 6}", "voiced_ms": 1600,
                        "basis": ["ep1", "microphone", i * 2000, i * 2000 + 1800],
                        "acoustic_revision": 1, "analysis_gen": 1,
                        "audio_start_ms": i * 2000, "audio_end_ms": i * 2000 + 1800,
                        "source": "microphone", "epoch": "ep1",
                    }
                self.store._put(db, MEETING_KIND, mid, ms)

        # 4a) 24 consecutive live updates on m-mem-0 MUST retain only 1 entry (0 zombie copies!)
        for step in range(24):
            sid = f"ep1:mic:seg-{step:04d}"
            with self.store.transaction() as db:
                seg = self.store._get(db, "wb_segment", f"m-mem-0:{sid}")
                seg["text"] = f"更新第{step}次"
                seg["revision"] += 1
                self.store._put(db, "wb_segment", f"m-mem-0:{sid}", seg)
            self.sl.meeting_view(self.owner, "m-mem-0")
            self.assertEqual(len(self.sl._meeting_view_cache), 1)
            self.assertEqual(len(self.sl._meeting_view_keys_by_scope), 1)

        # 4b) max_bytes LRU cap keeps total estimated bytes <= cap while still allowing at least 1 entry!
        orig_cap = self.sl._MEETING_VIEW_CACHE_MAX_BYTES
        try:
            # Cap at 2 MB: m-mem-0 alone (~2.46 MB) still allowed as single entry; adding m-mem-1 (~1.23 MB) evicts m-mem-0!
            self.sl._MEETING_VIEW_CACHE_MAX_BYTES = 2 * 1024 * 1024
            self.sl.meeting_view(self.owner, "m-mem-0")
            self.assertEqual(len(self.sl._meeting_view_cache), 1)
            self.sl.meeting_view(self.owner, "m-mem-1")
            self.assertEqual(len(self.sl._meeting_view_cache), 1)
            self.assertLessEqual(self.sl._meeting_view_cache_bytes, self.sl._MEETING_VIEW_CACHE_MAX_BYTES)
            # Adding m-mem-2 (~1.23 MB) exceeds 2 MB -> evicts m-mem-1 via LRU!
            self.sl.meeting_view(self.owner, "m-mem-2")
            self.assertEqual(len(self.sl._meeting_view_cache), 1)
            retained_mids = [k[3] for k in self.sl._meeting_view_cache]
            self.assertEqual(retained_mids, ["m-mem-2"])
        finally:
            self.sl._MEETING_VIEW_CACHE_MAX_BYTES = orig_cap

        # 4c) _sample_cohort_cache holds ZERO strong reference to _UnfencedReadConnection & cleans up on GC!
        def _cache_once():
            with self.store.read_transaction() as db:
                self.sl._load_active_cohort(db, self.proj_id, self.owner["id"], cache_version=self.store.write_version)
                return weakref.ref(db)

        conn_ref = _cache_once()
        self.assertIsNotNone(conn_ref())
        self.assertEqual(len(self.sl._sample_cohort_cache), 1)
        # Keys must be (int, str, str), NOT (sqlite3.Connection, str, str)
        only_key = next(iter(self.sl._sample_cohort_cache))
        self.assertIsInstance(only_key[0], int)

        # Bare sqlite3.Connection (no __dict__ / weakref) works cleanly without crashing or leaking
        bare = sqlite3.connect(str(self.db_path))
        try:
            cohort = self.sl._load_active_cohort(
                bare, self.proj_id, self.owner["id"], cache_version=self.store.write_version
            )
            self.assertIsInstance(cohort, dict)
        finally:
            bare.close()

        # Closing store releases pooled read connection -> GC immediately collects it & finalizer clears cache!
        self.store.close()
        gc.collect()
        self.assertIsNone(conn_ref(), "_sample_cohort_cache must not keep closed read connections alive")
        self.assertEqual(len(self.sl._sample_cohort_cache), 0)

    # ------------------------------------------------------------------
    # 5. LoopbackWSGIServer keep-alive, TCP_NODELAY, framing & shutdown
    # ------------------------------------------------------------------
    def test_loopback_server_keepalive_framing_concurrency_and_clean_shutdown(self):
        logging.getLogger("werkzeug").setLevel(logging.WARNING)
        ports_seen: list[int] = []
        nodelay_vals: list[int] = []
        lock = threading.Lock()

        def app(environ, start_response):
            path = environ.get("PATH_INFO", "/")
            sock = environ.get("werkzeug.socket")
            with lock:
                ports_seen.append(int(environ.get("REMOTE_PORT", 0)))
                if sock is not None:
                    nodelay_vals.append(sock.getsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY))
            if path == "/echo":
                body = environ["wsgi.input"].read()
                start_response("200 OK", [
                    ("Content-Type", "application/json"),
                    ("Content-Length", str(len(body))),
                ])
                return [body]
            if path == "/reject-unread":
                # Deliberately do NOT read wsgi.input before returning 401!
                body = b'{"error":"unauthorized"}'
                start_response("401 Unauthorized", [
                    ("Content-Type", "application/json"),
                    ("Content-Length", str(len(body))),
                ])
                return [body]
            if path == "/stream":
                start_response("200 OK", [("Content-Type", "text/plain")])
                return [b"chunk-1\n", b"chunk-2\n"]
            if path == "/nocontent":
                start_response("204 No Content", [])
                return []
            body = b'{"ok":true}'
            start_response("200 OK", [
                ("Content-Type", "application/json"),
                ("Content-Length", str(len(body))),
            ])
            return [body]

        server = make_loopback_server(0, app)
        th = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        th.start()
        base = f"http://127.0.0.1:{server.server_port}"
        sess = requests.Session()
        sess.trust_env = False
        idle_sessions: list[requests.Session] = []
        stalled_sock = None
        try:
            # 5a) 50 sequential GET + POST JSON requests reuse 1 single TCP connection + TCP_NODELAY=1
            for i in range(25):
                r1 = sess.get(f"{base}/ping", timeout=5)
                self.assertEqual(r1.status_code, 200)
                self.assertEqual(r1.headers.get("Connection"), "keep-alive")
                payload = json.dumps({"idx": i, "text": "合成负载"}).encode("utf-8")
                r2 = sess.post(f"{base}/echo", data=payload, timeout=5)
                self.assertEqual(r2.status_code, 200)
                self.assertEqual(r2.content, payload)
                self.assertEqual(r2.headers.get("Connection"), "keep-alive")
            self.assertEqual(len(set(ports_seen)), 1, f"expected 1 reused port, got {set(ports_seen)}")
            self.assertTrue(all(v != 0 for v in nodelay_vals), f"TCP_NODELAY must be enabled: {nodelay_vals[:5]}")

            # 5b) 204 No Content stays keep-alive cleanly
            r204 = sess.get(f"{base}/nocontent", timeout=5)
            self.assertEqual(r204.status_code, 204)
            self.assertEqual(r204.headers.get("Connection"), "keep-alive")
            self.assertEqual(len(set(ports_seen)), 1)

            # 5c) Unread POST body on 401 MUST return Connection: close and NOT corrupt next request!
            r401 = sess.post(f"{base}/reject-unread", data=b"X" * 4096, timeout=5)
            self.assertEqual(r401.status_code, 401)
            self.assertEqual(r401.headers.get("Connection"), "close")
            r_after = sess.get(f"{base}/ping", timeout=5)
            self.assertEqual(r_after.status_code, 200)
            self.assertEqual(r_after.json(), {"ok": True})

            # 5d) Streaming response without Content-Length uses chunked transfer + Connection: close
            r_stream = sess.get(f"{base}/stream", timeout=5)
            self.assertEqual(r_stream.status_code, 200)
            self.assertEqual(r_stream.text, "chunk-1\nchunk-2\n")
            self.assertEqual(r_stream.headers.get("Connection"), "close")

            # 5e) Keep-alive concurrency cap prevents thread-pool starvation:
            # open _keep_alive_limit + 4 concurrent idle sessions; additional client still succeeds immediately!
            for _ in range(server._keep_alive_limit + 4):
                s_idle = requests.Session()
                s_idle.trust_env = False
                idle_sessions.append(s_idle)
                ri = s_idle.get(f"{base}/ping", timeout=5)
                self.assertEqual(ri.status_code, 200)
            r_extra = sess.get(f"{base}/ping", timeout=5)
            self.assertEqual(r_extra.status_code, 200)

            # 5f) Open a stalled raw TCP client sending 0 bytes + keep idle sessions open ->
            # server.shutdown() + server.server_close() MUST complete quickly without hanging!
            stalled_sock = socket.create_connection(("127.0.0.1", server.server_port), timeout=5)
            time.sleep(0.05)

            t0 = time.perf_counter()
            server.shutdown()
            server.server_close()
            # Idempotent second close must not raise
            server.server_close()
            th.join(timeout=3.0)
            elapsed = time.perf_counter() - t0
            self.assertFalse(th.is_alive(), "serve_forever thread must exit cleanly")
            self.assertLess(elapsed, 2.0, f"shutdown+close took too long: {elapsed:.2f}s")
        finally:
            if stalled_sock is not None:
                try:
                    stalled_sock.close()
                except OSError:
                    pass
            sess.close()
            for s_idle in idle_sessions:
                s_idle.close()

    def test_loopback_server_stalled_header_and_body_shutdown_and_timeout(self):
        logging.getLogger("werkzeug").setLevel(logging.WARNING)
        body_reading = threading.Event()

        def app(environ, start_response):
            if environ.get("PATH_INFO") == "/echo":
                body_reading.set()
                body = environ["wsgi.input"].read()
                start_response("200 OK", [
                    ("Content-Type", "application/octet-stream"),
                    ("Content-Length", str(len(body))),
                ])
                return [body]
            body = b'{"ok":true}'
            start_response("200 OK", [
                ("Content-Type", "application/json"),
                ("Content-Length", str(len(body))),
            ])
            return [body]

        # 1) Stalled mid-header + stalled mid-body clients must NOT deadlock shutdown()+server_close() (<1s)
        server = make_loopback_server(0, app)
        th = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        th.start()
        header_stall = None
        body_stall = None
        try:
            header_stall = socket.create_connection(("127.0.0.1", server.server_port), timeout=5)
            header_stall.sendall(b"POST /echo HTTP/1.1\r\nHost: 127.0.0.1\r\nX-Stalled: 1\r\n")

            body_stall = socket.create_connection(("127.0.0.1", server.server_port), timeout=5)
            body_stall.sendall(
                b"POST /echo HTTP/1.1\r\nHost: 127.0.0.1\r\nContent-Length: 8192\r\n\r\npartial"
            )
            self.assertTrue(body_reading.wait(timeout=2.0), "body stall client did not enter wsgi.input.read()")
            deadline = time.monotonic() + 2.0
            while time.monotonic() < deadline:
                with server._state_lock:
                    if len(server._active_sockets) == 2 and len(server._idle_sockets) == 0:
                        break
                time.sleep(0.01)
            with server._state_lock:
                self.assertEqual(len(server._active_sockets), 2)
                self.assertEqual(len(server._idle_sockets), 0)

            t0 = time.perf_counter()
            server.shutdown()
            server.server_close()
            th.join(timeout=2.0)
            elapsed = time.perf_counter() - t0
            self.assertFalse(th.is_alive(), "serve_forever thread must exit cleanly")
            self.assertLess(elapsed, 1.0, f"shutdown+close deadlocked/slow on stalled clients: {elapsed:.2f}s")
            with server._state_lock:
                self.assertEqual(len(server._active_sockets), 0)
                self.assertEqual(server._active_workers, 0)
        finally:
            for sock in (header_stall, body_stall):
                if sock is not None:
                    try:
                        sock.close()
                    except OSError:
                        pass
            if th.is_alive():
                server.shutdown()
                server.server_close()
                th.join(timeout=2.0)

        # 2) Finite request_timeout drops mid-header and mid-body stalls without server shutdown
        body_reading.clear()
        server2 = make_loopback_server(0, app, request_timeout=0.15, keep_alive_timeout=0.5)
        th2 = threading.Thread(target=server2.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        th2.start()
        s_hdr = None
        s_body = None
        sess = requests.Session()
        sess.trust_env = False
        try:
            s_hdr = socket.create_connection(("127.0.0.1", server2.server_port), timeout=5)
            s_hdr.sendall(b"GET /ping HTTP/1.1\r\nHost: 127.0.0.1\r\n")
            s_body = socket.create_connection(("127.0.0.1", server2.server_port), timeout=5)
            s_body.sendall(
                b"POST /echo HTTP/1.1\r\nHost: 127.0.0.1\r\nContent-Length: 4096\r\n\r\nhalf"
            )
            self.assertTrue(body_reading.wait(timeout=2.0))

            deadline = time.monotonic() + 2.0
            while time.monotonic() < deadline:
                with server2._state_lock:
                    if server2._active_workers == 0:
                        break
                time.sleep(0.02)
            with server2._state_lock:
                self.assertEqual(server2._active_workers, 0, "stalled workers must time out via request_timeout")

            # Server remains healthy after dropping stalled clients
            r = sess.get(f"http://127.0.0.1:{server2.server_port}/ping", timeout=5)
            self.assertEqual(r.status_code, 200)
            self.assertEqual(r.json(), {"ok": True})
        finally:
            sess.close()
            for sock in (s_hdr, s_body):
                if sock is not None:
                    try:
                        sock.close()
                    except OSError:
                        pass
            server2.shutdown()
            server2.server_close()
            th2.join(timeout=2.0)

    def test_loopback_server_non_ascii_content_length_and_expect_100_continue_early_reject(self):
        logging.getLogger("werkzeug").setLevel(logging.WARNING)
        handler_errors: list[tuple] = []

        def app(environ, start_response):
            path = environ.get("PATH_INFO", "/")
            if path == "/reject-unread":
                body = b'{"error":"unauthorized"}'
                start_response("401 Unauthorized", [
                    ("Content-Type", "application/json"),
                    ("Content-Length", str(len(body))),
                ])
                return [body]
            if path == "/echo":
                body = environ["wsgi.input"].read()
                start_response("200 OK", [
                    ("Content-Type", "application/octet-stream"),
                    ("Content-Length", str(len(body))),
                ])
                return [body]
            body = b'{"ok":true}'
            start_response("200 OK", [
                ("Content-Type", "application/json"),
                ("Content-Length", str(len(body))),
            ])
            return [body]

        server = make_loopback_server(0, app)
        orig_handle_error = server.handle_error

        def _spy_handle_error(request, client_address):
            handler_errors.append((request, client_address))
            return orig_handle_error(request, client_address)

        server.handle_error = _spy_handle_error
        th = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        th.start()
        sess = requests.Session()
        sess.trust_env = False
        try:
            # 1) Non-ASCII Latin-1 Content-Length: \xb2 ('²') returns clean HTTP 400 with zero uncaught error
            for raw_req in (
                b"POST /echo HTTP/1.1\r\nHost: 127.0.0.1\r\nContent-Length: \xb2\r\n\r\n",
                b"POST /echo HTTP/1.1\r\nHost: 127.0.0.1\r\nExpect: 100-continue\r\nContent-Length: \xb2\r\n\r\n",
                b"POST /echo HTTP/1.1\r\nHost: 127.0.0.1\r\nContent-Length: 5\r\nContent-Length: 5\r\n\r\nhello",
            ):
                with socket.create_connection(("127.0.0.1", server.server_port), timeout=5) as s:
                    s.sendall(raw_req)
                    chunks = []
                    while True:
                        d = s.recv(4096)
                        if not d:
                            break
                        chunks.append(d)
                resp = b"".join(chunks)
                self.assertNotIn(b"100 Continue", resp)
                self.assertTrue(resp.startswith(b"HTTP/1.1 400 "), f"expected HTTP 400, got: {resp[:120]!r}")
                self.assertIn(b"Connection: close", resp)
            self.assertEqual(handler_errors, [], "malformed Content-Length must not crash handler thread")

            # 2) Expect: 100-continue early 401 rejection with unread body delivers clean JSON without TCP RST
            for _ in range(15):
                with socket.create_connection(("127.0.0.1", server.server_port), timeout=5) as s:
                    s.sendall(
                        b"POST /reject-unread HTTP/1.1\r\n"
                        b"Host: 127.0.0.1\r\n"
                        b"Expect: 100-continue\r\n"
                        b"Content-Length: 32768\r\n\r\n"
                    )
                    s.sendall(b"X" * 32768)
                    chunks = []
                    while True:
                        d = s.recv(4096)
                        if not d:
                            break
                        chunks.append(d)
                resp = b"".join(chunks)
                self.assertEqual(resp.count(b"HTTP/1.1 100 Continue\r\n\r\n"), 1, f"bad 100-continue count: {resp[:120]!r}")
                self.assertIn(b"HTTP/1.1 401 Unauthorized", resp)
                self.assertTrue(resp.endswith(b'{"error":"unauthorized"}'), f"truncated/missing body: {resp[-80:]!r}")

            # 3) Expect: 100-continue waiting for 100 Continue before sending body to early-reject route
            with socket.create_connection(("127.0.0.1", server.server_port), timeout=5) as s:
                s.sendall(
                    b"POST /reject-unread HTTP/1.1\r\n"
                    b"Host: 127.0.0.1\r\n"
                    b"Expect: 100-continue\r\n"
                    b"Content-Length: 16384\r\n\r\n"
                )
                first = b""
                while b"\r\n\r\n" not in first:
                    chunk = s.recv(4096)
                    if not chunk:
                        break
                    first += chunk
                self.assertTrue(first.startswith(b"HTTP/1.1 100 Continue\r\n\r\n"), f"unexpected interim: {first!r}")
                try:
                    s.sendall(b"Y" * 16384)
                except OSError:
                    pass
                chunks = [first]
                while True:
                    d = s.recv(4096)
                    if not d:
                        break
                    chunks.append(d)
            resp_wait = b"".join(chunks)
            self.assertIn(b"HTTP/1.1 401 Unauthorized", resp_wait)
            self.assertTrue(resp_wait.endswith(b'{"error":"unauthorized"}'))

            # 4) Expect: 100-continue on normal /echo succeeds and preserves keep-alive
            with socket.create_connection(("127.0.0.1", server.server_port), timeout=5) as s:
                payload = b"hello-100-continue"
                s.sendall(
                    f"POST /echo HTTP/1.1\r\nHost: 127.0.0.1\r\nExpect: 100-continue\r\nContent-Length: {len(payload)}\r\n\r\n".encode()
                )
                interim = b""
                while b"\r\n\r\n" not in interim:
                    chunk = s.recv(4096)
                    if not chunk:
                        break
                    interim += chunk
                self.assertEqual(interim, b"HTTP/1.1 100 Continue\r\n\r\n")
                s.sendall(payload)
                reply = b""
                while b"\r\n\r\n" not in reply:
                    chunk = s.recv(4096)
                    if not chunk:
                        break
                    reply += chunk
                head, _, body = reply.partition(b"\r\n\r\n")
                while len(body) < len(payload):
                    chunk = s.recv(4096)
                    if not chunk:
                        break
                    body += chunk
                reply = head + b"\r\n\r\n" + body
                self.assertIn(b"HTTP/1.1 200 OK", head)
                self.assertIn(b"Connection: keep-alive", head)
                self.assertEqual(body, payload)

            # Follow-up normal request still succeeds cleanly
            r = sess.get(f"http://127.0.0.1:{server.server_port}/ping", timeout=5)
            self.assertEqual(r.status_code, 200)
            self.assertEqual(r.json(), {"ok": True})
            self.assertEqual(handler_errors, [])
        finally:
            sess.close()
            server.shutdown()
            server.server_close()
            th.join(timeout=2.0)


if __name__ == "__main__":
    unittest.main()
