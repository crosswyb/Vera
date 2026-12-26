"""Adversarial security, N-1 upgrade, and concurrency tests for 50WH MinutesFence fast-path.

All fixtures are 100% synthetic and strictly isolated inside temporary directories.
"""

from __future__ import annotations

import ast
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import errno
import os
from pathlib import Path
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

from filelock import FileLock

from live.minutes_restore import MinutesFence, check_current
from live.reference_index_maintenance import maintain_reference_index_at_startup
from live.speaker_restore_fence import install_speaker_restore_fence, speaker_state_current
from live.store import LiveError, LiveStore, encode
from live.workbench_contracts import NewMeeting, Utterance
from live_api import create_app


class MinutesFence50WHSecurityTests(unittest.TestCase):
    def _make_app(self, state_dir: Path, *, authority_root: Path | None = None, backup_root: Path | None = None):
        state_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        out_dir = state_dir.parent / "outputs"
        out_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        cfg = {
            "TESTING": False,
            "WORKBENCH_ROOT": out_dir,
            "WORKBENCH_CAPABILITIES": {
                "model_enabled": True,
                "search_enabled": False,
                "minutes_v2": True,
            },
            "WORKBENCH_SPEECH_TOKEN": "synthetic-native-token",
        }
        if authority_root is not None:
            cfg["WORKBENCH_MINUTES_AUTHORITY_ROOT"] = authority_root
        if backup_root is not None:
            cfg["WORKBENCH_MINUTES_BACKUP_ROOT"] = backup_root
        app = create_app(state_dir / "workbench.sqlite3", cfg)
        wb = app.extensions["workbench"]
        self.addCleanup(wb.store.close)
        return app, wb

    def _seed(self, wb):
        wb.store.seed(fixture=True)
        owner = wb.store.authenticate("fixture-owner-0")
        mid = wb.create(owner, NewMeeting(title="合成安全围栏测试会", data_scope="synthetic"))["id"]
        wb.utterance(owner, mid, Utterance(text="我们确认周五前完成联调。", segment_id="s1"))
        wb.control(owner, mid, "end")
        return owner, mid

    def test_unfenced_read_transaction_fails_loudly_on_check_current(self):
        tmp = tempfile.TemporaryDirectory(prefix="vera-50wh-unfenced-")
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name).resolve()
        app, wb = self._make_app(root / "state")
        self._seed(wb)
        store = wb.store

        # Default read_transaction() is unfenced: check_current() MUST fail loudly.
        with store.read_transaction() as db:
            with self.assertRaisesRegex(RuntimeError, "fenced=True"):
                check_current(store, db)

        # Even if bootstrap_error is True, unfenced check_current() still fails loudly,
        # while fenced=True fails closed immediately at transaction entry.
        fence = store._minutes_restore_fence
        fence.bootstrap_error = True
        try:
            with store.read_transaction() as db:
                with self.assertRaisesRegex(RuntimeError, "fenced=True"):
                    check_current(store, db)
            with self.assertRaises(LiveError) as ctx:
                with store.read_transaction(fenced=True) as db:
                    self.fail("fenced=True must fail closed before entering body")
            self.assertEqual(409, ctx.exception.status)
        finally:
            fence.bootstrap_error = False

        # Nested read transactions keep per-connection fence state strictly isolated.
        with store.read_transaction(fenced=True) as outer_db:
            check_current(store, outer_db)
            with store.read_transaction() as inner_db:
                with self.assertRaises(RuntimeError):
                    check_current(store, inner_db)
            # Outer fenced connection must remain authorized after inner exits.
            check_current(store, outer_db)

        with store.read_transaction() as outer_unfenced:
            with store.read_transaction(fenced=True) as inner_fenced:
                check_current(store, inner_fenced)
            with self.assertRaises(RuntimeError):
                check_current(store, outer_unfenced)

    def test_db_rollback_tampering_still_caught_100_percent(self):
        tmp = tempfile.TemporaryDirectory(prefix="vera-50wh-rollback-")
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name).resolve()
        state_dir = root / "state"
        app, wb = self._make_app(state_dir)
        _, mid = self._seed(wb)
        h = {"Authorization": "Bearer fixture-owner-0"}
        client = app.test_client()

        self.assertEqual(
            200,
            client.put(
                f"/live/v2/meetings/{mid}/personal-notes/n1",
                headers=h,
                json={"text": "旧快照手记", "expected_revision": 0},
            ).status_code,
        )

        # Warm the location cache before checkpointing.
        for _ in range(20):
            with wb.store.read_transaction(fenced=True) as db:
                check_current(wb.store, db)

        # Backup snapshot at T0
        chk = sqlite3.connect(state_dir / "workbench.sqlite3")
        chk.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        chk.close()
        snap = root / "old-snap.sqlite3"
        shutil.copy2(state_dir / "workbench.sqlite3", snap)

        # Advance DB + witness to T1
        self.assertEqual(
            200,
            client.put(
                f"/live/v2/meetings/{mid}/personal-notes/n1",
                headers=h,
                json={"text": "新提交手记", "expected_revision": 1},
            ).status_code,
        )

        # Tamper witness token on disk while the SAME running LiveStore instance has warm cache
        fence = wb.store._minutes_restore_fence
        wfile = fence.authority / fence.file_name
        real_witness = wfile.read_bytes()
        wfile.write_bytes((("f" * 64) + "\n").encode("ascii"))
        os.chmod(wfile, 0o600)
        try:
            self.assertEqual(
                409,
                client.get(f"/live/v2/meetings/{mid}/personal-notes", headers=h).status_code,
            )
            with self.assertRaises(LiveError) as ctx:
                with wb.store.read_transaction(fenced=True) as db:
                    self.fail("fenced=True must fail closed on witness mismatch")
            self.assertEqual(409, ctx.exception.status)
        finally:
            wfile.write_bytes(real_witness)
            os.chmod(wfile, 0o600)

        # Roll back SQLite file alone to T0 (simulate restore tampering)
        wb.store.close()
        for suf in ("-wal", "-shm"):
            p = Path(str(state_dir / "workbench.sqlite3") + suf)
            if p.exists():
                p.unlink()
        shutil.copy2(snap, state_dir / "workbench.sqlite3")

        # Next fenced read on fresh app MUST fail with 409!
        app2, wb2 = self._make_app(state_dir)
        client2 = app2.test_client()
        self.assertEqual(
            409,
            client2.get(f"/live/v2/meetings/{mid}/personal-notes", headers=h).status_code,
        )
        self.assertEqual(
            409,
            client2.get(f"/live/v2/meetings/{mid}/minutes?section=focus", headers=h).status_code,
        )
        self.assertEqual(
            409,
            client2.get("/live/v2/vaults", headers=h).status_code,
        )
        # Non-minutes reads remain unaffected (quarantine does not break V1 home/auth).
        owner = wb2.store.authenticate("fixture-owner-0")
        self.assertEqual("owner", owner["role"])
        self.assertIn("meetings", wb2.home(owner))

    def test_symlink_swap_attacks_caught_even_with_warm_location_cache(self):
        # 1) Ancestor rename + symlink swap (preserves parent & leaf inodes!)
        with tempfile.TemporaryDirectory(prefix="vera-50wh-anc-sym-") as td:
            root = Path(td).resolve()
            anc = root / "anc"
            parent_dir = anc / "parent"
            parent_dir.mkdir(parents=True, mode=0o700)
            auth_dir = parent_dir / "auth"
            state_dir = root / "state"
            app, wb = self._make_app(state_dir, authority_root=auth_dir, backup_root=state_dir)
            self._seed(wb)
            fence = wb.store._minutes_restore_fence

            for _ in range(10):
                with wb.store.read_transaction(fenced=True) as db:
                    check_current(wb.store, db)
            if sys.platform == "darwin" or sys.platform.startswith("linux"):
                self.assertIsNotNone(fence._verified_location)

            moved = root / "moved-anc"
            shutil.move(str(anc), str(moved))
            anc.symlink_to(moved)

            with self.assertRaises(LiveError) as ctx:
                with wb.store.read_transaction(fenced=True) as db:
                    self.fail("ancestor symlink swap must fail closed at entry")
            self.assertEqual(409, ctx.exception.status)
            self.assertIsNone(fence._verified_location)

        # 2) Leaf directory replaced with symlink
        with tempfile.TemporaryDirectory(prefix="vera-50wh-leaf-sym-") as td:
            root = Path(td).resolve()
            auth_dir = root / "auth-leaf"
            state_dir = root / "state"
            app, wb = self._make_app(state_dir, authority_root=auth_dir, backup_root=state_dir)
            self._seed(wb)
            fence = wb.store._minutes_restore_fence
            with wb.store.read_transaction(fenced=True) as db:
                check_current(wb.store, db)

            moved_leaf = root / "moved-leaf"
            shutil.move(str(auth_dir), str(moved_leaf))
            auth_dir.symlink_to(moved_leaf)

            with self.assertRaises(LiveError) as ctx:
                with wb.store.read_transaction(fenced=True) as db:
                    self.fail("leaf symlink swap must fail closed at entry")
            self.assertEqual(409, ctx.exception.status)
            self.assertIsNone(fence._verified_location)

        # 3) Parent directory replaced with symlink
        with tempfile.TemporaryDirectory(prefix="vera-50wh-parent-sym-") as td:
            root = Path(td).resolve()
            parent_dir = root / "parent-box"
            parent_dir.mkdir(mode=0o700)
            auth_dir = parent_dir / "auth"
            state_dir = root / "state"
            app, wb = self._make_app(state_dir, authority_root=auth_dir, backup_root=state_dir)
            self._seed(wb)
            with wb.store.read_transaction(fenced=True) as db:
                check_current(wb.store, db)

            moved_parent = root / "moved-parent"
            shutil.move(str(parent_dir), str(moved_parent))
            parent_dir.symlink_to(moved_parent)

            with self.assertRaises(LiveError) as ctx:
                with wb.store.read_transaction(fenced=True) as db:
                    self.fail("parent symlink swap must fail closed at entry")
            self.assertEqual(409, ctx.exception.status)

        # 4) Witness file hardlink, symlink, and mode tampering
        with tempfile.TemporaryDirectory(prefix="vera-50wh-file-tamper-") as td:
            root = Path(td).resolve()
            state_dir = root / "state"
            app, wb = self._make_app(state_dir)
            self._seed(wb)
            fence = wb.store._minutes_restore_fence
            wfile = fence.authority / fence.file_name
            with wb.store.read_transaction(fenced=True) as db:
                check_current(wb.store, db)

            # Hardlink makes st_nlink == 2 -> MUST fail 409
            hard = fence.authority / "extra-link"
            os.link(wfile, hard)
            with self.assertRaises(LiveError) as ctx:
                with wb.store.read_transaction(fenced=True) as db:
                    self.fail("hardlinked witness must fail closed at entry")
            self.assertEqual(409, ctx.exception.status)
            hard.unlink()

            # World-readable mode -> MUST fail 409
            os.chmod(wfile, 0o644)
            with self.assertRaises(LiveError) as ctx:
                with wb.store.read_transaction(fenced=True) as db:
                    self.fail("world-readable witness must fail closed at entry")
            self.assertEqual(409, ctx.exception.status)
            os.chmod(wfile, 0o600)

            # Group-readable authority directory -> MUST fail 409
            os.chmod(fence.authority, 0o750)
            with self.assertRaises(LiveError) as ctx:
                with wb.store.read_transaction(fenced=True) as db:
                    self.fail("group-readable authority dir must fail closed at entry")
            self.assertEqual(409, ctx.exception.status)
            os.chmod(fence.authority, 0o700)

            # Recovers cleanly once permissions restored
            with wb.store.read_transaction(fenced=True) as db:
                check_current(wb.store, db)

            # Runtime authority attribute mutated inside backup_root -> MUST fail 409
            orig_auth = fence.authority
            fence.authority = fence.backup_root / "nested-bad"
            try:
                with self.assertRaises(LiveError) as ctx:
                    with wb.store.read_transaction(fenced=True) as db:
                        self.fail("mutated authority inside backup_root must fail closed at entry")
                self.assertEqual(409, ctx.exception.status)
            finally:
                fence.authority = orig_auth

    def test_speaker_restore_fence_warm_cache_catches_ancestor_symlink(self):
        with tempfile.TemporaryDirectory(prefix="vera-50wh-spk-sym-") as td:
            root = Path(td).resolve()
            app_data = root / "app-data"
            app_data.mkdir(mode=0o700)
            anc = root / "spk-anc"
            parent = anc / "box"
            parent.mkdir(parents=True, mode=0o700)
            authority = parent / "speaker-auth"
            store = LiveStore(app_data / "workbench.sqlite3")
            self.addCleanup(store.close)
            fence = install_speaker_restore_fence(store, authority_root=authority, backup_root=app_data)
            self.assertTrue(fence.initialized)

            with store.read_transaction() as db:
                self.assertTrue(speaker_state_current(store, db))
            if sys.platform == "darwin" or sys.platform.startswith("linux"):
                self.assertIsNotNone(fence._verified_location)

            moved = root / "spk-moved"
            shutil.move(str(anc), str(moved))
            anc.symlink_to(moved)

            with store.read_transaction() as db:
                self.assertFalse(speaker_state_current(store, db))
            self.assertIsNone(fence._verified_location)

    def test_xattr_ctime_mutation_causes_zero_false_positives(self):
        tmp = tempfile.TemporaryDirectory(prefix="vera-50wh-xattr-")
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name).resolve()
        app, wb = self._make_app(root / "state")
        _, mid = self._seed(wb)
        fence = wb.store._minutes_restore_fence
        wfile = fence.authority / fence.file_name

        # Warm cache
        with wb.store.read_transaction(fenced=True) as db:
            check_current(wb.store, db)

        before_file_ctime = os.stat(wfile).st_ctime_ns
        before_dir_ctime = os.stat(fence.authority).st_ctime_ns

        # Mutate xattr (macOS / Linux) to bump st_ctime_ns without altering file content
        if sys.platform == "darwin":
            subprocess.run(
                ["xattr", "-w", "com.vera.synthetic.test", "1", str(wfile)],
                check=True,
                capture_output=True,
            )
            subprocess.run(
                ["xattr", "-w", "com.vera.synthetic.test", "1", str(fence.authority)],
                check=True,
                capture_output=True,
            )
        elif hasattr(os, "setxattr"):
            try:
                os.setxattr(wfile, b"user.vera_synthetic", b"1")
                os.setxattr(fence.authority, b"user.vera_synthetic", b"1")
            except OSError:
                os.chmod(wfile, 0o600)
                os.chmod(fence.authority, 0o700)
        else:
            os.chmod(wfile, 0o600)
            os.chmod(fence.authority, 0o700)

        after_file_ctime = os.stat(wfile).st_ctime_ns
        after_dir_ctime = os.stat(fence.authority).st_ctime_ns
        self.assertGreaterEqual(after_file_ctime, before_file_ctime)
        self.assertGreaterEqual(after_dir_ctime, before_dir_ctime)

        # Fenced reads and HTTP routes MUST continue succeeding cleanly!
        for _ in range(10):
            with wb.store.read_transaction(fenced=True) as db:
                check_current(wb.store, db)
        r = app.test_client().get(
            f"/live/v2/meetings/{mid}/personal-notes",
            headers={"Authorization": "Bearer fixture-owner-0"},
        )
        self.assertEqual(200, r.status_code, r.data)

    def test_n_minus_1_dirty_state_upgrade_read_update_delete_and_rollback_block(self):
        """Simulate an N-1 DB created before security_guards/seq triggers existed, then upgrade."""
        tmp = tempfile.TemporaryDirectory(prefix="vera-50wh-n1-")
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name).resolve()
        state_dir = root / "state"
        state_dir.mkdir(mode=0o700)
        db_path = state_dir / "workbench.sqlite3"
        auth_dir = state_dir.with_name(state_dir.name + "-minutes-restore-authority")

        # 1) Create N-1 dirty state manually (old witness table + note table, NO seq table, NO v2/v3 triggers)
        store = LiveStore(db_path)
        store.seed(fixture=True)
        owner = store.authenticate("fixture-owner-0")
        old_token = "1" * 64
        pending_token = "2" * 64
        mid = "m-n1-legacy"
        with store.transaction() as db:
            store._put(
                db,
                "wb_meeting",
                mid,
                {
                    "id": mid,
                    "project_id": owner["project_id"],
                    "title": "N-1遗留会议",
                    "state": "ended",
                    "data_scope": "synthetic",
                    "created_at": 1000.0,
                    "ended_at": 1100.0,
                    "permissions": {"allow_model": True},
                    "recordings": [],
                    "capture_epochs": [],
                    "base_files": {},
                    "summary": {},
                },
            )
            db.execute(
                "CREATE TABLE wb_minutes_note(project TEXT,mid TEXT,owner TEXT,id TEXT,rev INTEGER,data TEXT,PRIMARY KEY(project,mid,owner,id))"
            )
            db.execute(
                "INSERT INTO wb_minutes_note VALUES(?,?,?,?,?,?)",
                (owner["project_id"], mid, owner["id"], "legacy-n1", 3, encode({"text": "旧版遗留手记", "offset_ms": 1200})),
            )
            db.execute(
                "CREATE TABLE wb_minutes_witness(singleton INTEGER PRIMARY KEY CHECK(singleton=1),token TEXT NOT NULL)"
            )
            db.execute("INSERT INTO wb_minutes_witness VALUES(1,?)", (old_token,))
            db.execute(
                "CREATE TRIGGER wm_guard_note_update AFTER UPDATE ON wb_minutes_note"
                " BEGIN UPDATE wb_minutes_witness SET token=lower(hex(randomblob(32))) WHERE singleton=1; END"
            )
        store.close()

        # Write matching N-1 two-slot unsettled witness file (old_token, pending_token) on disk
        fence_helper = MinutesFence(db_path, auth_dir, state_dir)
        auth_dir.mkdir(mode=0o700)
        wpath = auth_dir / fence_helper.file_name
        wpath.write_text(f"{old_token}\n{pending_token}\n", encoding="ascii")
        os.chmod(wpath, 0o600)

        # Save N-1 snapshot before N upgrade
        n1_snap = root / "n1-before-upgrade.sqlite3"
        shutil.copy2(db_path, n1_snap)

        # 2) Open with N (upgraded code): settles witness, adds seq/v2/v3 triggers, preserves data
        app, wb = self._make_app(state_dir)
        self.assertFalse(wb.store._minutes_restore_fence.bootstrap_error)
        h = {"Authorization": "Bearer fixture-owner-0"}
        c = app.test_client()

        # Read existing N-1 note cleanly
        r_get = c.get(f"/live/v2/meetings/{mid}/personal-notes", headers=h)
        self.assertEqual(200, r_get.status_code, r_get.data)
        self.assertEqual(1, len(r_get.json["notes"]))
        self.assertEqual("legacy-n1", r_get.json["notes"][0]["id"])
        self.assertEqual("旧版遗留手记", r_get.json["notes"][0]["text"])
        self.assertEqual(3, r_get.json["notes"][0]["revision"])

        # Update N-1 note cleanly
        r_put = c.put(
            f"/live/v2/meetings/{mid}/personal-notes/legacy-n1",
            headers=h,
            json={"text": "升级后更新手记", "expected_revision": 3},
        )
        self.assertEqual(200, r_put.status_code, r_put.data)
        self.assertEqual(4, r_put.json["revision"])

        # Delete N-1 note cleanly
        r_del = c.delete(
            f"/live/v2/meetings/{mid}/personal-notes/legacy-n1",
            headers=h,
            json={"expected_revision": 4},
        )
        self.assertEqual(200, r_del.status_code, r_del.data)
        self.assertEqual([], c.get(f"/live/v2/meetings/{mid}/personal-notes", headers=h).json["notes"])

        # 3) Rolling back SQLite to pre-upgrade N-1 snapshot MUST now fail closed (409)!
        wb.store.close()
        for suf in ("-wal", "-shm"):
            p = Path(str(db_path) + suf)
            if p.exists():
                p.unlink()
        shutil.copy2(n1_snap, db_path)
        app2, _ = self._make_app(state_dir)
        self.assertEqual(
            409,
            app2.test_client().get(f"/live/v2/meetings/{mid}/personal-notes", headers=h).status_code,
        )

    def test_concurrent_readers_writers_and_midflight_rollback_recovery(self):
        tmp = tempfile.TemporaryDirectory(prefix="vera-50wh-conc-")
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name).resolve()
        app, wb = self._make_app(root / "state")
        owner, mid = self._seed(wb)
        h = {"Authorization": "Bearer fixture-owner-0"}
        fence = wb.store._minutes_restore_fence

        stop = threading.Event()
        errors = []

        def fenced_reader():
            c = app.test_client()
            while not stop.is_set():
                r = c.get(f"/live/v2/meetings/{mid}/personal-notes", headers=h)
                if r.status_code != 200:
                    errors.append(("fenced_http", r.status_code, r.data))
                    return
                with wb.store.read_transaction(fenced=True) as db:
                    try:
                        check_current(wb.store, db)
                    except Exception as exc:
                        errors.append(("fenced_direct", repr(exc)))
                        return

        def unfenced_reader():
            while not stop.is_set():
                try:
                    wb.store.authenticate("fixture-owner-0")
                    wb.home(owner)
                except Exception as exc:
                    errors.append(("unfenced", repr(exc)))
                    return

        with ThreadPoolExecutor(max_workers=6) as pool:
            futs = [pool.submit(fenced_reader) for _ in range(3)]
            futs += [pool.submit(unfenced_reader) for _ in range(3)]
            c_write = app.test_client()
            for rev in range(20):
                r = c_write.put(
                    f"/live/v2/meetings/{mid}/personal-notes/n-conc",
                    headers=h,
                    json={"text": f"并发提交-{rev}", "expected_revision": rev},
                )
                self.assertEqual(200, r.status_code, r.data)

            # Inject a mid-flight SQLite COMMIT failure under concurrency
            conn = sqlite3.connect(root / "state" / "workbench.sqlite3", isolation_level=None)
            try:
                conn.execute("BEGIN IMMEDIATE")
                fence.begin(conn)
                conn.execute(
                    "UPDATE wb_minutes_note SET rev=99, data=? WHERE id='n-conc'",
                    (encode({"text": "异常中止", "offset_ms": None}),),
                )
                with self.assertRaises(sqlite3.OperationalError):
                    with fence.committing(conn):
                        raise sqlite3.OperationalError("simulated mid-flight abort")
                fence.end(conn)
            finally:
                conn.close()

            # One more commit after mid-flight abort must still succeed cleanly
            r_final = c_write.put(
                f"/live/v2/meetings/{mid}/personal-notes/n-conc",
                headers=h,
                json={"text": "恢复后提交", "expected_revision": 20},
            )
            self.assertEqual(200, r_final.status_code, r_final.data)
            stop.set()
            for f in futs:
                f.result(timeout=10)

        self.assertEqual([], errors)

        # Transient EMFILE returns 503 and recovers immediately without corrupting cache
        real_open = os.open

        def fail_emfile(path, flags, *args, **kwargs):
            if str(path) == str(fence.authority.parent) or str(path) == fence.authority.name:
                raise OSError(errno.EMFILE, "Too many open files")
            return real_open(path, flags, *args, **kwargs)

        with patch("live.speaker_restore_fence.os.open", side_effect=fail_emfile):
            r503 = app.test_client().get(f"/live/v2/meetings/{mid}/personal-notes", headers=h)
            self.assertEqual(503, r503.status_code, r503.data)
        self.assertIsNone(fence._verified_location)

        r_recovered = app.test_client().get(f"/live/v2/meetings/{mid}/personal-notes", headers=h)
        self.assertEqual(200, r_recovered.status_code, r_recovered.data)
        self.assertEqual("恢复后提交", r_recovered.json["notes"][0]["text"])

    def test_p0_1_rollback_to_pre_v2_head_blocks_meeting_file_summary_and_readonly_v2(self):
        """Carbon P0-1: rolling back to a T0 snapshot without wb_minutes_head MUST fail closed 409."""
        tmp = tempfile.TemporaryDirectory(prefix="vera-50wh-p01-")
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name).resolve()
        state_dir = root / "state"
        app, wb = self._make_app(state_dir)
        owner, mid = self._seed(wb)
        h = {"Authorization": "Bearer fixture-owner-0"}

        # T0: meeting has an ended summary file on disk, NO wb_minutes_head yet.
        t0_file = wb.meeting_file(owner, mid, "summary")
        self.assertIn("合成安全围栏测试会", t0_file["content"])

        chk = sqlite3.connect(state_dir / "workbench.sqlite3")
        chk.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        chk.close()
        snap_t0 = root / "snap-t0.sqlite3"
        shutil.copy2(state_dir / "workbench.sqlite3", snap_t0)

        # T1: advance DB + independent witness (simulate V2 minutes head + retracted segment).
        with wb.store.transaction() as db:
            m = wb.store._get(db, "wb_meeting", mid)
            db.execute(
                "INSERT INTO wb_minutes_head(project,mid,run,rev) VALUES(?,?,?,?)",
                (m["project_id"], mid, "run-1", 1),
            )
            row = db.execute(
                "SELECT id, data FROM records WHERE kind='wb_segment' AND id>=? AND id<? LIMIT 1",
                (mid + ":", mid + ";"),
            ).fetchone()
            self.assertIsNotNone(row)
            seg_key = row[0]
            seg = wb.store._get(db, "wb_segment", seg_key)
            seg["retracted"] = True
            seg["type"] = "transcript.retracted"
            wb.store._put(db, "wb_segment", seg_key, seg)

        # Roll back SQLite file alone to T0 (where wb_minutes_head has NO row for mid).
        wb.store.close()
        for suf in ("-wal", "-shm"):
            p = Path(str(state_dir / "workbench.sqlite3") + suf)
            if p.exists():
                p.unlink()
        shutil.copy2(snap_t0, state_dir / "workbench.sqlite3")

        # 1) minutes_v2=True: meeting_file("summary") MUST fail closed 409 (never return T0 summary!).
        app2, wb2 = self._make_app(state_dir)
        owner2 = wb2.store.authenticate("fixture-owner-0")
        with self.assertRaises(LiveError) as ctx:
            wb2.meeting_file(owner2, mid, "summary")
        self.assertEqual(409, ctx.exception.status)
        r_http = app2.test_client().get(f"/live/v2/meetings/{mid}/files/summary", headers=h)
        self.assertEqual(409, r_http.status_code, r_http.data)
        # Non-summary V1 transcript export stays usable in quarantine.
        t_res = wb2.meeting_file(owner2, mid, "transcript")
        self.assertIn("content", t_res)
        wb2.store.close()

        # 2) minutes_v2=False (VERA_MINUTES_V2=0 historical read-only mode):
        #    Must ALSO return 409 (NOT 200 {"enabled": false} or 404).
        out_dir = root / "outputs"
        cfg_ro = {
            "TESTING": False,
            "WORKBENCH_ROOT": out_dir,
            "WORKBENCH_CAPABILITIES": {
                "model_enabled": True,
                "search_enabled": False,
                "minutes_v2": False,
            },
            "WORKBENCH_SPEECH_TOKEN": "synthetic-native-token",
        }
        app_ro = create_app(state_dir / "workbench.sqlite3", cfg_ro)
        self.addCleanup(app_ro.extensions["workbench"].store.close)
        c_ro = app_ro.test_client()
        self.assertEqual(
            409,
            c_ro.get(f"/live/v2/meetings/{mid}/minutes?section=focus", headers=h).status_code,
        )
        self.assertEqual(
            409,
            c_ro.get(f"/live/v2/meetings/{mid}/minutes/search?q=联调", headers=h).status_code,
        )

    def test_p1_1_obsidian_search_audio_retry_fenced_and_block_on_rollback(self):
        """Carbon P1-1: Obsidian search, audio write preview, and retry.pending must all be fenced."""
        from live import obsidian_retry as retry
        from live.obsidian_query import VaultQuery

        tmp = tempfile.TemporaryDirectory(prefix="vera-50wh-obs-p11-")
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name).resolve()
        state_dir = root / "state"
        vault_dir = root / "vault"
        vault_dir.mkdir(mode=0o700)
        (vault_dir / ".obsidian").mkdir(mode=0o700)
        (vault_dir / "notes").mkdir(mode=0o700)
        (vault_dir / "notes" / "alpha.md").write_text("# 合成笔记\n核心关键词联调验证\n", encoding="utf-8")

        app, wb = self._make_app(state_dir)
        owner, mid = self._seed(wb)
        h = {"Authorization": "Bearer fixture-owner-0"}
        c = app.test_client()

        r_sel = c.post(
            "/live/v2/vaults/native-select",
            headers={**h, "X-ZSJH-Speech-Token": "synthetic-native-token"},
            json={"path": str(vault_dir)},
        )
        self.assertEqual(200, r_sel.status_code, r_sel.data)
        vid = r_sel.json["vault"]["id"]
        epoch = r_sel.json["vault"]["epoch"]
        r_cfg = c.put(
            f"/live/v2/vaults/{vid}",
            headers=h,
            json={
                "expected_epoch": epoch,
                "enabled": True,
                "ack_local_visibility": True,
                "read_folders": ["notes"],
                "purposes": ["ask"],
                "outputs": ["minutes", "audio"],
            },
        )
        self.assertEqual(200, r_cfg.status_code, r_cfg.data)

        # Trace every read_transaction call during VaultQuery.search and retry.pending -> zero unfenced!
        seen_fenced = []
        orig_rt = wb.store.read_transaction

        def traced_rt(*, fenced=False):
            seen_fenced.append(fenced)
            return orig_rt(fenced=fenced)

        with patch.object(wb.store, "read_transaction", side_effect=traced_rt):
            res_search = VaultQuery(wb.obsidian).search(owner, vid, "联调", "ask", True)
            self.assertEqual(1, len(res_search["results"]))
            self.assertFalse(retry.pending(wb.obsidian, owner, mid, vid, "minutes", None, 1))
            self.assertFalse(retry.step(wb.obsidian))
        # Idle polling also reads the protected vault retry journal.
        self.assertTrue(seen_fenced)
        self.assertTrue(all(seen_fenced), f"Expected all fenced=True, got {seen_fenced}")

        # Now corrupt witness on disk (quarantine) -> search, retry.pending, and audio.write MUST fail 409.
        fence = wb.store._minutes_restore_fence
        wfile = fence.authority / fence.file_name
        real_witness = wfile.read_bytes()
        wfile.write_bytes((("e" * 64) + "\n").encode("ascii"))
        os.chmod(wfile, 0o600)
        try:
            self.assertEqual(
                409,
                c.post(
                    f"/live/v2/vaults/{vid}/search",
                    headers=h,
                    json={"query": "联调", "purpose": "ask", "explicit": True},
                ).status_code,
            )
            with self.assertRaises(LiveError) as ctx_retry:
                retry.pending(wb.obsidian, owner, mid, vid, "minutes", None, 1)
            self.assertEqual(409, ctx_retry.exception.status)
            with self.assertRaises(LiveError) as ctx_poll:
                retry.step(wb.obsidian)
            self.assertEqual(409, ctx_poll.exception.status)

            # AudioOutput.write preview path also fails closed 409 before returning anything.
            with self.assertRaises(LiveError) as ctx_audio:
                wb.obsidian.audio.snapshot(owner, mid, vid, "track-1", False)
            self.assertEqual(409, ctx_audio.exception.status)
        finally:
            wfile.write_bytes(real_witness)
            os.chmod(wfile, 0o600)

        # Also verify AudioOutput.write() itself (line 127 post-stream read) uses fenced=True!
        from live.recording_archive import identity as file_identity

        with wb.store.transaction() as db:
            m = wb.store._get(db, "wb_meeting", mid)
            out_root = Path(m["output_root"])
            mdir = out_root / m["directory"]
            mdir.mkdir(parents=True, exist_ok=True)
            audio_file = mdir / "synthetic-track.wav"
            audio_file.write_bytes(b"RIFF\x24\x00\x00\x00WAVEfmt " + b"\x00" * 64)
            st_audio = os.stat(audio_file)
            m["recordings"] = [
                {
                    "id": "track-1",
                    "source": "microphone",
                    "state": "saved",
                    "path": f"{m['directory']}/synthetic-track.wav",
                    "size": st_audio.st_size,
                    "duration_ms": 1500,
                    "identity": list(file_identity(audio_file)),
                }
            ]
            wb.store._put(db, "wb_meeting", mid, m)
        audio_fenced = []

        def traced_audio_rt(*, fenced=False):
            audio_fenced.append(fenced)
            return orig_rt(fenced=fenced)

        with patch.object(wb.store, "read_transaction", side_effect=traced_audio_rt):
            preview = wb.obsidian.audio.write(owner, mid, vid, "track-1", "preview", False)
            self.assertEqual("preview", preview["state"])
        self.assertGreaterEqual(len(audio_fenced), 3)
        self.assertTrue(all(audio_fenced), f"Expected all audio write reads fenced=True, got {audio_fenced}")

        # Verify obsidian_monitor.refresh_registrations clears jobs cleanly on 409 instead of crashing.
        wb.obsidian.index_monitor.refresh_registrations()
        wfile.write_bytes((("d" * 64) + "\n").encode("ascii"))
        os.chmod(wfile, 0o600)
        try:
            wb.obsidian.index_monitor.refresh_registrations()
            self.assertEqual({}, wb.obsidian.index_monitor.jobs)
        finally:
            wfile.write_bytes(real_witness)
            os.chmod(wfile, 0o600)

    def test_p1_1_ask_evidence_overview_concurrent_writes_no_false_409_and_raw_conn_rejected(self):
        """Carbon P1-1: Ask Vera overview uses fenced read (0 false 409 under concurrent writes) & rejects raw conns."""
        tmp = tempfile.TemporaryDirectory(prefix="vera-50wh-ask-p11-")
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name).resolve()
        state_dir = root / "state"
        app, wb = self._make_app(state_dir)
        owner, mid = self._seed(wb)
        h = {"Authorization": "Bearer fixture-owner-0"}
        fence = wb.store._minutes_restore_fence

        # Seed minimal valid V2 minutes run + head so original_hints() calls make_projection -> check_current.
        with wb.store.transaction() as db:
            m = wb.store._get(db, "wb_meeting", mid)
            pid = m["project_id"]
            db.execute(
                "INSERT INTO wb_minutes_run(project,mid,run,input,coverage,created) VALUES(?,?,?,?,?,?)",
                (
                    pid,
                    mid,
                    "run-ask-1",
                    encode({"hash": "synthetic"}),
                    encode({"complete": True, "failed_pages": 0}),
                    1000.0,
                ),
            )
            db.execute(
                "INSERT INTO wb_minutes_head(project,mid,run,rev) VALUES(?,?,?,?)",
                (pid, mid, "run-ask-1", 1),
            )

        # 1) Raw unmanaged sqlite3.connect(?mode=ro) MUST fail loudly with RuntimeError on check_current.
        raw_conn = sqlite3.connect(
            (state_dir / "workbench.sqlite3").as_uri() + "?mode=ro",
            uri=True,
            isolation_level=None,
        )
        try:
            with self.assertRaisesRegex(RuntimeError, "fenced=True"):
                check_current(wb.store, raw_conn)
        finally:
            raw_conn.close()

        # 2) Concurrent personal-note writes while Ask Vera overview queries run -> ZERO false 409s!
        stop = threading.Event()
        ask_errors = []

        def ask_reader():
            while not stop.is_set():
                try:
                    wb.meeting_ask.evidence.select(owner, mid, "总结一下这场会议的重点")
                except Exception as exc:
                    ask_errors.append(repr(exc))
                    return

        with ThreadPoolExecutor(max_workers=2) as pool:
            futs = [pool.submit(ask_reader) for _ in range(2)]
            c = app.test_client()
            for rev in range(15):
                r = c.put(
                    f"/live/v2/meetings/{mid}/personal-notes/n-ask",
                    headers=h,
                    json={"text": f"并发手记-{rev}", "expected_revision": rev},
                )
                self.assertEqual(200, r.status_code, r.data)
            stop.set()
            for f in futs:
                f.result(timeout=10)
        self.assertEqual([], ask_errors)

        # 3) Under witness tampering (quarantine), Ask Vera overview fails closed with 409!
        wfile = fence.authority / fence.file_name
        real_witness = wfile.read_bytes()
        wfile.write_bytes((("c" * 64) + "\n").encode("ascii"))
        os.chmod(wfile, 0o600)
        try:
            with self.assertRaises(LiveError) as ctx:
                wb.meeting_ask.evidence.select(owner, mid, "总结一下这场会议的重点")
            self.assertEqual(409, ctx.exception.status)
        finally:
            wfile.write_bytes(real_witness)
            os.chmod(wfile, 0o600)

    def test_p1_2_cold_cache_and_create_ancestor_symlink_toctou_blocked(self):
        """Carbon P1-2: slow path (_verified_location=None / create=True) MUST block ancestor symlink TOCTOU."""
        if sys.platform != "darwin" and not sys.platform.startswith("linux"):
            self.skipTest("kernel fd path lookup only active on darwin/linux")

        with tempfile.TemporaryDirectory(prefix="vera-50wh-p12-toctou-") as td:
            root = Path(td).resolve()
            anc = root / "anc"
            parent_dir = anc / "parent"
            parent_dir.mkdir(parents=True, mode=0o700)
            auth_dir = parent_dir / "auth"
            state_dir = root / "state"
            app, wb = self._make_app(state_dir, authority_root=auth_dir, backup_root=state_dir)
            self._seed(wb)
            fence = wb.store._minutes_restore_fence

            # Prepare a spoofed directory INSIDE backup_root holding a copy of the witness file.
            spoof_anc = state_dir / "spoof_anc"
            spoof_auth = spoof_anc / "parent" / "auth"
            spoof_auth.mkdir(parents=True, mode=0o700)
            os.chmod(spoof_anc / "parent", 0o700)
            os.chmod(spoof_auth, 0o700)
            shutil.copy2(auth_dir / fence.file_name, spoof_auth / fence.file_name)
            os.chmod(spoof_auth / fence.file_name, 0o600)

            # Force cold cache (_verified_location = None) and swap ancestor RIGHT AFTER _location_is_independent().
            fence._verified_location = None
            real_indep = fence._location_is_independent
            moved_anc = root / "orig_anc_backup"

            def swap_after_check():
                ok = real_indep()
                if ok and not anc.is_symlink():
                    shutil.move(str(anc), str(moved_anc))
                    anc.symlink_to(spoof_anc)
                return ok

            with patch.object(fence, "_location_is_independent", side_effect=swap_after_check):
                with self.assertRaises(LiveError) as ctx:
                    with wb.store.read_transaction(fenced=True) as db:
                        self.fail("cold-cache ancestor symlink TOCTOU must fail closed")
                self.assertEqual(409, ctx.exception.status)
            self.assertIsNone(fence._verified_location)

            # Also verify create=True path rejects the exact same ancestor symlink TOCTOU!
            anc.unlink()
            shutil.move(str(moved_anc), str(anc))
            fence._verified_location = None
            with patch.object(fence, "_location_is_independent", side_effect=swap_after_check):
                with self.assertRaises(OSError):
                    with fence._directory(create=True, lock=True):
                        self.fail("create=True ancestor symlink TOCTOU must raise OSError")
            self.assertIsNone(fence._verified_location)

    def test_p2_1_cross_thread_connection_transfer_rejected_loudly(self):
        """Carbon P2-1: passing an active db connection to another thread MUST fail loudly with RuntimeError."""
        tmp = tempfile.TemporaryDirectory(prefix="vera-50wh-p21-")
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name).resolve()
        app, wb = self._make_app(root / "state")
        self._seed(wb)
        store = wb.store

        def call_on_other_thread(fn):
            err = []

            def worker():
                try:
                    fn()
                except BaseException as exc:
                    err.append(exc)

            t = threading.Thread(target=worker)
            t.start()
            t.join(timeout=5)
            return err[0] if err else None

        # 1) Unfenced read passed cross-thread -> RuntimeError
        with store.read_transaction() as db:
            exc = call_on_other_thread(lambda: check_current(store, db))
            self.assertIsInstance(exc, RuntimeError)

        # 2) Fenced read passed cross-thread -> RuntimeError
        with store.read_transaction(fenced=True) as db:
            exc = call_on_other_thread(lambda: check_current(store, db))
            self.assertIsInstance(exc, RuntimeError)

        # 3) Write transaction passed cross-thread -> RuntimeError
        with store.transaction() as db:
            exc = call_on_other_thread(lambda: check_current(store, db))
            self.assertIsInstance(exc, RuntimeError)

    def test_ask_evidence_quarantine_keyword_stays_200_while_overview_fenced_409(self):
        """Carbon R2 NEW-P2-1: ordinary single-meeting keyword Ask stays unfenced & usable in quarantine."""
        tmp = tempfile.TemporaryDirectory(prefix="vera-50wh-ask-r2-")
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name).resolve()
        state_dir = root / "state"
        app, wb = self._make_app(state_dir)
        owner, mid = self._seed(wb)
        fence = wb.store._minutes_restore_fence

        # Seed V2 minutes run + head so overview path really hits original_hints -> check_current.
        with wb.store.transaction() as db:
            m = wb.store._get(db, "wb_meeting", mid)
            pid = m["project_id"]
            db.execute(
                "INSERT INTO wb_minutes_run(project,mid,run,input,coverage,created) VALUES(?,?,?,?,?,?)",
                (
                    pid,
                    mid,
                    "run-r2-1",
                    encode({"hash": "synthetic"}),
                    encode({"complete": True, "failed_pages": 0}),
                    1000.0,
                ),
            )
            db.execute(
                "INSERT INTO wb_minutes_head(project,mid,run,rev) VALUES(?,?,?,?)",
                (pid, mid, "run-r2-1", 1),
            )

        orig_rt = wb.store.read_transaction

        def record_fenced(fn):
            seen = []

            def traced(*, fenced=False):
                seen.append(fenced)
                return orig_rt(fenced=fenced)

            with patch.object(wb.store, "read_transaction", side_effect=traced):
                res = fn()
            return res, seen

        # 1) Normal mode: keyword query uses ONLY a single unfenced read (no extra SQL/fence I/O).
        kw_res, kw_seen = record_fenced(
            lambda: wb.meeting_ask.evidence.select(owner, mid, "联调计划什么时候完成？")
        )
        self.assertTrue(kw_res)
        self.assertEqual([False], kw_seen)

        # 2) Normal mode: overview query with minutes_v2=True checks unfenced then upgrades to atomic fenced=True.
        ov_res, ov_seen = record_fenced(
            lambda: wb.meeting_ask.evidence.select(owner, mid, "总结一下这场会议的重点")
        )
        self.assertTrue(ov_res)
        self.assertEqual([False, True], ov_seen)

        # 3) Normal mode: minimize=True or explicit anchor never triggers overview fence upgrade.
        _, min_seen = record_fenced(
            lambda: wb.meeting_ask.evidence.select(owner, mid, "总结一下这场会议的重点", minimize=True)
        )
        self.assertEqual([False], min_seen)
        _, anc_seen = record_fenced(
            lambda: wb.meeting_ask.evidence.select(
                owner,
                mid,
                "总结一下这场会议的重点",
                anchor=[{"segment_id": kw_res[0]["segment_id"], "revision": kw_res[0]["revision"]}],
            )
        )
        self.assertEqual([False], anc_seen)

        # 4) Quarantine (tampered witness): keyword Ask MUST succeed; overview Ask MUST fail closed 409!
        wfile = fence.authority / fence.file_name
        real_witness = wfile.read_bytes()
        wfile.write_bytes((("b" * 64) + "\n").encode("ascii"))
        os.chmod(wfile, 0o600)
        try:
            kw_q_res, kw_q_seen = record_fenced(
                lambda: wb.meeting_ask.evidence.select(owner, mid, "联调计划什么时候完成？")
            )
            self.assertTrue(kw_q_res)
            self.assertEqual([False], kw_q_seen)

            with self.assertRaises(LiveError) as ctx:
                wb.meeting_ask.evidence.select(owner, mid, "总结一下这场会议的重点")
            self.assertEqual(409, ctx.exception.status)

            # With minutes_v2=False, overview also never touches V2 and stays usable in quarantine.
            wb.capabilities["minutes_v2"] = False
            try:
                ov_v1_res, ov_v1_seen = record_fenced(
                    lambda: wb.meeting_ask.evidence.select(owner, mid, "总结一下这场会议的重点")
                )
                self.assertTrue(ov_v1_res)
                self.assertEqual([False], ov_v1_seen)
            finally:
                wb.capabilities["minutes_v2"] = True
        finally:
            wfile.write_bytes(real_witness)
            os.chmod(wfile, 0o600)

    def test_v4_cross_pr_triggers_and_material_maint_startup_no_self_lock(self):
        """PR #137/#131 v4 triggers rotate witness on mutation; startup FTS compaction never self-locks 409."""
        tmp = tempfile.TemporaryDirectory(prefix="vera-50wh-v4-maint-")
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name).resolve()
        state_dir = root / "state"
        db_path = state_dir / "workbench.sqlite3"
        app, wb = self._make_app(state_dir)
        owner, mid = self._seed(wb)
        h = {"Authorization": "Bearer fixture-owner-0"}
        fence = wb.store._minutes_restore_fence

        # 1) Simulate legacy trigger without WHEN OLD.generation IS NOT NEW.generation,
        #    then reopen app to verify safe DROP+CREATE upgrade on existing DBs.
        wb.store.close()
        raw = sqlite3.connect(db_path)
        try:
            raw.execute("DROP TRIGGER IF EXISTS wm_guard_local_material_maint_update")
            raw.execute(
                "CREATE TRIGGER wm_guard_local_material_maint_update AFTER UPDATE ON wb_local_material_maintenance"
                " BEGIN UPDATE wb_minutes_witness SET token=lower(hex(randomblob(32))) WHERE singleton=1; END"
            )
            raw.commit()
        finally:
            raw.close()

        app, wb = self._make_app(state_dir)
        owner = wb.store.authenticate("fixture-owner-0")
        fence = wb.store._minutes_restore_fence
        with wb.store.read_transaction(fenced=True) as db:
            trig_sql = db.execute(
                "SELECT sql FROM sqlite_master WHERE type='trigger' AND name='wm_guard_local_material_maint_update'"
            ).fetchone()[0]
            self.assertIn("OLD.generation IS NOT NEW.generation", trig_sql)
            trig_names = {
                r[0]
                for r in db.execute(
                    "SELECT name FROM sqlite_master WHERE type='trigger' AND name GLOB 'wm_guard_*'"
                )
            }
            for expected in (
                "wm_guard_ref_insert_v4",
                "wm_guard_ref_update_v4",
                "wm_guard_ref_delete_v4",
                "wm_guard_local_passage_meta_update",
                "wm_guard_local_passage_meta_delete",
                "wm_guard_local_material_maint_update",
            ):
                self.assertIn(expected, trig_names)

        # 2) Verify PR #137 (wb_voice_local_undo, wb_voice_local_live_seg) INSERT/UPDATE/DELETE all rotate witness.
        def current_token():
            with wb.store.read_transaction(fenced=True) as db:
                return fence.token(db)

        for kind in ("wb_voice_local_undo", "wb_voice_local_live_seg"):
            rec_id = f"{mid}:syn-{kind}"
            t0 = current_token()
            with wb.store.transaction() as db:
                wb.store._put(db, kind, rec_id, {"meeting_id": mid, "rev": 1})
            t1 = current_token()
            self.assertNotEqual(t0, t1, f"INSERT on {kind} must rotate witness")

            with wb.store.transaction() as db:
                wb.store._put(db, kind, rec_id, {"meeting_id": mid, "rev": 2})
            t2 = current_token()
            self.assertNotEqual(t1, t2, f"UPDATE on {kind} must rotate witness")

            with wb.store.transaction() as db:
                db.execute("DELETE FROM records WHERE kind=? AND id=?", (kind, rec_id))
            t3 = current_token()
            self.assertNotEqual(t2, t3, f"DELETE on {kind} must rotate witness")

        # 3) Attach + update/delete wb_local_passage_meta rotate witness; deleting attachment + startup compaction
        #    MUST NOT self-lock 409!
        attached = wb.local_materials.attach(
            owner, mid, "synthetic-spec.txt", "合成参考资料段落一，包含联调验收标准。\n".encode("utf-8")
        )
        doc_id = attached["doc_id"]

        t_before_meta = current_token()
        with wb.store.transaction() as db:
            db.execute(
                "UPDATE wb_local_passage_meta SET locator_label='第1页-更新' WHERE meeting_id=? AND doc_id=?",
                (mid, doc_id),
            )
        t_after_meta_upd = current_token()
        self.assertNotEqual(t_before_meta, t_after_meta_upd, "UPDATE on wb_local_passage_meta must rotate witness")

        # Independently verify DELETE trigger on wb_local_passage_meta rotates witness on its own.
        with wb.store.transaction() as db:
            db.execute(
                "INSERT INTO wb_local_passage_meta(passage_rowid,meeting_id,doc_id,chunk_id,ordinal,locator_label,text) "
                "VALUES(999999,?,?,?,?,?,?)",
                (mid, doc_id, "syn-del-probe", 999, "探针页", "独立删除探针"),
            )
        t_before_meta_del = current_token()
        with wb.store.transaction() as db:
            db.execute("DELETE FROM wb_local_passage_meta WHERE passage_rowid=999999")
        t_after_meta_del = current_token()
        self.assertNotEqual(
            t_before_meta_del, t_after_meta_del, "DELETE on wb_local_passage_meta must independently rotate witness"
        )

        # Ensure meeting is in clean startup-safe idle/ended state before startup compaction.
        with wb.store.transaction() as db:
            m = wb.store._get(db, "wb_meeting", mid)
            m["state"] = "ended"
            m["coordinator_state"] = "idle"
            m["summary"] = {"state": "idle"}
            wb.store._put(db, "wb_meeting", mid, m)

        # Delete attachment -> rotates witness via wb_local_passage_meta delete, wb_local_material delete, and generation+1.
        t_before_del = current_token()
        del_res = wb.local_materials.delete(owner, mid, doc_id)
        self.assertTrue(del_res["deleted"])
        t_after_del = current_token()
        self.assertNotEqual(t_before_del, t_after_del)
        with wb.store.read_transaction(fenced=True) as db:
            self.assertTrue(wb.store.local_material_maintenance_pending(db))

        # Close store cleanly to mimic app restart startup window, then run maintain_reference_index_at_startup().
        wb.store.close()
        lock = FileLock(str(db_path) + ".workbench-runtime.lock", timeout=0)
        with lock:
            maint_out = maintain_reference_index_at_startup(db_path, lock)
        self.assertEqual("maintained", maint_out["state"], maint_out)
        self.assertFalse(maint_out["attachment_index_maintenance_pending"])

        # Reopen app -> witness token MUST stay identical and fenced routes MUST stay 200 (zero self-lock)!
        app2, wb2 = self._make_app(state_dir)
        fence2 = wb2.store._minutes_restore_fence
        with wb2.store.read_transaction(fenced=True) as db:
            self.assertEqual(t_after_del, fence2.token(db))
            self.assertFalse(wb2.store.local_material_maintenance_pending(db))
        r_notes = app2.test_client().get(f"/live/v2/meetings/{mid}/personal-notes", headers=h)
        self.assertEqual(200, r_notes.status_code, r_notes.data)

        # 4) Verify incrementing generation STILL rotates witness 100% (and DB-only rollback is blocked 409).
        with wb2.store.transaction() as db:
            db.execute("UPDATE wb_local_material_maintenance SET generation=generation+1 WHERE id=1")
        with wb2.store.read_transaction(fenced=True) as db:
            t_after_gen = fence2.token(db)
        self.assertNotEqual(t_after_del, t_after_gen, "generation bump MUST still rotate witness")

        # Simulate raw DB-only generation mutation without updating external witness -> MUST block 409!
        wb2.store.close()
        raw2 = sqlite3.connect(db_path)
        try:
            raw2.execute("UPDATE wb_local_material_maintenance SET generation=generation+1 WHERE id=1")
            raw2.commit()
        finally:
            raw2.close()
        app3, _ = self._make_app(state_dir)
        self.assertEqual(
            409,
            app3.test_client().get(f"/live/v2/meetings/{mid}/personal-notes", headers=h).status_code,
        )

    def test_linux_proc_self_fd_and_non_darwin_linux_fallback_matrix(self):
        """Full test matrix for Linux /proc/self/fd verification and non-Darwin/Linux fallback."""
        tmp = tempfile.TemporaryDirectory(prefix="vera-50wh-linux-fd-")
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name).resolve()
        state_dir = root / "state"
        auth_dir = root / "linux-auth"
        app, wb = self._make_app(state_dir, authority_root=auth_dir, backup_root=state_dir)
        self._seed(wb)
        fence = wb.store._minutes_restore_fence
        expected_auth = os.fspath(fence.authority)

        # --- Matrix A: Linux /proc/self/fd exact match -> warm cache takes effect ---
        fence._verified_location = None
        seen_links = []

        def readlink_exact(p):
            seen_links.append(p)
            return expected_auth

        with (
            patch("live.speaker_restore_fence._F_GETPATH", None),
            patch("live.speaker_restore_fence._LINUX_PROC_FD", True),
            patch("live.speaker_restore_fence.os.readlink", side_effect=readlink_exact),
        ):
            with wb.store.read_transaction(fenced=True) as db:
                check_current(wb.store, db)
            self.assertIsNotNone(fence._verified_location)
            self.assertTrue(seen_links and seen_links[-1].startswith("/proc/self/fd/"))

            # Subsequent warm reads MUST skip _location_is_independent().
            with patch.object(fence, "_location_is_independent", wraps=fence._location_is_independent) as spy_indep:
                for _ in range(5):
                    with wb.store.read_transaction(fenced=True) as db:
                        check_current(wb.store, db)
                self.assertEqual(0, spy_indep.call_count)

            # --- Matrix B: Mismatch (ancestor symlink), "(deleted)", and readlink OSError ---
            cases = [
                ("mismatch_ancestor_symlink", lambda _p: os.fspath(root / "moved-anc" / "linux-auth")),
                ("kernel_deleted_suffix", lambda _p: f"{expected_auth} (deleted)"),
                ("readlink_oserror", lambda _p: (_ for _ in ()).throw(OSError(errno.ENOENT, "no procfs"))),
            ]
            for name, bad_readlink in cases:
                with self.subTest(case=name):
                    # Warm the cache first with exact match.
                    fence._verified_location = None
                    with wb.store.read_transaction(fenced=True) as db:
                        check_current(wb.store, db)
                    self.assertIsNotNone(fence._verified_location)

                    with patch("live.speaker_restore_fence.os.readlink", side_effect=bad_readlink):
                        # 1) Warm fast path -> fail closed 409 and clear cache.
                        with self.assertRaises(LiveError) as ctx_fast:
                            with wb.store.read_transaction(fenced=True):
                                self.fail(f"{name}: warm fast path must fail closed")
                        self.assertEqual(409, ctx_fast.exception.status)
                        self.assertIsNone(fence._verified_location)

                        # 2) Cold path (_verified_location is None) -> fail closed 409 / OSError.
                        with self.assertRaises(LiveError) as ctx_cold:
                            with wb.store.read_transaction(fenced=True):
                                self.fail(f"{name}: cold path must fail closed")
                        self.assertEqual(409, ctx_cold.exception.status)
                        with self.assertRaises(OSError):
                            with fence._directory():
                                self.fail(f"{name}: direct cold _directory() must raise OSError")
                        self.assertIsNone(fence._verified_location)

                        # 3) create=True path -> fail closed OSError.
                        with self.assertRaises(OSError):
                            with fence._directory(create=True, lock=True):
                                self.fail(f"{name}: create=True path must raise OSError")
                        self.assertIsNone(fence._verified_location)

        # --- Matrix C: Non-Darwin & Non-Linux fallback (_F_GETPATH=None, _LINUX_PROC_FD=False) ---
        fence._verified_location = None
        with (
            patch("live.speaker_restore_fence._F_GETPATH", None),
            patch("live.speaker_restore_fence._LINUX_PROC_FD", False),
            patch.object(fence, "_location_is_independent", wraps=fence._location_is_independent) as spy_indep,
        ):
            for _ in range(3):
                with wb.store.read_transaction(fenced=True) as db:
                    check_current(wb.store, db)
                self.assertIsNone(fence._verified_location)
            self.assertEqual(3, spy_indep.call_count)

            # Symlinked authority is still caught immediately via _location_is_independent().
            moved = root / "moved-fallback-auth"
            shutil.move(str(auth_dir), str(moved))
            auth_dir.symlink_to(moved)
            try:
                with self.assertRaises(LiveError) as ctx_fb:
                    with wb.store.read_transaction(fenced=True):
                        self.fail("fallback branch must reject symlinked authority")
                self.assertEqual(409, ctx_fb.exception.status)
            finally:
                auth_dir.unlink()
                shutil.move(str(moved), str(auth_dir))

    def test_ast_static_guard_all_read_transactions_fenced_hygiene(self):
        """Repo-wide AST gate blocking any new unfenced minutes/obsidian/guarded read_transaction."""
        live_dir = Path(__file__).resolve().parent.parent / "live"
        protected_domains_whitelist = {
            ("live/minutes_restore.py", "MinutesFence.provision"),
            ("live/minutes_service.py", "register_minutes"),
        }
        other_guarded_with_whitelist = {
            ("live/meeting_archive.py", "MeetingArchive.meeting_file"),
            ("live/meeting_archive.py", "MeetingArchive.check_summary_work"),
            ("live/meeting_storage.py", "MeetingStorage.storage"),
        }
        other_wrapper_whitelist = {
            ("live/meeting_ask_evidence.py", "MeetingAskEvidence._read"),
        }
        sensitive_symbols = {
            "check_current",
            "original_hints",
            "make_projection",
            "local_material_maintenance_pending",
            "transcript_digest",
        }
        sensitive_prefixes = ("wb_minutes_", "wb_obsidian_", "wb_local_material", "wb_local_passage")

        def audit_sources(sources: dict[str, str], *, check_whitelist_used: bool = True):
            violations = []
            used_protected_wl = set()
            used_other_with_wl = set()
            used_wrapper_wl = set()

            for rel, src in sorted(sources.items()):
                tree = ast.parse(src, filename=rel)
                parents = {}
                for parent in ast.walk(tree):
                    for child in ast.iter_child_nodes(parent):
                        parents[child] = parent

                def qualname(node):
                    cur = node
                    parts = []
                    while cur in parents:
                        cur = parents[cur]
                        if isinstance(cur, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                            parts.append(cur.name)
                    return ".".join(reversed(parts)) or "<module>"

                def is_rt_call(node):
                    return (
                        isinstance(node, ast.Call)
                        and isinstance(node.func, ast.Attribute)
                        and node.func.attr == "read_transaction"
                    )

                def fenced_kw(call_node):
                    for kw in call_node.keywords:
                        if kw.arg == "fenced":
                            return kw.value
                    return None

                def body_sensitive_hits(stmts):
                    hits = set()

                    def walk_stmts(node_list):
                        for stmt in node_list:
                            walk_node(stmt)

                    def walk_node(n):
                        # Skip nested with-blocks that open their own read_transaction (audited separately).
                        if isinstance(n, (ast.With, ast.AsyncWith)):
                            if any(
                                is_rt_call(sub)
                                for item in n.items
                                for sub in ast.walk(item.context_expr)
                            ):
                                return
                        if isinstance(n, ast.Constant) and isinstance(n.value, str):
                            for pref in sensitive_prefixes:
                                if pref in n.value:
                                    hits.add(pref)
                        elif isinstance(n, ast.Name) and n.id in sensitive_symbols:
                            hits.add(n.id)
                        elif isinstance(n, ast.Attribute) and n.attr in sensitive_symbols:
                            hits.add(n.attr)
                        elif isinstance(n, ast.alias) and (
                            n.name in sensitive_symbols or n.name == "head"
                        ):
                            hits.add(n.name)
                        elif isinstance(n, ast.Call):
                            if (isinstance(n.func, ast.Name) and n.func.id == "head") or (
                                isinstance(n.func, ast.Attribute) and n.func.attr == "head"
                            ):
                                hits.add("head(")
                        for child in ast.iter_child_nodes(n):
                            walk_node(child)

                    walk_stmts(stmts)
                    return sorted(hits)

                base_name = Path(rel).name
                in_protected_domain = base_name.startswith(("minutes_", "obsidian_")) or base_name == "meeting_references.py"

                # Map each read_transaction call inside a With's context_expr (or assigned
                # to a local variable and entered via `with var as db:`) to its With node(s).
                rt_to_withs = {}
                for node in ast.walk(tree):
                    if isinstance(node, (ast.With, ast.AsyncWith)):
                        for item in node.items:
                            for sub in ast.walk(item.context_expr):
                                if is_rt_call(sub):
                                    rt_to_withs.setdefault(sub, []).append(node)

                for fn_node in ast.walk(tree):
                    if not isinstance(fn_node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                        continue
                    var_to_rt = {}
                    for stmt in ast.walk(fn_node):
                        if isinstance(stmt, ast.Assign) and len(stmt.targets) == 1 and isinstance(stmt.targets[0], ast.Name):
                            rt_calls = [s for s in ast.walk(stmt.value) if is_rt_call(s)]
                            if rt_calls:
                                var_to_rt.setdefault(stmt.targets[0].id, []).extend(rt_calls)
                    if var_to_rt:
                        for wnode in ast.walk(fn_node):
                            if isinstance(wnode, (ast.With, ast.AsyncWith)):
                                for item in wnode.items:
                                    if isinstance(item.context_expr, ast.Name) and item.context_expr.id in var_to_rt:
                                        for rt_call in var_to_rt[item.context_expr.id]:
                                            rt_to_withs.setdefault(rt_call, []).append(wnode)

                for node in ast.walk(tree):
                    if not is_rt_call(node):
                        continue
                    key = (rel, qualname(node))
                    fval = fenced_kw(node)
                    if in_protected_domain:
                        if key in protected_domains_whitelist:
                            used_protected_wl.add(key)
                            continue
                        if not (isinstance(fval, ast.Constant) and fval.value is True):
                            violations.append(
                                f"{rel}:{node.lineno} [{key[1]}] in protected domain must pass fenced=True"
                            )
                    else:
                        with_nodes = rt_to_withs.get(node)
                        if not with_nodes:
                            if key in other_wrapper_whitelist:
                                used_wrapper_wl.add(key)
                                if fval is None:
                                    violations.append(
                                        f"{rel}:{node.lineno} [{key[1]}] wrapper must pass fenced="
                                    )
                            else:
                                violations.append(
                                    f"{rel}:{node.lineno} [{key[1]}] read_transaction() outside with-block not in audit whitelist"
                                )
                        else:
                            hits = sorted(
                                {h for wn in with_nodes for h in body_sensitive_hits(wn.body)}
                            )
                            if hits:
                                if fval is None:
                                    violations.append(
                                        f"{rel}:{node.lineno} [{key[1]}] touches {hits} without explicit fenced= kwarg"
                                    )
                                if key in other_guarded_with_whitelist:
                                    used_other_with_wl.add(key)
                                else:
                                    violations.append(
                                        f"{rel}:{node.lineno} [{key[1]}] touches {hits} and is not in audit whitelist"
                                    )

            if check_whitelist_used:
                stale = (
                    (protected_domains_whitelist - used_protected_wl)
                    | (other_guarded_with_whitelist - used_other_with_wl)
                    | (other_wrapper_whitelist - used_wrapper_wl)
                )
                for item in sorted(stale):
                    violations.append(f"stale whitelist entry not matched in repo: {item}")
            return violations

        # 1) Audit every file in live/**/*.py
        repo_sources = {
            f"live/{py.relative_to(live_dir).as_posix()}": py.read_text(encoding="utf-8")
            for py in sorted(live_dir.rglob("*.py"))
        }
        self.assertGreater(len(repo_sources), 40)
        self.assertEqual([], audit_sources(repo_sources, check_whitelist_used=True))

        # 2) Also verify MeetingAskEvidence.select passes explicit fenced= on every self._read() call.
        ask_tree = ast.parse(repo_sources["live/meeting_ask_evidence.py"], filename="live/meeting_ask_evidence.py")
        select_fenced_vals = []
        for node in ast.walk(ask_tree):
            if isinstance(node, ast.FunctionDef) and node.name == "select":
                for sub in ast.walk(node):
                    if (
                        isinstance(sub, ast.Call)
                        and isinstance(sub.func, ast.Attribute)
                        and sub.func.attr == "_read"
                    ):
                        kws = [kw.value for kw in sub.keywords if kw.arg == "fenced"]
                        self.assertEqual(1, len(kws), f"select._read at L{sub.lineno} must pass explicit fenced=")
                        self.assertIsInstance(kws[0], ast.Constant)
                        select_fenced_vals.append(kws[0].value)
        self.assertEqual([False, True], select_fenced_vals)

        # 2b) Verify MeetingStorage.storage unconditionally passes fenced=True.
        storage_tree = ast.parse(repo_sources["live/meeting_storage.py"], filename="live/meeting_storage.py")
        storage_fenced_vals = []
        for node in ast.walk(storage_tree):
            if isinstance(node, ast.FunctionDef) and node.name == "storage":
                for sub in ast.walk(node):
                    if (
                        isinstance(sub, ast.Call)
                        and isinstance(sub.func, ast.Attribute)
                        and sub.func.attr == "read_transaction"
                    ):
                        kws = [kw.value for kw in sub.keywords if kw.arg == "fenced"]
                        self.assertEqual(1, len(kws), f"storage read_transaction at L{sub.lineno} must pass fenced=True")
                        self.assertIsInstance(kws[0], ast.Constant)
                        storage_fenced_vals.append(kws[0].value)
        self.assertEqual([True], storage_fenced_vals)

        # 3) Negative self-tests: confirm the AST gate catches every kind of missing fence.
        bad_cases = {
            "live/minutes_new_leak.py": "def f(store):\n    with store.read_transaction() as db:\n        pass\n",
            "live/obsidian_new_leak.py": "def f(store):\n    with store.read_transaction(fenced=False) as db:\n        pass\n",
            "live/other_table_leak.py": (
                "def f(store):\n"
                "    with store.read_transaction() as db:\n"
                "        db.execute('SELECT 1 FROM wb_minutes_head')\n"
            ),
            "live/other_obsidian_leak.py": (
                "def f(store):\n"
                "    with store.read_transaction() as db:\n"
                "        db.execute(\"SELECT 1 FROM records WHERE kind='wb_obsidian_grant'\")\n"
            ),
            "live/other_local_material_leak.py": (
                "def f(store):\n"
                "    with store.read_transaction() as db:\n"
                "        db.execute('SELECT 1 FROM wb_local_material')\n"
            ),
            "live/other_local_material_maint_leak.py": (
                "def f(store):\n"
                "    with store.read_transaction() as db:\n"
                "        return store.local_material_maintenance_pending(db)\n"
            ),
            "live/other_local_passage_leak.py": (
                "def f(store):\n"
                "    with store.read_transaction() as db:\n"
                "        db.execute('SELECT 1 FROM wb_local_passage_meta')\n"
            ),
            "live/other_symbol_leak.py": (
                "def f(store, wb, m):\n"
                "    with store.read_transaction() as db:\n"
                "        return original_hints(wb, db, m)\n"
            ),
            "live/other_head_leak.py": (
                "def f(store, m):\n"
                "    with store.read_transaction() as db:\n"
                "        return head(db, m)\n"
            ),
            "live/other_aliased_ctx_leak.py": (
                "def f(store):\n"
                "    ctx = store.read_transaction()\n"
                "    with ctx as db:\n"
                "        db.execute('SELECT 1 FROM wb_minutes_head')\n"
            ),
        }
        for path, code in bad_cases.items():
            with self.subTest(bad_case=path):
                caught = audit_sources({path: code}, check_whitelist_used=False)
                self.assertTrue(caught, f"AST guard failed to catch synthetic leak in {path}")

    def test_sqlite_authorizer_unfenced_hot_paths_never_touch_minutes_or_obsidian(self):
        """Runtime SQLite set_authorizer defense: unfenced hot paths never read wb_minutes_* or wb_obsidian_*."""
        tmp = tempfile.TemporaryDirectory(prefix="vera-50wh-authz-")
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name).resolve()
        state_dir = root / "state"
        app, wb = self._make_app(state_dir)
        owner, mid = self._seed(wb)
        h = {"Authorization": "Bearer fixture-owner-0"}
        client = app.test_client()

        # Populate both wb_minutes_* tables and wb_obsidian_* records so any accidental scan would touch real rows.
        with wb.store.transaction() as db:
            m = wb.store._get(db, "wb_meeting", mid)
            pid = m["project_id"]
            db.execute(
                "INSERT INTO wb_minutes_run(project,mid,run,input,coverage,created) VALUES(?,?,?,?,?,?)",
                (pid, mid, "run-authz", encode({"hash": "syn"}), encode({"complete": True, "failed_pages": 0}), 1000.0),
            )
            db.execute(
                "INSERT INTO wb_minutes_head(project,mid,run,rev) VALUES(?,?,?,?)",
                (pid, mid, "run-authz", 1),
            )
            db.execute(
                "INSERT INTO wb_minutes_note(project,mid,owner,id,rev,data) VALUES(?,?,?,?,?,?)",
                (pid, mid, owner["id"], "n-authz", 1, encode({"text": "合成手记"})),
            )
            wb.store._put(db, "wb_obsidian_grant", "vault-authz", {"id": "vault-authz", "project_id": pid, "enabled": True})
            db.execute(
                "INSERT INTO wb_local_material(doc_id,meeting_id,file_name,chunk_count,created_at,extraction_note) "
                "VALUES(?,?,?,?,?,?)",
                ("doc-authz", mid, "syn-authz.txt", 1, 1000.0, ""),
            )
            db.execute(
                "INSERT INTO wb_local_passage(meeting_id,doc_id,chunk_id,ordinal,locator_label,text) "
                "VALUES(?,?,?,?,?,?)",
                (mid, "doc-authz", "c-0000", 0, "第1段", "合成参考资料段落"),
            )

        authorizer_violations = []
        sql_violations = []
        unfenced_tx_count = 0
        fenced_tx_count = 0
        orig_rt = wb.store.read_transaction
        sql_forbidden_re = re.compile(
            r"wb_minutes_|wb_obsidian_|wb_local_material|wb_local_passage", re.IGNORECASE
        )

        @contextmanager
        def guarded_read_transaction(*, fenced=False):
            nonlocal unfenced_tx_count, fenced_tx_count
            with orig_rt(fenced=fenced) as db:
                if not fenced:
                    unfenced_tx_count += 1

                    def authorizer(action, arg1, arg2, dbname, source):
                        if arg1 and arg1.startswith(
                            ("wb_minutes_", "wb_obsidian_", "wb_local_material", "wb_local_passage")
                        ):
                            authorizer_violations.append((action, arg1, arg2))
                            return sqlite3.SQLITE_DENY
                        return sqlite3.SQLITE_OK

                    def trace_sql(stmt):
                        if sql_forbidden_re.search(stmt):
                            sql_violations.append(stmt)

                    db.set_authorizer(authorizer)
                    db.set_trace_callback(trace_sql)
                    try:
                        yield db
                    finally:
                        db.set_authorizer(None)
                        db.set_trace_callback(None)
                else:
                    fenced_tx_count += 1
                    yield db

        with patch.object(wb.store, "read_transaction", side_effect=guarded_read_transaction):
            # 1) authenticate
            authed = wb.store.authenticate("fixture-owner-0")
            self.assertEqual("owner", authed["role"])

            # 2) home
            home_data = wb.home(owner)
            self.assertIn("meetings", home_data)

            # 3) snapshot (direct + HTTP)
            snap_data = wb.snapshot(owner, mid)
            self.assertEqual(mid, snap_data["meeting"]["id"])
            r_snap = client.get(f"/live/v2/meetings/{mid}/snapshot", headers=h)
            self.assertEqual(200, r_snap.status_code, r_snap.data)

            # 4) ordinary single-meeting keyword Ask Vera
            ask_excerpts = wb.meeting_ask.evidence.select(owner, mid, "联调什么时候完成？")
            self.assertTrue(ask_excerpts)

            # 5) transcript export (direct + HTTP)
            tr_file = wb.meeting_file(owner, mid, "transcript")
            self.assertIn("content", tr_file)
            r_tr = client.get(f"/live/v2/meetings/{mid}/files/transcript", headers=h)
            self.assertEqual(200, r_tr.status_code, r_tr.data)

            # 5b) storage() touches wb_local_material_maintenance so it MUST enter fenced=True.
            fenced_before_storage = fenced_tx_count
            storage_info = wb.storage(owner)
            self.assertIn("attachment_index_maintenance_pending", storage_info)
            self.assertEqual(fenced_before_storage + 1, fenced_tx_count)

            self.assertGreaterEqual(unfenced_tx_count, 5)
            self.assertEqual([], authorizer_violations)
            self.assertEqual([], sql_violations)

            # 6) Negative proof: any unfenced SELECT against wb_minutes_* or wb_local_material*/wb_local_passage*
            # is IMMEDIATELY denied by SQLite authorizer!
            with wb.store.read_transaction() as db:
                with self.assertRaisesRegex(sqlite3.DatabaseError, r"prohibited|not authorized"):
                    db.execute("SELECT run FROM wb_minutes_head").fetchall()
                with self.assertRaisesRegex(sqlite3.DatabaseError, r"prohibited|not authorized"):
                    db.execute("SELECT token FROM wb_minutes_witness").fetchall()
                with self.assertRaisesRegex(sqlite3.DatabaseError, r"prohibited|not authorized"):
                    db.execute("SELECT doc_id FROM wb_local_material").fetchall()
                with self.assertRaisesRegex(sqlite3.DatabaseError, r"prohibited|not authorized"):
                    db.execute("SELECT generation FROM wb_local_material_maintenance").fetchall()
                with self.assertRaisesRegex(
                    sqlite3.DatabaseError, r"prohibited|not authorized|vtable constructor failed"
                ):
                    db.execute("SELECT doc_id FROM wb_local_passage").fetchall()
                # Unfenced query touching wb_obsidian_* data in records is caught immediately by SQL trace guard.
                db.execute("SELECT id FROM records WHERE kind='wb_obsidian_grant'").fetchall()

            self.assertGreaterEqual(len(authorizer_violations), 5)
            self.assertTrue(any(tbl == "wb_minutes_head" for _, tbl, _ in authorizer_violations))
            self.assertTrue(any(tbl == "wb_minutes_witness" for _, tbl, _ in authorizer_violations))
            self.assertTrue(any(tbl == "wb_local_material" for _, tbl, _ in authorizer_violations))
            self.assertTrue(any(tbl == "wb_local_material_maintenance" for _, tbl, _ in authorizer_violations))
            self.assertTrue(any(tbl.startswith("wb_local_passage") for _, tbl, _ in authorizer_violations))
            self.assertTrue(any("wb_obsidian_grant" in s for s in sql_violations))

            # 7) Pooled connection cleanup proof: fenced=True reads still succeed cleanly after unfenced exits.
            with wb.store.read_transaction(fenced=True) as db:
                check_current(wb.store, db)
                self.assertEqual(1, len(db.execute("SELECT run FROM wb_minutes_head").fetchall()))
                self.assertEqual(
                    1,
                    len(db.execute("SELECT id FROM records WHERE kind='wb_obsidian_grant'").fetchall()),
                )


if __name__ == "__main__":
    unittest.main()
