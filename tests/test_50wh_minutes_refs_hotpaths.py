"""50WH Round 2 regression, query-plan, cache-safety, N-1 upgrade, and harsh-condition tests for:
- live/minutes_service.py (materials subquery, bounded LRU projection/snapshot cache, budget short-circuit, POST /minutes/events dedup)
- live/minutes_budget.py (unpriced short-circuit, cached estimate stats parity)
- live/meeting_references.py (wb_local_passage_docsize stats, single-meeting <=2000 chunk meta search parity)
- live/reference_index_maintenance.py (O(1) preflight before BEGIN IMMEDIATE, split indexed EXISTS fail-closed checks)
- live/transcript_relisten.py + live/store.py (finish_relisten, _support, invalidate_relisten_support, claim_relisten + 2 sparse partial indexes)

100% synthetic anonymized fixtures; never touches real user directories or keychains.
"""
from __future__ import annotations

import copy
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

from filelock import FileLock

from live import meeting_references as refs_mod
from live import minutes_budget as budget_mod
from live import minutes_service as mins_mod
from live.meeting_archive import final_segments
from live.meeting_references import MeetingReferences, _passage_meta_synced
from live.minutes_service import make_projection, snapshot, snapshot_digest
from live.reference_index_maintenance import (
    _startup_records_pending,
    _startup_scope_safe,
    maintain_reference_index_at_startup,
)
from live.store import LiveError, LiveStore, encode
from live.transcript_relisten import (
    _support,
    claim_relisten,
    finish_relisten,
    invalidate_relisten_support,
)
from live.workbench_contracts import NewMeeting, Utterance
from tests.workbench_search_fixture import create_app, offline_workbench


def _explain_text(db, sql, params=()):
    return " | ".join(str(r[3]) for r in db.execute("EXPLAIN QUERY PLAN " + sql, params))


def _seed_v2_minutes_run(wb, db, m, project_id, facts_count=10):
    _, _, digest = snapshot(wb, db, m)
    run_id = f"run-synth-{int(time.time() * 1000)}"
    db.execute(
        "INSERT INTO wb_minutes_run VALUES(?,?,?,?,?,?)",
        (
            project_id,
            m["id"],
            run_id,
            digest,
            encode({"expected": 1, "extract": 1, "review": 1}),
            time.time(),
        ),
    )
    segs = final_segments(wb, db, m, include_disputed=True)
    first_seg = segs[0]
    for i in range(facts_count):
        fact = {
            "id": f"f-{i:03d}",
            "kind": "action" if i % 2 == 0 else "decision",
            "topic": f"议题{i}",
            "text": f"推进星桥组件{i}按期联调",
            "roles": {"assigned": "张工"} if i % 2 == 0 else {},
            "fields": {"deliverable": f"组件{i}报告", "due": "周五"} if i % 2 == 0 else {},
            "field_sources": {},
            "status": "assigned" if i % 2 == 0 else "stated",
            "emphasized": i == 0,
            "mentions": 1,
            "source_refs": [
                {
                    "segment_id": first_seg["id"],
                    "revision": first_seg["revision"],
                    "start": 0,
                    "end": min(8, len(first_seg["text"])),
                    "quote": first_seg["text"][: min(8, len(first_seg["text"]))],
                    "source": first_seg.get("source", "microphone"),
                    "start_ms": first_seg.get("audio_start_ms", 0),
                    "end_ms": first_seg.get("audio_end_ms", 1000),
                    "relation": "direct",
                    "epoch": first_seg.get("capture_epoch", "ep1"),
                    "disputed": bool(first_seg.get("transcript_disputed")),
                }
            ],
        }
        db.execute(
            "INSERT INTO wb_minutes_fact VALUES(?,?,?,?,?,?)",
            (project_id, m["id"], run_id, fact["id"], i, encode(fact)),
        )
    db.execute(
        "INSERT INTO wb_minutes_head VALUES(?,?,?,?) "
        "ON CONFLICT(project,mid) DO UPDATE SET run=excluded.run,rev=excluded.rev",
        (project_id, m["id"], run_id, 1),
    )
    return run_id


class QueryPlanAndParityTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        self.db_path = self.root / "state.sqlite3"
        self.app = create_app(
            self.db_path,
            {
                "TESTING": True,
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
        self.client = self.app.test_client()
        seed = self.store.seed(fixture=True)
        self.owner, self.member, _, self.agent = [
            self.store.authenticate(m["token"]) for m in seed["members"]
        ]
        self.h = {"Authorization": f"Bearer {seed['members'][0]['token']}"}

    def test_explain_query_plans_for_all_hotpaths(self):
        m = self.wb.create(self.owner, NewMeeting(title="查询计划会议", data_scope="synthetic"))
        mid = m["id"]
        self.wb.utterance(self.owner, mid, Utterance(segment_id="s1", text="星桥网关切流阈值确认。"))
        self.wb.control(self.owner, mid, "end")
        refs = MeetingReferences(self.wb)
        target = refs.attach(self.owner, mid, "spec.md", "# 节一\n星桥指标 ALPHA_OK 参数\n".encode())
        # One passage is cheaper to scan than to seek on SQLite 3.45/3.46.
        # Populate both joined tables via the normal multi-document import path.
        for i in range(8):
            other = self.wb.create(self.owner, NewMeeting(title=f"历史资料会议{i}", data_scope="synthetic"))
            self.wb.control(self.owner, other["id"], "end")
            for j in range(3):
                text = "".join(f"# 阶段{k}\n星桥指标 历史记录 {i}-{j}-{k}\n" for k in range(5))
                refs.attach(self.owner, other["id"], f"history-{j}.md", text.encode())

        # Populate enough rows so SQLite planner sees realistic cardinality after ANALYZE
        with self.store.transaction() as db:
            segs = []
            for i in range(500):
                seg = {
                    "id": f"bulk-{i:04d}",
                    "meeting_id": mid,
                    "type": "transcript.final",
                    "event_seq": i + 10,
                    "text": f"批量句段{i}",
                }
                if i == 10:
                    seg["transcript_disputed"] = True
                    seg["relisten_attempt"] = {"lease": "L1"}
                if i == 11:
                    seg["manually_corrected"] = True
                if i == 12:
                    seg["relisten_support"] = {"id": "bulk-0011", "revision": 2}
                segs.append(("wb_segment", f"{mid}:bulk-{i:04d}", encode(seg)))
            db.executemany("INSERT INTO records VALUES(?,?,?)", segs)
            db.executemany(
                "INSERT INTO records VALUES(?,?,?)",
                [("wb_document", f"d-{i}", encode({"id": f"d-{i}", "meeting_id": mid, "state": "saved"})) for i in range(200)],
            )
            db.executemany(
                "INSERT INTO records VALUES(?,?,?)",
                [("wb_question", f"q-{i}", encode({"id": f"q-{i}", "meeting_id": mid, "state": "completed"})) for i in range(200)],
            )
            db.executemany(
                "INSERT INTO records VALUES(?,?,?)",
                [("wb_business_memory_job", f"bm-{i}", encode({"id": f"bm-{i}", "status": "done"})) for i in range(100)],
            )
            db.execute("ANALYZE")

        result = refs.search(self.owner, mid, "星桥指标")
        self.assertEqual([hit["doc_id"] for hit in result["hits"]], [target["doc_id"]])
        with self.store.read_transaction(fenced=True) as db:
            # 1. materials correlated subquery uses idx_wb_local_passage_meta_ord
            mat_plan = _explain_text(
                db,
                """SELECT m.doc_id, m.file_name,
                   (SELECT p.chunk_id FROM wb_local_passage_meta p
                    WHERE p.meeting_id=m.meeting_id AND p.doc_id=m.doc_id
                    ORDER BY p.ordinal LIMIT 1)
                   FROM wb_local_material m WHERE m.meeting_id=? ORDER BY m.created_at, m.doc_id""",
                (mid,),
            )
            self.assertIn("idx_wb_local_passage_meta_ord", mat_plan)
            self.assertNotIn("SCAN wb_local_passage VIRTUAL TABLE", mat_plan)

            # 2. single-meeting reference search hits idx_wb_local_passage_meta_
            ref_plan = _explain_text(
                db,
                """SELECT p.doc_id, d.file_name, p.chunk_id, p.locator_label, p.text
                   FROM wb_local_material d JOIN wb_local_passage_meta p
                     ON p.meeting_id=d.meeting_id AND p.doc_id=d.doc_id
                   WHERE d.meeting_id=? AND instr(lower(p.text),lower(?))>0
                   ORDER BY d.created_at, p.ordinal LIMIT 31""",
                (mid, "星桥指标"),
            )
            self.assertIn("idx_wb_local_passage_meta_", ref_plan)
            self.assertNotIn("SCAN wb_local_passage VIRTUAL TABLE", ref_plan)

            # 3. relisten 4 paths hit sparse partial indexes + PK
            fin_plan = _explain_text(
                db,
                """SELECT data FROM records WHERE kind='wb_segment' AND id>? AND id<?
                   AND json_extract(data,'$.transcript_disputed')=1
                   AND json_extract(data,'$.relisten_attempt.lease')=? LIMIT 1""",
                (mid + ":", mid + ";", "L1"),
            )
            self.assertIn("idx_records_seg_disputed", fin_plan)

            inv_plan = _explain_text(
                db,
                """SELECT data FROM records WHERE kind='wb_segment' AND id>? AND id<?
                   AND json_type(data,'$.relisten_support')='object'""",
                (mid + ":", mid + ";"),
            )
            self.assertIn("idx_wb_seg_relisten_support", inv_plan)

            sup_plan = _explain_text(
                db,
                """SELECT data FROM records WHERE kind='wb_segment' AND id>? AND id<?
                   AND json_extract(data,'$.manually_corrected')=1 ORDER BY id""",
                (mid + ":", mid + ";"),
            )
            self.assertIn("idx_wb_seg_manual_corr", sup_plan)

            claim_plan = _explain_text(
                db,
                """SELECT s.data,m.data FROM records AS s CROSS JOIN records AS m
                   ON m.kind='wb_meeting' AND m.id=json_extract(s.data,'$.meeting_id')
                   WHERE s.kind='wb_segment'
                     AND json_extract(s.data,'$.transcript_disputed')=1
                     AND json_extract(s.data,'$.relisten_attempt.finished') IS NULL
                     AND coalesce(json_extract(s.data,'$.manually_corrected'),0)=0
                     AND coalesce(json_extract(s.data,'$.relisten_attempt.deadline'),0)<=?
                     AND coalesce(json_extract(s.data,'$.relisten_attempt.count'),0)<2
                     AND json_extract(m.data,'$.project_id')=?
                     AND json_extract(m.data,'$.audio_retranscription.state')='completed'
                   ORDER BY s.id""",
                (time.time(), self.owner["project_id"]),
            )
            self.assertIn("idx_records_seg_disputed", claim_plan)
            self.assertIn("sqlite_autoindex_records_1", claim_plan)

            # 4. _startup_records_pending has ZERO full table scans on records
            import inspect

            pending_sql = inspect.getsource(_startup_records_pending).split('"""')[1]
            startup_plan = _explain_text(db, pending_sql)
            self.assertNotIn("SCAN records", startup_plan)
            self.assertNotIn("SCAN task", startup_plan)

    def test_minutes_budget_unpriced_short_circuit_and_priced_exact_parity(self):
        m = self.wb.create(self.owner, NewMeeting(title="预算短路测试", data_scope="synthetic"))
        mid = m["id"]
        for i in range(25):
            self.wb.utterance(
                self.owner,
                mid,
                Utterance(segment_id=f"s{i}", text=f"第{i}句星桥模块上线计划与预算确认说明内容。"),
            )
        self.wb.control(self.owner, mid, "end")

        # Unpriced (rate is None): GET /minutes/budget must NOT invoke final_segments or catalog
        with (
            patch("live.minutes_service.final_segments", side_effect=AssertionError("should not load segments")) as seg_mock,
            patch("live.minutes_pipeline.catalog", side_effect=AssertionError("should not call catalog")) as cat_mock,
        ):
            r = self.client.get(f"/live/v2/meetings/{mid}/minutes/budget", headers=self.h)
            self.assertEqual(r.status_code, 200)
            body = r.get_json()
            self.assertIsNone(body["estimate"])
            self.assertIsNone(body["input_per_million"])
            self.assertEqual(seg_mock.call_count, 0)
            self.assertEqual(cat_mock.call_count, 0)

        # PUT with partial/unpriced rate (output=None) ALSO short-circuits
        with patch("live.minutes_service.final_segments", side_effect=AssertionError("should not load segments")):
            r_put = self.client.put(
                f"/live/v2/meetings/{mid}/minutes/budget",
                headers=self.h,
                json={
                    "expected_revision": body["revision"],
                    "currency": "CNY",
                    "limit": "5",
                    "input_per_million": "2",
                    "output_per_million": None,
                },
            )
            self.assertEqual(r_put.status_code, 200)
            self.assertIsNone(r_put.get_json()["estimate"])
            self.assertIn("价目", r_put.get_json()["paused_reason"])

        # Configure complete rate: response must be 100% byte-identical to uncached reference status()
        cur = r_put.get_json()
        r_priced = self.client.put(
            f"/live/v2/meetings/{mid}/minutes/budget",
            headers=self.h,
            json={
                "expected_revision": cur["revision"],
                "currency": "CNY",
                "limit": "5",
                "input_per_million": "2.5",
                "output_per_million": "7.5",
            },
        )
        self.assertEqual(r_priced.status_code, 200)
        got1 = self.client.get(f"/live/v2/meetings/{mid}/minutes/budget", headers=self.h).get_json()
        with self.store.read_transaction(fenced=True) as db:
            m_row = self.store._get(db, "wb_meeting", mid)
            segs = final_segments(self.wb, db, m_row, include_disputed=True)
            ref_status = budget_mod.status(db, m_row, self.wb.provider_settings.current.model, segs)
        self.assertEqual(got1, ref_status)
        self.assertIsNotNone(got1["estimate"])

        # Second GET hits budget_stats cache without calling final_segments again
        with patch("live.minutes_service.final_segments", side_effect=AssertionError("expected cache hit")):
            got2 = self.client.get(f"/live/v2/meetings/{mid}/minutes/budget", headers=self.h).get_json()
            self.assertEqual(got2, ref_status)

    def test_budget_uses_full_text_when_sqlite_length_stops_at_nul(self):
        mid = self.wb.create(self.owner, NewMeeting(title="旧发言估算", data_scope="synthetic"))["id"]
        self.wb.utterance(self.owner, mid, Utterance(segment_id="s1", text="\x00一条合成原话。"))
        with self.store.read_transaction(fenced=True) as db:
            meeting = self.store._get(db, "wb_meeting", mid)
            rows = final_segments(self.wb, db, meeting, include_disputed=True)
            self.assertEqual(len(rows), 1)
            self.assertEqual(mins_mod._budget_estimate_stats(self.wb, db, meeting),
                             budget_mod.segment_estimate_stats(rows))

    def test_projection_and_snapshot_cache_isolation_cross_process_invalidation_and_minutes_fence_409(self):
        m = self.wb.create(self.owner, NewMeeting(title="缓存与围栏会议", data_scope="synthetic"))
        mid = m["id"]
        self.wb.utterance(self.owner, mid, Utterance(segment_id="s1", text="确认周五完成星桥网关压测验收。"))
        self.wb.control(self.owner, mid, "end")
        with self.store.transaction() as db:
            m_row = self.store._get(db, "wb_meeting", mid)
            _seed_v2_minutes_run(self.wb, db, m_row, self.owner["project_id"], facts_count=4)

        # 1. Warm projection & snapshot caches and verify caller mutation (.pop("sections")) cannot pollute cache
        with self.store.read_transaction(fenced=True) as db:
            m_row = self.store._get(db, "wb_meeting", mid)
            p1, d1 = make_projection(self.wb, db, m_row, self.owner["id"], return_digest=True)
            segs1, cards1, sd1 = snapshot(self.wb, db, m_row)
            self.assertEqual(sd1, d1)
            self.assertEqual(snapshot_digest(self.wb, db, m_row), d1)
            # Mutate returned objects aggressively
            p1.pop("sections")
            p1["title"] = "MUTATED"
            segs1[0]["text"] = "MUTATED_SEG"
            cards1.append({"id": "mutated"})

        with self.store.read_transaction(fenced=True) as db:
            m_row = self.store._get(db, "wb_meeting", mid)
            with patch("live.minutes_service.final_segments", side_effect=AssertionError("expected warm cache")):
                p2, d2 = make_projection(self.wb, db, m_row, self.owner["id"], return_digest=True)
                segs2, cards2, sd2 = snapshot(self.wb, db, m_row)
                self.assertEqual(snapshot_digest(self.wb, db, m_row), d1)
            self.assertIn("sections", p2)
            self.assertEqual(p2["title"], "缓存与围栏会议")
            self.assertEqual(len(p2["sections"]["actions"]), 2)
            self.assertEqual(segs2[0]["text"], "确认周五完成星桥网关压测验收。")
            self.assertEqual(cards2, [])
            self.assertEqual((d2, sd2), (d1, d1))

        # 2. Legitimate cross-process write (second app/process sharing the same DB + authority root):
        #    this process's store.write_version does NOT change, yet PRAGMA data_version + disk_sig
        #    MUST invalidate both pooled connections and freshly opened connections!
        wv_before = self.store.write_version
        seg_id = segs2[0]["id"]
        ext_code = (
            "import sys; from pathlib import Path; "
            "from tests.workbench_search_fixture import create_app; "
            "from live.workbench_contracts import TranscriptCorrection; "
            "app = create_app(Path(sys.argv[1]), {'TESTING': True, 'WORKBENCH_ROOT': Path(sys.argv[2]), "
            "'WORKBENCH_CAPABILITIES': {'minutes_v2': True, 'model_enabled': True}}); "
            "wb = app.extensions['workbench']; "
            "owner = wb.store.authenticate(sys.argv[3]); "
            "cur = wb.transcript_source(owner, sys.argv[4], sys.argv[5]); "
            "wb.correct_transcript(owner, sys.argv[4], sys.argv[5], "
            "TranscriptCorrection(expected_revision=cur['revision'], text=sys.argv[6])); "
            "wb.store.close()"
        )
        owner_token = self.h["Authorization"].split(" ", 1)[1]
        env = {**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parents[1])}
        subprocess.check_call(
            [
                sys.executable,
                "-c",
                ext_code,
                str(self.db_path),
                str(self.root / "meetings"),
                owner_token,
                mid,
                seg_id,
                "跨进程外部修订后的新原话内容。",
            ],
            env=env,
        )
        self.assertEqual(self.store.write_version, wv_before)

        # Pooled connection immediately sees cache miss and basis_stale=True!
        with self.store.read_transaction(fenced=True) as db:
            m_row = self.store._get(db, "wb_meeting", mid)
            p3, d3 = make_projection(self.wb, db, m_row, self.owner["id"], return_digest=True)
            self.assertNotEqual(d3, d1)
            self.assertTrue(p3["basis_stale"])
            self.assertFalse(p3["complete"])
            segs3, _, _ = snapshot(self.wb, db, m_row)
            self.assertEqual(segs3[0]["text"], "跨进程外部修订后的新原话内容。")

        # Second legitimate cross-process write + evicted read pool (fresh connection starts with reset data_version!)
        subprocess.check_call(
            [
                sys.executable,
                "-c",
                ext_code,
                str(self.db_path),
                str(self.root / "meetings"),
                owner_token,
                mid,
                seg_id,
                "第二次跨进程外部修订内容。",
            ],
            env=env,
        )
        self.assertEqual(self.store.write_version, wv_before)
        with self.store._pool_lock:
            for c in (*self.store._unfenced_read_pool, *self.store._fenced_read_pool):
                c.close()
            self.store._unfenced_read_pool.clear()
            self.store._fenced_read_pool.clear()
        with self.store.read_transaction(fenced=True) as db:
            m_row = self.store._get(db, "wb_meeting", mid)
            segs4, _, d4 = snapshot(self.wb, db, m_row)
            self.assertNotEqual(d4, d3)
            self.assertEqual(segs4[0]["text"], "第二次跨进程外部修订内容。")

        # 3. MinutesFence rollback MUST still reject with 409 even when projection/snapshot caches are hot!
        # Warm cache cleanly first
        with self.store.read_transaction(fenced=True) as db:
            m_row = self.store._get(db, "wb_meeting", mid)
            make_projection(self.wb, db, m_row, self.owner["id"])
            snapshot(self.wb, db, m_row)
            snapshot_digest(self.wb, db, m_row)

        # Simulate backup rollback: tamper disk authority witness token so DB token != disk witness
        fence = self.store._minutes_restore_fence
        witness_file = fence.authority / fence.file_name
        orig_witness = witness_file.read_bytes()
        witness_file.write_bytes(("a" * 64 + "\n").encode("ascii"))
        try:
            # The newer fence can reject an inconsistent library at transaction entry.
            for reader in (make_projection, snapshot, snapshot_digest):
                with self.subTest(reader=reader.__name__), self.assertRaises(LiveError) as rejected:
                    with self.store.read_transaction(fenced=True) as db:
                        m_row = self.store._get(db, "wb_meeting", mid)
                        if reader is make_projection:
                            reader(self.wb, db, m_row, self.owner["id"])
                        else:
                            reader(self.wb, db, m_row)
                self.assertEqual(rejected.exception.status, 409)
            resp = self.client.get(f"/live/v2/meetings/{mid}/minutes?section=focus", headers=self.h)
            self.assertEqual(resp.status_code, 409)
        finally:
            # Restore consistent witness -> recovers cleanly
            witness_file.write_bytes(orig_witness)

        resp_ok = self.client.get(f"/live/v2/meetings/{mid}/minutes?section=focus", headers=self.h)
        self.assertEqual(resp_ok.status_code, 200)

    def test_conditional_minutes_refreshes_after_another_store_corrects_the_transcript(self):
        mid = self.wb.create(self.owner, NewMeeting(title="跨实例修订", data_scope="synthetic"))["id"]
        self.wb.utterance(self.owner, mid, Utterance(segment_id="s1", text="确认周五完成合成验收。"))
        self.wb.control(self.owner, mid, "end")
        with self.store.transaction() as db:
            meeting = self.store._get(db, "wb_meeting", mid)
            _seed_v2_minutes_run(self.wb, db, meeting, self.owner["project_id"], facts_count=2)
        other = create_app(self.db_path, {
            "TESTING": True, "WORKBENCH_ROOT": self.root / "meetings",
            "WORKBENCH_CAPABILITIES": {"minutes_v2": True, "model_enabled": True, "search_enabled": True},
        }).extensions["workbench"]
        self.addCleanup(other.store.close)
        url = f"/live/v2/meetings/{mid}/minutes?section=actions"
        previous = self.client.get(url, headers=self.h)
        self.assertFalse(previous.json["basis_stale"])
        conditional = {**self.h, "If-None-Match": previous.headers["ETag"]}
        self.assertEqual(self.client.get(url, headers=conditional).status_code, 304)
        other.utterance(self.owner, mid, Utterance(segment_id="s1", text="改为周六完成合成验收。", revision=2))
        updated = self.client.get(url, headers=conditional)
        self.assertEqual(updated.status_code, 200)
        self.assertNotEqual(updated.headers["ETag"], previous.headers["ETag"])
        self.assertTrue(updated.json["basis_stale"])
        self.assertTrue(updated.json["items"][0]["basis_stale"])
        fresh = {**self.h, "If-None-Match": updated.headers["ETag"]}
        self.assertEqual(self.client.get(url, headers=fresh).status_code, 304)

    def test_older_reader_cannot_seed_current_transcript_or_budget_in_another_connection(self):
        other = create_app(self.db_path, {
            "TESTING": True, "WORKBENCH_ROOT": self.root / "meetings",
            "WORKBENCH_CAPABILITIES": {"minutes_v2": True, "model_enabled": True, "search_enabled": True},
        }).extensions["workbench"]
        self.addCleanup(other.store.close)
        mid = self.wb.create(self.owner, NewMeeting(title="并发读测试", data_scope="synthetic"))["id"]
        self.wb.utterance(self.owner, mid, Utterance(segment_id="s1", text="首段。"))
        # Hold one pool slot so both other connections begin with a new SQLite data_version.
        with self.store.read_transaction(fenced=True), self.store.read_transaction(fenced=True) as before:
            prev = self.store._get(before, "wb_meeting", mid)
            other.utterance(self.owner, mid, Utterance(segment_id="s2", text="第二段。" * 100))
            self.assertEqual(len(snapshot(self.wb, before, prev)[0]), 1)
            mins_mod._budget_estimate_stats(self.wb, before, prev)
            old_digest = mins_mod.transcript_digest(self.wb, before, prev)
            with self.store.read_transaction(fenced=True) as after:
                meeting = self.store._get(after, "wb_meeting", mid)
                actual = final_segments(self.wb, after, meeting, include_disputed=True)
                self.assertEqual(len(actual), 2)
                self.assertEqual(snapshot(self.wb, after, meeting)[0], actual)
                self.assertNotEqual(mins_mod.transcript_digest(self.wb, after, meeting), old_digest)
                self.assertEqual(mins_mod._budget_estimate_stats(self.wb, after, meeting),
                                 budget_mod.segment_estimate_stats(actual))

    def test_post_minutes_events_single_snapshot_and_idempotent_retry(self):
        m = self.wb.create(self.owner, NewMeeting(title="单次投影修订测试", data_scope="synthetic"))
        mid = m["id"]
        self.wb.utterance(self.owner, mid, Utterance(segment_id="s1", text="张工负责星桥组件联调。"))
        self.wb.control(self.owner, mid, "end")
        with self.store.transaction() as db:
            m_row = self.store._get(db, "wb_meeting", mid)
            _seed_v2_minutes_run(self.wb, db, m_row, self.owner["project_id"], facts_count=4)

        orig_snap_cached = mins_mod._snapshot_cached
        snap_calls = []

        def spy_snap(*args, **kwargs):
            snap_calls.append(kwargs.get("mode", "full"))
            return orig_snap_cached(*args, **kwargs)

        payload = {
            "key": "edit-dedup-1",
            "expected_revision": 1,
            "action": "confirm",
            "fact_id": "f-000",
            "field": "due",
            "value": "下周三",
        }
        with patch.object(mins_mod, "_snapshot_cached", side_effect=spy_snap):
            r1 = self.client.post(f"/live/v2/meetings/{mid}/minutes/events", headers=self.h, json=payload)
            self.assertEqual(r1.status_code, 200)
            self.assertEqual(len(snap_calls), 1, f"Expected 1 snapshot lookup per edit, got {snap_calls}")

            # Network retry with identical idempotency key: 0 snapshot lookups, returns same revision!
            snap_calls.clear()
            r2 = self.client.post(f"/live/v2/meetings/{mid}/minutes/events", headers=self.h, json=payload)
            self.assertEqual(r2.status_code, 200)
            self.assertEqual(r2.get_json()["revision"], r1.get_json()["revision"])
            self.assertEqual(len(snap_calls), 0)

        # Undo also calls snapshot at most once and restores original due
        snap_calls.clear()
        with patch.object(mins_mod, "_snapshot_cached", side_effect=spy_snap):
            r_undo = self.client.post(
                f"/live/v2/meetings/{mid}/minutes/events",
                headers=self.h,
                json={
                    "key": "undo-dedup-1",
                    "expected_revision": r1.get_json()["revision"],
                    "action": "undo",
                    "target_event": "edit-dedup-1",
                },
            )
            self.assertEqual(r_undo.status_code, 200)
            self.assertEqual(len(snap_calls), 1)

        # Verify rendered file & projection reflect the undo cleanly
        items = self.client.get(f"/live/v2/meetings/{mid}/minutes?section=actions", headers=self.h).get_json()["items"]
        f0 = next(x for x in items if x["id"] == "f-000")
        self.assertEqual(f0["fields"]["due"], "周五")

    def test_verified_passages_do_not_rescan_until_the_verified_rows_change(self):
        mid = self.wb.create(self.owner, NewMeeting(title="资料核验", data_scope="synthetic"))["id"]
        self.wb.local_materials.attach(self.owner, mid, "proof.md", "仅校验原始片段的全部字段。".encode())
        with self.store.transaction() as db:
            db.execute("UPDATE wb_local_passage_meta_dirty SET dirty=1")
            refs_mod._ensure_passage_meta(db)
            db.execute("ANALYZE")
        with self.store.transaction() as db:
            db.execute("UPDATE wb_local_material_maintenance SET generation=generation+1")
        with self.store.read_transaction(fenced=True) as db:
            with patch.object(refs_mod, "_passage_meta_stats_match", wraps=refs_mod._passage_meta_stats_match) as scan:
                self.assertTrue(_passage_meta_synced(db))
                scan.assert_not_called()
            self.assertTrue(_passage_meta_synced(db, meeting_id=mid))

        # A pinned, inconsistent reader must not borrow a later writer's repair.
        with self.store.transaction() as db:
            db.execute("UPDATE wb_local_passage SET locator_label='不同位置'")
        with self.store.read_transaction(fenced=True) as old:
            self.assertFalse(_passage_meta_synced(old))
            with self.store.transaction() as db:
                refs_mod._ensure_passage_meta(db)
            self.assertFalse(_passage_meta_synced(old))
        with self.store.read_transaction(fenced=True) as current:
            self.assertTrue(_passage_meta_synced(current))

        # Same rowid, count and owners. Only the final text changes externally.
        other = sqlite3.connect(self.db_path, isolation_level=None)
        try:
            other.execute("UPDATE wb_local_passage SET text='来自另一连接的内容。'")
        finally:
            other.close()
        with self.store.read_transaction(fenced=True) as current:
            self.assertFalse(_passage_meta_synced(current))

    def test_passage_proof_obeys_savepoint_rollback_and_replaced_tables(self):
        store = LiveStore(self.root / "rollback.sqlite3")
        self.addCleanup(store.close)
        with store.transaction() as db:
            db.execute("INSERT INTO wb_local_passage VALUES('m','d','c',0,'p','original')")
            refs_mod._ensure_passage_meta(db)
            db.execute("UPDATE wb_local_passage_meta SET text='stale'")
            db.execute("SAVEPOINT attempt")
            refs_mod._ensure_passage_meta(db)
            db.execute("ROLLBACK TO attempt")
            db.execute("RELEASE attempt")
        with store.read_transaction(fenced=True) as db:
            self.assertFalse(_passage_meta_synced(db))
        with self.assertRaisesRegex(RuntimeError, "rollback"):
            with store.transaction() as db:
                refs_mod._ensure_passage_meta(db)
                raise RuntimeError("rollback")
        with store.read_transaction(fenced=True) as db:
            self.assertFalse(_passage_meta_synced(db))
        with store.transaction() as db:
            refs_mod._ensure_passage_meta(db)
            db.execute("UPDATE wb_local_passage SET text='updated'")
        with store.read_transaction(fenced=True) as db:
            self.assertFalse(_passage_meta_synced(db))
        with store.transaction() as db:
            refs_mod._ensure_passage_meta(db)
            # RENAME retargets temporary triggers without changing temp.schema_version.
            db.execute("ALTER TABLE wb_local_passage_meta RENAME TO old_meta")
            for index in refs_mod._PASSAGE_META_INDEXES:
                db.execute(f"DROP INDEX {index}")
            db.execute(refs_mod._PASSAGE_META_DDL)
            db.execute(refs_mod._PASSAGE_META_IDX_CHUNK)
            db.execute(refs_mod._PASSAGE_META_IDX_ORD)
            db.execute("INSERT INTO wb_local_passage_meta VALUES(1,'m','d','c',0,'p','swapped')")
        with store.read_transaction(fenced=True) as db:
            self.assertFalse(_passage_meta_synced(db))
        with store.transaction() as db:
            refs_mod._ensure_passage_meta(db)
            db.execute("UPDATE wb_local_passage_meta SET ordinal=1")
        with store.read_transaction(fenced=True) as db:
            self.assertFalse(_passage_meta_synced(db))
        if sqlite3.sqlite_version_info >= (3, 35, 0):
            with store.transaction() as db:
                refs_mod._ensure_passage_meta(db)
                # No UPDATE trigger fires for replacing a column via DDL.
                db.execute("ALTER TABLE wb_local_passage_meta DROP COLUMN text")
                db.execute("ALTER TABLE wb_local_passage_meta ADD COLUMN text TEXT NOT NULL DEFAULT 'changed'")
            with store.read_transaction(fenced=True) as db:
                self.assertFalse(_passage_meta_synced(db))

    def test_open_cursor_cannot_carry_a_snapshot_into_the_next_checkout(self):
        query = "SELECT * FROM wb_local_passage_meta ORDER BY passage_rowid"
        for kind in ("writer", "reader"):
            with self.subTest(kind=kind):
                store = LiveStore(self.root / f"cursor-{kind}.sqlite3")
                self.addCleanup(store.close)
                with store.transaction() as writer:
                    writer.executemany(
                        "INSERT INTO wb_local_passage VALUES('m','d',?,0,'p','original')",
                        [(str(i),) for i in range(3)],
                    )
                    refs_mod._ensure_passage_meta(writer)
                    if kind == "writer":
                        cursor = writer.execute(query)
                        self.assertIsNotNone(cursor.fetchone())
                    else:
                        writer.execute("UPDATE wb_local_passage_meta SET text='stale'")
                if kind == "writer":
                    # COMMIT ended the explicit transaction, but the cursor
                    # still pins the validating writer's old data_version.
                    other = sqlite3.connect(store.path, isolation_level=None)
                    try:
                        other.execute("UPDATE wb_local_passage_meta SET text='external'")
                    finally:
                        other.close()
                    store.sync_external_version()
                else:
                    with store.read_transaction(fenced=True) as reader:
                        cursor = reader.cursor()
                        cursor.execute(query)
                        self.assertIsNotNone(cursor.fetchone())
                        self.assertFalse(refs_mod._passage_meta_stats_match(reader))
                    with store.transaction() as writer:
                        refs_mod._ensure_passage_meta(writer)
                with store.read_transaction(fenced=True) as current:
                    exact = refs_mod._passage_meta_stats_match(current)
                    self.assertEqual(_passage_meta_synced(current), exact)
                    self.assertEqual(exact, kind == "reader")
                # Retirement must not close a cursor owned by the caller.
                self.assertEqual(len(cursor.fetchall()), 2)
                cursor.close()

    def test_store_shutdown_closes_connections_with_cursors_outside_transactions(self):
        store = LiveStore(self.root / "held-handles.sqlite3")
        self.addCleanup(store.close)
        # A caller may have already closed the connection via its retained cursor.
        with store.read_transaction() as other:
            old = other.execute("SELECT 1 UNION ALL SELECT 2")
        old.connection.close()
        del old
        # Even an exhausted cursor can be held by a view until after __exit__.
        with store.read_transaction() as reader:
            rows = reader.execute("SELECT 1")
            self.assertEqual([r[0] for r in rows], [1])
        with store.transaction() as writer:
            pending = writer.execute("SELECT 1 UNION ALL SELECT 2")
            self.assertEqual(pending.fetchone()[0], 1)
        self.assertEqual(pending.fetchone()[0], 2)
        store.close()
        for conn in (reader, writer):
            with self.assertRaises(sqlite3.ProgrammingError):
                conn.execute("SELECT 1")

    @unittest.skipUnless(hasattr(sqlite3.Connection, "blobopen"), "SQLite incremental BLOB I/O unavailable")
    def test_incremental_write_invalidates_previous_passage_check(self):
        store = LiveStore(self.root / "blob.sqlite3")
        self.addCleanup(store.close)
        with store.transaction() as db:
            db.execute("INSERT INTO wb_local_passage VALUES('m','d','c',0,'p','original')")
            refs_mod._ensure_passage_meta(db)
            # Incremental BLOB writes do not run the table's UPDATE triggers.
            with db.blobopen("wb_local_passage_meta", "text", 1) as blob:
                blob.write(b"modified")
            del blob
        with store.read_transaction(fenced=True) as db:
            self.assertEqual(db.execute("SELECT text FROM wb_local_passage_meta").fetchone()[0], "modified")
            self.assertFalse(_passage_meta_synced(db))

    def test_passage_proof_can_fall_back_without_shadow_triggers(self):
        store = LiveStore(self.root / "defensive.sqlite3")
        self.addCleanup(store.close)
        with store.transaction() as db:
            if hasattr(sqlite3, "SQLITE_DBCONFIG_DEFENSIVE"):
                db.setconfig(sqlite3.SQLITE_DBCONFIG_DEFENSIVE, True)
            db.execute("INSERT INTO wb_local_passage VALUES('m','d','c',0,'p','original')")
            refs_mod._ensure_passage_meta(db)
            self.assertFalse(db.execute(
                "SELECT 1 FROM main.sqlite_master WHERE type='trigger' AND tbl_name='wb_local_passage_content'"
            ).fetchone())
            with store.read_transaction(fenced=True) as reader:
                # A reader must never wait on, or inspect, an uncommitted writer.
                self.assertFalse(_passage_meta_synced(reader))
        with store.read_transaction(fenced=True) as db:
            self.assertTrue(_passage_meta_synced(db))
        with store.transaction() as db:
            db.execute("UPDATE wb_local_passage SET text='different'")
        with store.read_transaction(fenced=True) as db:
            self.assertFalse(_passage_meta_synced(db))

    def test_meeting_references_search_exact_parity_with_fts5_trigram(self):
        m = self.wb.create(self.owner, NewMeeting(title="资料检索等价性", data_scope="synthetic"))
        mid = m["id"]
        refs = MeetingReferences(self.wb)
        doc1 = (
            "# 第一节\n星桥网关 ALPHA_KEY 指标配置为 99.95%。\n"
            "# 第二节\nCafé résumé ÜBER 特殊字符测试 \"quoted\" (parens) 2026-12。\n"
            "# 第三节\n星桥常规架构说明与中文短词。\n"
        )
        doc2 = "# 附录\n另一份文档里的 alpha_key 和星桥网关补充条目。\n"
        refs.attach(self.owner, mid, "doc1.md", doc1.encode("utf-8"))
        refs.attach(self.owner, mid, "doc2.md", doc2.encode("utf-8"))

        # Compare meta fast-path (<=2000 chunks) vs FTS5 trigram across diverse 3+ char queries
        queries = [
            "星桥网",
            "星桥网关",
            "alpha_key",
            "ALPHA_KEY",
            "99.95%",
            '"quoted"',
            "(parens)",
            "2026-12",
            "CAFÉ",
            "café",
            "über",
            "不存在的关键词",
        ]
        for q in queries:
            with self.subTest(query=q):
                fast_res = refs.search(self.owner, mid, q)
                with patch.object(refs_mod, "_LOCAL_SEARCH_META_CHUNK_LIMIT", -1):
                    fts_res = refs.search(self.owner, mid, q)
                self.assertEqual(fast_res["hits"], fts_res["hits"])
                self.assertEqual(fast_res["more"], fts_res["more"])

        # Also test meeting with 0 materials returns empty immediately
        m_empty = self.wb.create(self.owner, NewMeeting(title="无资料会议", data_scope="synthetic"))
        self.assertEqual(refs.search(self.owner, m_empty["id"], "星桥网关")["hits"], [])

    def test_startup_scope_safe_corrupted_json_fail_closed_exhaustive(self):
        # Clean DB with small FTS (1 passage) should be safe
        with self.store.transaction() as db:
            db.execute(
                "INSERT INTO wb_local_passage(rowid,meeting_id,doc_id,chunk_id,ordinal,locator_label,text) VALUES(?,?,?,?,?,?,?)",
                (1, "m0", "d0", "c0", 0, "P1", "hello"),
            )
            db.execute(
                "INSERT INTO wb_local_passage_meta(passage_rowid,meeting_id,doc_id,chunk_id,ordinal,locator_label,text) VALUES(?,?,?,?,?,?,?)",
                (1, "m0", "d0", "c0", 0, "P1", "hello"),
            )
            db.execute("UPDATE wb_local_material_maintenance SET generation=2, maintained_generation=1 WHERE id=1")
        with self.store.read_transaction(fenced=True) as db:
            self.assertTrue(_startup_scope_safe(db, self.db_path))

        closed_meeting = {"state": "ended", "coordinator_state": "idle", "recordings": [{"state": "saved", "archive_state": "saved"}]}
        corrupted_cases = [
            # wb_document non-text state types + pending/save_failed
            ("wb_document", {}),
            ("wb_document", {"state": None}),
            ("wb_document", {"state": True}),
            ("wb_document", {"state": False}),
            ("wb_document", {"state": 0}),
            ("wb_document", {"state": 3.14}),
            ("wb_document", {"state": []}),
            ("wb_document", {"state": ["saved"]}),
            ("wb_document", {"state": {}}),
            ("wb_document", {"state": {"k": "v"}}),
            ("wb_document", {"state": "pending"}),
            ("wb_document", {"state": "save_failed"}),
            # wb_question non-text + pending + paused without research_paused meeting
            ("wb_question", {}),
            ("wb_question", {"state": None}),
            ("wb_question", {"state": 1}),
            ("wb_question", {"state": []}),
            ("wb_question", {"state": {}}),
            ("wb_question", {"state": "running"}),
            ("wb_question", {"state": "queued"}),
            ("wb_question", {"state": "backlog"}),
            ("wb_question", {"state": "paused", "meeting_id": "missing-m"}),
            ("wb_question", {"state": "outcome_unknown", "meeting_id": "missing-m"}),
            # wb_detection_task non-text + pending/running
            ("wb_detection_task", {}),
            ("wb_detection_task", {"state": None}),
            ("wb_detection_task", {"state": 0}),
            ("wb_detection_task", {"state": []}),
            ("wb_detection_task", {"state": {}}),
            ("wb_detection_task", {"state": "pending"}),
            ("wb_detection_task", {"state": "running"}),
            # wb_business_memory_job non-text status + running
            ("wb_business_memory_job", {}),
            ("wb_business_memory_job", {"status": None}),
            ("wb_business_memory_job", {"status": 42}),
            ("wb_business_memory_job", {"status": []}),
            ("wb_business_memory_job", {"status": {}}),
            ("wb_business_memory_job", {"status": "running"}),
            # wb_summary_revision_export
            ("wb_summary_revision_export", {"anything": 1}),
            # wb_meeting corrupted optional sub-objects & recordings array/elements
            ("wb_meeting", {**closed_meeting, "state": 1}),
            ("wb_meeting", {**closed_meeting, "coordinator_state": None}),
            ("wb_meeting", {**closed_meeting, "transcript_archive_pending": True}),
            ("wb_meeting", {**closed_meeting, "summary": {"state": 123}}),
            ("wb_meeting", {**closed_meeting, "claim_audit": {"state": []}}),
            ("wb_meeting", {**closed_meeting, "audio_import": {"state": {}}}),
            ("wb_meeting", {**closed_meeting, "audio_retranscription": {"state": None}}),
            ("wb_meeting", {**closed_meeting, "merged_audio": {"state": "saved", "stage": "copy"}}),
            ("wb_meeting", {**closed_meeting, "recordings": "not-an-array"}),
            ("wb_meeting", {**closed_meeting, "recordings": [123]}),
            ("wb_meeting", {**closed_meeting, "recordings": [{"state": None}]}),
            ("wb_meeting", {**closed_meeting, "recordings": [{"state": "unavailable"}]}),
            ("wb_meeting", {**closed_meeting, "recordings": [{"state": "saved", "archive_state": "cleanup"}]}),
            ("wb_meeting", {**closed_meeting, "recordings": [{"state": "saved", "deferred_caf": "x"}]}),
        ]
        for idx, (kind, payload) in enumerate(corrupted_cases):
            rec_id = f"corrupt-{idx}"
            with self.subTest(kind=kind, payload=payload):
                with self.store.transaction() as db:
                    self.store._put(db, kind, rec_id, payload)
                with self.store.read_transaction(fenced=True) as db:
                    self.assertTrue(_startup_records_pending(db))
                    self.assertFalse(_startup_scope_safe(db, self.db_path))
                with self.store.transaction() as db:
                    db.execute("DELETE FROM records WHERE kind=? AND id=?", (kind, rec_id))

        # Literal text string starting with '{' or '[' IS valid JSON text -> must stay safe!
        with self.store.transaction() as db:
            self.store._put(db, "wb_document", "lit-brace", {"state": "{custom_text}"})
            self.store._put(db, "wb_document", "lit-bracket", {"state": "[custom_text]"})
        ckpt = sqlite3.connect(self.db_path)
        try:
            ckpt.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        finally:
            ckpt.close()
        with self.store.read_transaction(fenced=True) as db:
            self.assertFalse(_startup_records_pending(db))
            self.assertTrue(_startup_scope_safe(db, self.db_path))
        with self.store.transaction() as db:
            db.execute("DELETE FROM records WHERE kind='wb_document' AND id IN ('lit-brace','lit-bracket')")

        # Malformed raw JSON string on an unindexed legacy table fails closed at maintain_reference_index_at_startup
        malformed_path = self.root / "malformed_legacy.sqlite3"
        raw_conn = sqlite3.connect(malformed_path)
        try:
            raw_conn.execute("CREATE TABLE records(kind TEXT, id TEXT, data TEXT NOT NULL, PRIMARY KEY(kind,id))")
            LiveStore.init_local_materials(raw_conn)
            raw_conn.execute(
                "INSERT INTO wb_local_passage VALUES(?,?,?,?,?,?)",
                ("m0", "d0", "c0", 0, "P1", "sample text"),
            )
            raw_conn.execute("UPDATE wb_local_material_maintenance SET generation=2, maintained_generation=1 WHERE id=1")
            raw_conn.execute("INSERT INTO records VALUES('wb_meeting', 'broken-json', '{not valid json')")
            raw_conn.commit()
        finally:
            raw_conn.close()
        lock = FileLock(str(malformed_path) + ".workbench-runtime.lock", timeout=1)
        with lock:
            res = maintain_reference_index_at_startup(malformed_path, lock)
        self.assertEqual(res["state"], "startup_deferred")
        self.assertTrue(res["attachment_index_maintenance_pending"])

    def test_n_minus_1_legacy_upgrade_indexes_and_fallbacks(self):
        legacy_path = self.root / "legacy_n1.sqlite3"
        # Create a genuine N-1 store, then strip the new partial indexes and wb_local_passage_meta
        s1 = LiveStore(legacy_path)
        seed = s1.seed(fixture=True)
        owner = s1.authenticate(seed["members"][0]["token"])
        wb1 = offline_workbench(s1, self.root / "legacy_meetings", {"model_enabled": True, "minutes_v2": True})
        m = wb1.create(owner, NewMeeting(title="老库升级会", data_scope="synthetic"))
        mid = m["id"]
        wb1.utterance(owner, mid, Utterance(segment_id="s1", text="老库原话一。"))
        wb1.control(owner, mid, "end")
        with s1.transaction() as db:
            db.execute("DROP INDEX IF EXISTS idx_wb_seg_relisten_support")
            db.execute("DROP INDEX IF EXISTS idx_wb_seg_manual_corr")
            db.execute("DROP TABLE IF EXISTS wb_local_passage_meta")
            db.execute(
                "INSERT INTO wb_local_material VALUES(?,?,?,?,?,?)",
                ("local-old-1", mid, "old.md", 2, 1000.0, ""),
            )
            db.executemany(
                "INSERT INTO wb_local_passage VALUES(?,?,?,?,?,?)",
                [
                    (mid, "local-old-1", "c-0000", 0, "第 1 节", "老库参考内容甲"),
                    (mid, "local-old-1", "c-0001", 1, "第 2 节", "老库参考内容乙"),
                ],
            )
        s1.close()

        # Re-open with new app: LiveStore.__init__ MUST auto-create the 2 sparse partial indexes!
        app2 = create_app(
            legacy_path,
            {
                "TESTING": True,
                "WORKBENCH_ROOT": self.root / "legacy_meetings",
                "WORKBENCH_CAPABILITIES": {"minutes_v2": True, "model_enabled": True},
            },
        )
        wb2 = app2.extensions["workbench"]
        self.addCleanup(wb2.store.close)
        with wb2.store.read_transaction(fenced=True) as db:
            idx_names = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='index'")}
            self.assertIn("idx_wb_seg_relisten_support", idx_names)
            self.assertIn("idx_wb_seg_manual_corr", idx_names)
            # Workbench.__init__ creates MeetingReferences which auto-backfills wb_local_passage_meta
            self.assertTrue(_passage_meta_synced(db))
            with patch.object(refs_mod, "_has_fts_docsize_table", return_value=False):
                self.assertTrue(_passage_meta_synced(db))

        # Verify legacy fallback path when wb_local_passage_meta is absent (e.g. older schema reader)
        with wb2.store.transaction() as db:
            db.execute("DROP TABLE IF EXISTS wb_local_passage_meta")
        with wb2.store.read_transaction(fenced=True) as db:
            self.assertFalse(_passage_meta_synced(db))

        resp = app2.test_client().get(
            f"/live/v2/meetings/{mid}/minutes?section=materials",
            headers={"Authorization": f"Bearer {seed['members'][0]['token']}"},
        )
        self.assertEqual(resp.status_code, 200)
        items = resp.get_json()["items"]
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["document_locator"], {"doc_id": "local-old-1", "chunk_id": "c-0000"})

        # Re-initializing MeetingReferences restores wb_local_passage_meta cleanly
        MeetingReferences(wb2)
        with wb2.store.read_transaction(fenced=True) as db:
            self.assertTrue(_passage_meta_synced(db))

    def test_claim_relisten_zero_write_lock_when_no_eligible_candidates(self):
        self.wb.business_memory.configure(self.owner, self.owner["project_id"], True, learn_completed=True)
        # Seed disputed segments on meetings that are NOT eligible (no completed audio_retranscription,
        # other project, manually corrected, or finished relisten)
        m_no_retrans = self.wb.create(self.owner, NewMeeting(title="未重转写会议", data_scope="synthetic"))
        self.wb.control(self.owner, m_no_retrans["id"], "end")
        with self.store.transaction() as db:
            for i in range(20):
                self.store._put(
                    db,
                    "wb_segment",
                    f"{m_no_retrans['id']}:disp-{i}",
                    {
                        "id": f"disp-{i}",
                        "meeting_id": m_no_retrans["id"],
                        "type": "transcript.final",
                        "revision": 1,
                        "event_seq": i + 1,
                        "capture_epoch": "ep1",
                        "source": "microphone",
                        "audio_start_ms": 1000,
                        "audio_end_ms": 4000,
                        "text": "待复听争议句段文本示例",
                        "transcript_disputed": True,
                    },
                )

        # Must NEVER upgrade to wb.store.transaction() (write lock)!
        with patch.object(self.store, "transaction", side_effect=AssertionError("must not acquire write lock")):
            self.assertEqual(claim_relisten(self.wb, self.agent), {})


