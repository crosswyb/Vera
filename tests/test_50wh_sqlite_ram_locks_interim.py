"""50WH Round 2: SQLite RAM slimming, interim lock-storm elimination, and zero-schema query/cold-start wins.

All fixtures are strictly synthetic and anonymized.
"""

import hashlib
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from live.business_memory import (
    FINISHED_MEMORY_ASK_DISABLE_ENV,
    validate_finished_memory_ask_env as bm_validate_env,
)
from live.local_files import validate_finished_memory_ask_env as lf_validate_env
from live.provider_settings import normalize_base_url
from live.recording_archive import _LEGACY_IMPORT_DIGEST_CACHE, _LEGACY_IMPORT_DIGEST_LOCK, audio_file_identity
from live.speaker_view_status import TRIGGER_PREFIX, _install as install_speaker_view_status
from live.store import (
    LiveError,
    LiveStore,
    SQLITE_CACHE_SIZE_KIB,
    SQLITE_CACHED_STATEMENTS,
    SQLITE_READ_POOL_LIMIT,
    SQLITE_WRITE_POOL_LIMIT,
)
from live.transcript_relisten import finish_relisten
from live.workbench_contracts import AudioEvent, NewMeeting, NewQuestion, Utterance
from tests.workbench_search_fixture import create_app


REPO_ROOT = Path(__file__).resolve().parents[1]


