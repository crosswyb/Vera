"""Adversarial security, N-1 upgrade, and concurrency tests for 50WH MinutesFence fast-path.

All fixtures are 100% synthetic and strictly isolated inside temporary directories.
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import errno
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

from live.minutes_restore import MinutesFence, check_current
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


if __name__ == "__main__":
    unittest.main()
