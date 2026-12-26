"""Synthetic startup maintenance tests; no existing app or real DB needed."""
import os
from pathlib import Path
import sqlite3
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from filelock import FileLock

from live.reference_index_maintenance import maintain_reference_index_at_startup
from live.store import LiveStore
from live.workbench_cli import attachment_index_maintenance_enabled, maintain_local_material_index
from live.workbench_runtime import WorkbenchRuntime


class LocalReferenceIndexStartupTests(unittest.TestCase):
    # Older installations rotated the witness even on maintenance-only writes.
    _LEGACY_GUARD_SQL = (
        "CREATE TRIGGER wm_guard_local_material_maint_update"
        " AFTER UPDATE ON wb_local_material_maintenance"
        " BEGIN UPDATE wb_minutes_witness SET token=lower(hex(randomblob(32))) WHERE singleton=1; END"
    )

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()
        self.path = self.root / "workbench.sqlite3"
        self.store = LiveStore(self.path)
        self.addCleanup(self.store.close)
        with self.store.transaction() as db:
            db.execute("INSERT INTO wb_local_passage VALUES(?,?,?,?,?,?)",
                       ("meeting", "doc", "chunk", 0, "Page", "Retained sample text."))
            db.execute("UPDATE wb_local_material_maintenance SET generation=1 WHERE id=1")
        self.lock = FileLock(str(self.path) + ".workbench-runtime.lock", timeout=0)

    def pending(self):
        with self.store.read_transaction(fenced=True) as db:
            return self.store.local_material_maintenance_pending(db)

    def test_offline_cleanup_before_app_upgrade_preserves_minutes_witness(self):
        with self.store.transaction() as db:
            db.execute("CREATE TABLE wb_minutes_witness(singleton INTEGER PRIMARY KEY, token TEXT NOT NULL)")
            db.execute("INSERT INTO wb_minutes_witness VALUES(1, lower(hex(randomblob(32))))")
            db.execute(self._LEGACY_GUARD_SQL)
            token = db.execute("SELECT token FROM wb_minutes_witness").fetchone()[0]

        self.assertEqual(maintain_local_material_index(self.path, dry_run=True)["state"], "pending")
        with self.store.read_transaction() as db:
            self.assertEqual(db.execute(
                "SELECT sql FROM sqlite_master WHERE name='wm_guard_local_material_maint_update'"
            ).fetchone()[0], self._LEGACY_GUARD_SQL)
        self.assertEqual(maintain_local_material_index(self.path)["state"], "maintained")
        self.assertFalse(self.pending())
        with self.store.transaction() as db:
            self.assertEqual(db.execute("SELECT token FROM wb_minutes_witness").fetchone()[0], token)
            db.execute("UPDATE wb_local_material_maintenance SET generation=generation+1 WHERE id=1")
            self.assertNotEqual(db.execute("SELECT token FROM wb_minutes_witness").fetchone()[0], token)
        self.assertTrue(self.pending())

    def test_offline_cleanup_does_not_install_a_missing_guard(self):
        with self.store.transaction() as db:
            db.execute("CREATE TABLE wb_minutes_witness(singleton INTEGER PRIMARY KEY, token TEXT NOT NULL)")
        self.assertEqual(maintain_local_material_index(self.path)["state"], "maintained")
        with self.store.read_transaction() as db:
            self.assertIsNone(db.execute(
                "SELECT 1 FROM sqlite_master WHERE name='wm_guard_local_material_maint_update'"
            ).fetchone())

    def test_incomplete_or_interrupted_guard_upgrade_keeps_pending_marker(self):
        with self.store.transaction() as db:
            db.execute(self._LEGACY_GUARD_SQL)
        self.assertEqual(maintain_local_material_index(self.path)["state"], "pending")
        with self.store.transaction() as db:
            db.execute("CREATE TABLE wb_minutes_witness(singleton INTEGER PRIMARY KEY, token TEXT NOT NULL)")
            db.execute("INSERT INTO wb_minutes_witness VALUES(1, lower(hex(randomblob(32))))")
            db.execute("""CREATE TRIGGER fail_marker BEFORE UPDATE OF maintained_generation
                          ON wb_local_material_maintenance BEGIN SELECT RAISE(ABORT, 'interrupted'); END""")
        with self.assertRaisesRegex(sqlite3.IntegrityError, "interrupted"):
            maintain_local_material_index(self.path)
        self.assertTrue(self.pending())
        with self.store.transaction() as db:
            self.assertEqual(db.execute(
                "SELECT sql FROM sqlite_master WHERE name='wm_guard_local_material_maint_update'"
            ).fetchone()[0], self._LEGACY_GUARD_SQL)
            db.execute("DROP TRIGGER fail_marker")
        self.assertEqual(maintain_local_material_index(self.path)["state"], "maintained")

    def test_locked_startup_cleans_ordinary_small_index_before_recovery(self):
        self.assertEqual(maintain_reference_index_at_startup(self.path, self.lock)["state"], "startup_deferred")
        self.assertTrue(self.pending())
        with self.store.transaction() as db:
            self.store._put(db, "wb_meeting", "ordinary",
                            {"state": "ended", "coordinator_state": "idle", "research_paused": True})
            self.store._put(db, "wb_question", "ordinary", {"state": "paused", "meeting_id": "ordinary"})
        fake_workbench = SimpleNamespace(store=self.store, recover=Mock(side_effect=lambda **unused: self.assertFalse(self.pending())))
        runtime = WorkbenchRuntime(fake_workbench)
        with patch.object(runtime, "_run"):
            try:
                runtime.start(maintain_attachment_index=True)
                self.assertEqual(fake_workbench.recover.call_count, 1)
            finally:
                runtime.close()
        self.assertFalse(self.pending())
        with self.store.read_transaction(fenced=True) as db:
            self.assertEqual(db.execute(
                "SELECT doc_id FROM wb_local_passage WHERE text MATCH ?", ('"Retained"',)).fetchone()[0], "doc")

    def test_known_recovery_or_malformed_state_stays_pending(self):
        closed = {"state": "ended", "coordinator_state": "idle"}
        fixtures = [
            ("wb_meeting", {"state": "active"}),
            ("wb_meeting", {"state": "ended"}),  # Missing required coordinator state.
            ("wb_meeting", {**closed, "summary": {}}),
            ("wb_meeting", {**closed, "audio_import": {"state": "processing"}}),
            ("wb_meeting", {**closed, "audio_retranscription": {"state": "processing"}}),
            ("wb_meeting", {**closed, "merged_audio": {"state": "merging"}}),
            ("wb_meeting", {**closed, "recordings": [{"state": "recording"}]}),
            ("wb_meeting", {**closed, "summary": {"state": "running"}}),
            ("wb_document", {"state": "save_failed"}),
            ("wb_summary_revision_export", {"stage": "pending"}),
            ("wb_question", {"state": "queued"}),
            ("wb_question", {"state": "backlog"}),
            ("wb_question", {"state": "paused", "meeting_id": "not-restored"}),
            ("wb_question", {"state": "outcome_unknown", "meeting_id": "not-restored"}),
            ("wb_question", {}),
            ("wb_detection_task", {"state": "pending"}),
            ("wb_business_memory_job", {"status": "running"}),
        ]
        fixtures += [("wb_meeting", {**closed, "coordinator_state": state})
                     for state in ("pending", "retry_wait", "running", "unknown_state")]
        fixtures += [("wb_meeting", {**closed, "recordings": [{"state": "saved", "archive_state": state}]})
                     for state in ("pending", "converting", "cleanup")]
        fixtures.append(("wb_meeting", {**closed, "recordings": [{"state": "saved", "deferred_caf": {}}]}))
        for kind, row in fixtures:
            with self.subTest(kind=kind, row=row):
                with self.store.transaction() as db:
                    self.store._put(db, kind, "synthetic", row)
                with self.lock:
                    out = maintain_reference_index_at_startup(self.path, self.lock)
                self.assertEqual(out["state"], "startup_deferred")
                self.assertTrue(self.pending())
                with self.store.transaction() as db:
                    db.execute("DELETE FROM records WHERE kind=? AND id='synthetic'", (kind,))

    def test_startup_checks_main_and_sidecar_links_before_sqlite_open(self):
        # Check the actual startup guard under the runtime lock. Never run
        # SQLite maintenance while a synthetic database file has extra links.
        for suffix in ("", "-wal", "-shm"):
            with self.subTest(suffix=suffix):
                original = Path(str(self.path) + suffix)
                link = self.root / "extra-link"
                os.link(original, link)
                try:
                    with self.lock, patch("live.reference_index_maintenance.sqlite3.connect") as connect:
                        self.assertEqual(maintain_reference_index_at_startup(self.path, self.lock)["state"],
                                         "startup_deferred")
                        connect.assert_not_called()
                finally:
                    link.unlink()
                self.assertTrue(self.pending())

    def test_busy_deadline_and_scale_leave_pending(self):
        contender = sqlite3.connect(self.path, timeout=0)
        try:
            contender.execute("BEGIN IMMEDIATE")
            with self.lock:
                self.assertTrue(maintain_reference_index_at_startup(self.path, self.lock)
                                ["attachment_index_maintenance_pending"])
        finally:
            contender.close()
        with patch("live.reference_index_maintenance._STARTUP_SECONDS", 0), self.lock:
            self.assertTrue(maintain_reference_index_at_startup(self.path, self.lock)
                            ["attachment_index_maintenance_pending"])
        self.assertTrue(self.pending())
        with patch("live.reference_index_maintenance._STARTUP_MAX_CHARS", 1), self.lock:
            self.assertEqual(maintain_reference_index_at_startup(self.path, self.lock)["state"], "startup_deferred")
        self.assertTrue(self.pending())

    def test_desktop_detects_os_default_without_trusting_home_or_symlinks(self):
        home = self.root / "account"
        normal = home / "Library/Application Support/ZSJH/Workbench"
        normal.mkdir(parents=True)
        database = normal / "workbench.sqlite3"
        database.touch()
        qa = self.root / "qa" / "Library/Application Support/ZSJH/Workbench"
        qa.mkdir(parents=True)
        with (patch("sys.platform", "darwin"), patch("pwd.getpwuid", return_value=SimpleNamespace(pw_dir=str(home))),
              patch.dict(os.environ, {"HOME": str(self.root / "qa")}, clear=True)):
            self.assertTrue(attachment_index_maintenance_enabled(normal, desktop=True, synthetic_network=False))
            self.assertFalse(attachment_index_maintenance_enabled(qa, desktop=True, synthetic_network=False))
            self.assertFalse(attachment_index_maintenance_enabled(normal, desktop=True, synthetic_network=True))
            self.assertFalse(attachment_index_maintenance_enabled(normal, desktop=False, synthetic_network=False))
            with patch.dict(os.environ, {"VERA_WORKBENCH_STATE_DIR": str(normal)}):
                self.assertFalse(attachment_index_maintenance_enabled(normal, desktop=True, synthetic_network=False))
            database.unlink()
            database.symlink_to(self.path)
            self.assertFalse(attachment_index_maintenance_enabled(normal, desktop=True, synthetic_network=False))
