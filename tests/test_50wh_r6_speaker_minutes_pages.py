"""50WH R6-Impl-4: Speaker Verification, Minutes Page-Cache & Feishu Recent Optimization.

Covers all 5 targeted wins and all 4 harsh conditions:
  1. Huge account (5k segs / 30x15 speaker profiles / 3k tombstones / 12x500 links / 50 failed Feishu jobs)
  2. Concurrent operations (concurrent save_page + wb_segment refinement; concurrent list_profiles + revocation)
  3. Constrained device / SQLite 3.45 compat (PRAGMA cache_size=-256; EQP without USING COVERING INDEX)
  4. Mid-flight restore-fence rollback / N-1 trigger drop / permission & recording revocation fail-closed
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from live.feishu_sync import DELIVERY_VERSION, FeishuSync, _basis_hash, _result_signature, digest
from live.minutes_pipeline import catalog
from live.minutes_service import (
    _MINUTES_SOURCE_SEQ_TRIGGERS,
    _read_source_seq,
    make_projection,
    page_callbacks,
    snapshot,
    transcript_digest,
    write_run,
)
from live.speaker_ask_guard import PersonAsk, _AMBIGUOUS, _NO_EVIDENCE, local_speaker_answer
from live.speaker_attribution import (
    AttributionReference,
    SPEAKER_GRANT,
    SPEAKER_LABEL,
    SPEAKER_WINDOW,
    SpeakerAttribution,
)
from live.speaker_cleanup import SAMPLE, SpeakerCleanup
from live.speaker_confirmed_evidence import (
    HISTORY,
    HISTORY_PURPOSE,
    LINK,
    PERSON,
    EvidenceLookup,
    SpeakerConfirmedEvidence,
    _quote_signature,
)
from live.speaker_profiles import (
    PROFILE,
    ProfileControl,
    SourceWithdrawal,
    SpeakerProfiles,
    _hash,
)
from live.speaker_restore_fence import install_speaker_restore_fence
from live.speaker_subject_binding import BINDING
from live.store import LiveError, LiveStore, WB_SPK_SAMPLE_ACTIVE_WHERE, encode
from live.workbench import Workbench
from live.workbench_contracts import NewMeeting
from live_api import create_app


class Test50WHR6MinutesPageCacheAndEdits(unittest.TestCase):
    def _setup_app(self, root: Path):
        db_path = root / "state" / "wb.sqlite3"
        db_path.parent.mkdir(parents=True, exist_ok=True)
        app = create_app(
            db_path,
            {
                "TESTING": True,
                "WORKBENCH_ROOT": root / "meetings",
                "WORKBENCH_MINUTES_AUTHORITY_ROOT": root / "authority",
                "WORKBENCH_MINUTES_BACKUP_ROOT": root / "state",
                "WORKBENCH_CAPABILITIES": {"minutes_v2": True, "model_enabled": True},
            },
        )
        wb = app.extensions["workbench"]
        self.addCleanup(wb.store.close)
        creds = wb.store.seed(fixture=True)
        owner = wb.store.authenticate(next(x["token"] for x in creds["members"] if x["role"] == "owner"))
        agent = wb.store.authenticate(next(x["token"] for x in creds["members"] if x["role"] == "agent"))
        owner_token = next(x["token"] for x in creds["members"] if x["role"] == "owner")
        return app, wb, owner, agent, {"Authorization": f"Bearer {owner_token}"}

    def _seed_meeting_with_segments(self, wb, owner, seg_count: int, *, lease_id="lease-r6"):
        m = wb.create(owner, NewMeeting(title="合成长会压测", data_scope="synthetic"))
        mid = m["id"]
        with wb.store.transaction() as db:
            m_row = wb.store._get(db, "wb_meeting", mid)
            m_row["state"] = "ended"
            m_row["recordings"] = [
                {"id": "ep1:microphone", "epoch": "ep1", "source": "microphone", "started_at": 1700000000.0}
            ]
            m_row["summary"] = {"state": "running", "lease_id": lease_id}
            wb.store._put(db, "wb_meeting", mid, m_row)
            for i in range(seg_count):
                sid = f"seg-{i:05d}"
                wb.store._put(
                    db,
                    "wb_segment",
                    f"{mid}:{sid}",
                    {
                        "id": sid,
                        "segment_id": sid,
                        "meeting_id": mid,
                        "type": "transcript.final",
                        "event_seq": i + 1,
                        "revision": 1,
                        "capture_epoch": "ep1",
                        "source": "microphone",
                        "audio_start_ms": i * 2000,
                        "audio_end_ms": i * 2000 + 1800,
                        "received_at": 1700000000.0 + i * 2,
                        "text": f"合成讨论片段{i:05d}，用于核验纪要分页缓存与修订。",
                        "transcript_disputed": False,
                    },
                )
        return mid

    def _seed_minutes_run(self, wb, mid, facts):
        with wb.store.transaction() as db:
            m_now = wb.store._get(db, "wb_meeting", mid)
            m_now["summary"] = {"state": "completed"}
            wb.store._put(db, "wb_meeting", mid, m_now)
            src, _, full_digest = snapshot(wb, db, m_now)
            exp = len(catalog(src))
            rev = write_run(
                db,
                m_now,
                {"lease_id": "run-r6", "segments": src},
                {"coverage": {"segments": len(src), "expected": exp, "extract": exp, "review": exp, "complete": True}, "facts": facts},
                input_digest=full_digest,
            )
            return rev

    def test_01_huge_account_page_callbacks_export_and_minutes_edit_cache_reuse(self):
        """Condition 1 (Huge account): 5k segments, 50 pages, export writes, and minutes_edit reuse source_seq cache."""
        with tempfile.TemporaryDirectory(prefix="vera-r6-min1-") as td:
            app, wb, owner, agent, owner_h = self._setup_app(Path(td).resolve())
            mid = self._seed_meeting_with_segments(wb, owner, 5000)

            with wb.store.read_transaction(fenced=True) as db:
                m_now = wb.store._get(db, "wb_meeting", mid)
                seq_before = _read_source_seq(db)
                self.assertIsInstance(seq_before, int)
                tdigest = transcript_digest(wb, db, m_now)

            # 50 pages (50 load_page + 50 save_page = 100 transcript_digest calls) must NOT rescan final_segments!
            cbs = page_callbacks(wb, agent, {"meeting": m_now, "lease_id": "lease-r6", "minutes_transcript": tdigest})
            with patch("live.minutes_service.final_segments", side_effect=AssertionError("must hit transcript_digest_src cache")):
                for ix in range(50):
                    self.assertIsNone(cbs["load_page"]("scan", ix))
                    cbs["save_page"]("scan", ix, {"page": ix, "items": []})
                    self.assertEqual(cbs["load_page"]("scan", ix), {"page": ix, "items": []})

            # Source seq did not move across 50 wb_minutes_page writes
            with wb.store.read_transaction(fenced=True) as db:
                self.assertEqual(_read_source_seq(db), seq_before)

            # Seed run with 40 facts (including variant and rebind_task facts)
            facts = []
            for i in range(40):
                sid = f"seg-{i:05d}"
                quote = f"合成讨论片段{i:05d}，用于核验纪要分页缓存与修订。"
                f = {
                    "id": f"f-{i:03d}",
                    "kind": "action" if i % 2 == 0 else "decision",
                    "topic": f"主题{i}",
                    "text": f"合成事项{i}",
                    "fields": {"scope": f"范围{i}"},
                    "roles": {"assigned": "合成人员甲"} if i % 2 == 0 else {},
                    "status": "assigned" if i % 2 == 0 else "stated",
                    "emphasized": i < 3,
                    "mentions": 1,
                    "source_refs": [
                        {
                            "segment_id": sid,
                            "revision": 1,
                            "start": 0,
                            "end": len(quote),
                            "quote": quote,
                            "source": "microphone",
                            "start_ms": i * 2000,
                            "end_ms": i * 2000 + 1800,
                            "relation": "direct",
                            "epoch": "ep1",
                            "disputed": False,
                        }
                    ],
                }
                if i == 1:
                    f["variants"] = {
                        "quantity": [
                            {"value": "10台", "source_refs": f["source_refs"]},
                            {"value": "12台", "source_refs": f["source_refs"]},
                        ]
                    }
                if i == 2:
                    f["requires_rebind"] = True
                    f["possible_ancestors"] = ["old-anchor-1", "old-anchor-2"]
                if i == 4:
                    f["requires_rebind"] = True
                    f["possible_ancestors"] = ["old-anchor-1"]
                facts.append(f)
            rev = self._seed_minutes_run(wb, mid, facts)

            # Prime snapshot_src cache once
            with wb.store.read_transaction(fenced=True) as db:
                m_now = wb.store._get(db, "wb_meeting", mid)
                proj0 = make_projection(wb, db, m_now, owner["id"], include_local_speakers=False)
                self.assertTrue(proj0["complete"])
                synth_source_id = proj0["sections"]["sources"][0]["id"]
                self.assertTrue(synth_source_id.startswith("s-"))

            # Subsequent wb_obsidian_artifact writes + make_projection MUST hit snapshot_src cache (zero final_segments!)
            with patch("live.minutes_service.final_segments", side_effect=AssertionError("must hit snapshot_src across obsidian writes")):
                for i in range(4):
                    with wb.store.transaction() as db:
                        wb.store._put(
                            db,
                            "wb_obsidian_artifact",
                            f"art-{i}",
                            {"id": f"art-{i}", "meeting_id": mid, "project_id": owner["project_id"]},
                        )
                    with wb.store.read_transaction(fenced=True) as db:
                        m_now = wb.store._get(db, "wb_meeting", mid)
                        proj = make_projection(wb, db, m_now, owner["id"], include_local_speakers=False)
                        self.assertTrue(proj["complete"])

            # minutes_edit direct PK validation + single _build_projection_from_parts + snapshot_src cache hit
            client = app.test_client()
            with patch("live.minutes_service.final_segments", side_effect=AssertionError("must hit snapshot_src across minutes_edit")):
                # 1. Synthesized source ID returns 400 (exact parity with prior projection-based lookup)
                r_src = client.post(
                    f"/live/v2/meetings/{mid}/minutes/events",
                    json={"key": "e-src", "expected_revision": rev, "action": "confirm", "fact_id": synth_source_id, "field": "text", "value": "不可改"},
                    headers=owner_h,
                    environ_base={"REMOTE_ADDR": "127.0.0.1"},
                )
                self.assertEqual(r_src.status_code, 400)
                self.assertIn("可修订", r_src.get_json()["error"])

                # 2. Missing fact returns 404
                r_miss = client.post(
                    f"/live/v2/meetings/{mid}/minutes/events",
                    json={"key": "e-miss", "expected_revision": rev, "action": "confirm", "fact_id": "f-missing", "field": "text", "value": "不存在"},
                    headers=owner_h,
                    environ_base={"REMOTE_ADDR": "127.0.0.1"},
                )
                self.assertEqual(r_miss.status_code, 404)

                # 3. Valid confirm runs _build_projection_from_parts ONCE (not twice!)
                from live import minutes_service as ms
                orig_build = ms._build_projection_from_parts
                build_calls = [0]

                def counting_build(*a, **kw):
                    build_calls[0] += 1
                    return orig_build(*a, **kw)

                with patch.object(ms, "_build_projection_from_parts", side_effect=counting_build):
                    r_ok = client.post(
                        f"/live/v2/meetings/{mid}/minutes/events",
                        json={"key": "e-ok-1", "expected_revision": rev, "action": "confirm", "fact_id": "f-000", "field": "text", "value": "修订后合成事项0"},
                        headers=owner_h,
                        environ_base={"REMOTE_ADDR": "127.0.0.1"},
                    )
                    self.assertEqual(r_ok.status_code, 200)
                    rev = r_ok.get_json()["revision"]
                    self.assertEqual(build_calls[0], 1)

                    # 4. choose_variant runs _build_projection_from_parts ONCE
                    build_calls[0] = 0
                    r_var = client.post(
                        f"/live/v2/meetings/{mid}/minutes/events",
                        json={"key": "e-var-1", "expected_revision": rev, "action": "choose_variant", "fact_id": "f-001", "field": "quantity", "variant_index": 1},
                        headers=owner_h,
                        environ_base={"REMOTE_ADDR": "127.0.0.1"},
                    )
                    self.assertEqual(r_var.status_code, 200)
                    rev = r_var.get_json()["revision"]
                    self.assertEqual(build_calls[0], 1)

                # 5. rebind_task binds f-002 -> old-anchor-1, then rejects duplicate bind from f-004 -> old-anchor-1 (409!)
                r_rb1 = client.post(
                    f"/live/v2/meetings/{mid}/minutes/events",
                    json={"key": "e-rb-1", "expected_revision": rev, "action": "rebind_task", "fact_id": "f-002", "field": "task_lineage", "value": "old-anchor-1"},
                    headers=owner_h,
                    environ_base={"REMOTE_ADDR": "127.0.0.1"},
                )
                self.assertEqual(r_rb1.status_code, 200)
                rev = r_rb1.get_json()["revision"]
                r_rb_dup = client.post(
                    f"/live/v2/meetings/{mid}/minutes/events",
                    json={"key": "e-rb-dup", "expected_revision": rev, "action": "rebind_task", "fact_id": "f-004", "field": "task_lineage", "value": "old-anchor-1"},
                    headers=owner_h,
                    environ_base={"REMOTE_ADDR": "127.0.0.1"},
                )
                self.assertEqual(r_rb_dup.status_code, 409)

            # Unfenced read connection MUST be hard-blocked from reading wb_minutes_source_seq
            with wb.store.read_transaction(fenced=False) as db:
                with self.assertRaises(sqlite3.DatabaseError):
                    db.execute("SELECT seq FROM wb_minutes_source_seq").fetchall()

    def test_02_concurrent_save_page_and_segment_refinement_invalidates_immediately(self):
        """Condition 2 (Concurrency): wb_segment mutation mid-run bumps wb_minutes_source_seq and rejects stale page_callbacks with 409."""
        with tempfile.TemporaryDirectory(prefix="vera-r6-min2-") as td:
            _app, wb, owner, agent, _owner_h = self._setup_app(Path(td).resolve())
            mid = self._seed_meeting_with_segments(wb, owner, 200)
            with wb.store.read_transaction(fenced=True) as db:
                m_now = wb.store._get(db, "wb_meeting", mid)
                tdigest = transcript_digest(wb, db, m_now)
            cbs = page_callbacks(wb, agent, {"meeting": m_now, "lease_id": "lease-r6", "minutes_transcript": tdigest})

            refined = threading.Event()
            page_errors = []
            saved_before_refine = [0]

            def worker_pages():
                for ix in range(40):
                    try:
                        cbs["load_page"]("scan", ix)
                        cbs["save_page"]("scan", ix, {"page": ix})
                        if not refined.is_set():
                            saved_before_refine[0] += 1
                    except LiveError as exc:
                        page_errors.append((ix, exc.status))
                        return
                    if ix == 5:
                        # Let refiner mutate a segment while cache is hot
                        time.sleep(0.02)

            def worker_refine():
                while saved_before_refine[0] < 3:
                    time.sleep(0.002)
                with wb.store.transaction() as db:
                    seg = wb.store._get(db, "wb_segment", f"{mid}:seg-00010")
                    seg["revision"] = 2
                    seg["text"] = "并发精转修订后的原话文本。"
                    wb.store._put(db, "wb_segment", f"{mid}:seg-00010", seg)
                refined.set()

            t1 = threading.Thread(target=worker_pages)
            t2 = threading.Thread(target=worker_refine)
            t1.start()
            t2.start()
            t1.join(timeout=15)
            t2.join(timeout=15)
            self.assertTrue(refined.is_set())
            self.assertTrue(page_errors, "Expected 409 after concurrent segment refinement")
            self.assertEqual(page_errors[0][1], 409)

            # Even a brand-new load_page after refinement MUST reject with 409
            with self.assertRaises(LiveError) as ctx:
                cbs["load_page"]("scan", 99)
            self.assertEqual(ctx.exception.status, 409)

    def test_03_trigger_drop_fallback_and_restore_fence_409_and_low_cache(self):
        """Conditions 3 & 4: DROP TRIGGER falls back cleanly to (write_version, witness); rollback 409 holds; cache_size=-256 works."""
        with tempfile.TemporaryDirectory(prefix="vera-r6-min3-") as td:
            app, wb, owner, agent, owner_h = self._setup_app(Path(td).resolve())
            mid = self._seed_meeting_with_segments(wb, owner, 50)
            with wb.store.read_transaction(fenced=True) as db:
                db.execute("PRAGMA cache_size=-256")
                m_now = wb.store._get(db, "wb_meeting", mid)
                d0 = transcript_digest(wb, db, m_now)
                _, _, s0 = snapshot(wb, db, m_now)

            # 1. Restore-fence rollback while transcript_digest_src & snapshot_src caches are HOT -> MUST 409!
            fence = wb.store._minutes_restore_fence
            witness_file = fence.authority / fence.file_name
            orig_witness = witness_file.read_bytes()
            witness_file.write_bytes(("b" * 64 + "\n").encode("ascii"))
            try:
                cbs = page_callbacks(wb, agent, {"meeting": m_now, "lease_id": "lease-r6", "minutes_transcript": d0})
                for fn in (
                    lambda: cbs["load_page"]("scan", 0),
                    lambda: cbs["save_page"]("scan", 0, {"x": 1}),
                ):
                    with self.assertRaises(LiveError) as exc:
                        fn()
                    self.assertEqual(exc.exception.status, 409)
                with self.assertRaises(LiveError) as exc:
                    with wb.store.read_transaction(fenced=True) as db:
                        transcript_digest(wb, db, wb.store._get(db, "wb_meeting", mid))
                self.assertEqual(exc.exception.status, 409)
            finally:
                witness_file.write_bytes(orig_witness)

            # 2. N-1 DROP TRIGGER test for each trigger: must fall back cleanly and NEVER return stale digest/snapshot!
            for trg in _MINUTES_SOURCE_SEQ_TRIGGERS:
                with closing(sqlite3.connect(wb.store.path)) as ext, ext:
                    ext.execute(f"DROP TRIGGER IF EXISTS {trg}")
                with wb.store.read_transaction(fenced=True) as db:
                    self.assertIsNone(_read_source_seq(db))
                    m_now = wb.store._get(db, "wb_meeting", mid)
                    d_before = transcript_digest(wb, db, m_now)
                    _, _, s_before = snapshot(wb, db, m_now)
                # Mutate segment in-process WITHOUT the dropped trigger (same-length text edit!)
                with wb.store.transaction() as db:
                    seg = wb.store._get(db, "wb_segment", f"{mid}:seg-00001")
                    seg["text"] = seg["text"][:-1] + ("甲" if seg["text"][-1] != "甲" else "乙")
                    wb.store._put(db, "wb_segment", f"{mid}:seg-00001", seg)
                with wb.store.read_transaction(fenced=True) as db:
                    m_now = wb.store._get(db, "wb_meeting", mid)
                    d_after = transcript_digest(wb, db, m_now)
                    _, _, s_after = snapshot(wb, db, m_now)
                self.assertNotEqual(d_after, d_before, f"stale transcript_digest after dropping {trg}")
                self.assertNotEqual(s_after, s_before, f"stale snapshot after dropping {trg}")
                # Restore trigger via init(db) for next iteration
                with wb.store.transaction() as db:
                    from live.minutes_service import init as minutes_init
                    minutes_init(db)
                    self.assertIsInstance(_read_source_seq(db), int)

            # 3. Verified card (wb_question) mutation immediately bumps source_seq and invalidates snapshot_src!
            with wb.store.read_transaction(fenced=True) as db:
                m_now = wb.store._get(db, "wb_meeting", mid)
                seq_q0 = _read_source_seq(db)
                _, cards0, _ = snapshot(wb, db, m_now)
                self.assertEqual(cards0, [])
            with wb.store.transaction() as db:
                seg0 = wb.store._get(db, "wb_segment", f"{mid}:seg-00000")
                wb.store._put(
                    db,
                    "wb_question",
                    "q-r6-1",
                    {
                        "id": "q-r6-1",
                        "project_id": owner["project_id"],
                        "meeting_id": mid,
                        "title": "合成公开核验题",
                        "state": "completed",
                        "version": 1,
                        "generation": 1,
                        "evidence_need": "public",
                        "detection_context": "meeting",
                        "answer_context": "no_memory",
                        "source_refs": [{"segment_id": "seg-00000", "revision": 1, "quote": seg0["text"]}],
                        "transcript_dependencies": [],
                        "result": {
                            "evidence_status": "supported",
                            "brief": {"short_answer": "公开来源已核验"},
                            "sources": [
                                {
                                    "url": "https://example.org/spec",
                                    "title": "Spec",
                                    "read_status": "read",
                                    "content_hash": "abc123",
                                    "retrieved_at": "2026-12-26T10:00:00Z",
                                }
                            ],
                        },
                    },
                )
            with wb.store.read_transaction(fenced=True) as db:
                self.assertGreater(_read_source_seq(db), seq_q0)
                m_now = wb.store._get(db, "wb_meeting", mid)
                _, cards1, _ = snapshot(wb, db, m_now)
                self.assertEqual(len(cards1), 1)

    def test_source_cache_falls_back_when_update_trigger_has_an_older_body(self):
        from live.minutes_service import init as init_minutes
        with tempfile.TemporaryDirectory() as td:
            _, wb, owner, _, _ = self._setup_app(Path(td).resolve())
            mid = self._seed_meeting_with_segments(wb, owner, 2)
            with wb.store.read_transaction(fenced=True) as db:
                meeting = wb.store._get(db, "wb_meeting", mid)
                old_digest = transcript_digest(wb, db, meeting)
                snapshot(wb, db, meeting)
            with wb.store.transaction() as db:
                db.execute("DROP TRIGGER trg_wb_min_src_upd")
                db.execute("""CREATE TRIGGER trg_wb_min_src_upd AFTER UPDATE ON records
                              WHEN NEW.kind='wb_question' BEGIN
                              UPDATE wb_minutes_source_seq SET seq=seq+1 WHERE singleton=1; END""")
                seg = wb.store._get(db, "wb_segment", mid + ":seg-00000")
                seg["text"] = "替换后的合成原话"
                wb.store._put(db, "wb_segment", mid + ":seg-00000", seg)
            with wb.store.read_transaction(fenced=True) as db:
                self.assertEqual(snapshot(wb, db, meeting)[0][0]["text"], seg["text"])
                self.assertNotEqual(transcript_digest(wb, db, meeting), old_digest)
                self.assertIsNone(_read_source_seq(db))
            with wb.store.transaction() as db:
                init_minutes(db)
                seq = _read_source_seq(db)
                self.assertIsNotNone(seq)
                wb.store._put(db, "wb_segment", mid + ":seg-00000", seg)
                self.assertGreater(_read_source_seq(db), seq)

    def test_replaced_database_is_used_by_authentication_and_the_next_writer(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            _, wb, owner, _, headers = self._setup_app(root)
            token = headers["Authorization"].split()[-1]
            self.assertEqual(wb.store.authenticate(token)["id"], owner["id"])
            path = wb.store.path
            replacement = root / "replacement.sqlite3"
            with closing(sqlite3.connect(path)) as src, closing(sqlite3.connect(replacement)) as dst:
                src.execute("PRAGMA wal_checkpoint(TRUNCATE)")
                src.backup(dst)
                with dst:
                    dst.execute("UPDATE records SET data=json_set(data, '$.enabled', 0) WHERE kind='member' AND id=?",
                                (owner["id"],))
                dst.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            os.replace(replacement, path)
            for suffix in ("-wal", "-shm"):
                Path(str(path) + suffix).unlink(missing_ok=True)
            with self.assertRaises(LiveError) as denied:
                wb.store.authenticate(token)
            self.assertEqual(denied.exception.status, 401)
            self.assertIsNone(wb.store.cached_member(owner["id"]))
            with wb.store.transaction() as db:
                self.assertEqual(db.file_identity, (path.stat().st_dev, path.stat().st_ino))
                self.assertFalse(wb.store._get(db, "member", owner["id"])["enabled"])
                wb.store._put(db, "synthetic", "write", {"visible": True})
            with closing(sqlite3.connect(path)) as db:
                self.assertTrue(wb.store._get(db, "synthetic", "write")["visible"])

    def test_03b_atomic_db_inode_replace_never_poisons_source_cache_and_reopens_probe(self):
        """Atomic os.replace of DB inode while pooled conn + _probe_conn are open must never poison snapshot_src, must reopen _probe_conn on I2, and must invalidate on subsequent external commits to I2."""
        with tempfile.TemporaryDirectory(prefix="vera-r6-min-ino-") as td:
            root = Path(td).resolve()
            _app, wb, owner, _agent, _owner_h = self._setup_app(root)
            mid = self._seed_meeting_with_segments(wb, owner, 10)
            db_path = Path(wb.store._resolved_path)

            # Checkpoint WAL so the main DB file contains all committed pages before snapshotting.
            with closing(sqlite3.connect(db_path)) as ckpt:
                ckpt.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            wb.store.sync_external_version()

            # Warm pooled fenced read connection, _probe_conn, and snapshot_src / transcript_digest_src on inode I1.
            with wb.store.read_transaction(fenced=True) as db:
                m_now = wb.store._get(db, "wb_meeting", mid)
                orig_witness = db.execute("SELECT token FROM wb_minutes_witness WHERE singleton=1").fetchone()[0]
                seq_i1 = _read_source_seq(db)
                segs_i1, _, digest_i1 = snapshot(wb, db, m_now)
                tdigest_i1 = transcript_digest(wb, db, m_now)
                self.assertEqual(segs_i1[0]["text"], "合成讨论片段00000，用于核验纪要分页缓存与修订。")

            st_i1 = os.stat(db_path)
            stat_i1 = (st_i1.st_dev, st_i1.st_ino)
            old_probe_conn = wb.store._probe_conn
            ext_ver_before = wb.store.external_version
            self.assertIsNotNone(old_probe_conn)
            self.assertEqual(wb.store._probe_conn_file_id, stat_i1)
            self.assertTrue(wb.store._fenced_read_pool)
            self.assertEqual(wb.store._fenced_read_pool[0].file_identity, stat_i1)
            cache = wb.store._minutes_query_cache
            self.assertTrue(cache._buckets["snapshot_src"])
            self.assertTrue(cache._buckets["transcript_digest_src"])

            def _build_replacement_db(target_tmp: Path, new_text: str):
                with closing(sqlite3.connect(db_path)) as src, closing(sqlite3.connect(target_tmp)) as dst:
                    src.backup(dst)
                with closing(sqlite3.connect(target_tmp)) as dst:
                    with dst:
                        raw = dst.execute(
                            "SELECT data FROM records WHERE kind='wb_segment' AND id=?",
                            (f"{mid}:seg-00000",),
                        ).fetchone()[0]
                        seg_obj = json.loads(raw)
                        seg_obj["text"] = new_text
                        dst.execute(
                            "UPDATE records SET data=? WHERE kind='wb_segment' AND id=?",
                            (encode(seg_obj), f"{mid}:seg-00000"),
                        )
                        # Keep identical witness token & source_seq (worst-case cache key collision across inodes).
                        dst.execute("UPDATE wb_minutes_witness SET token=? WHERE singleton=1", (orig_witness,))
                        dst.execute("UPDATE wb_minutes_source_seq SET seq=? WHERE singleton=1", (seq_i1,))
                    dst.execute("PRAGMA journal_mode=WAL")
                    dst.execute("PRAGMA wal_checkpoint(TRUNCATE)")

            # Atomically replace db_path (I1 -> I2) while pooled conn AND _probe_conn remain open on unlinked I1!
            replacement_i2 = db_path.with_name("wb-replacement-i2.sqlite3")
            _build_replacement_db(replacement_i2, "新节点I2原子替换后的原话文本。")
            # Only a previously checked-out transaction can remain pinned to I1.
            # Newly requested readers and writers must use I2 immediately.
            db_stale = self.enterContext(wb.store.read_transaction(fenced=True))
            m_stale = wb.store._get(db_stale, "wb_meeting", mid)
            os.replace(replacement_i2, db_path)
            for suffix in ("-wal", "-shm"):
                sidecar = Path(str(db_path) + suffix)
                if sidecar.exists():
                    sidecar.unlink()
            st_i2 = os.stat(db_path)
            stat_i2 = (st_i2.st_dev, st_i2.st_ino)
            self.assertNotEqual(stat_i2, stat_i1)

            # The old in-flight snapshot must never populate I2's cache.
            self.assertEqual(db_stale.file_identity, stat_i1)
            snapshot(wb, db_stale, m_stale)
            transcript_digest(wb, db_stale, m_stale)

            self.assertIsNotNone(wb.store._probe_conn)
            self.assertIsNot(wb.store._probe_conn, old_probe_conn)
            self.assertEqual(wb.store._probe_conn_file_id, stat_i2)
            self.assertGreater(wb.store.external_version, ext_ver_before)
            for bucket in ("snapshot_src", "transcript_digest_src", "snapshot", "transcript_digest"):
                self.assertEqual(len(cache._buckets[bucket]), 0, f"stale pooled conn poisoned {bucket}")

            snapshot(wb, db_stale, m_stale)
            transcript_digest(wb, db_stale, m_stale)
            for bucket in ("snapshot_src", "transcript_digest_src", "snapshot", "transcript_digest"):
                self.assertEqual(len(cache._buckets[bucket]), 0, f"second read on stale conn poisoned {bucket}")

            # Fresh pooled readers must serve I2 without manual draining.
            with wb.store.read_transaction(fenced=True) as db_first:
                self.assertEqual(db_first.file_identity, stat_i2)
                with wb.store.read_transaction(fenced=True) as db_i2:
                    self.assertEqual(db_i2.file_identity, stat_i2)
                    m_i2 = wb.store._get(db_i2, "wb_meeting", mid)
                    segs_i2, _, digest_i2 = snapshot(wb, db_i2, m_i2)
                    tdigest_i2 = transcript_digest(wb, db_i2, m_i2)
                    self.assertEqual(segs_i2[0]["text"], "新节点I2原子替换后的原话文本。")
                    self.assertNotEqual(digest_i2, digest_i1)
                    self.assertNotEqual(tdigest_i2, tdigest_i1)

                # Confirm snapshot_src & transcript_digest_src are populated under stat_i2 and serve cache hits cleanly.
                self.assertTrue(cache._buckets["snapshot_src"])
                self.assertTrue(cache._buckets["transcript_digest_src"])
                with patch("live.minutes_service.final_segments", side_effect=AssertionError("expected cache hit on I2")):
                    with wb.store.read_transaction(fenced=True) as db_i2_hit:
                        self.assertEqual(db_i2_hit.file_identity, stat_i2)
                        m_i2_hit = wb.store._get(db_i2_hit, "wb_meeting", mid)
                        segs_hit, _, digest_hit = snapshot(wb, db_i2_hit, m_i2_hit)
                        tdigest_hit = transcript_digest(wb, db_i2_hit, m_i2_hit)
                        self.assertEqual(segs_hit[0]["text"], "新节点I2原子替换后的原话文本。")
                        self.assertEqual(digest_hit, digest_i2)
                        self.assertEqual(tdigest_hit, tdigest_i2)

                # (c): Subsequent external commit on I2 (even keeping source_seq & witness identical!) MUST immediately
                # invalidate snapshot_src & transcript_digest_src via reopened _probe_conn on I2!
                with closing(sqlite3.connect(db_path)) as ext, ext:
                    raw = ext.execute(
                        "SELECT data FROM records WHERE kind='wb_segment' AND id=?",
                        (f"{mid}:seg-00000",),
                    ).fetchone()[0]
                    seg_obj = json.loads(raw)
                    seg_obj["text"] = "新节点I2外部提交后的最新原话。"
                    ext.execute(
                        "UPDATE records SET data=? WHERE kind='wb_segment' AND id=?",
                        (encode(seg_obj), f"{mid}:seg-00000"),
                    )
                    ext.execute("UPDATE wb_minutes_witness SET token=? WHERE singleton=1", (orig_witness,))
                    ext.execute("UPDATE wb_minutes_source_seq SET seq=? WHERE singleton=1", (seq_i1,))

                with wb.store.read_transaction(fenced=True) as db_i2_after:
                    self.assertEqual(db_i2_after.file_identity, stat_i2)
                    m_i2_after = wb.store._get(db_i2_after, "wb_meeting", mid)
                    segs_after, _, digest_after = snapshot(wb, db_i2_after, m_i2_after)
                    tdigest_after = transcript_digest(wb, db_i2_after, m_i2_after)
                    self.assertEqual(segs_after[0]["text"], "新节点I2外部提交后的最新原话。")
                    self.assertNotEqual(digest_after, digest_i2)
                    self.assertNotEqual(tdigest_after, tdigest_i2)

                ext_ver_i2 = wb.store.external_version
                wb.store.sync_external_version()
                self.assertGreater(wb.store.external_version, ext_ver_i2)
                self.assertEqual(len(cache._buckets["snapshot_src"]), 0)

                # Mid-transaction atomic replacement (I2 -> I3 during final_segments): _source_cache_still_valid
                # must reject caching I2's data under I2 or I3!
                replacement_i3 = db_path.with_name("wb-replacement-i3.sqlite3")
                _build_replacement_db(replacement_i3, "新节点I3事务中替换原话。")
                from live import minutes_service as ms
                orig_final_segments = ms.final_segments
                swapped_mid_tx = [False]

                def swap_during_scan(*a, **kw):
                    res = orig_final_segments(*a, **kw)
                    if not swapped_mid_tx[0]:
                        swapped_mid_tx[0] = True
                        os.replace(replacement_i3, db_path)
                        for suffix in ("-wal", "-shm"):
                            sidecar = Path(str(db_path) + suffix)
                            if sidecar.exists():
                                sidecar.unlink()
                    return res

                orig_still_valid = ms._source_cache_still_valid
                still_valid_results = []

                def track_still_valid(*a, **kw):
                    ok = orig_still_valid(*a, **kw)
                    still_valid_results.append(ok)
                    return ok

                with patch.object(ms, "final_segments", side_effect=swap_during_scan), patch.object(
                    ms, "_source_cache_still_valid", side_effect=track_still_valid
                ):
                    with wb.store.read_transaction(fenced=True) as db_mid:
                        self.assertEqual(db_mid.file_identity, stat_i2)
                        m_mid = wb.store._get(db_mid, "wb_meeting", mid)
                        snapshot(wb, db_mid, m_mid)

                self.assertTrue(swapped_mid_tx[0])
                self.assertEqual(still_valid_results, [False])
                st_i3 = os.stat(db_path)
                stat_i3 = (st_i3.st_dev, st_i3.st_ino)
                self.assertNotEqual(stat_i3, stat_i2)
                self.assertEqual(wb.store._probe_conn_file_id, stat_i3)
                for bucket in ("snapshot_src", "transcript_digest_src", "snapshot", "transcript_digest"):
                    self.assertEqual(len(cache._buckets[bucket]), 0, f"mid-tx inode swap poisoned {bucket}")

            # Verify entry_files inode mismatch is rejected by both _source_cache_probe and _source_cache_still_valid.
            with wb.store.read_transaction(fenced=True) as db_i3:
                self.assertEqual(db_i3.file_identity, stat_i3)
                with wb.store.read_transaction(fenced=True) as db_fresh_i3:
                    self.assertEqual(db_fresh_i3.file_identity, stat_i3)
                    real_info = wb.store.tx_cache_context(db_fresh_i3)
                    self.assertIsNotNone(real_info)
                    clean_f, wv_f, files_f = real_info
                    bogus_entry_files = ((stat_i1[0], stat_i1[1], 0, 0, 0), files_f[1])
                    with patch.object(wb.store, "tx_cache_context", return_value=(clean_f, wv_f, bogus_entry_files)):
                        self.assertIsNone(ms._source_cache_probe(wb, db_fresh_i3))
                        self.assertFalse(
                            ms._source_cache_still_valid(
                                wb,
                                db_fresh_i3,
                                wb.store._resolved_path,
                                stat_i3,
                                wb.store.external_version,
                                _read_source_seq(db_fresh_i3),
                                wv_f,
                            )
                        )


class Test50WHR6SpeakerProfilesCleanupEvidenceAndFeishu(unittest.TestCase):
    def _seed_speaker_profiles_world(self, root: Path, *, num_profiles=30, samples_per_profile=15, num_meetings=10):
        state = root / "state"
        meetings_root = root / "meetings"
        auth = root / "authority"
        state.mkdir(parents=True, exist_ok=True)
        meetings_root.mkdir(parents=True, exist_ok=True)
        store = LiveStore(state / "wb.sqlite3")
        self.addCleanup(store.close)
        wb = Workbench(store, meetings_root, capabilities={"audio_enabled": True})
        fence = install_speaker_restore_fence(store, authority_root=auth, backup_root=state)
        self.assertTrue(fence.initialized)
        creds = store.seed(synthetic=True)
        owner = store.authenticate(next(x["token"] for x in creds["members"] if x["role"] == "owner"))
        pid, oid = owner["project_id"], owner["id"]
        speaker = SpeakerAttribution(wb, experimental=True)
        profiles = SpeakerProfiles(speaker, now=lambda: 1700001000.0)
        wb.speaker_profiles = profiles

        created = [wb.create(owner, NewMeeting(title=f"合成会议{mi}", data_scope="synthetic")) for mi in range(num_meetings)]
        total_samples = num_profiles * samples_per_profile
        per_meeting = (total_samples + num_meetings - 1) // num_meetings
        caf_paths = []
        sample_ids = []

        with store.transaction() as db:
            idx = 0
            for mi, mc in enumerate(created):
                mid = mc["id"]
                m_row = store._get(db, "wb_meeting", mid)
                mdir = m_row["directory"]
                rel_caf = f"{mdir}/01-原始音频-microphone-ep1.caf"
                caf_path = Path(m_row["output_root"]) / rel_caf
                caf_path.write_bytes(b"caff" + b"\x00" * 1024)
                caf_paths.append(caf_path)
                st = caf_path.lstat()
                closed_id = [st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns]
                sealed = _hash(json.dumps(closed_id, separators=(",", ":")))
                m_row["state"] = "ended"
                m_row["capture_epochs"] = {"ep1": {"state": "complete", "sources": ["microphone"], "gaps": []}}
                m_row["recordings"] = [
                    {
                        "id": "ep1:microphone",
                        "epoch": "ep1",
                        "source": "microphone",
                        "state": "saved",
                        "path": rel_caf,
                        "closed_identity": closed_id,
                        "duration_ms": 900000,
                        "started_at": 1700000000.0,
                    }
                ]
                store._put(db, "wb_meeting", mid, m_row)
                store._put(
                    db,
                    SPEAKER_GRANT,
                    mid,
                    {"project_id": pid, "owner_id": oid, "version": 1, "enabled": True, "activated_at": 1699999900.0},
                )
                for si in range(per_meeting):
                    if idx >= total_samples:
                        break
                    seg_id = f"s-{mi:02d}-{si:03d}"
                    start_ms = si * 6000
                    end_ms = start_ms + 4000
                    grp = f"g{si % 5}"
                    store._put(
                        db,
                        "wb_segment",
                        f"{mid}:{seg_id}",
                        {
                            "id": seg_id,
                            "segment_id": seg_id,
                            "meeting_id": mid,
                            "type": "transcript.final",
                            "event_seq": si + 1,
                            "revision": 1,
                            "capture_epoch": "ep1",
                            "source": "microphone",
                            "stream_id": "microphone-ep1",
                            "audio_start_ms": start_ms,
                            "audio_end_ms": end_ms,
                            "received_at": 1700000000.0 + si * 6,
                            "text": f"合成发言{mi}-{si}",
                        },
                    )
                    store._put(
                        db,
                        SPEAKER_WINDOW,
                        f"{mid}:ep1:microphone:{si+1:06d}",
                        {
                            "project_id": pid,
                            "authorization_version": 1,
                            "capture_epoch": "ep1",
                            "source": "microphone",
                            "stream_id": "microphone-ep1",
                            "window_number": si + 1,
                            "start_ms": start_ms,
                            "end_ms": end_ms,
                            "intervals": [{"start_ms": start_ms, "end_ms": end_ms, "quality": "speech", "anonymous_group": grp}],
                        },
                    )
                    item = {"segment_id": seg_id, "revision": 1, "epoch": "ep1", "source": "microphone", "group": grp, "state": "anonymous"}
                    prof_idx = idx // samples_per_profile
                    store._put(
                        db,
                        SPEAKER_LABEL,
                        f"{mid}:{seg_id}",
                        {
                            "project_id": pid,
                            "revision": 1,
                            "authorization_version": 1,
                            "version": 1,
                            "acoustic_basis": speaker._acoustic_basis(item),
                            "manual_group": None,
                            "display_name": f"合成人物{prof_idx:02d}",
                        },
                    )
                    prof_id = f"{prof_idx:032x}"
                    gen = f"{(idx + 1):032x}"
                    store._put(
                        db,
                        BINDING,
                        f"{mid}:{seg_id}",
                        {
                            "project_id": pid,
                            "owner_id": oid,
                            "meeting_id": mid,
                            "segment_id": seg_id,
                            "person_id": None,
                            "profile_id": prof_id,
                            "generation": gen,
                        },
                    )
                    sid_hex = f"{(0x1000 + idx):032x}"
                    sample_ids.append(sid_hex)
                    state_val = "active" if si % 3 != 0 else ("prepared" if si % 6 == 0 else "waiting_vault")
                    store._put(
                        db,
                        SAMPLE,
                        sid_hex,
                        {
                            "profile_id": prof_id,
                            "project_id": pid,
                            "owner_id": oid,
                            "meeting_id": mid,
                            "state": state_val,
                            "version": 1,
                            "vault_store_issued": True,
                            "vault_physical_version": 1,
                            "environment": "desk",
                            "consent": {
                                "basis_digest": "x",
                                "purposes": ["enroll"],
                                "expires_at": 1700099999 + idx,
                                "recorded_at": 1700000000,
                                "match_meetings": [],
                            },
                            "source": {
                                "meeting_id": mid,
                                "segment_id": seg_id,
                                "revision": 1,
                                "scope": ["ep1", "microphone", grp],
                                "grant": 1,
                                "source_range": [start_ms, end_ms],
                                "recording_id": "ep1:microphone",
                                "sealed_source": sealed,
                                "subject_generation": gen,
                            },
                        },
                    )
                    idx += 1
            for pi in range(num_profiles):
                prof_data = {"project_id": pid, "owner_id": oid, "version": 1, "inventory_version": 1, "state": "available"}
                if pi == 0:
                    prof_data["identity"] = {"version": 1, "display_name": "自定义称呼", "alias": None, "organization": None, "is_self": False}
                store._put(db, PROFILE, f"{pi:032x}", prof_data)
        return store, wb, owner, profiles, caf_paths, sample_ids, fence

    def test_profile_list_during_revocation_waits_for_the_committed_snapshot(self):
        with tempfile.TemporaryDirectory(prefix="vera-profile-read-") as td:
            _, _, owner, profiles, _, ids, fence = self._seed_speaker_profiles_world(
                Path(td).resolve(), num_profiles=2, samples_per_profile=2, num_meetings=1,
            )
            published = threading.Event()
            reader_checked = threading.Event()
            seal, read = fence.seal, fence._read

            def hold_publication(db):
                seal(db)
                if not published.is_set():
                    published.set()
                    self.assertTrue(reader_checked.wait(5))

            def observe_read(directory):
                marker = read(directory)
                if published.is_set():
                    reader_checked.set()
                return marker

            # Hold the writer between independent publication and SQLite COMMIT.
            with patch.object(fence, "seal", hold_publication), patch.object(fence, "_read", observe_read):
                with ThreadPoolExecutor(2) as pool:
                    revoke = pool.submit(profiles.remove_source, owner, ids[0], SourceWithdrawal(expected_sample_version=1))
                    self.assertTrue(published.wait(5))
                    listing = pool.submit(profiles.list_profiles, owner)
                    self.assertEqual(revoke.result(timeout=6)["state"], "cleanup_pending")
                    result = listing.result(timeout=6)
            self.assertEqual(result, profiles.list_profiles(owner))
            self.assertEqual(len(result["profiles"]), 2)
            self.assertEqual(sum(p["samples"]["cleanup_pending"] for p in result["profiles"]), 1)

    def test_profile_details_rechecks_after_commit_during_sample_verification(self):
        with tempfile.TemporaryDirectory(prefix="vera-profile-read-") as td:
            _, _, owner, profiles, _, ids, _ = self._seed_speaker_profiles_world(
                Path(td).resolve(), num_profiles=1, samples_per_profile=3, num_meetings=1,
            )
            pid = f"{0:032x}"
            verify = profiles._verify_samples_batch
            committed = []
            with ThreadPoolExecutor(1) as pool:
                def verify_while_revoking(db, samples, **kwargs):
                    # Each withdrawal lands after a validated snapshot. Even
                    # during a re-read, scanning must not hold the writer slot.
                    verified = verify(db, samples, **kwargs)
                    if len(committed) < 2:
                        sid = ids[len(committed)]
                        change = SourceWithdrawal(expected_sample_version=1)
                        result = pool.submit(profiles.remove_source, owner, sid, change).result(timeout=5)
                        committed.append(result["state"])
                    return verified

                with patch.object(profiles, "_verify_samples_batch", verify_while_revoking):
                    result = profiles.details(owner, pid)
            self.assertEqual(committed, ["cleanup_pending", "cleanup_pending"])
            self.assertEqual(result, profiles.details(owner, pid))
            self.assertEqual(result["current_valid_sample_count"], 1)
            self.assertEqual(result["samples"]["cleanup_pending"], 2)

    def test_04_speaker_profiles_30x15_byte_identical_tamper_fence_and_concurrency(self):
        """Item 2 + Conditions 1, 2, 3, 4: 30x15 profiles byte-identical output, low os.open, tamper/fence fail-closed, concurrent revocation."""
        with tempfile.TemporaryDirectory(prefix="vera-r6-spkp-") as td:
            store, _wb, owner, profiles, caf_paths, sample_ids, fence = self._seed_speaker_profiles_world(Path(td).resolve())

            # 1. Measure os.open on batched path (30 profiles x 15 samples = 450 samples across 10 meetings)
            orig_open = os.open
            open_cnt = [0]

            def count_open(*a, **kw):
                open_cnt[0] += 1
                return orig_open(*a, **kw)

            os.open = count_open
            try:
                batched_list = profiles.list_profiles(owner)
                batched_details_0 = profiles.details(owner, f"{0:032x}")
                batched_details_1 = profiles.details(owner, f"{1:032x}")
            finally:
                os.open = orig_open

            # Batched path verifies fence once per call (<= 15 os.open vs 4,000+ before!)
            self.assertLessEqual(open_cnt[0], 20, f"expected minimal os.open, got {open_cnt[0]}")
            self.assertEqual(len(batched_list["profiles"]), 30)

            # 2. Prove 100% BYTE-IDENTICAL output vs unbatched _source_current fallback path!
            orig_sc = SpeakerProfiles._source_current
            profiles._source_current = lambda db, s: orig_sc(profiles, db, s)
            try:
                unbatched_list = profiles.list_profiles(owner)
                unbatched_details_0 = profiles.details(owner, f"{0:032x}")
                unbatched_details_1 = profiles.details(owner, f"{1:032x}")
            finally:
                del profiles._source_current

            self.assertEqual(
                json.dumps(batched_list, sort_keys=True, ensure_ascii=False),
                json.dumps(unbatched_list, sort_keys=True, ensure_ascii=False),
            )
            self.assertEqual(
                json.dumps(batched_details_0, sort_keys=True, ensure_ascii=False),
                json.dumps(unbatched_details_0, sort_keys=True, ensure_ascii=False),
            )
            self.assertEqual(
                json.dumps(batched_details_1, sort_keys=True, ensure_ascii=False),
                json.dumps(unbatched_details_1, sort_keys=True, ensure_ascii=False),
            )

            # 3. Condition 4: Tampered audio file on disk MUST fail closed and freeze affected samples!
            caf_paths[0].write_bytes(b"tampered-audio-bytes")
            after_tamper = profiles.list_profiles(owner)
            by_pid = {p["profile_id"]: p for p in after_tamper["profiles"]}
            # Meeting 0 holds the first 45 samples (profiles 0, 1, 2) -> all 15 samples of profile 0 must be cleanup_pending!
            self.assertEqual(by_pid[f"{0:032x}"]["samples"]["cleanup_pending"], 15)
            self.assertEqual(by_pid[f"{0:032x}"]["current_valid_sample_count"], 0)
            # Unaffected profile 5 (in later meetings) stays valid!
            self.assertGreater(by_pid[f"{5:032x}"]["current_valid_sample_count"], 0)

            # 4. Condition 2: Concurrent list_profiles readers + profile revocation (forget_voice + remove_source)
            errs = []

            def reader():
                for _ in range(8):
                    try:
                        res = profiles.list_profiles(owner)
                        self.assertEqual(len(res["profiles"]), 30)
                    except Exception as exc:
                        errs.append(exc)

            def revoker():
                try:
                    profiles.control(owner, f"{5:032x}", ProfileControl(expected_profile_version=1, action="forget_voice"))
                    profiles.remove_source(owner, sample_ids[100], SourceWithdrawal(expected_sample_version=1))
                except Exception as exc:
                    errs.append(exc)

            t1 = threading.Thread(target=reader)
            t2 = threading.Thread(target=revoker)
            t1.start()
            t2.start()
            t1.join(timeout=15)
            t2.join(timeout=15)
            self.assertFalse(t1.is_alive())
            self.assertFalse(t2.is_alive())
            self.assertEqual(errs, [])
            final_by_pid = {p["profile_id"]: p for p in profiles.list_profiles(owner)["profiles"]}
            self.assertEqual(final_by_pid[f"{5:032x}"]["state"], "forgotten")
            self.assertEqual(final_by_pid[f"{5:032x}"]["samples"]["cleanup_pending"], 15)
            self.assertEqual(final_by_pid[f"{6:032x}"]["samples"]["cleanup_pending"], 1)

            # 5. Condition 4: Tampered speaker restore fence MUST fail closed!
            marker = fence.authority / fence.file_name
            orig_marker = marker.read_bytes()
            marker.write_bytes(("0" * 64 + "\n").encode("ascii"))
            try:
                with self.assertRaises(LiveError) as exc:
                    profiles.list_profiles(owner)
                self.assertEqual(exc.exception.status, 404)
            finally:
                marker.write_bytes(orig_marker)

    def test_05_speaker_cleanup_pending_indexed_vs_3k_tombstones_and_low_cache(self):
        """Item 3 + Conditions 1 & 3: SpeakerCleanup.pending uses idx_wb_spk_sample_proj_active, skips 3k tombstones, paginates >48 leased rows."""
        with tempfile.TemporaryDirectory(prefix="vera-r6-cln-") as td:
            root = Path(td).resolve()
            state, auth = root / "state", root / "authority"
            state.mkdir(parents=True)
            store = LiveStore(state / "wb.sqlite3")
            self.addCleanup(store.close)
            wb = Workbench(store, root / "meetings")
            fence = install_speaker_restore_fence(store, authority_root=auth, backup_root=state)
            self.assertTrue(fence.initialized)
            creds = store.seed(synthetic=True)
            owner = store.authenticate(next(x["token"] for x in creds["members"] if x["role"] == "owner"))
            agent = store.authenticate(next(x["token"] for x in creds["members"] if x["role"] == "agent"))
            pid, oid = owner["project_id"], owner["id"]
            now_ts = 1700001000.0
            cleanup = SpeakerCleanup(
                wb,
                roots={"managed_root": root / "reading", "authority_root": auth, "backup_root": state},
                now=lambda: now_ts,
            )

            with store.transaction() as db:
                # 3,000 historical removed tombstones
                for i in range(3000):
                    store._put(
                        db,
                        SAMPLE,
                        f"{(i + 1):032x}",
                        {
                            "profile_id": f"{1:032x}",
                            "project_id": pid,
                            "owner_id": oid,
                            "meeting_id": "m-old",
                            "version": 2,
                            "state": "removed",
                            "physical_cleanup": "verified_removed",
                        },
                    )
                # 52 currently leased cleanup_pending rows (exceeds 48-row page size!)
                for i in range(52):
                    store._put(
                        db,
                        SAMPLE,
                        f"{(0x80000 + i):032x}",
                        {
                            "profile_id": f"{1:032x}",
                            "project_id": pid,
                            "owner_id": oid,
                            "meeting_id": "m-leased",
                            "version": 2,
                            "state": "cleanup_pending",
                            "vault_store_issued": True,
                            "vault_physical_version": 1,
                            "lease": {"boot": wb.boot_id, "until": now_ts + 300},
                        },
                    )
                # 5 unleased cleanup_pending rows sorted AFTER the 52 leased rows
                expected_ids = []
                for i in range(5):
                    sid = f"{(0x90000 + i):032x}"
                    expected_ids.append(sid)
                    store._put(
                        db,
                        SAMPLE,
                        sid,
                        {
                            "profile_id": f"{1:032x}",
                            "project_id": pid,
                            "owner_id": oid,
                            "meeting_id": "m-pend",
                            "version": 2,
                            "state": "cleanup_pending",
                            "vault_store_issued": True,
                            "vault_physical_version": 1,
                        },
                    )

            # Verify EXPLAIN QUERY PLAN uses existing partial index idx_wb_spk_sample_proj_active under low cache (SQLite 3.45 compat: no COVERING assertion!)
            with store.read_transaction() as db:
                db.execute("PRAGMA cache_size=-256")
                plan = " ".join(
                    str(r[3])
                    for r in db.execute(
                        f"""EXPLAIN QUERY PLAN
                            SELECT id,data FROM records WHERE {WB_SPK_SAMPLE_ACTIVE_WHERE}
                            AND json_extract(data,'$.project_id')=?
                            AND json_extract(data,'$.state')='cleanup_pending'
                            AND json_extract(data,'$.owner_id')=?
                            ORDER BY id LIMIT 48""",
                        (pid, oid),
                    ).fetchall()
                )
                self.assertIn("idx_wb_spk_sample_proj_active", plan)

            res = cleanup.pending(agent)
            self.assertEqual([item["sample_id"] for item in res["items"]], expected_ids)

    def test_06_confirmed_evidence_local_speaker_answer_12x500_parity_and_revocation(self):
        """Item 4 + Conditions 1, 3, 4: 12x500 links, minimal os.open, exact parity, Unicode/ambiguous handling, history/fence fail-closed."""
        with tempfile.TemporaryDirectory(prefix="vera-r6-ev-") as td:
            root = Path(td).resolve()
            state, auth = root / "state", root / "authority"
            state.mkdir(parents=True)
            store = LiveStore(state / "wb.sqlite3")
            self.addCleanup(store.close)
            wb = Workbench(store, root / "meetings")
            fence = install_speaker_restore_fence(store, authority_root=auth, backup_root=state)
            self.assertTrue(fence.initialized)
            creds = store.seed(synthetic=True)
            owner = store.authenticate(next(x["token"] for x in creds["members"] if x["role"] == "owner"))
            pid, oid = owner["project_id"], owner["id"]
            now_ts = 1700100000.0
            speaker = SpeakerAttribution(wb, experimental=True)
            ev = SpeakerConfirmedEvidence(speaker, now=lambda: now_ts)

            with store.transaction() as db:
                for p_idx in range(10):
                    store._put(
                        db,
                        PERSON,
                        f"{(p_idx + 1):032x}",
                        {"owner_id": oid, "project_id": pid, "state": "active", "version": 1, "profile_id": None},
                    )
                for mi in range(12):
                    mid = f"m-hist-{mi:02d}"
                    store._put(
                        db,
                        "wb_meeting",
                        mid,
                        {
                            "id": mid,
                            "project_id": pid,
                            "title": f"历史合成会议{mi}",
                            "state": "ended",
                            "input_kind": "live",
                            "data_scope": "synthetic",
                            "created_at": now_ts - 3600,
                            "capture_epochs": {"ep1": {"state": "complete", "sources": ["microphone"], "gaps": []}},
                            "recordings": [],
                        },
                    )
                    store._put(
                        db,
                        SPEAKER_GRANT,
                        mid,
                        {"project_id": pid, "owner_id": oid, "version": 1, "enabled": True, "activated_at": now_ts - 7200},
                    )
                    allowed_by_person = {f"{(p + 1):032x}": {} for p in range(10)}
                    for si in range(500):
                        seg_id = f"s-{si:04d}"
                        start_ms = si * 3000
                        end_ms = start_ms + 2000
                        is_target = mi in (0, 5) and si < 3
                        is_dup = mi == 2 and si in (0, 1)
                        if is_target:
                            p_idx, dname = 0, "张三"
                        elif is_dup:
                            p_idx, dname = (1 if si == 0 else 2), "Ａｌｉｃｅ" if si == 0 else "alice"
                        else:
                            p_idx, dname = 3 + (si % 7), f"参会人{3 + (si % 7)}"
                        person_id = f"{(p_idx + 1):032x}"
                        grp = f"g{p_idx}"
                        seg = {
                            "id": seg_id,
                            "segment_id": seg_id,
                            "meeting_id": mid,
                            "type": "transcript.final",
                            "event_seq": si + 1,
                            "revision": 1,
                            "capture_epoch": "ep1",
                            "source": "microphone",
                            "stream_id": "microphone-ep1",
                            "audio_start_ms": start_ms,
                            "audio_end_ms": end_ms,
                            "received_at": now_ts - 3600 + si,
                            "text": f"合成原话内容{mi}-{si}",
                        }
                        store._put(db, "wb_segment", f"{mid}:{seg_id}", seg)
                        store._put(
                            db,
                            SPEAKER_WINDOW,
                            f"{mid}:ep1:microphone:{si+1:06d}",
                            {
                                "project_id": pid,
                                "authorization_version": 1,
                                "capture_epoch": "ep1",
                                "source": "microphone",
                                "stream_id": "microphone-ep1",
                                "window_number": si + 1,
                                "start_ms": start_ms,
                                "end_ms": end_ms,
                                "intervals": [{"start_ms": start_ms, "end_ms": end_ms, "quality": "speech", "anonymous_group": grp}],
                            },
                        )
                        item = {"segment_id": seg_id, "revision": 1, "epoch": "ep1", "source": "microphone", "group": grp, "state": "anonymous"}
                        store._put(
                            db,
                            SPEAKER_LABEL,
                            f"{mid}:{seg_id}",
                            {
                                "project_id": pid,
                                "revision": 1,
                                "authorization_version": 1,
                                "version": 1,
                                "acoustic_basis": speaker._acoustic_basis(item),
                                "manual_group": None,
                                "display_name": dname,
                            },
                        )
                        store._put(
                            db,
                            LINK,
                            f"{mid}:{seg_id}",
                            {
                                "meeting_id": mid,
                                "owner_id": oid,
                                "project_id": pid,
                                "person_id": person_id,
                                "segment_id": seg_id,
                                "revision": 1,
                                "attribution_version": 1,
                                "authorization_version": 1,
                                "source_signature": _quote_signature(seg),
                                "classification": "quote_only",
                                "version": 1,
                                "active": True,
                            },
                        )
                        allowed_by_person[person_id][seg_id] = 1
                    for person_id, allowed in allowed_by_person.items():
                        if allowed:
                            store._put(
                                db,
                                HISTORY,
                                f"{mid}:{person_id}",
                                {
                                    "owner_id": oid,
                                    "project_id": pid,
                                    "meeting_id": mid,
                                    "person_id": person_id,
                                    "purpose": HISTORY_PURPOSE,
                                    "enabled": True,
                                    "version": 1,
                                    "expires_at": int(now_ts) + 86400,
                                    "authorization_version": 1,
                                    "allowed": allowed,
                                },
                            )

            # 1. Measure os.open & verify exact answer under constrained cache_size=-256
            orig_open = os.open
            open_cnt = [0]

            def count_open(*a, **kw):
                open_cnt[0] += 1
                return orig_open(*a, **kw)

            q_zhang = PersonAsk(who="张三", when="今天", commitments_only=False)
            os.open = count_open
            try:
                with store.read_transaction() as db:
                    db.execute("PRAGMA cache_size=-256")
                    ans_opt, lits_opt = local_speaker_answer(db, ev, owner, None, q_zhang, read_allowed=True)
            finally:
                os.open = orig_open

            self.assertEqual(len(lits_opt), 6)
            self.assertLessEqual(open_cnt[0], 100, f"expected <=100 os.open (down from 18,000+), got {open_cnt[0]}")

            # 2. Prove exact parity against _rows(..., exact_name=None) full scan!
            with store.read_transaction() as db:
                all_rows = []
                for mi in range(12):
                    m_obj, g_obj = speaker._owner_grant(db, owner, f"m-hist-{mi:02d}")
                    all_rows.extend(ev._rows(db, owner, m_obj, g_obj, history=True, exact_name=None))
                expected_quotes = [r["quote"] for r in all_rows if r["display_name"] == "张三"]
            self.assertEqual(len(expected_quotes), 6)
            for qtext in expected_quotes:
                self.assertIn(qtext, ans_opt)

            # 3. NFKC + casefold ambiguous duplicate people ("Ａｌｉｃｅ" vs "alice") MUST return _AMBIGUOUS!
            with store.read_transaction() as db:
                ans_amb, lits_amb = local_speaker_answer(
                    db, ev, owner, None, PersonAsk(who="Alice", when="今天"), read_allowed=True
                )
            self.assertEqual(ans_amb, _AMBIGUOUS)
            self.assertEqual(lits_amb, [])

            # Lookup API parity with exact_name
            lu = ev.lookup(owner, "m-hist-02", EvidenceLookup(exact_name="Alice"))
            self.assertEqual(lu["state"], "choose_person")
            self.assertEqual(len(lu["choices"]), 2)

            # 4. Condition 4: Revoking HISTORY consent for m-hist-00 removes its 3 quotes immediately
            with store.transaction() as db:
                h0 = store._get(db, HISTORY, f"m-hist-00:{1:032x}")
                h0["enabled"] = False
                store._put(db, HISTORY, f"m-hist-00:{1:032x}", h0)
                # Tamper one segment text in m-hist-05 -> source_signature mismatch must reject it!
                s50 = store._get(db, "wb_segment", "m-hist-05:s-0000")
                s50["text"] = "被篡改的原话内容"
                store._put(db, "wb_segment", "m-hist-05:s-0000", s50)
            with store.read_transaction() as db:
                ans_rev, lits_rev = local_speaker_answer(db, ev, owner, None, q_zhang, read_allowed=True)
            self.assertEqual(len(lits_rev), 2)
            self.assertNotIn("合成原话内容0-", ans_rev)
            self.assertNotIn("被篡改", ans_rev)

            # 5. Condition 4: Tampered speaker restore fence MUST fail closed!
            marker = fence.authority / fence.file_name
            orig_marker = marker.read_bytes()
            marker.write_bytes(("f" * 64 + "\n").encode("ascii"))
            try:
                with self.assertRaises(LiveError):
                    with store.read_transaction() as db:
                        local_speaker_answer(db, ev, owner, None, q_zhang, read_allowed=True)
                with store.read_transaction() as db:
                    ans_no, lits_no = local_speaker_answer(
                        db, ev, owner, "m-hist-05", PersonAsk(who="张三", when=""), read_allowed=True
                    )
                    self.assertEqual(ans_no, _NO_EVIDENCE)
                    self.assertEqual(lits_no, [])
            finally:
                marker.write_bytes(orig_marker)

    def test_07_feishu_recent_shared_cache_multi_meeting_isolation_and_sql_reduction(self):
        """Item 5 + Conditions 1 & 3: 50 failed/unknown jobs across 2 meetings with identical segment_id, test & deleted meeting jobs."""
        with tempfile.TemporaryDirectory(prefix="vera-r6-fs-") as td:
            store = LiveStore(Path(td).resolve() / "wb.sqlite3")
            self.addCleanup(store.close)
            store.seed(fixture=True)
            owner = store.authenticate("fixture-owner-0")
            pid, oid = owner["project_id"], owner["id"]
            fs = FeishuSync(store, None)
            settings = {
                "enabled": True,
                "folder_token": "fldcnR6Test123456",
                "folder_name": "合成目录",
                "chat_id": "",
                "chat_name": "",
                "account_key": "acct-r6",
                "account_name": "合成账号",
                "authorized_by": oid,
                "revision": 1,
            }
            target_hash = digest(encode(settings))

            m_clean = {
                "id": "m-fs-clean",
                "project_id": pid,
                "title": "公开标准产品发布讨论",
                "state": "active",
                "data_scope": "real",
                "generation": 1,
                "permissions": {"allow_web_search": True},
            }
            m_restr = {
                "id": "m-fs-restr",
                "project_id": pid,
                "title": "公开标准产品发布讨论",
                "state": "active",
                "data_scope": "real",
                "generation": 1,
                "permissions": {"allow_web_search": True},
            }

            with store.transaction() as db:
                store._put(db, "wb_feishu_settings", pid, settings)
                store._put(db, "wb_meeting", m_clean["id"], m_clean)
                store._put(db, "wb_meeting", m_restr["id"], m_restr)
                # Both meetings share IDENTICAL segment_id "s000".."s019", but m_restr has restricted speech in neighbor "s001"!
                for m_obj, is_restricted in ((m_clean, False), (m_restr, True)):
                    mid = m_obj["id"]
                    for si in range(20):
                        txt = "这是内部机密不要外传的报价底线。" if (is_restricted and si == 1) else f"公开标准条款{si}技术参数。"
                        store._put(
                            db,
                            "wb_segment",
                            f"{mid}:s{si:03d}",
                            {
                                "id": f"s{si:03d}",
                                "segment_id": f"s{si:03d}",
                                "meeting_id": mid,
                                "type": "transcript.final",
                                "event_seq": si + 1,
                                "revision": 1,
                                "text": txt,
                            },
                        )
                    for qi in range(4):
                        qid = f"{mid}-q-{qi}"
                        doc_id = f"{mid}-doc-{qi}"
                        q = {
                            "id": qid,
                            "project_id": pid,
                            "meeting_id": mid,
                            "title": f"公开条款{qi}",
                            "state": "completed",
                            "version": 1,
                            "generation": 1,
                            "artifact_id": doc_id,
                            "origin": "manual",
                            "initial_request_kind": "explicit",
                            "request_kind": "explicit",
                            "evidence_need": "public",
                            "detection_context": "meeting",
                            "answer_context": "no_memory",
                            "public_query": f"公开条款{qi}",
                            "public_query_origin": "model",
                            "web_search_requested": True,
                            "source_refs": [{"segment_id": "s002", "revision": 1}],
                            "transcript_dependencies": [],
                            "result": {
                                "evidence_status": "supported",
                                "claims": [{"text": "已核验"}],
                                "brief": {"short_answer": "已核验"},
                                "meeting_evidence": [],
                            },
                        }
                        content = f"# {qid}\n公开核验结果。"
                        doc_hash = digest(content)
                        store._put(db, "wb_question", qid, q)
                        store._put(
                            db,
                            "wb_document",
                            doc_id,
                            {
                                "id": doc_id,
                                "meeting_id": mid,
                                "question_id": qid,
                                "question_version": 1,
                                "question_generation": 1,
                                "meeting_generation": 1,
                                "state": "saved",
                                "content": content,
                                "hash": doc_hash,
                            },
                        )
                        bhash = _basis_hash(db, m_obj, q)
                        for ri in range(6):
                            jid = f"job-{mid}-{qi}-{ri}"
                            store._put(
                                db,
                                "wb_feishu_job",
                                jid,
                                {
                                    "id": jid,
                                    "project_id": pid,
                                    "meeting_id": mid,
                                    "question_id": qid,
                                    "doc_id": doc_id,
                                    "doc_hash": doc_hash,
                                    "title": q["title"],
                                    "version": 1,
                                    "generation": 1,
                                    "meeting_generation": 1,
                                    "meeting_state": "active",
                                    "meeting_title_hash": digest(m_obj["title"]),
                                    "permissions_hash": digest(encode(m_obj["permissions"])),
                                    "signature": _result_signature(q),
                                    "basis_hash": bhash,
                                    "revision": 1,
                                    "target_hash": target_hash,
                                    "delivery_version": DELIVERY_VERSION,
                                    "mode": "auto",
                                    "stage": "document",
                                    "state": "failed" if ri % 2 == 0 else "unknown",
                                    "created_at": 1700000000.0 + (0 if not is_restricted else 100) + qi * 10 + ri,
                                    "updated_at": 1700000000.0 + qi * 10 + ri,
                                },
                            )
                # Add 1 failed test job + 1 failed job pointing to a deleted meeting
                store._put(
                    db,
                    "wb_feishu_job",
                    "job-test-1",
                    {
                        "id": "job-test-1",
                        "project_id": pid,
                        "title": "测试",
                        "test": True,
                        "revision": 1,
                        "target_hash": target_hash,
                        "delivery_version": DELIVERY_VERSION,
                        "mode": "auto",
                        "stage": "document",
                        "state": "failed",
                        "created_at": 1700000998.0,
                        "updated_at": 1700000998.0,
                    },
                )
                store._put(
                    db,
                    "wb_feishu_job",
                    "job-deleted-m",
                    {
                        "id": "job-deleted-m",
                        "project_id": pid,
                        "meeting_id": "m-gone",
                        "question_id": "q-gone",
                        "doc_id": "d-gone",
                        "revision": 1,
                        "target_hash": target_hash,
                        "delivery_version": DELIVERY_VERSION,
                        "mode": "auto",
                        "stage": "document",
                        "state": "failed",
                        "created_at": 1700000999.0,
                        "updated_at": 1700000999.0,
                    },
                )

            sql_cached = [0]
            with store.read_transaction() as db:
                db.execute("PRAGMA cache_size=-256")
                db.set_trace_callback(lambda _s: sql_cached.__setitem__(0, sql_cached[0] + 1))
                recent_jobs = fs.recent(owner, for_display=True, db=db)
                db.set_trace_callback(None)

                # Verify 100% parity against uncached _payload(db, job) for every single job!
                sql_uncached = [0]
                db.set_trace_callback(lambda _s: sql_uncached.__setitem__(0, sql_uncached[0] + 1))
                for job in recent_jobs:
                    if job["state"] in {"failed", "unknown"}:
                        expected_retryable = bool(fs._payload(db, job))
                        self.assertEqual(job["retryable"], expected_retryable, f"mismatch on {job['id']}")
                db.set_trace_callback(None)

            self.assertEqual(len(recent_jobs), 50)
            by_id = {j["id"]: j for j in recent_jobs}
            # Multi-meeting isolation: clean meeting is retryable=True, restricted meeting (same segment_id s002!) is retryable=False!
            self.assertTrue(by_id["job-m-fs-clean-0-0"]["retryable"])
            self.assertFalse(by_id["job-m-fs-restr-0-0"]["retryable"])
            self.assertTrue(by_id["job-test-1"]["retryable"])
            self.assertFalse(by_id["job-deleted-m"]["retryable"])
            # Significant SQL reduction (cached << uncached)
            self.assertLess(sql_cached[0] * 3, sql_uncached[0], f"cached={sql_cached[0]} vs uncached={sql_uncached[0]}")


if __name__ == "__main__":
    unittest.main()
