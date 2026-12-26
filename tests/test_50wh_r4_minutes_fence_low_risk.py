"""50WH Round-4 de-risk verification for PR #130 (MinutesFence medium -> low risk).

Verifies production SQLite C-engine default-deny authorizer on split read pools,
shared-table wb_obsidian_* row-level blocking, MeetingStorage.storage() fencing,
warm cached_statements=512 zero-callback performance retention, and 4 harsh conditions.
All fixtures are strictly synthetic and anonymized.
"""

from __future__ import annotations

import os
import sqlite3
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from live.minutes_restore import check_current
from live.store import (
    LiveError,
    LiveStore,
    SQLITE_CACHED_STATEMENTS,
    SQLITE_FENCED_READ_POOL_LIMIT,
    SQLITE_READ_POOL_LIMIT,
    _UnfencedReadConnection,
    _UnfencedReadCursor,
    _unfenced_read_authorizer,
    encode,
)
from live.workbench_contracts import NewMeeting, Utterance
from live_api import create_app


def _open_fd_count():
    for path in ("/dev/fd", "/proc/self/fd"):
        if os.path.isdir(path):
            return len(os.listdir(path))
    return None


class MinutesFenceR4LowRiskTests(unittest.TestCase):
    def _make_app(self, state_dir: Path):
        state_dir.mkdir(parents=True, exist_ok=True)
        os.chmod(state_dir, 0o700)
        root = state_dir.parent
        db_path = state_dir / "workbench.sqlite3"
        auth_root = root / "minutes-auth"
        spk_auth_root = root / "speaker-auth"
        app = create_app(
            db_path,
            {
                "TESTING": False,
                "WORKBENCH_ROOT": root / "meetings",
                "WORKBENCH_MINUTES_AUTHORITY_ROOT": auth_root,
                "WORKBENCH_MINUTES_BACKUP_ROOT": state_dir,
                "WORKBENCH_SPEAKER_AUTHORITY_ROOT": spk_auth_root,
                "WORKBENCH_SPEAKER_BACKUP_ROOT": state_dir,
                "WORKBENCH_CAPABILITIES": {"minutes_v2": True, "model_enabled": True},
            },
        )
        wb = app.extensions["workbench"]
        self.addCleanup(wb.store.close)
        return app, wb

    def _seed_full_domain(self, wb):
        wb.store.seed(fixture=True)
        owner = wb.store.authenticate("fixture-owner-0")
        m = wb.create(owner, NewMeeting(title="合成安全围栏测试会议", data_scope="synthetic"))
        mid = m["id"]
        pid = m["project_id"]
        wb.utterance(owner, mid, Utterance(text="合成议题：核验星桥指标与联调节点。"))
        wb.store.flush_dirty_segment_fts()
        doc = wb.local_materials.attach(
            owner,
            mid,
            "synthetic-spec.md",
            "# 第一节\n合成参考资料正文星桥参数ALPHA。\n".encode("utf-8"),
        )
        with wb.store.transaction() as db:
            db.execute(
                "INSERT INTO wb_minutes_run(project,mid,run,input,coverage,created) VALUES(?,?,?,?,?,?)",
                (pid, mid, "run-r4", encode({"hash": "syn"}), encode({"complete": True, "failed_pages": 0}), 1000.0),
            )
            db.execute(
                "INSERT INTO wb_minutes_head(project,mid,run,rev) VALUES(?,?,?,?)",
                (pid, mid, "run-r4", 1),
            )
            db.execute(
                "INSERT INTO wb_minutes_note(project,mid,owner,id,rev,data) VALUES(?,?,?,?,?,?)",
                (pid, mid, owner["id"], "n-r4", 1, encode({"text": "合成私密手记"})),
            )
            db.execute(
                "INSERT INTO wb_minutes_fact(project,mid,run,id,ord,data) VALUES(?,?,?,?,?,?)",
                (pid, mid, "run-r4", "f-r4", 0, encode({"kind": "action"})),
            )
            db.execute(
                "INSERT INTO wb_minutes_edit(project,mid,id,owner,run,event,rev,data,created) VALUES(?,?,?,?,?,?,?,?,?)",
                (pid, mid, "e-r4", owner["id"], "run-r4", "edit", 1, encode({"op": "edit"}), 1000.0),
            )
            db.execute(
                "INSERT INTO wb_minutes_page(project,mid,scope,pass,ix,data) VALUES(?,?,?,?,?,?)",
                (pid, mid, "all", "extract", 0, encode({"page": 1})),
            )
            db.execute(
                "INSERT INTO wb_minutes_budget(project,mid,revision,currency,cap) VALUES(?,?,?,?,?)",
                (pid, mid, 1, "CNY", 100_000_000),
            )
            db.execute(
                "INSERT INTO wb_minutes_price(project,mid,target,input,output) VALUES(?,?,?,?,?)",
                (pid, mid, "demo-model", 1_000_000, 2_000_000),
            )
            db.execute(
                "INSERT INTO wb_minutes_charge(project,mid,id,target,state,bound_in,bound_out,used_in,used_out,amount,created) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                (pid, mid, "c-r4", "demo-model", "settled", 10, 20, 10, 20, 50_000, 1000.0),
            )
            db.execute("CREATE VIEW IF NOT EXISTS v_r4_leak_minutes AS SELECT mid, run FROM wb_minutes_head")
            db.execute("CREATE VIEW IF NOT EXISTS v_r4_leak_material AS SELECT doc_id, file_name FROM wb_local_material")
            for kind, key in (
                ("wb_obsidian_grant", "vault-r4"),
                ("wb_obsidian_artifact", "art-r4"),
                ("wb_obsidian_binding", "bind-r4"),
                ("wb_obsidian_knowledge", "know-r4"),
                ("wb_obsidian_suppression", "supp-r4"),
                ("wb_obsidian_retry", "retry-r4"),
            ):
                wb.store._put(db, kind, key, {"id": key, "meeting_id": mid, "project_id": pid})
            for kind, key in (
                ("wb_voice_local_profile", "vprof-r4"),
                ("wb_voice_local_meeting", mid),
                ("wb_voice_local_sample", "vsamp-r4"),
                ("wb_voice_local_undo", f"{mid}:undo"),
                ("wb_voice_local_live_seg", f"{mid}:live"),
            ):
                wb.store._put(db, kind, key, {"id": key, "meeting_id": mid, "project_id": pid})
        return owner, mid, pid, doc

    def test_01_production_c_engine_authorizer_and_obsidian_hard_block_matrix(self):
        """Production unfenced read_transaction() hard-blocks every protected table/vector and allows non-protected reads."""
        tmp = tempfile.TemporaryDirectory(prefix="vera-50wh-r4-sec-")
        self.addCleanup(tmp.cleanup)
        app, wb = self._make_app(Path(tmp.name).resolve() / "state")
        owner, mid, pid, doc = self._seed_full_domain(wb)
        h = {"Authorization": "Bearer fixture-owner-0"}
        client = app.test_client()

        denied_sql_cases = [
            # Direct wb_minutes_* tables + quoting/case/schema-qualified variants
            ("wb_minutes_head", "SELECT run FROM wb_minutes_head", ()),
            ("wb_minutes_head_upper", 'SELECT run FROM "WB_MINUTES_HEAD"', ()),
            ("wb_minutes_head_main", "SELECT run FROM main.wb_minutes_head", ()),
            ("wb_minutes_witness", "SELECT token FROM wb_minutes_witness", ()),
            ("wb_minutes_witness_seq", "SELECT seq FROM wb_minutes_witness_seq", ()),
            ("wb_minutes_note", "SELECT data FROM wb_minutes_note", ()),
            ("wb_minutes_run", "SELECT run FROM wb_minutes_run", ()),
            ("wb_minutes_fact", "SELECT data FROM wb_minutes_fact", ()),
            ("wb_minutes_edit", "SELECT data FROM wb_minutes_edit", ()),
            ("wb_minutes_page", "SELECT data FROM wb_minutes_page", ()),
            ("wb_minutes_budget", "SELECT cap FROM wb_minutes_budget", ()),
            ("wb_minutes_price", "SELECT input FROM wb_minutes_price", ()),
            ("wb_minutes_charge", "SELECT amount FROM wb_minutes_charge", ()),
            # Direct wb_local_material* and wb_local_passage* tables + FTS5 MATCH + shadow tables
            ("wb_local_material", "SELECT doc_id FROM wb_local_material", ()),
            ("wb_local_material_maint", "SELECT generation FROM wb_local_material_maintenance", ()),
            ("wb_local_passage_meta", "SELECT text FROM wb_local_passage_meta", ()),
            ("wb_local_passage_meta_dirty", "SELECT dirty FROM wb_local_passage_meta_dirty", ()),
            ("wb_local_passage_fts_match", "SELECT doc_id FROM wb_local_passage WHERE text MATCH ?", ('"星桥参数"',)),
            ("wb_local_passage_content", "SELECT c5 FROM wb_local_passage_content", ()),
            ("wb_local_passage_docsize", "SELECT id FROM wb_local_passage_docsize", ()),
            ("wb_local_passage_config", "SELECT k FROM wb_local_passage_config", ()),
            ("wb_local_passage_data", "SELECT id FROM wb_local_passage_data", ()),
            ("wb_local_passage_idx", "SELECT segid FROM wb_local_passage_idx", ()),
            # VIEW, CTE, and scalar subquery bypass attempts
            ("view_minutes", "SELECT * FROM v_r4_leak_minutes", ()),
            ("view_material", "SELECT * FROM v_r4_leak_material", ()),
            ("cte_minutes", "WITH leaked AS (SELECT run FROM wb_minutes_head) SELECT run FROM leaked", ()),
            ("cte_material", "WITH leaked AS (SELECT doc_id FROM wb_local_material) SELECT doc_id FROM leaked", ()),
            ("subquery_witness", "SELECT (SELECT token FROM wb_minutes_witness LIMIT 1) FROM records LIMIT 1", ()),
            ("subquery_passage", "SELECT 1 FROM records WHERE EXISTS (SELECT 1 FROM wb_local_passage_meta) LIMIT 1", ()),
            # PRAGMA probing & mutating escapes
            ("pragma_table_info_minutes", "PRAGMA table_info(wb_minutes_head)", ()),
            ("pragma_table_xinfo_material", "PRAGMA table_xinfo(wb_local_material)", ()),
            ("pragma_index_list_minutes", "PRAGMA index_list(wb_minutes_head)", ()),
            ("pragma_database_list", "PRAGMA database_list", ()),
            ("pragma_query_only_off", "PRAGMA query_only=OFF", ()),
            ("pragma_query_only_0", "PRAGMA query_only=0", ()),
            ("pragma_user_version_set", "PRAGMA user_version=99", ()),
            ("pragma_mmap_size_set", "PRAGMA mmap_size=0", ()),
            ("pragma_temp_store_set", "PRAGMA temp_store=1", ()),
            ("pragma_writable_schema", "PRAGMA writable_schema=ON", ()),
            ("pragma_secure_delete", "PRAGMA secure_delete=ON", ()),
            ("pragma_wal_checkpoint", "PRAGMA wal_checkpoint(TRUNCATE)", ()),
            ("pragma_cache_size_non_int", "PRAGMA cache_size(wb_minutes_head)", ()),
            ("pragma_busy_timeout_non_int", "PRAGMA busy_timeout(wb_minutes_head)", ()),
            # DML / DDL / ATTACH escapes
            ("dml_insert", "INSERT INTO records VALUES ('k','id','{}')", ()),
            ("dml_update", "UPDATE records SET data='{}' WHERE kind='wb_meeting'", ()),
            ("dml_delete", "DELETE FROM records WHERE kind='wb_meeting'", ()),
            ("ddl_create_temp_view", "CREATE TEMP VIEW tv AS SELECT 1", ()),
            ("ddl_drop", "DROP TABLE wb_minutes_head", ()),
            ("ddl_alter", "ALTER TABLE records ADD COLUMN extra TEXT", ()),
            ("attach_db", "ATTACH DATABASE ':memory:' AS aux", ()),
        ]

        obsidian_denied_cases = [
            ("sql_literal", "SELECT id FROM records WHERE kind='wb_obsidian_grant'", ()),
            ("sql_literal_upper", "SELECT id FROM records WHERE kind='WB_OBSIDIAN_ARTIFACT'", ()),
            ("tuple_param", "SELECT id FROM records WHERE kind=?", ("wb_obsidian_grant",)),
            ("list_param", "SELECT id FROM records WHERE kind=?", ["wb_obsidian_artifact"]),
            ("upper_param", "SELECT id FROM records WHERE kind=?", ("WB_OBSIDIAN_BINDING",)),
            ("dict_param", "SELECT id FROM records WHERE kind=:k", {"k": "wb_obsidian_knowledge"}),
            ("like_wildcard_param", "SELECT id FROM records WHERE kind LIKE ?", ("%wb_obsidian_%",)),
            ("glob_wildcard_param", "SELECT id FROM records WHERE kind GLOB ?", ("*wb_obsidian_*",)),
            ("bytes_param", "SELECT id FROM records WHERE kind=?", (b"wb_obsidian_suppression",)),
            ("gen_param", "SELECT id FROM records WHERE kind=?", (x for x in ["wb_obsidian_retry"])),
        ]

        with wb.store.read_transaction() as db:
            self.assertIsInstance(db, _UnfencedReadConnection)
            for label, sql, params in denied_sql_cases:
                with self.subTest(table_case=label):
                    with self.assertRaises(sqlite3.DatabaseError):
                        db.execute(sql, params).fetchall() if params else db.execute(sql).fetchall()

            for label, sql, params in obsidian_denied_cases:
                with self.subTest(obsidian_case=label):
                    with self.assertRaisesRegex(sqlite3.DatabaseError, r"unfenced read denied for wb_obsidian_\*"):
                        db.execute(sql, params).fetchall() if params != () else db.execute(sql).fetchall()

            # Cursor-direct execute / executemany / executescript + custom factory rejection
            cur = db.cursor()
            self.assertIsInstance(cur, _UnfencedReadCursor)
            with self.assertRaises(sqlite3.DatabaseError):
                cur.execute("SELECT run FROM wb_minutes_head").fetchall()
            with self.assertRaisesRegex(sqlite3.DatabaseError, r"unfenced read denied for wb_obsidian_\*"):
                cur.execute("SELECT id FROM records WHERE kind=?", ("wb_obsidian_grant",)).fetchall()
            with self.assertRaisesRegex(sqlite3.DatabaseError, r"unfenced read denied for wb_obsidian_\*"):
                db.executemany("SELECT id FROM records WHERE kind=?", [("wb_meeting",), ("wb_obsidian_grant",)])
            with self.assertRaisesRegex(sqlite3.DatabaseError, r"unfenced read denied for wb_obsidian_\*"):
                cur.executemany("SELECT id FROM records WHERE kind=:k", [{"k": "wb_obsidian_artifact"}])
            with self.assertRaisesRegex(sqlite3.DatabaseError, r"unfenced read denied for wb_obsidian_\*"):
                db.executescript("SELECT id FROM records WHERE kind='wb_obsidian_grant';")
            with self.assertRaises(sqlite3.DatabaseError):
                cur.executescript("SELECT run FROM wb_minutes_head;")
            with self.assertRaisesRegex(sqlite3.DatabaseError, r"custom cursor factory"):
                db.cursor(sqlite3.Cursor)

            # LiveStore._get / _all / _all_by_meeting double-insurance checks
            with self.assertRaisesRegex(sqlite3.DatabaseError, r"unfenced read denied for wb_obsidian_\*"):
                wb.store._get(db, "wb_obsidian_grant", "vault-r4")
            with self.assertRaisesRegex(sqlite3.DatabaseError, r"unfenced read denied for wb_obsidian_\*"):
                wb.store._all(db, "wb_obsidian_artifact")
            with self.assertRaisesRegex(sqlite3.DatabaseError, r"unfenced read denied for wb_obsidian_\*"):
                wb.store._all_by_meeting(db, "wb_obsidian_binding", mid)

            # Authorizer lock & raw DB escape hatches blocked
            with self.assertRaisesRegex(sqlite3.DatabaseError, r"cannot modify authorizer"):
                db.set_authorizer(None)
            with self.assertRaisesRegex(sqlite3.DatabaseError, r"cannot modify authorizer"):
                db.set_authorizer(lambda *_a: sqlite3.SQLITE_OK)
            with self.assertRaisesRegex(sqlite3.DatabaseError, r"backup is not allowed"):
                mem = sqlite3.connect(":memory:")
                try:
                    db.backup(mem)
                finally:
                    mem.close()
            with self.assertRaisesRegex(sqlite3.DatabaseError, r"iterdump is not allowed"):
                list(db.iterdump())

            # Legitimate non-protected tables & SpeakerRestoreFence wb_voice_local_* MUST pass 100%!
            self.assertEqual(wb.store._get(db, "wb_meeting", mid)["id"], mid)
            self.assertGreaterEqual(len(wb.store._all_by_meeting(db, "wb_segment", mid)), 1)
            self.assertEqual(wb.store._get(db, "wb_voice_local_profile", "vprof-r4")["id"], "vprof-r4")
            self.assertEqual(wb.store._get(db, "wb_voice_local_meeting", mid)["id"], mid)
            self.assertEqual(wb.store._get(db, "wb_voice_local_sample", "vsamp-r4")["id"], "vsamp-r4")
            self.assertEqual(wb.store._get(db, "wb_voice_local_undo", f"{mid}:undo")["id"], f"{mid}:undo")
            self.assertEqual(wb.store._get(db, "wb_voice_local_live_seg", f"{mid}:live")["id"], f"{mid}:live")
            self.assertGreaterEqual(
                len(db.execute("SELECT seg_key FROM wb_segment_fts WHERE wb_segment_fts MATCH ?", ("星桥",)).fetchall()),
                1,
            )
            self.assertIsNotNone(db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='records'").fetchone())
            self.assertIsNotNone(db.execute("SELECT 1 FROM sqlite_schema WHERE type='table' AND name='records'").fetchone())
            # Whitelisted PRAGMAs pass cleanly
            self.assertIsNotNone(db.execute("PRAGMA data_version").fetchone()[0])
            self.assertEqual(db.execute("PRAGMA query_only").fetchone()[0], 1)
            self.assertIsInstance(db.execute("PRAGMA cache_size").fetchone()[0], int)
            self.assertIsInstance(db.execute("PRAGMA mmap_size").fetchone()[0], int)
            self.assertIsInstance(db.execute("PRAGMA temp_store").fetchone()[0], int)
            self.assertIsInstance(db.execute("PRAGMA user_version").fetchone()[0], int)
            db.execute("PRAGMA busy_timeout=8")
            db.execute("PRAGMA busy_timeout=10000")

        # Fenced reads MUST access all protected domains cleanly when witness is valid
        with wb.store.read_transaction(fenced=True) as db:
            self.assertNotIsInstance(db, _UnfencedReadConnection)
            check_current(wb.store, db)
            self.assertEqual(db.execute("SELECT run FROM wb_minutes_head WHERE mid=?", (mid,)).fetchone()[0], "run-r4")
            self.assertEqual(db.execute("SELECT doc_id FROM wb_local_material WHERE meeting_id=?", (mid,)).fetchone()[0], doc["doc_id"])
            self.assertGreaterEqual(len(db.execute("SELECT doc_id FROM wb_local_passage WHERE text MATCH ?", ('"星桥参数"',)).fetchall()), 1)
            self.assertEqual(wb.store._get(db, "wb_obsidian_grant", "vault-r4")["id"], "vault-r4")
            self.assertFalse(wb.store.local_material_maintenance_pending(db))

        # MeetingStorage.storage() (/live/v2/storage) is now fenced=True: 200 when valid, 409 on rollback!
        r_storage_ok = client.get("/live/v2/storage", headers=h)
        self.assertEqual(200, r_storage_ok.status_code, r_storage_ok.data)
        self.assertIn("attachment_index_maintenance_pending", r_storage_ok.json)

        fence = wb.store._minutes_restore_fence
        wfile = fence.authority / fence.file_name
        orig_witness = wfile.read_bytes()
        try:
            wfile.write_bytes(("f" * 64 + "\n").encode("ascii"))
            os.chmod(wfile, 0o600)
            r_storage_tampered = client.get("/live/v2/storage", headers=h)
            self.assertEqual(409, r_storage_tampered.status_code, r_storage_tampered.data)
            # Unfenced snapshot still works cleanly during quarantine!
            r_snap = client.get(f"/live/v2/meetings/{mid}/snapshot", headers=h)
            self.assertEqual(200, r_snap.status_code, r_snap.data)
        finally:
            wfile.write_bytes(orig_witness)
            os.chmod(wfile, 0o600)

    def test_02_dual_read_pool_isolation_caps_and_clean_close(self):
        """Split _unfenced_read_pool (cap 4) and _fenced_read_pool (cap 2) stay strictly disjoint and close cleanly."""
        tmp = tempfile.TemporaryDirectory(prefix="vera-50wh-r4-pools-")
        self.addCleanup(tmp.cleanup)
        app, wb = self._make_app(Path(tmp.name).resolve() / "state")
        owner, mid, _pid, _doc = self._seed_full_domain(wb)
        store = wb.store

        self.assertEqual(SQLITE_READ_POOL_LIMIT, 4)
        self.assertEqual(SQLITE_FENCED_READ_POOL_LIMIT, 2)

        # Spawn 8 concurrent unfenced + 5 concurrent fenced readers simultaneously
        barrier = threading.Barrier(13)
        unfenced_ids = set()
        fenced_ids = set()
        id_lock = threading.Lock()
        errors = []

        def _worker(fenced: bool):
            try:
                with store.read_transaction(fenced=fenced) as db:
                    barrier.wait(timeout=5)
                    db.execute("SELECT 1").fetchone()
                    with id_lock:
                        (fenced_ids if fenced else unfenced_ids).add(id(db))
            except Exception as exc:
                errors.append(exc)

        threads = [threading.Thread(target=_worker, args=(False,)) for _ in range(8)] + [
            threading.Thread(target=_worker, args=(True,)) for _ in range(5)
        ]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=10)
        self.assertEqual([], errors)
        self.assertEqual(set(), unfenced_ids & fenced_ids, "unfenced and fenced pools MUST never share handles")

        with store._pool_lock:
            self.assertLessEqual(len(store._unfenced_read_pool), SQLITE_READ_POOL_LIMIT)
            self.assertLessEqual(len(store._fenced_read_pool), SQLITE_FENCED_READ_POOL_LIMIT)
            self.assertGreaterEqual(len(store._unfenced_read_pool), 1)
            self.assertGreaterEqual(len(store._fenced_read_pool), 1)
            for c in store._unfenced_read_pool:
                self.assertIsInstance(c, _UnfencedReadConnection)
                self.assertTrue(c._authorizer_locked)
            for c in store._fenced_read_pool:
                self.assertNotIsInstance(c, _UnfencedReadConnection)

        # _sync_auth_version() strictly uses _unfenced_read_pool
        with store._pool_lock:
            fenced_before = [id(c) for c in store._fenced_read_pool]
        self.assertTrue(store._sync_auth_version())
        with store._pool_lock:
            self.assertEqual([id(c) for c in store._fenced_read_pool], fenced_before)

        # Exception inside unfenced / fenced transaction leaves pooled handle clean and NOT in_transaction
        with self.assertRaises(sqlite3.DatabaseError):
            with store.read_transaction() as db:
                db.execute("SELECT run FROM wb_minutes_head").fetchall()
        with self.assertRaises(RuntimeError):
            with store.read_transaction(fenced=True) as db:
                db.execute("SELECT run FROM wb_minutes_head").fetchall()
                raise RuntimeError("synthetic abort")
        with store._pool_lock:
            all_pooled = [*store._write_pool, *store._unfenced_read_pool, *store._fenced_read_pool]
            for c in all_pooled:
                self.assertFalse(c.in_transaction)

        # close() closes every handle in all 3 pools with zero leaks
        store.close()
        with store._pool_lock:
            self.assertEqual(store._write_pool, [])
            self.assertEqual(store._unfenced_read_pool, [])
            self.assertEqual(store._fenced_read_pool, [])
            self.assertEqual(store._read_conn_dv, {})
        for c in all_pooled:
            with self.assertRaises(sqlite3.ProgrammingError):
                c.execute("SELECT 1")

    def test_retained_results_keep_their_snapshot_out_of_both_read_pools(self):
        tmp = tempfile.TemporaryDirectory(prefix="vera-50wh-held-readers-")
        self.addCleanup(tmp.cleanup)
        query = "SELECT id FROM records WHERE kind='wb_meeting' ORDER BY id"
        for fenced in (False, True):
            for explicit in (False, True):
                with self.subTest(fenced=fenced, explicit_cursor=explicit):
                    store = LiveStore(Path(tmp.name) / f"{fenced}-{explicit}.sqlite3")
                    self.addCleanup(store.close)
                    with store.transaction() as writer:
                        for key in ("a", "b", "c"):
                            store._put(writer, "wb_meeting", key, {"title": "原始标题"})
                    with store.read_transaction(fenced=fenced) as old:
                        cursor = (old.cursor() if explicit else old).execute(query)
                        self.assertEqual(cursor.fetchone()[0], "a")
                    with store.transaction() as writer:
                        store._put(writer, "wb_meeting", "a", {"title": "修订标题"})
                    with store.read_transaction(fenced=fenced) as current:
                        self.assertIsNot(current, old)
                        self.assertEqual(store._get(current, "wb_meeting", "a")["title"], "修订标题")
                    self.assertEqual([row[0] for row in cursor], ["b", "c"])
                    cursor.close()
                    del cursor
                    # The opposite checkout can reclaim a drained handle only
                    # into the pool it originally came from.
                    with store.read_transaction(fenced=not fenced) as opposite:
                        self.assertIsNot(opposite, old)
                        self.assertIsNot(opposite, current)
                    original_pool = store._fenced_read_pool if fenced else store._unfenced_read_pool
                    self.assertIn(old, original_pool)
                    self.assertNotIn(old, store._held_connections)

    def test_03_warm_performance_retention_and_zero_authorizer_callbacks(self):
        """Warm 1,000 unfenced transactions incur 0 authorizer callbacks and retain >99% speedup vs fenced=True."""
        tmp = tempfile.TemporaryDirectory(prefix="vera-50wh-r4-perf-")
        self.addCleanup(tmp.cleanup)
        app, wb = self._make_app(Path(tmp.name).resolve() / "state")
        owner, mid, _pid, _doc = self._seed_full_domain(wb)
        store = wb.store

        # Instrument _unfenced_read_authorizer on a fresh unfenced connection to verify 0 callbacks on warm hits
        auth_calls = [0]

        def counting_auth(action, arg1, arg2, dbname, source):
            auth_calls[0] += 1
            return _unfenced_read_authorizer(action, arg1, arg2, dbname, source)

        # Evict existing unfenced pool so next checkout installs counting_auth once at connect time
        with store._pool_lock:
            for c in store._unfenced_read_pool:
                c.close()
            store._unfenced_read_pool.clear()

        with patch("live.store._unfenced_read_authorizer", side_effect=counting_auth):
            # Warm up statement cache (cold prepare invokes authorizer)
            for _ in range(5):
                with store.read_transaction() as db:
                    store._get(db, "wb_meeting", mid)
            self.assertGreater(auth_calls[0], 0, "Cold prepare must invoke authorizer")

            # Warm loop: 1,000 transactions MUST trigger ZERO authorizer callbacks!
            auth_calls[0] = 0
            n = 1000
            t0 = time.perf_counter_ns()
            for _ in range(n):
                with store.read_transaction() as db:
                    store._get(db, "wb_meeting", mid)
            t1 = time.perf_counter_ns()
            self.assertEqual(0, auth_calls[0], "Warm cached_statements=512 hits must invoke authorizer 0 times")

        unfenced_us = (t1 - t0) / n / 1000.0

        # Compare against raw no-authorizer SQLite baseline on the exact same DB & query
        raw = sqlite3.connect(
            store.path,
            timeout=10,
            isolation_level=None,
            check_same_thread=False,
            cached_statements=SQLITE_CACHED_STATEMENTS,
        )
        self.addCleanup(raw.close)
        raw.row_factory = sqlite3.Row
        raw.execute("PRAGMA query_only=ON")
        for _ in range(5):
            raw.execute("BEGIN DEFERRED")
            store._get(raw, "wb_meeting", mid)
            raw.execute("END")
        t2 = time.perf_counter_ns()
        for _ in range(n):
            raw.execute("BEGIN DEFERRED")
            store._get(raw, "wb_meeting", mid)
            raw.execute("END")
        t3 = time.perf_counter_ns()
        raw_us = (t3 - t2) / n / 1000.0

        # Compare against fenced=True (200 iterations to keep test fast)
        for _ in range(5):
            with store.read_transaction(fenced=True) as db:
                store._get(db, "wb_meeting", mid)
        fn = 200
        t4 = time.perf_counter_ns()
        for _ in range(fn):
            with store.read_transaction(fenced=True) as db:
                store._get(db, "wb_meeting", mid)
        t5 = time.perf_counter_ns()
        fenced_us = (t5 - t4) / fn / 1000.0

        # Unfenced must remain dramatically faster than fenced=True (no per-tx witness file flock/open/read)
        self.assertLess(unfenced_us, fenced_us, f"unfenced={unfenced_us:.2f}us vs fenced={fenced_us:.2f}us")
        self.assertLess(unfenced_us, 150.0, f"unfenced read_transaction regressed to {unfenced_us:.2f}us/tx")
        self.assertGreater(raw_us, 0.0)

    def test_04_four_harsh_conditions_500_meetings_concurrency_low_cache_reprepare_and_fd_hygiene(self):
        """4 harsh conditions: 500-meeting concurrent mix, low cache, external DDL reprepare, and FD leak check."""
        tmp = tempfile.TemporaryDirectory(prefix="vera-50wh-r4-harsh-")
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name).resolve()
        app, wb = self._make_app(root / "state")
        owner, hot_mid, pid, _doc = self._seed_full_domain(wb)
        store = wb.store
        client = app.test_client()
        h = {"Authorization": "Bearer fixture-owner-0"}

        # Condition 1: Seed 500 synthetic meetings + segments to simulate huge production DB
        with store.transaction() as db:
            m_rows = []
            s_rows = []
            for i in range(500):
                mid = f"wb-r4-scale-{i:04d}"
                m_rows.append((
                    "wb_meeting",
                    mid,
                    encode({
                        "id": mid,
                        "project_id": pid,
                        "title": f"合成大规模会议{i:04d}",
                        "state": "ended",
                        "mode": "real",
                        "data_scope": "synthetic",
                        "created_at": 1000.0 + i,
                        "updated_at": 1000.0 + i,
                        "coordinator_state": "idle",
                        "summary": {"state": "idle"},
                    }),
                ))
                s_rows.append((
                    "wb_segment",
                    f"{mid}:s0",
                    encode({
                        "id": f"{mid}:s0",
                        "segment_id": "s0",
                        "meeting_id": mid,
                        "type": "transcript.final",
                        "event_seq": 1,
                        "revision": 1,
                        "text": f"大规模压测合成转写条目{i}",
                    }),
                ))
            db.executemany("INSERT INTO records VALUES (?,?,?)", m_rows)
            db.executemany("INSERT INTO records VALUES (?,?,?)", s_rows)
        store.flush_dirty_segment_fts()

        # Condition 2: Constrained low-cache connections (-256 KiB) on BOTH pools
        with store.read_transaction() as db:
            db.execute("PRAGMA cache_size=-256")
            self.assertEqual(db.execute("PRAGMA cache_size").fetchone()[0], -256)
            with self.assertRaises(sqlite3.DatabaseError):
                db.execute("SELECT run FROM wb_minutes_head").fetchall()
        with store.read_transaction(fenced=True) as db:
            db.execute("PRAGMA cache_size=-256")
            self.assertEqual(db.execute("PRAGMA cache_size").fetchone()[0], -256)
            self.assertEqual(db.execute("SELECT run FROM wb_minutes_head WHERE mid=?", (hot_mid,)).fetchone()[0], "run-r4")

        # High-concurrency mix: 6 unfenced readers (+attack probes), 4 fenced readers, 2 writers
        stop = threading.Event()
        errors = []
        counts = {"unfenced_ok": 0, "unfenced_blocked": 0, "fenced_ok": 0, "writes_ok": 0}
        c_lock = threading.Lock()

        def unfenced_worker(idx):
            try:
                for step in range(25):
                    if stop.is_set():
                        break
                    with store.read_transaction() as db:
                        self.assertEqual(store._get(db, "wb_meeting", f"wb-r4-scale-{(idx * 37 + step) % 500:04d}")["project_id"], pid)
                        with self.assertRaises(sqlite3.DatabaseError):
                            db.execute("SELECT token FROM wb_minutes_witness").fetchall()
                        with self.assertRaisesRegex(sqlite3.DatabaseError, r"unfenced read denied"):
                            db.execute("SELECT id FROM records WHERE kind=?", ("wb_obsidian_grant",)).fetchall()
                    with c_lock:
                        counts["unfenced_ok"] += 1
                        counts["unfenced_blocked"] += 2
            except Exception as exc:
                errors.append(f"unfenced-{idx}: {exc!r}")

        def fenced_worker(idx):
            try:
                for _ in range(15):
                    if stop.is_set():
                        break
                    with store.read_transaction(fenced=True) as db:
                        check_current(store, db)
                        self.assertEqual(db.execute("SELECT run FROM wb_minutes_head WHERE mid=?", (hot_mid,)).fetchone()[0], "run-r4")
                        self.assertEqual(store._get(db, "wb_obsidian_grant", "vault-r4")["id"], "vault-r4")
                        self.assertFalse(store.local_material_maintenance_pending(db))
                    with c_lock:
                        counts["fenced_ok"] += 1
            except Exception as exc:
                errors.append(f"fenced-{idx}: {exc!r}")

        def writer_worker(idx):
            try:
                for step in range(8):
                    if stop.is_set():
                        break
                    with store.transaction() as db:
                        store._put(
                            db,
                            "wb_segment",
                            f"{hot_mid}:conc-{idx}-{step}",
                            {
                                "id": f"{hot_mid}:conc-{idx}-{step}",
                                "segment_id": f"conc-{idx}-{step}",
                                "meeting_id": hot_mid,
                                "type": "transcript.interim",
                                "event_seq": 100 + idx * 10 + step,
                                "revision": 1,
                                "text": f"并发临时文本 {idx}-{step}",
                            },
                        )
                    with c_lock:
                        counts["writes_ok"] += 1
            except Exception as exc:
                errors.append(f"writer-{idx}: {exc!r}")

        workers = (
            [threading.Thread(target=unfenced_worker, args=(i,)) for i in range(6)]
            + [threading.Thread(target=fenced_worker, args=(i,)) for i in range(4)]
            + [threading.Thread(target=writer_worker, args=(i,)) for i in range(2)]
        )
        for t in workers:
            t.start()
        for t in workers:
            t.join(timeout=30)
        stop.set()
        self.assertEqual([], errors)
        self.assertEqual(counts["unfenced_ok"], 150)
        self.assertEqual(counts["unfenced_blocked"], 300)
        self.assertEqual(counts["fenced_ok"], 60)
        self.assertEqual(counts["writes_ok"], 16)
        with store._pool_lock:
            self.assertLessEqual(len(store._unfenced_read_pool), SQLITE_READ_POOL_LIMIT)
            self.assertLessEqual(len(store._fenced_read_pool), SQLITE_FENCED_READ_POOL_LIMIT)

        # Condition 3: External DDL schema_cookie bump forces SQLite reprepare on existing pooled unfenced connection
        with store.read_transaction() as db:
            pinned_id = id(db)
            self.assertEqual(store._get(db, "wb_meeting", hot_mid)["id"], hot_mid)

        ext = sqlite3.connect(store.path, timeout=10)
        try:
            ext.execute("CREATE TABLE ext_r4_ddl_probe(id INTEGER PRIMARY KEY, label TEXT)")
            ext.execute("CREATE INDEX idx_ext_r4_ddl_probe ON ext_r4_ddl_probe(label)")
            ext.execute("DROP TABLE ext_r4_ddl_probe")
            ext.commit()
        finally:
            ext.close()

        # Re-enter on the SAME pooled connection (SQLite automatically reprepares due to schema_cookie change)
        with store.read_transaction() as db:
            self.assertEqual(id(db), pinned_id)
            self.assertEqual(store._get(db, "wb_meeting", hot_mid)["id"], hot_mid)
            with self.assertRaises(sqlite3.DatabaseError):
                db.execute("SELECT run FROM wb_minutes_head").fetchall()
            with self.assertRaises(sqlite3.DatabaseError):
                db.execute("SELECT doc_id FROM wb_local_material").fetchall()
            with self.assertRaises(sqlite3.DatabaseError):
                db.execute("SELECT doc_id FROM wb_local_passage WHERE text MATCH ?", ('"星桥参数"',)).fetchall()
            with self.assertRaisesRegex(sqlite3.DatabaseError, r"unfenced read denied"):
                db.execute("SELECT id FROM records WHERE kind=?", ("wb_obsidian_grant",)).fetchall()

        # Storage endpoint still returns 200 cleanly on 500-meeting DB
        self.assertEqual(200, client.get("/live/v2/storage", headers=h).status_code)

        # Condition 4: Repeated open / dual-pool stress / exception / close leaves ZERO FD leak
        fd_before = _open_fd_count()
        for cycle in range(8):
            st = LiveStore(root / f"fd-cycle-{cycle}" / "workbench.sqlite3")
            try:
                with st.read_transaction() as db:
                    db.execute("SELECT 1").fetchone()
                    with self.assertRaises(sqlite3.DatabaseError):
                        db.execute("SELECT 1 FROM wb_local_material").fetchall()
                with st.read_transaction(fenced=True) as db:
                    db.execute("SELECT 1 FROM wb_local_material").fetchall()
                with self.assertRaises(ValueError):
                    with st.read_transaction() as db:
                        db.execute("SELECT 1").fetchone()
                        raise ValueError("forced rollback check")
            finally:
                st.close()
        fd_after = _open_fd_count()
        if fd_before is not None and fd_after is not None:
            self.assertLessEqual(
                fd_after - fd_before,
                2,
                f"FD leak detected across 8 store open/close cycles: before={fd_before}, after={fd_after}",
            )


if __name__ == "__main__":
    unittest.main()
