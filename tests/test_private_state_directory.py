"""Check normal local workspace access without modifying existing permissions."""

import os
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from live.local_files import require_private_state_directory
from live.store import LiveStore
from live.workbench_cli import compact_database, maintain_local_material_index


class PrivateStateDirectoryTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.state = Path(folder.name) / "state"
        self.db = self.state / "workbench.sqlite3"

    def test_store_creates_private_state_and_reopens_it(self):
        first = LiveStore(self.db)
        first.close()
        self.assertEqual(stat.S_IMODE(self.state.stat().st_mode), 0o700)
        self.assertTrue(self.db.is_file())
        reopened = LiveStore(self.db)
        self.addCleanup(reopened.close)

    def test_refuses_shared_directory_before_editing_any_state(self):
        self.state.mkdir()
        self.state.chmod(0o770)
        with self.assertRaises(PermissionError):
            LiveStore(self.db)
        self.assertEqual(list(self.state.iterdir()), [])
        self.assertEqual(stat.S_IMODE(self.state.stat().st_mode), 0o770)

    def test_refuses_private_state_in_shared_parent(self):
        self.state.mkdir(mode=0o700)
        self.state.parent.chmod(0o770)
        with self.assertRaises(PermissionError):
            LiveStore(self.db)
        self.assertEqual(list(self.state.iterdir()), [])

    def test_maintenance_also_refuses_shared_state_without_modifying_it(self):
        store = LiveStore(self.db)
        store.close()
        original = self.db.read_bytes()
        self.state.chmod(0o770)
        for operation in (compact_database, maintain_local_material_index):
            with self.subTest(operation=operation.__name__), self.assertRaises(PermissionError):
                operation(self.db)
        self.assertEqual(self.db.read_bytes(), original)
        self.assertEqual(stat.S_IMODE(self.state.stat().st_mode), 0o770)

    @unittest.skipUnless(sys.platform == "darwin", "macOS ACLs")
    def test_mac_directory_acl_respects_deny_and_checks_ancestor_write_grants(self):
        self.state.mkdir(mode=0o700)
        parent = os.fspath(self.state.parent)
        self.addCleanup(subprocess.run, ["/bin/chmod", "-N", parent], check=True)
        subprocess.run(["/bin/chmod", "+a", "everyone deny delete", parent], check=True, capture_output=True)
        require_private_state_directory(self.state)
        subprocess.run(["/bin/chmod", "+a", "everyone allow add_subdirectory", parent], check=True, capture_output=True)
        with self.assertRaises(PermissionError):
            require_private_state_directory(self.state)

    def test_cli_rejects_a_symbolic_state_directory_before_initializing(self):
        self.state.mkdir(mode=0o700)
        alias = self.state.parent / "alias"
        alias.symlink_to(self.state)
        result = subprocess.run(
            [sys.executable, "-m", "live.workbench_cli", "init", "--state-dir", str(alias)],
            capture_output=True, text=True, check=False,
        )
        self.assertEqual(result.returncode, os.EX_CONFIG)
        self.assertIn("不能是链接", result.stderr)
        self.assertEqual(list(self.state.iterdir()), [])