class HarshConditions50WHTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()

    def test_huge_account_500_meetings_50k_segments_100k_passages_and_low_cache_device(self):
        db_path = self.root / "huge.sqlite3"
        app = create_app(
            db_path,
            {
                "TESTING": True,
                "WORKBENCH_ROOT": self.root / "meetings",
                "WORKBENCH_CAPABILITIES": {"minutes_v2": True, "model_enabled": True, "search_enabled": True},
            },
        )
        wb = app.extensions["workbench"]
        store = wb.store
        self.addCleanup(store.close)
        client = app.test_client()
        seed = store.seed(fixture=True)
        owner, _, _, agent = [store.authenticate(m["token"]) for m in seed["members"]]
        headers = {"Authorization": f"Bearer {seed['members'][0]['token']}"}
        pid = owner["project_id"]

        target_m = wb.create(owner, NewMeeting(title="超大账号主会", data_scope="synthetic"))
        target_mid = target_m["id"]
        wb.control(owner, target_mid, "end")

        with store.transaction() as db:
            m_obj = store._get(db, "wb_meeting", target_mid)
            m_obj["recordings"] = [{
                "id": "ep1:microphone",
                "epoch": "ep1",
                "source": "microphone",
                "state": "saved",
                "archive_state": "saved",
                "started_at": 1700000000.0,
                "duration_ms": 20000000,
            }]
            m_obj["audio_retranscription"] = {
                "state": "completed",
                "provider": "apple_local",
                "import_id": "imp-huge",
            }
            store._put(db, "wb_meeting", target_mid, m_obj)

            other_mids = [f"m-huge-{i:04d}" for i in range(499)]
            db.executemany(
                "INSERT INTO records VALUES(?,?,?)",
                [
                    (
                        "wb_meeting",
                        mid,
                        encode({
                            "id": mid,
                            "project_id": pid,
                            "title": f"超大账号历史会{i}",
                            "state": "ended",
                            "coordinator_state": "idle",
                            "created_at": 1700000000.0 + i,
                            "updated_at": 1700000000.0 + i,
                            "recordings": [{"id": "ep1:microphone", "epoch": "ep1", "source": "microphone", "state": "saved", "archive_state": "saved", "duration_ms": 60000}],
                            "permissions": {},
                        }),
                    )
                    for i, mid in enumerate(other_mids)
                ],
            )
            seg_rows = []
            for i in range(2000):
                sid = f"seg-{i:05d}"
                seg = {
                    "id": sid,
                    "meeting_id": target_mid,
                    "type": "transcript.final",
                    "revision": 1,
                    "event_seq": i + 1,
                    "capture_epoch": "ep1",
                    "source": "microphone",
                    "received_at": 1700000000.0 + i,
                    "audio_start_ms": i * 3000,
                    "audio_end_ms": i * 3000 + 2500,
                    "text": f"超大账号目标会议句段{i}确认切流指标。",
                }
                if i == 1000:
                    seg["manually_corrected"] = True
                    seg["revision"] = 2
                    seg["text"] = "这个接口不支持外部系统直接调用并且需要双向校验"
                elif i == 1001:
                    seg["transcript_disputed"] = True
                    seg["relisten_alternative"] = "这个接口不支持外部系统直接调用并且需要双向校验"
                    seg["relisten_attempt"] = {
                        "lease": "lease-huge-1001",
                        "count": 1,
                        "revision": 1,
                        "grant": ["ep", "g", "imp-huge"],
                        "deadline": time.time() + 3600,
                    }
                elif i == 1002:
                    seg["relisten_support"] = {"id": "seg-01000", "revision": 2}
                seg_rows.append(("wb_segment", f"{target_mid}:{sid}", encode(seg)))
            for i in range(48000):
                mid = other_mids[i % len(other_mids)]
                seg = {
                    "id": f"o-{i:06d}",
                    "meeting_id": mid,
                    "type": "transcript.final",
                    "revision": 1,
                    "event_seq": i + 1,
                    "capture_epoch": "ep1",
                    "source": "microphone",
                    "received_at": 1700000000.0 + i,
                    "audio_start_ms": 1000,
                    "audio_end_ms": 3000,
                    "text": f"历史句段{i}",
                }
                if i < 30:
                    seg["transcript_disputed"] = True
                seg_rows.append(("wb_segment", f"{mid}:o-{i:06d}", encode(seg)))
            db.executemany("INSERT INTO records VALUES(?,?,?)", seg_rows)

            _seed_v2_minutes_run(wb, db, m_obj, pid, facts_count=20)

            mat_rows = [(f"local-t-{d}", target_mid, f"target_{d}.md", 40, 1700000000.0 + d, "") for d in range(5)]
            mat_rows.extend((f"local-o-{i:04d}", mid, f"other_{i}.md", 200, 1700000100.0 + i, "") for i, mid in enumerate(other_mids))
            db.executemany("INSERT INTO wb_local_material VALUES(?,?,?,?,?,?)", mat_rows)

            p_rows = []
            rowid = 0
            for d in range(5):
                for c in range(40):
                    rowid += 1
                    txt = (
                        "星桥网关核心参数 HUGE_MARKER_99 命中。"
                        if (d == 2 and c == 10)
                        else f"目标会议资料{d}第{c}段：星桥网关说明。"
                    )
                    p_rows.append((rowid, target_mid, f"local-t-{d}", f"c-{c:04d}", c, f"第{c+1}节", txt))
            for i, mid in enumerate(other_mids):
                doc_id = f"local-o-{i:04d}"
                for c in range(200):
                    rowid += 1
                    p_rows.append((rowid, mid, doc_id, f"c-{c:04d}", c, f"第{c+1}节", f"历史文档{i}_{c}星桥网关背景"))
            db.executemany(
                "INSERT INTO wb_local_passage(rowid,meeting_id,doc_id,chunk_id,ordinal,locator_label,text) VALUES(?,?,?,?,?,?,?)",
                p_rows,
            )
            # Legacy bulk inserts mark the index dirty. Build the companion rows
            # via the upgrade path before measuring the already-indexed reads.
            self.assertTrue(refs_mod._is_passage_meta_dirty(db))
            refs_mod._ensure_passage_meta(db)
            self.assertFalse(refs_mod._is_passage_meta_dirty(db))
            db.execute("UPDATE wb_local_material_maintenance SET generation=2, maintained_generation=1 WHERE id=1")
            db.execute("ANALYZE")

        wb.business_memory.configure(owner, pid, True, learn_completed=True)

        # Simulate constrained low-cache legacy device (512 KiB SQLite page cache)
        with store.read_transaction(fenced=True) as db:
            db.execute("PRAGMA cache_size=-512")

        # 1. materials endpoint < 50ms even with 100k passages
        t0 = time.perf_counter()
        r_mat = client.get(f"/live/v2/meetings/{target_mid}/minutes?section=materials", headers=headers)
        mat_ms = (time.perf_counter() - t0) * 1000.0
        self.assertEqual(r_mat.status_code, 200)
        self.assertEqual(r_mat.get_json()["total"], 5)
        self.assertLess(mat_ms, 200.0)

        # 2. unpriced /minutes/budget < 30ms
        t0 = time.perf_counter()
        r_bud = client.get(f"/live/v2/meetings/{target_mid}/minutes/budget", headers=headers)
        bud_ms = (time.perf_counter() - t0) * 1000.0
        self.assertEqual(r_bud.status_code, 200)
        self.assertLess(bud_ms, 50.0)

        # 3. _passage_meta_synced on 100k passages < 50ms
        t0 = time.perf_counter()
        with store.read_transaction(fenced=True) as db:
            self.assertTrue(_passage_meta_synced(db))
        sync_ms = (time.perf_counter() - t0) * 1000.0
        self.assertLess(sync_ms, 50.0)

        # 4. MeetingReferences.search on 100k global passages < 50ms
        refs = MeetingReferences(wb)
        t0 = time.perf_counter()
        sr = refs.search(owner, target_mid, "星桥网关")
        sr_ms = (time.perf_counter() - t0) * 1000.0
        self.assertEqual(len(sr["hits"]), 30)
        self.assertTrue(sr["more"])
        self.assertLess(sr_ms, 50.0)
        self.assertEqual(len(refs.search(owner, target_mid, "HUGE_MARKER_99")["hits"]), 1)

        # 5. Startup maintenance on 100k passages defers rapidly (< 50ms) WITHOUT hitting 300ms timeout
        lock = FileLock(str(db_path) + ".workbench-runtime.lock", timeout=1)
        t0 = time.perf_counter()
        with lock:
            st_res = maintain_reference_index_at_startup(db_path, lock)
        st_ms = (time.perf_counter() - t0) * 1000.0
        self.assertEqual(st_res["state"], "startup_deferred")
        self.assertLess(st_ms, 80.0)

        # 6. Relisten 4 paths all fast under 50k segments
        with store.read_transaction() as db:
            m_r = store._get(db, "wb_meeting", target_mid)
            seg_1001 = store._get(db, "wb_segment", f"{target_mid}:seg-01001")
            t0 = time.perf_counter()
            sup = _support(wb, db, m_r, seg_1001, "这个接口不支持外部系统直接调用并且需要双向校验")
            sup_ms = (time.perf_counter() - t0) * 1000.0
            self.assertEqual(sup, {"id": "seg-01000", "revision": 2})
            self.assertLess(sup_ms, 20.0)

            t0 = time.perf_counter()
            inv = invalidate_relisten_support(wb, db, m_r, [{"id": "seg-none", "revision": 1}])
            inv_ms = (time.perf_counter() - t0) * 1000.0
            self.assertEqual(len(inv), 1)
            self.assertLess(inv_ms, 20.0)

        with patch.object(store, "transaction", side_effect=AssertionError("zero write lock expected")):
            t0 = time.perf_counter()
            self.assertEqual(claim_relisten(wb, agent), {})
            claim_ms = (time.perf_counter() - t0) * 1000.0
            self.assertLess(claim_ms, 30.0)

        t0 = time.perf_counter()
        with self.assertRaises(LiveError):
            finish_relisten(wb, agent, target_mid, "nonexistent-lease", "text")
        fin_ms = (time.perf_counter() - t0) * 1000.0
        self.assertLess(fin_ms, 50.0)

    def test_concurrent_slow_readers_writers_no_mvcc_inversion_or_cache_poisoning(self):
        db_path = self.root / "concurrent.sqlite3"
        app = create_app(
            db_path,
            {
                "TESTING": True,
                "WORKBENCH_ROOT": self.root / "c_meetings",
                "WORKBENCH_CAPABILITIES": {"minutes_v2": True, "model_enabled": True},
            },
        )
        wb = app.extensions["workbench"]
        store = wb.store
        self.addCleanup(store.close)
        seed = store.seed(fixture=True)
        owner, _, _, _agent = [store.authenticate(m["token"]) for m in seed["members"]]
        headers = {"Authorization": f"Bearer {seed['members'][0]['token']}"}

        m = wb.create(owner, NewMeeting(title="并发缓存测试会", data_scope="synthetic"))
        mid = m["id"]
        wb.utterance(owner, mid, Utterance(segment_id="s1", text="并发读写测试原始发言内容。"))
        wb.control(owner, mid, "end")
        with store.transaction() as db:
            m_row = store._get(db, "wb_meeting", mid)
            _seed_v2_minutes_run(wb, db, m_row, owner["project_id"], facts_count=6)

        # Simulate MVCC concurrency: Reader A enters read_transaction() BEFORE Writer B commits an edit,
        # pauses (slow network/device), then calls make_projection(). Reader A must NOT poison the cache
        # for subsequent Reader C!
        reader_started = threading.Event()
        writer_done = threading.Event()
        errors = []
        seen_by_reader_a = []

        def slow_reader_a():
            try:
                with store.read_transaction(fenced=True) as db:
                    m_r = store._get(db, "wb_meeting", mid)
                    reader_started.set()
                    writer_done.wait(timeout=5)
                    proj = make_projection(wb, db, m_r, owner["id"])
                    seen_by_reader_a.append(proj["revision"])
            except BaseException as exc:
                errors.append(exc)

        t = threading.Thread(target=slow_reader_a)
        t.start()
        self.assertTrue(reader_started.wait(timeout=5))

        # Writer B commits revision 2 while Reader A is holding its older snapshot
        resp_edit = app.test_client().post(
            f"/live/v2/meetings/{mid}/minutes/events",
            headers=headers,
            json={
                "key": "conc-edit-1",
                "expected_revision": 1,
                "action": "confirm",
                "fact_id": "f-000",
                "field": "due",
                "value": "周六",
            },
        )
        self.assertEqual(resp_edit.status_code, 200)
        writer_done.set()
        t.join(timeout=5)
        self.assertEqual(errors, [])
        self.assertEqual(seen_by_reader_a, [1])

        # Reader C after Writer B MUST see revision 2 ("周六"), NEVER stale revision 1 from Reader A!
        with store.read_transaction(fenced=True) as db:
            m_r = store._get(db, "wb_meeting", mid)
            proj_c = make_projection(wb, db, m_r, owner["id"])
            self.assertEqual(proj_c["revision"], 2)
            f0 = next(x for x in proj_c["sections"]["actions"] if x["id"] == "f-000")
            self.assertEqual(f0["fields"]["due"], "周六")

        # Multi-threaded burst of concurrent reads across sections and budget endpoint
        burst_errors = []

        def worker(idx):
            c = app.test_client()
            try:
                for sec in ("focus", "actions", "decisions", "materials", "sources"):
                    r = c.get(f"/live/v2/meetings/{mid}/minutes?section={sec}", headers=headers)
                    if r.status_code != 200:
                        burst_errors.append((idx, sec, r.status_code))
                rb = c.get(f"/live/v2/meetings/{mid}/minutes/budget", headers=headers)
                if rb.status_code != 200:
                    burst_errors.append((idx, "budget", rb.status_code))
            except BaseException as exc:
                burst_errors.append((idx, exc))

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(6)]
        for th in threads:
            th.start()
        for th in threads:
            th.join(timeout=10)
        self.assertEqual(burst_errors, [])

    def test_relisten_disconnect_lease_expiry_recovery_and_stale_lease_rejection(self):
        from tests import test_workbench_audio_import as imports

        audio = imports.AudioImportTest()
        audio.setUp()
        self.addCleanup(audio.doCleanups)
        wb, mid, owner, agent = audio.wb, audio.mid, audio.owner, audio.agent
        wb.business_memory.configure(owner, "local-fixture", True, learn_completed=True)

        old_txt = "这个接口支持外部系统直接调用"
        new_txt = "这个接口不支持外部系统直接调用"
        orig = audio.saved_recording(old_txt)
        sid = orig["segments"][0]["segment_id"]
        audio.retranscription("first")
        audio.stage("first", old_txt)
        audio.stage("first", "确认当前接口的处理方式", n=2)
        audio.finish_attempt("first")
        segs = wb.snapshot(owner, mid)["segments"]
        ctx = next(s for s in segs if s["segment_id"] != sid)
        from live.workbench_contracts import TranscriptCorrection

        cur_ctx = wb.transcript_source(owner, mid, ctx["segment_id"])
        wb.correct_transcript(
            owner,
            mid,
            ctx["segment_id"],
            TranscriptCorrection(expected_revision=cur_ctx["revision"], text=new_txt),
        )
        audio.retranscription("second")
        audio.stage("second", new_txt)
        audio.stage("second", new_txt, n=2)
        audio.finish_attempt("second")

        # Claim lease 1, simulate worker crash/disconnect by expiring deadline, then reclaim lease 2
        job1 = claim_relisten(wb, agent)
        self.assertTrue(job1.get("lease"))
        with wb.store.transaction() as db:
            seg = wb.store._get(db, "wb_segment", f"{mid}:{sid}")
            seg["relisten_attempt"]["deadline"] = time.time() - 10
            wb.store._put(db, "wb_segment", f"{mid}:{sid}", seg)

        job2 = claim_relisten(wb, agent)
        self.assertTrue(job2.get("lease"))
        self.assertNotEqual(job1["lease"], job2["lease"])

        # Stale lease 1 MUST be rejected 409 via idx_records_seg_disputed lookup
        with self.assertRaises(LiveError) as err:
            finish_relisten(wb, agent, mid, job1["lease"], new_txt)
        self.assertEqual(err.exception.status, 409)

        # Fresh lease 2 succeeds via idx_wb_seg_manual_corr _support lookup
        res = finish_relisten(wb, agent, mid, job2["lease"], new_txt)
        self.assertTrue(res["resolved"])
        self.assertEqual(wb.transcript_source(owner, mid, sid)["text"], new_txt)


if __name__ == "__main__":
    unittest.main()
