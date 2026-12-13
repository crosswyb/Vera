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
from live.workbench_cli import attachment_index_maintenance_enabled
from live.workbench_runtime import WorkbenchRuntime


class LocalReferenceIndexStartupTests(unittest.TestCase):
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
        with self.store.read_transaction() as db:
            return self.store.local_material_maintenance_pending(db)

    def test_locked_startup_cleans_ordinary_small_index_before_recovery(self):
        self.assertEqual(maintain_reference_index_at_startup(self.path, self.lock)["state"], "startup_deferred")
        self.assertTrue(self.pending())
        fake_workbench = SimpleNamespace(store=self.store, recover=Mock(side_effect=lambda **unused: self.assertFalse(self.pending())))
        runtime = WorkbenchRuntime(fake_workbench)
        with patch.object(runtime, "_run"):
            try:
                runtime.start(maintain_attachment_index=True)
                self.assertEqual(fake_workbench.recover.call_count, 1)
            finally:
                runtime.close()
        self.assertFalse(self.pending())
        with self.store.read_transaction() as db:
            self.assertEqual(db.execute(
                "SELECT doc_id FROM wb_local_passage WHERE text MATCH ?", ('"Retained"',)).fetchone()[0], "doc")

    def test_active_and_import_recovery_stay_pending(self):
        for row in ({"state": "active"},
                    {"state": "ended", "audio_import": {"state": "processing"}},
                    {"state": "ended", "recordings": [{"state": "recording"}]}):
            with self.subTest(row=row):
                with self.store.transaction() as db:
                    self.store._put(db, "wb_meeting", "synthetic", row)
                with self.lock:
                    out = maintain_reference_index_at_startup(self.path, self.lock)
                self.assertEqual(out["state"], "startup_deferred")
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