class FiftyWinHuntRound2Test(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="vera-50wh-r2-")
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        self.db_path = self.root / "state" / "workbench.sqlite3"
        self.app = create_app(
            self.db_path,
            {
                "TESTING": False,
                "WORKBENCH_ROOT": self.root / "meetings",
                "WORKBENCH_CAPABILITIES": {
                    "minutes_v2": True,
                    "model_enabled": True,
                    "search_enabled": True,
                },
            },
        )
        self.wb = self.app.extensions["workbench"]
        self.store = self.wb.store
        self.addCleanup(self.store.close)
        seed = self.store.seed(fixture=True)
        self.pid = seed["project_id"]
        self.owner_token = seed["members"][0]["token"]
        self.member_token = seed["members"][1]["token"]
        self.agent_token = seed["members"][3]["token"]
        self.owner = self.store.authenticate(self.owner_token)
        self.member = self.store.authenticate(self.member_token)
        self.agent = self.store.authenticate(self.agent_token)
        self.client = self.app.test_client()

    def _explain(self, sql, params=()):
        with self.store.read_transaction(fenced=sql.lstrip().upper().startswith("DELETE")) as db:
            return " | ".join(r[3] for r in db.execute("EXPLAIN QUERY PLAN " + sql, params))

    def _checkpoint_copy(self, dest_path):
        conn = sqlite3.connect(self.db_path)
        try:
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        finally:
            conn.close()
        shutil.copy2(self.db_path, dest_path)

    # ------------------------------------------------------------------
    # 1. SQLite connection pool RAM limits, PRAGMAs, cached_statements
    # ------------------------------------------------------------------
    def test_01_sqlite_pool_limits_pragmas_mmap_env_and_cached_statements(self):
        self.assertEqual(SQLITE_CACHE_SIZE_KIB, -8192)
        self.assertEqual(SQLITE_WRITE_POOL_LIMIT, 1)
        self.assertEqual(SQLITE_READ_POOL_LIMIT, 4)
        self.assertEqual(SQLITE_CACHED_STATEMENTS, 512)

        with self.store.transaction() as db:
            self.assertEqual(db.execute("PRAGMA cache_size").fetchone()[0], -8192)
            self.assertEqual(db.execute("PRAGMA mmap_size").fetchone()[0], 0)
            self.assertEqual(db.execute("PRAGMA temp_store").fetchone()[0], 2)

        # Spawn 8 concurrent readers; pool must retain at most 4 read connections and 1 write connection.
        barrier = threading.Barrier(8)

        def _reader():
            with self.store.read_transaction() as db:
                barrier.wait(timeout=5)
                db.execute("SELECT 1").fetchone()

        threads = [threading.Thread(target=_reader) for _ in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=5)
        self.assertLessEqual(len(self.store._read_pool), 4)
        self.assertLessEqual(len(self.store._write_pool), 1)

        # Optional VERA_SQLITE_MMAP_MB enables mmap only when explicitly requested.
        with patch.dict(os.environ, {"VERA_SQLITE_MMAP_MB": "64"}):
            st2 = LiveStore(self.root / "state2" / "mmap.sqlite3")
            self.addCleanup(st2.close)
            with st2.read_transaction() as db:
                self.assertEqual(db.execute("PRAGMA mmap_size").fetchone()[0], 64 * 1024 * 1024)
        with patch.dict(os.environ, {"VERA_SQLITE_MMAP_MB": "not-an-int"}):
            self.assertEqual(LiveStore._sqlite_mmap_bytes(), 0)

        # Verify cached_statements=512 is passed to sqlite3.connect on unpatched connections.
        seen_kwargs = []
        orig_connect = sqlite3.connect

        def _spy_connect(*args, **kwargs):
            seen_kwargs.append(dict(kwargs))
            return orig_connect(*args, **kwargs)

        with patch("live.store._ORIG_SQLITE_CONNECT", _spy_connect), patch("live.store.sqlite3.connect", _spy_connect):
            st3 = LiveStore(self.root / "state3" / "cs.sqlite3")
            self.addCleanup(st3.close)
            with st3.read_transaction() as db:
                db.execute("SELECT 1").fetchone()
        self.assertTrue(any(kw.get("cached_statements") == 512 for kw in seen_kwargs), seen_kwargs)

    # ------------------------------------------------------------------
    # 2a. MinutesFence interim exemption + ZERO security degradation
    # ------------------------------------------------------------------
    def test_02a_minutes_fence_skips_pure_interim_but_blocks_all_security_rollbacks(self):
        m = self.wb.create(self.owner, NewMeeting(title="零退化围栏验收", data_scope="synthetic"))
        mid = m["id"]
        with self.store.transaction() as db:
            mm = self.store._get(db, "wb_meeting", mid)
            mm["capture_epochs"] = {"ep1": {"state": "active", "sources": ["microphone"], "gaps": []}}
            self.wb._save(db, mm)

        fence = self.store._minutes_restore_fence
        self.assertIsNotNone(fence)

        # First interim insert + 20 interim updates must NOT rotate witness token or mark FTS dirty.
        self.wb.audio(
            self.agent,
            mid,
            AudioEvent(
                meeting_id=mid, occurred_at="2026-12-26T10:00:00Z", type="transcript.interim",
                source="microphone", capture_epoch="ep1", stream_id="mic-1", segment_id="seg-1",
                revision=1, seq=1, text="初版识别", audio_start_ms=0, audio_end_ms=400,
            ),
        )
        with self.store.read_transaction(fenced=True) as db:
            tok_after_first_interim = fence.token(db)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM wb_segment_fts_state WHERE dirty=1").fetchone()[0], 0)

        for rev in range(2, 22):
            self.wb.audio(
                self.agent,
                mid,
                AudioEvent(
                    meeting_id=mid, occurred_at="2026-12-26T10:00:00Z", type="transcript.interim",
                    source="microphone", capture_epoch="ep1", stream_id="mic-1", segment_id="seg-1",
                    revision=rev, seq=rev, text=f"实时流式修订 {rev}", audio_start_ms=0, audio_end_ms=400 + rev * 50,
                ),
            )
        with self.store.read_transaction(fenced=True) as db:
            self.assertEqual(fence.token(db), tok_after_first_interim, "Pure interim->interim must not rotate witness")
            self.assertEqual(db.execute("SELECT COUNT(*) FROM wb_segment_fts_state WHERE dirty=1").fetchone()[0], 0)

        # Security invariant 1: interim -> final MUST rotate witness and mark FTS dirty!
        self.wb.audio(
            self.agent,
            mid,
            AudioEvent(
                meeting_id=mid, occurred_at="2026-12-26T10:00:01Z", type="transcript.final",
                source="microphone", capture_epoch="ep1", stream_id="mic-1", segment_id="seg-1",
                revision=22, seq=22, text="最终定稿内容", audio_start_ms=0, audio_end_ms=1500,
            ),
        )
        with self.store.read_transaction(fenced=True) as db:
            tok_after_final = fence.token(db)
            self.assertNotEqual(tok_after_final, tok_after_first_interim, "interim->final MUST rotate witness")
            self.assertEqual(db.execute("SELECT COUNT(*) FROM wb_segment_fts_state WHERE dirty=1").fetchone()[0], 1)
        self.store.flush_dirty_segment_fts()

        # Security invariant 2: final -> edited final (text / acoustic_revision / original_source) MUST rotate witness!
        seg_key = f"{mid}:ep1:mic-1:seg-1"
        for field, val in [("text", "人工修正终稿"), ("acoustic_revision", 9), ("original_source", "system")]:
            with self.store.read_transaction(fenced=True) as db:
                before_tok = fence.token(db)
            with self.store.transaction() as db:
                s = self.store._get(db, "wb_segment", seg_key)
                s[field] = val
                self.store._put(db, "wb_segment", seg_key, s)
            with self.store.read_transaction(fenced=True) as db:
                self.assertNotEqual(fence.token(db), before_tok, f"final update of {field} MUST rotate witness")

        # Security invariant 3: final -> interim downgrade MUST rotate witness!
        with self.store.read_transaction(fenced=True) as db:
            before_downgrade = fence.token(db)
        with self.store.transaction() as db:
            s = self.store._get(db, "wb_segment", seg_key)
            s["type"] = "transcript.interim"
            self.store._put(db, "wb_segment", seg_key, s)
        with self.store.read_transaction(fenced=True) as db:
            self.assertNotEqual(fence.token(db), before_downgrade, "final->interim downgrade MUST rotate witness")
            # FTS entry for downgraded segment must be purged immediately!
            self.assertEqual(db.execute("SELECT COUNT(*) FROM wb_segment_fts WHERE seg_key=?", (seg_key,)).fetchone()[0], 0)

        # Restore to final, snapshot DB, then retract -> single-DB rollback MUST be blocked with HTTP 409!
        with self.store.transaction() as db:
            s = self.store._get(db, "wb_segment", seg_key)
            s["type"] = "transcript.final"
            s["revision"] = 30
            self.store._put(db, "wb_segment", seg_key, s)
        self.store.flush_dirty_segment_fts()
        self.assertEqual(
            self.client.put(
                f"/live/v2/meetings/{mid}/personal-notes/n1",
                headers={"Authorization": "Bearer " + self.owner_token},
                json={"text": "核验纪要笔记", "expected_revision": 0},
            ).status_code,
            200,
        )
        snap_before_retract = self.root / "snap-before-retract.sqlite3"
        self._checkpoint_copy(snap_before_retract)

        with self.store.read_transaction(fenced=True) as db:
            before_retract = fence.token(db)
        self.wb.audio(
            self.agent,
            mid,
            AudioEvent(
                meeting_id=mid, occurred_at="2026-12-26T10:00:02Z", type="transcript.retracted",
                source="microphone", capture_epoch="ep1", stream_id="mic-1", segment_id="seg-1",
                revision=31, seq=31, text="", audio_start_ms=0, audio_end_ms=1500,
            ),
        )
        with self.store.read_transaction(fenced=True) as db:
            self.assertNotEqual(fence.token(db), before_retract, "final->retracted MUST rotate witness")
            self.assertEqual(db.execute("SELECT COUNT(*) FROM wb_segment_fts WHERE seg_key=?", (seg_key,)).fetchone()[0], 0)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM wb_segment_fts_state WHERE id=?", (seg_key,)).fetchone()[0], 0)

        # Roll back SQLite file alone -> MinutesFence MUST reject reads with 409!
        self.store.close()
        for suf in ("-wal", "-shm"):
            p = Path(str(self.db_path) + suf)
            if p.exists():
                p.unlink()
        shutil.copy2(snap_before_retract, self.db_path)
        app2 = create_app(
            self.db_path,
            {
                "TESTING": False,
                "WORKBENCH_ROOT": self.root / "meetings",
                "WORKBENCH_CAPABILITIES": {"minutes_v2": True},
            },
        )
        self.addCleanup(app2.extensions["live_store"].close)
        resp = app2.test_client().get(
            f"/live/v2/meetings/{mid}/personal-notes",
            headers={"Authorization": "Bearer " + self.owner_token},
        )
        self.assertEqual(resp.status_code, 409, "Single-DB rollback after retraction MUST be blocked")

    # ------------------------------------------------------------------
    # 2b & 2c. _auth_version isolation & cross-process PRAGMA data_version
    # ------------------------------------------------------------------
    def test_legacy_segments_without_type_still_advance_the_witness(self):
        fence = self.store._minutes_restore_fence
        with self.store.transaction() as db:
            row = {"meeting_id": "legacy", "text": "待复核的旧记录", "event_seq": 1}
            self.store._put(db, "wb_segment", "legacy:one", row)
            for field, change in (("text", "已复核"), ("source", "system"), ("acoustic_revision", 2)):
                with self.subTest(field=field):
                    before = fence.token(db)
                    row[field] = change
                    self.store._put(db, "wb_segment", "legacy:one", row)
                    self.assertNotEqual(fence.token(db), before)

    def test_auth_cache_is_bypassed_until_the_version_can_be_read_again(self):
        self.assertEqual(self.store.authenticate(self.member_token)["id"], self.member["id"])
        with sqlite3.connect(self.db_path) as other:
            other.execute(
                "UPDATE records SET data=json_set(data, '$.enabled', 0) WHERE kind='member' AND id=?",
                (self.member["id"],),
            )
        with patch.object(self.store, "_read_auth_db_version", return_value=None):
            self.assertIsNone(self.store.cached_member(self.member["id"]))
            with self.assertRaises(LiveError) as denied:
                self.store.authenticate(self.member_token)
            self.assertEqual(denied.exception.status, 401)
        with self.assertRaises(LiveError):
            self.store.authenticate(self.member_token)
        self.assertEqual(self.store.authenticate(self.owner_token)["id"], self.owner["id"])

    def test_old_writer_without_auth_metadata_refreshes_the_cached_member(self):
        self.assertEqual(self.store.authenticate(self.member_token)["id"], self.member["id"])
        # Simulate the schema of a legacy writer after an older-version reopen.
        with sqlite3.connect(self.db_path) as other:
            other.execute("DROP TRIGGER trg_wb_auth_meta_upd")
            other.execute(
                "UPDATE records SET data=json_set(data, '$.enabled', 0) WHERE kind='member' AND id=?",
                (self.member["id"],),
            )
        with self.assertRaises(LiveError) as denied:
            self.store.authenticate(self.member_token)
        self.assertEqual(denied.exception.status, 401)
        self.assertIsNone(self.store.cached_member(self.member["id"]))

    def test_schema_refresh_removes_coexisting_legacy_segment_trigger(self):
        with self.store.transaction() as db:
            db.execute("""CREATE TRIGGER trg_wb_seg_meta_upd_v4 AFTER UPDATE ON records
                       WHEN NEW.kind='wb_segment' BEGIN
                       INSERT OR REPLACE INTO wb_segment_fts_state(id,dirty) VALUES(NEW.id,1); END""")
            self.store._init_derived_schema(db)
            names = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='trigger'")}
            self.assertNotIn("trg_wb_seg_meta_upd_v4", names)
            self.assertIn("trg_wb_seg_meta_upd_v5", names)

    def test_02c_auth_version_survives_interim_and_invalidates_cross_process(self):
        m = self.wb.create(self.owner, NewMeeting(title="鉴权缓存隔离", data_scope="synthetic"))
        mid = m["id"]
        with self.store.transaction() as db:
            mm = self.store._get(db, "wb_meeting", mid)
            mm["capture_epochs"] = {"ep1": {"state": "active", "sources": ["microphone"], "gaps": []}}
            self.wb._save(db, mm)

        # Warm auth cache & ETag meeting cache.
        self.assertEqual(self.store.authenticate(self.owner_token)["id"], self.owner["id"])
        auth_ver_before = self.store._auth_version
        etag1 = self.wb.state_etag(self.owner, "snapshot", mid)

        # Multiple interim writes bump write_version, but MUST NOT clear _auth_cache or bump _auth_version.
        for rev in range(1, 10):
            self.wb.audio(
                self.agent,
                mid,
                AudioEvent(
                    meeting_id=mid, occurred_at="2026-12-26T10:00:00Z", type="transcript.interim",
                    source="microphone", capture_epoch="ep1", stream_id="mic-1", segment_id="auth-seg",
                    revision=rev, seq=rev, text=f"发言中 {rev}", audio_start_ms=0, audio_end_ms=200 * rev,
                ),
            )
        self.assertEqual(self.store._auth_version, auth_ver_before)
        self.assertTrue(len(self.store._auth_cache) > 0)
        self.assertIsNotNone(self.store.cached_member(self.owner["id"]))
        etag2 = self.wb.state_etag(self.owner, "snapshot", mid)
        self.assertNotEqual(etag1, etag2)

        # Authenticate hits cache without invoking read_transaction.
        with patch.object(self.store, "read_transaction", side_effect=AssertionError("should hit auth cache")):
            got = self.store.authenticate(self.owner_token)
            self.assertEqual(got["id"], self.owner["id"])

        # Cross-process / separate sqlite3 connection disables member -> MUST invalidate immediately!
        self.assertEqual(self.store.authenticate(self.member_token)["id"], self.member["id"])
        ext = sqlite3.connect(self.db_path, timeout=10, isolation_level=None)
        try:
            ext.execute("BEGIN IMMEDIATE")
            row = ext.execute("SELECT data FROM records WHERE kind='member' AND id=?", (self.member["id"],)).fetchone()
            mem = json.loads(row[0])
            mem["enabled"] = False
            ext.execute("UPDATE records SET data=? WHERE kind='member' AND id=?", (json.dumps(mem), self.member["id"]))
            ext.execute("COMMIT")
        finally:
            ext.close()

        with self.assertRaises(LiveError) as ctx:
            self.store.authenticate(self.member_token)
        self.assertEqual(ctx.exception.status, 401)
        self.assertGreater(self.store._auth_version, auth_ver_before)
        self.assertIsNone(self.store.cached_member(self.member["id"]))

        # In-process credential deletion MUST also invalidate immediately!
        cred_key = hashlib.sha256(self.agent_token.encode()).hexdigest()
        self.assertEqual(self.store.authenticate(self.agent_token)["id"], self.agent["id"])
        with self.store.transaction() as db:
            db.execute("DELETE FROM records WHERE kind='credential' AND id=?", (cred_key,))
        with self.assertRaises(LiveError) as ctx2:
            self.store.authenticate(self.agent_token)
        self.assertEqual(ctx2.exception.status, 401)

    # ------------------------------------------------------------------
    # 3. search_meeting parity (small/large/dirty FTS/ASCII/escaped JSON)
    # ------------------------------------------------------------------
    def test_03_search_meeting_parity_across_small_large_dirty_ascii_and_escaped_json(self):
        m = self.wb.create(self.owner, NewMeeting(title="搜索全路径等价性", data_scope="synthetic"))
        mid = m["id"]
        other = self.wb.create(self.owner, NewMeeting(title="干扰会议", data_scope="synthetic"))
        omid = other["id"]

        samples = [
            "讨论 GPU 集群与星桥网关方案",
            "小写的 gpu 也应该命中",
            '包含双引号"与反斜杠\\还有百分号_%的字面量',
            "支持 JSON Unicode 转义检测",
            "版本号 v0.2.3 灰度切流",
        ]
        with self.store.transaction() as db:
            for i, text in enumerate(samples, start=1):
                rec = {
                    "id": f"s-{i}", "segment_id": f"s-{i}", "meeting_id": mid,
                    "type": "transcript.final", "revision": 1, "event_seq": i, "text": text,
                }
                # Store sample 4 with ensure_ascii=True (\uXXXX escapes) to prove raw prefilter soundness!
                raw = json.dumps(rec, ensure_ascii=(i == 4))
                db.execute("INSERT INTO records VALUES ('wb_segment', ?, ?)", (f"{mid}:s-{i}", raw))
            # Add non-final rows that must never appear.
            self.store._put(db, "wb_segment", f"{mid}:interim-x", {
                "id": "interim-x", "segment_id": "interim-x", "meeting_id": mid,
                "type": "transcript.interim", "revision": 1, "event_seq": 99, "text": "GPU 方案 临时",
            })
            # Add 400 distractor rows in another meeting.
            for j in range(400):
                self.store._put(db, "wb_segment", f"{omid}:d-{j}", {
                    "id": f"d-{j}", "segment_id": f"d-{j}", "meeting_id": omid,
                    "type": "transcript.final", "revision": 1, "event_seq": j + 1, "text": "GPU 方案干扰",
                })
        self.store.flush_dirty_segment_fts()

        def oracle(target_mid, q):
            with self.store.read_transaction() as db:
                rows = db.execute(
                    """SELECT data FROM records WHERE kind='wb_segment'
                       AND id>=? AND id<? AND json_extract(data,'$.type')='transcript.final'
                       AND instr(lower(json_extract(data,'$.text')),lower(?))>0
                       ORDER BY json_extract(data,'$.event_seq') DESC""",
                    (target_mid + ":", target_mid + ";", q),
                ).fetchall()
            return [json.loads(r[0])["segment_id"] for r in rows]

        for q in ("GPU", "gpu", "方案", "转义", '"与反斜杠\\', "_%", "v0.2.3", "不存在的词"):
            got = self.wb.search_meeting(self.owner, mid, q)
            exp = oracle(mid, q)
            self.assertEqual([s["segment_id"] for s in got["segments"]], exp[:20], f"small query={q!r}")
            self.assertEqual(got["segment_total"], len(exp), f"small total query={q!r}")
            # Out-of-range offset still returns exact segment_total.
            far = self.wb.search_meeting(self.owner, mid, q, segment_offset=50)
            self.assertEqual(far["segments"], [])
            self.assertEqual(far["segment_total"], len(exp))

        # Large meeting (>3000 segments) exercises BOTH clean FTS5 and dirty-row UNION ALL paths!
        big = self.wb.create(self.owner, NewMeeting(title="超长会议搜索", data_scope="synthetic"))
        bmid = big["id"]
        with self.store.transaction() as db:
            for i in range(3100):
                txt = f"超长句段 {i} " + ("星桥网关指标" if i % 100 == 0 else "常规讨论")
                self.store._put(db, "wb_segment", f"{bmid}:b-{i:04d}", {
                    "id": f"b-{i:04d}", "segment_id": f"b-{i:04d}", "meeting_id": bmid,
                    "type": "transcript.final", "revision": 1, "event_seq": i + 1, "text": txt,
                })
        self.store.flush_dirty_segment_fts()
        # Clean FTS path (>3000 segments)
        got_clean = self.wb.search_meeting(self.owner, bmid, "星桥网关")
        exp_clean = oracle(bmid, "星桥网关")
        self.assertEqual(got_clean["segment_total"], len(exp_clean))
        self.assertEqual([s["segment_id"] for s in got_clean["segments"]], exp_clean[:20])

        # Insert 3 dirty segments WITHOUT flushing FTS -> UNION ALL path must match oracle!
        with self.store.transaction() as db:
            for k in range(3):
                self.store._put(db, "wb_segment", f"{bmid}:dirty-{k}", {
                    "id": f"dirty-{k}", "segment_id": f"dirty-{k}", "meeting_id": bmid,
                    "type": "transcript.final", "revision": 1, "event_seq": 4000 + k, "text": "新增星桥网关变更",
                })
        got_dirty = self.wb.search_meeting(self.owner, bmid, "星桥网关")
        exp_dirty = oracle(bmid, "星桥网关")
        self.assertEqual(got_dirty["segment_total"], len(exp_dirty))
        self.assertEqual([s["segment_id"] for s in got_dirty["segments"]], exp_dirty[:20])

    # ------------------------------------------------------------------
    # 4a, 4b, 4h. EXPLAIN QUERY PLAN for all new indexes & OR-split DELETE
    # ------------------------------------------------------------------
    def test_04_explain_query_plans_without_analyze_and_delete_or_split(self):
        m = self.wb.create(self.owner, NewMeeting(title="索引计划核验", data_scope="synthetic"))
        mid = m["id"]
        with self.store.transaction() as db:
            for i in range(60):
                self.store._put(db, "wb_meeting", f"m-idx-{i:03d}", {
                    "id": f"m-idx-{i:03d}", "project_id": self.pid, "state": "ended",
                    "audio_import": {"audio_digest": f"{i:064x}", "original_state": "saved", "state": "completed"},
                })
            db.executemany(
                "INSERT INTO events VALUES(?,?,?,?)",
                [(mid, 100 + i, f"ev-{i}", json.dumps({"type": "transcript.final"})) for i in range(200)],
            )

        # Notice: NO ANALYZE after data growth — plans must STILL choose the exact sparse partial indexes!
        speech_plan = self._explain(
            "SELECT data FROM events WHERE meeting=? AND json_extract(data,'$.type') "
            "IN ('asr.error','asr.status','asr.gap','audio.error','audio.gap') ORDER BY seq",
            (mid,),
        )
        self.assertIn("idx_events_speech_diag", speech_plan)

        audio_plan = self._explain(
            """SELECT data FROM records INDEXED BY idx_wb_m_audio_digest
               WHERE kind='wb_meeting' AND id != ?
               AND json_extract(data,'$.project_id')=? AND json_extract(data,'$.audio_import.audio_digest')=?
               AND json_extract(data,'$.audio_import.audio_digest') IS NOT NULL
               AND json_extract(data,'$.state') IN ('active','ended')
               AND (json_extract(data,'$.audio_import.original_state')='saved'
                    OR json_extract(data,'$.audio_import.state')='processing')
               ORDER BY coalesce(json_extract(data,'$.audio_import.original_state')='saved',0) DESC, id LIMIT 1""",
            ("", self.pid, f"{10:064x}"),
        )
        self.assertIn("idx_wb_m_audio_digest", audio_plan)

        interim_count_plan = self._explain(
            "SELECT COUNT(*), COALESCE(SUM(LENGTH(data)), 0) FROM events WHERE json_extract(data,'$.type')='transcript.interim'"
        )
        self.assertIn("idx_events_interim", interim_count_plan)

        interim_del_plan = self._explain(
            "SELECT rowid FROM events WHERE json_extract(data,'$.type')='transcript.interim' LIMIT 10000"
        )
        self.assertIn("idx_events_interim", interim_del_plan)

        del_pk_plan = self._explain(
            "DELETE FROM records WHERE kind=? AND id>=? AND id<?",
            ("wb_segment", mid + ":", mid + ";"),
        )
        self.assertIn("sqlite_autoindex_records_1", del_pk_plan)
        del_mid_plan = self._explain(
            "DELETE FROM records WHERE kind=? AND json_extract(data,'$.meeting_id')=?",
            ("wb_segment", mid),
        )
        self.assertIn("idx_records_meeting_id", del_mid_plan)

        # Functional test: delete_meeting removes both id-prefixed and meeting_id-only rows!
        from live.meeting_archive import SUMMARY_REVISION_RECORD
        with self.store.transaction() as db:
            self.store._put(db, "wb_segment", f"{mid}:prefixed", {
                "id": "prefixed", "meeting_id": mid, "type": "transcript.final", "text": "a", "revision": 1, "event_seq": 1,
                "capture_epoch": "manual", "source": "manual", "received_at": 1000.0,
            })
            self.store._put(db, "wb_retranscript", "legacy-unprefixed-id", {
                "id": "legacy-unprefixed-id", "meeting_id": mid, "text": "b",
            })
            self.store._put(db, SUMMARY_REVISION_RECORD, f"{mid}:rev1", {"meeting_id": mid})
        self.wb.control(self.owner, mid, "end")
        self.wb.delete_meeting(self.owner, mid, mid)
        with self.store.read_transaction() as db:
            self.assertIsNone(db.execute("SELECT 1 FROM records WHERE kind='wb_segment' AND id=?", (f"{mid}:prefixed",)).fetchone())
            self.assertIsNone(db.execute("SELECT 1 FROM records WHERE kind='wb_retranscript' AND id='legacy-unprefixed-id'").fetchone())
            self.assertIsNone(db.execute("SELECT 1 FROM records WHERE kind=? AND id=?", (SUMMARY_REVISION_RECORD, f"{mid}:rev1")).fetchone())

    # ------------------------------------------------------------------
    # 4c. publish_index JOIN meta parity + single call after archive_meeting
    # ------------------------------------------------------------------
    def test_04c_publish_index_meta_join_and_no_duplicate_publish_after_archive(self):
        m = self.wb.create(self.owner, NewMeeting(title="索引发布验证", data_scope="synthetic"))
        mid = m["id"]
        self.wb.utterance(self.owner, mid, Utterance(segment_id="s1", text="原始发言内容需要核实"))
        q = self.wb.question(self.owner, mid, NewQuestion(title="含[方括号]\n换行的标题"))
        with self.store.transaction() as db:
            mm = self.store._get(db, "wb_meeting", mid)
            self.store._put(db, "wb_document", "doc-1", {
                "id": "doc-1", "meeting_id": mid, "question_id": q["id"], "question_version": 2,
                "state": "saved", "basis_stale": True, "path": f"{mm['directory']}/q-doc-1.md",
                "hash": "h1", "created_at": 100.0, "content": "超大文档内容" * 5000,
            })
        self.assertEqual(self.wb.publish_index(mid), "saved")
        with self.store.read_transaction() as db:
            mm = self.store._get(db, "wb_meeting", mid)
            idx_text = (self.root / "meetings" / mm["index_path"]).read_text(encoding="utf-8")
        self.assertIn("- [含（方括号） 换行的标题](q-doc-1.md) · v2 · saved · 依据已更正", idx_text)

        # correct_transcript must call publish_index exactly ONCE (via archive_meeting), not twice!
        seg_id = self.wb.snapshot(self.owner, mid)["segments"][0]["segment_id"]
        self.wb.control(self.owner, mid, "end")
        from live.workbench_contracts import TranscriptCorrection
        with patch.object(self.wb, "publish_index", wraps=self.wb.publish_index) as spy_pub:
            self.wb.correct_transcript(
                self.owner, mid, seg_id,
                TranscriptCorrection(text="更正后的发言内容", expected_revision=1),
            )
            self.assertEqual(spy_pub.call_count, 1)

    # ------------------------------------------------------------------
    # 4d. Workbench.claim windowed context parity (with disputed + reordered)
    # ------------------------------------------------------------------
    def test_04d_claim_windowed_matches_full_ordered_with_disputed_and_reordered(self):
        m = self.wb.create(self.owner, NewMeeting(title="claim窗口等价性", data_scope="synthetic"))
        mid = m["id"]
        with self.store.transaction() as db:
            mm = self.store._get(db, "wb_meeting", mid)
            mm["data_scope"] = "real"
            mm["permissions"] = {"model": True, "search": True, "auto_search": True}
            self.wb._save(db, mm)
            # Create 40 segments with disputed rows and out-of-order transcript_order.
            for i in range(1, 41):
                seg = {
                    "id": f"seg-{i:02d}", "segment_id": f"seg-{i:02d}", "meeting_id": mid,
                    "type": "transcript.final", "revision": 1, "event_seq": i,
                    "text": f"普通讨论第 {i} 句", "transcript_disputed": (i in {18, 21}),
                }
                if i == 35:
                    # Reordered earlier right next to seg-20, carrying a restricted phrase!
                    seg["transcript_order"] = 17
                    seg["text"] = "这段属于公司内部机密不要外传"
                self.store._put(db, "wb_segment", f"{mid}:seg-{i:02d}", seg)

            # Verify helper matches full _ordered_final_utterances for BOTH restricted_meeting_context & _discussion_context!
            from live.source_reader import restricted_meeting_context
            full = self.wb._ordered_final_utterances(db, mm)
            for refs in (
                [{"segment_id": "seg-20", "revision": 1}],
                [{"segment_id": "seg-01", "revision": 1}, {"segment_id": "seg-40", "revision": 1}],
                [{"segment_id": "seg-10", "revision": 1}, {"segment_id": "seg-12", "revision": 1}],
            ):
                windowed = self.wb._claim_window_segments(db, mm, refs)
                q_fake = {"source_refs": refs}
                self.assertEqual(
                    restricted_meeting_context(windowed, refs),
                    restricted_meeting_context(full, refs),
                    f"restricted mismatch for {refs}",
                )
                self.assertEqual(
                    self.wb._discussion_context(db, mm, q_fake, segments=windowed),
                    self.wb._discussion_context(db, mm, q_fake, segments=full),
                    f"discussion_context mismatch for {refs}",
                )
            # Confirm seg-20 DOES detect the reordered seg-35 (at transcript_order=17, ignoring disputed seg-18)!
            self.assertTrue(
                restricted_meeting_context(
                    self.wb._claim_window_segments(db, mm, [{"segment_id": "seg-20", "revision": 1}]),
                    [{"segment_id": "seg-20", "revision": 1}],
                )
            )
            # Confirm disputed seg-18 and seg-21 are excluded from window!
            win20_ids = {s["id"] for s in self.wb._claim_window_segments(db, mm, [{"segment_id": "seg-20", "revision": 1}])}
            self.assertNotIn("seg-18", win20_ids)
            self.assertNotIn("seg-21", win20_ids)

    # ------------------------------------------------------------------
    # 4e. invalidate_detection_tasks_batch equivalence
    # ------------------------------------------------------------------
    def test_04e_invalidate_detection_tasks_batch_equivalence(self):
        m = self.wb.create(self.owner, NewMeeting(title="批量失效检测任务", data_scope="synthetic"))
        mid = m["id"]
        with self.store.transaction() as db:
            mm = self.store._get(db, "wb_meeting", mid)
            tasks = [
                {
                    "id": "t-partial-running", "meeting_id": mid, "state": "running", "attempts": 2,
                    "source_refs": [
                        {"segment_id": "s1", "revision": 1},
                        {"segment_id": "s2", "revision": 1},
                        {"segment_id": "s3", "revision": 1},
                    ],
                },
                {
                    "id": "t-all-gone", "meeting_id": mid, "state": "pending", "attempts": 1,
                    "source_refs": [{"segment_id": "s1", "revision": 1}, {"segment_id": "s2", "revision": 1}],
                },
                {
                    "id": "t-terminal", "meeting_id": mid, "state": "dismissed", "attempts": 1,
                    "source_refs": [{"segment_id": "s1", "revision": 1}],
                },
            ]
            for t in tasks:
                self.store._put(db, "wb_detection_task", t["id"], t)

            self.wb.invalidate_detection_tasks_batch(db, mm, {"s1": 2, "s2": 2})

            t1 = self.store._get(db, "wb_detection_task", "t-partial-running")
            self.assertEqual(t1["state"], "pending")
            self.assertEqual(t1["attempts"], 1)  # decremented once, not twice
            self.assertEqual(t1["source_refs"], [{"segment_id": "s3", "revision": 1}])
            self.assertEqual(len(t1["original_source_refs"]), 3)

            t2 = self.store._get(db, "wb_detection_task", "t-all-gone")
            self.assertEqual(t2["state"], "superseded")
            self.assertEqual(t2["source_refs"], [])

            t3 = self.store._get(db, "wb_detection_task", "t-terminal")
            self.assertEqual(t3["state"], "dismissed")

    # ------------------------------------------------------------------
    # 4f. meeting_ask.purge_meeting RETURNING id targeted recompute
    # ------------------------------------------------------------------
    def test_04f_ask_purge_meeting_returning_id_only_touches_affected_sessions(self):
        with self.store.transaction() as db:
            # 1) Bound session with only target meeting turn -> deleted
            self.store._put(db, "wb_ask_session", "s-bound", {
                "id": "s-bound", "project": self.pid, "owner": self.owner["id"],
                "title": "将被删除", "meeting_id": "m-del",
            })
            self.store._put(db, "wb_ask_turn", "s-bound:t1", {
                "id": "t1", "project": self.pid, "sequence": 1, "status": "completed",
                "question": "涉及目标会议", "meeting_id": "m-del",
            })
            # 2) Cross-meeting session citing m-del in turn 1 and keeping turn 2 -> title updated
            self.store._put(db, "wb_ask_session", "s-cross", {
                "id": "s-cross", "project": self.pid, "owner": self.owner["id"],
                "title": "第一问旧标题", "meeting_id": None,
            })
            self.store._put(db, "wb_ask_turn", "s-cross:t1", {
                "id": "t1", "project": self.pid, "sequence": 1, "status": "completed",
                "question": "第一问旧标题", "citations": [{"meeting_id": "m-del"}],
            })
            self.store._put(db, "wb_ask_turn", "s-cross:t2", {
                "id": "t2", "project": self.pid, "sequence": 2, "status": "completed",
                "question": "保留的第二问标题", "meeting_id": "m-other",
            })
            # 3) Unrelated session -> completely untouched
            self.store._put(db, "wb_ask_session", "s-other", {
                "id": "s-other", "project": self.pid, "owner": self.owner["id"],
                "title": "无关会话标题", "meeting_id": "m-other",
            })
            self.store._put(db, "wb_ask_turn", "s-other:t1", {
                "id": "t1", "project": self.pid, "sequence": 1, "status": "completed",
                "question": "无关问题", "meeting_id": "m-other",
            })

            self.wb.meeting_ask.purge_meeting(db, "m-del", self.pid)

            self.assertIsNone(db.execute("SELECT 1 FROM records WHERE kind='wb_ask_session' AND id='s-bound'").fetchone())
            s_cross = self.store._get(db, "wb_ask_session", "s-cross")
            self.assertEqual(s_cross["title"], "保留的第二问标题")
            self.assertEqual(self.store._get(db, "wb_ask_turn", "s-cross:t1")["status"], "forgotten")
            self.assertEqual(self.store._get(db, "wb_ask_session", "s-other")["title"], "无关会话标题")

    # ------------------------------------------------------------------
    # 4g. recording_archive verify_legacy_import bounded LRU cache
    # ------------------------------------------------------------------
    def test_04g_legacy_import_audio_digest_lru_cache_hits_and_invalidates(self):
        with _LEGACY_IMPORT_DIGEST_LOCK:
            _LEGACY_IMPORT_DIGEST_CACHE.clear()
        mdir = self.root / "meetings" / "legacy-dir"
        mdir.mkdir(parents=True, exist_ok=True)
        audio_path = mdir / "01-import.m4a"
        audio_path.write_bytes(b"synthetic-audio-v1" * 1024)
        digest_v1 = hashlib.sha256(audio_path.read_bytes()).hexdigest()
        meeting = {
            "directory": "legacy-dir",
            "audio_import": {
                "original_path": "legacy-dir/01-import.m4a",
                "import_id": "imp1",
                "audio_digest": digest_v1,
            },
        }
        record = {"source": "file", "epoch": "imp1", "path": "legacy-dir/01-import.m4a", "state": "saved"}

        def verify():
            return audio_file_identity(meeting, record, self.root / "meetings", verify_legacy_import=True)

        original = audio_path.stat()
        receipt = [original.st_dev, original.st_ino, original.st_size, original.st_mtime_ns]

        def rewrite_preserving_mtime():
            if sys.platform.startswith("linux"):
                time.sleep(0.02)  # Linux filesystems can stamp ctime on coarse clock ticks.
            audio_path.write_bytes(b"synthetic-audio-v2" * 1024)
            os.utime(audio_path, ns=(original.st_atime_ns, original.st_mtime_ns))
            changed = audio_path.stat()
            self.assertEqual([changed.st_dev, changed.st_ino, changed.st_size, changed.st_mtime_ns], receipt)

        with patch("live.recording_archive.hashlib.file_digest", wraps=hashlib.file_digest) as spy_hash:
            for _ in range(5):
                self.assertEqual(verify(), receipt)
            self.assertEqual(spy_hash.call_count, 1, "Unchanged legacy audio must hash only once")

            rewrite_preserving_mtime()
            self.assertIsNone(verify(), "A restored mtime must not hide changed audio")

        audio_path.write_bytes(b"synthetic-audio-v1" * 1024)
        os.utime(audio_path, ns=(original.st_atime_ns, original.st_mtime_ns))
        self.assertEqual(verify(), receipt)
        if sys.platform.startswith("linux"):
            time.sleep(0.02)
        if sys.platform == "darwin":
            subprocess.run(["xattr", "-w", "com.vera.synthetic.test", "1", str(audio_path)], check=True)
        elif hasattr(os, "setxattr"):
            try:
                os.setxattr(audio_path, b"user.vera_synthetic", b"1")
            except OSError:
                audio_path.chmod(0o600)
        else:
            audio_path.chmod(0o600)
        with patch("live.recording_archive.hashlib.file_digest", wraps=hashlib.file_digest) as spy_hash:
            self.assertEqual(verify(), receipt, "Metadata-only changes must allow playback")
            self.assertEqual(verify(), receipt)
            self.assertEqual(spy_hash.call_count, 1, "Refresh once after metadata changes, then reuse")

        real_hash = hashlib.file_digest

        def rewrite_after_hash(stream, algorithm):
            digest = real_hash(stream, algorithm)
            rewrite_preserving_mtime()
            return digest

        with _LEGACY_IMPORT_DIGEST_LOCK:
            _LEGACY_IMPORT_DIGEST_CACHE.clear()
        with patch("live.recording_archive.hashlib.file_digest", side_effect=rewrite_after_hash):
            self.assertIsNone(verify(), "A change during hashing must invalidate the result")
        self.assertIsNone(verify())

        # Tampering with file size/content MUST miss cache and fail verification!
        audio_path.write_bytes(b"tampered-audio-v2" * 1200)
        self.assertIsNone(audio_file_identity(meeting, record, self.root / "meetings", verify_legacy_import=True))

        # Wrong expected digest against cached file MUST still be rejected!
        audio_path.write_bytes(b"synthetic-audio-v1" * 1024)
        self.assertIsNotNone(audio_file_identity(meeting, record, self.root / "meetings", verify_legacy_import=True))
        bad_meeting = {**meeting, "audio_import": {**meeting["audio_import"], "audio_digest": "0" * 64}}
        self.assertIsNone(audio_file_identity(bad_meeting, record, self.root / "meetings", verify_legacy_import=True))

    # ------------------------------------------------------------------
    # 4h. speaker_view_status CROSS JOIN & snapshot shared bm_memo
    # ------------------------------------------------------------------
    def test_04h_speaker_view_status_cross_join_and_snapshot_shared_bm_memo(self):
        with self.store.transaction() as db:
            install_speaker_view_status(db)
            sql = db.execute(
                "SELECT sql FROM sqlite_master WHERE type='trigger' AND name=?",
                (f"{TRIGGER_PREFIX}insert",),
            ).fetchone()[0]
            self.assertIn("CROSS JOIN", sql)
            # Simulate legacy trigger without CROSS JOIN -> re-running _install upgrades it cleanly!
            legacy_sql = sql.replace("CROSS JOIN", "JOIN")
            db.execute(f"DROP TRIGGER {TRIGGER_PREFIX}insert")
            db.execute(legacy_sql)
            install_speaker_view_status(db)
            upgraded_sql = db.execute(
                "SELECT sql FROM sqlite_master WHERE type='trigger' AND name=?",
                (f"{TRIGGER_PREFIX}insert",),
            ).fetchone()[0]
            self.assertIn("CROSS JOIN", upgraded_sql)

        # Snapshot shares bm_memo + bm_config across multiple questions with memory_used.
        m = self.wb.create(self.owner, NewMeeting(title="共享记忆缓存", data_scope="synthetic"))
        mid = m["id"]
        with self.store.transaction() as db:
            for i in range(6):
                self.store._put(db, "wb_question", f"q-mem-{i}", {
                    "id": f"q-mem-{i}", "meeting_id": mid, "project_id": self.pid,
                    "title": f"问题 {i}", "state": "completed", "version": 1, "generation": 1,
                    "created_at": 100.0 + i, "updated_at": 100.0 + i, "source_refs": [],
                    "memory_used": {"entries": [{"id": "e1", "version": 1}], "conflicts": []},
                })
        with patch.object(self.wb.business_memory, "_config", wraps=self.wb.business_memory._config) as spy_cfg:
            self.wb.snapshot(self.owner, mid)
            # _config called once for shared snapshot loop (not 6 times)!
            self.assertEqual(spy_cfg.call_count, 1)

    # ------------------------------------------------------------------
    # 4i. Cold-start slimming contracts
    # ------------------------------------------------------------------
    def test_04i_cold_start_import_hygiene_and_url_validator_parity(self):
        # 1) live.store does NOT pull in live.contracts or pydantic
        out_store = subprocess.check_output(
            [sys.executable, "-B", "-c",
             f"import sys; sys.path.insert(0, {str(REPO_ROOT)!r}); import live.store; "
             "print('live.contracts' in sys.modules, 'pydantic' in sys.modules)"],
            text=True,
        ).strip()
        self.assertEqual(out_store, "False False")

        # 2) live.provider_settings.normalize_base_url does NOT pull in requests
        out_ps = subprocess.check_output(
            [sys.executable, "-B", "-c",
             f"import sys; sys.path.insert(0, {str(REPO_ROOT)!r}); "
             "from live.provider_settings import normalize_base_url; "
             "normalize_base_url('https://api.deepseek.com/v1'); "
             "print('requests' in sys.modules)"],
            text=True,
        ).strip()
        self.assertEqual(out_ps, "False")

        # 3) live.workbench_cli does NOT pull in live.business_memory
        out_cli = subprocess.check_output(
            [sys.executable, "-B", "-c",
             f"import sys; sys.path.insert(0, {str(REPO_ROOT)!r}); import live.workbench_cli; "
             "print('live.business_memory' in sys.modules)"],
            text=True,
        ).strip()
        self.assertEqual(out_cli, "False")
        self.assertIs(bm_validate_env, lf_validate_env)
        self.assertFalse(lf_validate_env({}))
        self.assertTrue(lf_validate_env({FINISHED_MEMORY_ASK_DISABLE_ENV: "1"}))

        # 4) normalize_base_url matches requests.Request.prepare().url across adversarial URLs
        import requests
        for url in (
            "https://api.deepseek.com",
            "https://api.deepseek.com:443/v1",
            "https://api.deepseek.com:/v1",
            "https://.example.com/v1",
            "https://*.example.com/v1",
            "https://example.com/v1/a%20b",
            "https://example.com/v1/a%2fb",
            "https://example.com/v1/a%61b",
            "https://example.com/v1/a%ZZb",
            "https://example.com/v1/a<b",
            "https://example.com/v1/a[0]",
            "https://example.com/v1/../v2",
            "http://[::1]:8080/v1",
        ):
            try:
                norm = normalize_base_url(url)
                our_ok = True
            except ValueError:
                norm = None
                our_ok = False
            try:
                from urllib.parse import urlsplit, urlunsplit
                p = urlsplit(url.strip())
                path = p.path.rstrip("/")
                cand = urlunsplit((p.scheme, p.netloc.lower(), path, "", ""))
                exp = cand if path else cand + "/"
                req_ok = requests.Request("POST", cand).prepare().url == exp
            except Exception:
                req_ok = False
            self.assertEqual(our_ok, req_ok, f"URL parity mismatch on {url!r}")

        # 5) workbench_backend_entry defers reference_pdf_worker import & build script excludes unused modules
        entry_src = (REPO_ROOT / "tools" / "workbench_backend_entry.py").read_text(encoding="utf-8")
        self.assertLess(entry_src.index("_PDF_WORKER_ARG"), entry_src.index("from live.reference_pdf_worker"))
        build_sh = (REPO_ROOT / "tools" / "build_workbench_backend.sh").read_text(encoding="utf-8")
        for mod in ("pygments", "setuptools", "rich", "markdown_it", "unittest"):
            self.assertIn(f"--exclude-module {mod}", build_sh)

    # ------------------------------------------------------------------
    # 5. Four adversarial stress conditions:
    #    (a) 500 meetings / 100k records scale
    #    (b) Concurrent interim writes x readers
    #    (c) 256KB low-cache constrained device
    #    (d) Mid-flight rollback & N-1 schema/trigger upgrade
    # ------------------------------------------------------------------
    def test_05_adversarial_four_conditions(self):
        # (a) Large account: 500 meetings + 100,000 synthetic rows in records/events
        m_hot = self.wb.create(self.owner, NewMeeting(title="超大账号目标会", data_scope="synthetic"))
        hot_mid = m_hot["id"]
        with self.store.transaction() as db:
            # 500 meetings
            meeting_rows = []
            for i in range(500):
                bmid = f"wb-scale-{i:04d}"
                meeting_rows.append(("wb_meeting", bmid, json.dumps({
                    "id": bmid, "project_id": self.pid, "title": f"规模会议 {i}",
                    "state": "ended", "data_scope": "synthetic", "mode": "live",
                    "directory": f"scale-{bmid[-8:]}", "output_root": str(self.root / "meetings"),
                    "seq": 100, "generation": 1, "created_at": 1000.0 + i,
                    "audio_import": {"audio_digest": f"{i:064x}", "original_state": "saved", "state": "completed"},
                })))
            db.executemany("INSERT INTO records VALUES(?,?,?)", meeting_rows)
            # 100,000 synthetic rows across events (95k) + records (5k segments)
            ev_rows = [
                (hot_mid, 1000 + i, f"ev-scale-{i}", json.dumps({
                    "id": f"{hot_mid}:{1000+i}", "seq": 1000 + i, "meeting_id": hot_mid,
                    "type": "coordinator.processed", "payload": {"i": i},
                }))
                for i in range(95000)
            ]
            ev_rows.append((hot_mid, 200000, "ev-gap-1", json.dumps({
                "id": f"{hot_mid}:200000", "seq": 200000, "meeting_id": hot_mid,
                "type": "asr.gap", "payload": {"capture_epoch": "ep-s", "source": "microphone", "code": "g1", "audio_start_ms": 0, "audio_end_ms": 500},
            })))
            db.executemany("INSERT INTO events VALUES(?,?,?,?)", ev_rows)
            seg_rows = [
                ("wb_segment", f"{hot_mid}:hs-{i:04d}", json.dumps({
                    "id": f"hs-{i:04d}", "segment_id": f"hs-{i:04d}", "meeting_id": hot_mid,
                    "type": "transcript.final", "revision": 1, "event_seq": i + 1,
                    "text": f"核心规模讨论第 {i} 句" + (" GPU 延迟" if i == 42 else ""),
                }))
                for i in range(500)
            ]
            # 4,500 distractor segments in background meetings
            for j in range(4500):
                bmid = f"wb-scale-{j % 500:04d}"
                seg_rows.append(("wb_segment", f"{bmid}:bs-{j:05d}", json.dumps({
                    "id": f"bs-{j:05d}", "segment_id": f"bs-{j:05d}", "meeting_id": bmid,
                    "type": "transcript.final", "revision": 1, "event_seq": j + 1,
                    "text": "背景会议常规讨论内容",
                })))
            db.executemany("INSERT INTO records VALUES(?,?,?)", seg_rows)
            hm = self.store._get(db, "wb_meeting", hot_mid)
            hm["capture_epochs"] = {
                "ep-s": {"state": "closed", "gaps": [{"source": "microphone", "start_ms": 0, "end_ms": 500, "code": "g1"}]},
                "ep-c": {"state": "active", "sources": ["microphone"], "gaps": []},
            }
            self.wb._save(db, hm)

        # (c) 256KB low-cache constrained device check on this 100k-row DB!
        with self.store.read_transaction() as db:
            db.execute("PRAGMA cache_size=-256")
            hm = self.store._get(db, "wb_meeting", hot_mid)
            gaps = self.wb._speech_gaps(db, hm)
            self.assertEqual(len(gaps), 1)
            src = self.wb._audio_source(db, self.pid, f"{499:064x}")
            self.assertEqual(src["id"], "wb-scale-0499")
            # Restore cache_size on pooled read connection
            db.execute(f"PRAGMA cache_size={SQLITE_CACHE_SIZE_KIB}")

        res_gpu = self.wb.search_meeting(self.owner, hot_mid, "GPU")
        self.assertEqual(res_gpu["segment_total"], 1)
        self.assertEqual(res_gpu["segments"][0]["segment_id"], "hs-0042")

        # (b) Concurrent interim writes x readers under MinutesFence
        self.wb.audio(
            self.agent, hot_mid,
            AudioEvent(
                meeting_id=hot_mid, occurred_at="2026-12-26T10:00:00Z", type="transcript.interim",
                source="microphone", capture_epoch="ep-c", stream_id="mic-c", segment_id="c-1",
                revision=1, seq=1, text="并发起步", audio_start_ms=0, audio_end_ms=200,
            ),
        )
        with self.store.read_transaction(fenced=True) as db:
            tok_start = self.store._minutes_restore_fence.token(db)
        stop = threading.Event()
        errors = []
        reads_done = [0]

        def _concurrent_reader():
            try:
                while not stop.is_set():
                    self.store.authenticate(self.owner_token)
                    self.wb.search_meeting(self.owner, hot_mid, "GPU")
                    reads_done[0] += 1
            except Exception as exc:
                errors.append(exc)

        rt = threading.Thread(target=_concurrent_reader)
        rt.start()
        try:
            for rev in range(2, 27):
                self.wb.audio(
                    self.agent, hot_mid,
                    AudioEvent(
                        meeting_id=hot_mid, occurred_at="2026-12-26T10:00:00Z", type="transcript.interim",
                        source="microphone", capture_epoch="ep-c", stream_id="mic-c", segment_id="c-1",
                        revision=rev, seq=rev, text=f"并发流式文本 {rev}", audio_start_ms=0, audio_end_ms=200 + rev * 40,
                    ),
                )
        finally:
            stop.set()
            rt.join(timeout=10)
        self.assertEqual(errors, [])
        self.assertGreater(reads_done[0], 0)
        with self.store.read_transaction(fenced=True) as db:
            self.assertEqual(self.store._minutes_restore_fence.token(db), tok_start)

        # (d) Mid-flight transaction rollback leaves auth version & witness intact,
        #     and N-1 legacy triggers upgrade cleanly in place!
        auth_v_before_rb = self.store._auth_version
        with self.assertRaises(RuntimeError):
            with self.store.transaction() as db:
                mem = self.store._get(db, "member", self.owner["id"])
                mem["name"] = "不会提交的修改"
                self.store._put(db, "member", self.owner["id"], mem)
                raise RuntimeError("simulated mid-flight crash")
        self.assertEqual(self.store._auth_version, auth_v_before_rb)
        self.assertEqual(self.store.authenticate(self.owner_token)["name"], self.owner["name"])

        # Simulate N-1 DB with legacy v4 segment triggers & legacy wm_guard_ref_update (without interim exclusion)
        self.store.close()
        raw_db = sqlite3.connect(self.db_path)
        try:
            raw_db.execute("DROP TRIGGER IF EXISTS trg_wb_seg_meta_ins_v5")
            raw_db.execute("DROP TRIGGER IF EXISTS trg_wb_seg_meta_upd_v5")
            raw_db.execute("DROP TRIGGER IF EXISTS trg_wb_seg_meta_del_v5")
            raw_db.execute(
                "CREATE TRIGGER trg_wb_seg_meta_ins_v4 AFTER INSERT ON records WHEN NEW.kind='wb_segment' "
                "BEGIN INSERT OR REPLACE INTO wb_segment_fts_state(id, dirty) VALUES (NEW.id, 1); END"
            )
            raw_db.execute("DROP TRIGGER IF EXISTS wm_guard_ref_update")
            raw_db.execute(
                "CREATE TRIGGER wm_guard_ref_update AFTER UPDATE ON records WHEN OLD.kind='wb_segment' "
                "BEGIN UPDATE wb_minutes_witness SET token=lower(hex(randomblob(32))) WHERE singleton=1; END"
            )
            raw_db.commit()
        finally:
            raw_db.close()

        app_upg = create_app(
            self.db_path,
            {
                "TESTING": False,
                "WORKBENCH_ROOT": self.root / "meetings",
                "WORKBENCH_CAPABILITIES": {"minutes_v2": True},
            },
        )
        st_upg = app_upg.extensions["live_store"]
        self.addCleanup(st_upg.close)
        with st_upg.read_transaction() as db:
            trgs = {
                r[0]: r[1] or ""
                for r in db.execute("SELECT name, sql FROM sqlite_master WHERE type='trigger'")
            }
            self.assertIn("trg_wb_seg_meta_ins_v5", trgs)
            self.assertNotIn("trg_wb_seg_meta_ins_v4", trgs)
            self.assertIn("'transcript.interim'", trgs["wm_guard_ref_update"])
            # Interim segment stays in wb_segment_meta, NOT in wb_segment_fts_state
            self.assertEqual(
                db.execute("SELECT COUNT(*) FROM wb_segment_fts_state WHERE id LIKE '%:c-1'").fetchone()[0],
                0,
            )


if __name__ == "__main__":
    unittest.main()
