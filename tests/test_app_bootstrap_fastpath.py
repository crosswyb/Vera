"""Tests for create_app() COW url_map caching, Darwin native ACL checks, and lazy ArtifactWriter DB."""

import ctypes
import errno
import os
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import live_api
from live.artifact_writer import ArtifactWriter
from live.local_files import (
    StateDirectoryError,
    _validate_darwin_acl_text,
    require_private_state_directory,
)


class AppBootstrapFastpathTests(unittest.TestCase):
    def test_cached_url_map_isolates_app_state_topologies_and_post_init_mutations(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            app1 = live_api.create_app(
                root / "s1" / "db.sqlite3",
                {"TESTING": True, "WORKBENCH_ROOT": root / "m1"},
            )
            self.addCleanup(app1.extensions["workbench"].store.close)
            app2 = live_api.create_app(
                root / "s2" / "db.sqlite3",
                {"TESTING": True, "WORKBENCH_ROOT": root / "m2"},
            )
            self.addCleanup(app2.extensions["workbench"].store.close)

            # Same topology shares the compiled matcher & rule index via COW shallow copy,
            # while view functions and stores remain completely isolated per app.
            self.assertIsNot(app1.url_map, app2.url_map)
            self.assertIs(app1.url_map._matcher, app2.url_map._matcher)
            self.assertIs(app1.url_map._rules_by_endpoint, app2.url_map._rules_by_endpoint)
            self.assertIsNot(app1.extensions["workbench"], app2.extensions["workbench"])
            self.assertEqual(app1.test_client().get("/health").status_code, 200)
            self.assertEqual(app2.test_client().get("/health").status_code, 200)

            # Static endpoint works on both cache-miss and cache-hit apps.
            with app2.test_request_context("/"):
                from flask import url_for

                self.assertEqual(url_for("static", filename="app/workbench.js"), "/static/app/workbench.js")

            # Distinct route topology (minutes_v2 -> obsidian routes) gets its own cached map.
            app_obs = live_api.create_app(
                root / "s3" / "db.sqlite3",
                {
                    "TESTING": True,
                    "WORKBENCH_ROOT": root / "m3",
                    "WORKBENCH_CAPABILITIES": {"minutes_v2": True},
                },
            )
            self.addCleanup(app_obs.extensions["workbench"].store.close)
            base_rule_count = len(list(app1.url_map.iter_rules()))
            obs_rule_count = len(list(app_obs.url_map.iter_rules()))
            self.assertGreater(obs_rule_count, base_rule_count)

            # Post-create_app dynamic route (before first request) triggers COW without
            # polluting cached or sibling maps.
            app_mut = live_api.create_app(
                root / "s3_mut" / "db.sqlite3",
                {"TESTING": True, "WORKBENCH_ROOT": root / "m3_mut"},
            )
            self.addCleanup(app_mut.extensions["workbench"].store.close)
            self.assertIs(app1.url_map._matcher, app_mut.url_map._matcher)

            @app_mut.get("/synthetic-cow-probe")
            def synthetic_cow_probe():
                return {"ok": True}

            self.assertEqual(app_mut.test_client().get("/synthetic-cow-probe").status_code, 200)
            self.assertEqual(app1.test_client().get("/synthetic-cow-probe").status_code, 404)
            self.assertIsNot(app1.url_map._matcher, app_mut.url_map._matcher)
            self.assertEqual(len(list(app1.url_map.iter_rules())), base_rule_count)
            self.assertEqual(len(list(app_mut.url_map.iter_rules())), base_rule_count + 1)

            app3 = live_api.create_app(
                root / "s4" / "db.sqlite3",
                {"TESTING": True, "WORKBENCH_ROOT": root / "m4"},
            )
            self.addCleanup(app3.extensions["workbench"].store.close)
            self.assertEqual(len(list(app3.url_map.iter_rules())), base_rule_count)
            self.assertEqual(app3.test_client().get("/synthetic-cow-probe").status_code, 404)

    def test_darwin_acl_parser_fails_closed_on_malformed_or_write_entries(self):
        # Valid header + deny + read-only with inheritance flags pass.
        _validate_darwin_acl_text(
            b"!#acl 1\n"
            b"group:ABCDEFAB-CDEF-ABCD-EFAB-CDEF0000000C:everyone:12:deny:delete\n"
            b"group:ABCDEFAB-CDEF-ABCD-EFAB-CDEF0000000C:everyone:12:allow,inherited,file_inherit:"
            b"read,execute,readattr,readextattr,readsecurity\n"
        )
        for bad_payload in (
            b"",
            b"not-a-header\n",
            b"!#acl 1\nmalformed-entry\n",
            b"!#acl 1\ngroup:UUID:everyone:12:allow,unknown_flag:read\n",
            b"!#acl 1\ngroup:UUID:everyone:12:allow:read,append\n",
            b"!#acl 1\ngroup:UUID:everyone:12:allow:write\n",
            b"!#acl 1\ngroup:UUID:everyone:12:allow:delete\n",
            b"!#acl 1\ngroup:UUID:everyone:12:allow:writeattr\n",
        ):
            with self.subTest(payload=bad_payload), self.assertRaises(StateDirectoryError):
                _validate_darwin_acl_text(bad_payload)

    @unittest.skipUnless(sys.platform == "darwin", "macOS extended ACL checks")
    def test_darwin_native_acl_enforces_real_chmod_rules_and_non_enoent_fail_closed(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            state = root / "state"
            state.mkdir(mode=0o700)
            try:
                # Clean directory passes via native ctypes without spawning /bin/ls.
                with patch("live.local_files.subprocess.run", side_effect=AssertionError("unexpected /bin/ls spawn")):
                    require_private_state_directory(state)

                # Deny ACL + read-only allow ACL with inheritance flags pass.
                subprocess.run(["/bin/chmod", "+a", "everyone deny delete", str(root)], check=True, capture_output=True)
                subprocess.run(
                    [
                        "/bin/chmod",
                        "+a",
                        "everyone allow list,search,readattr,readextattr,readsecurity,file_inherit,directory_inherit",
                        str(root),
                    ],
                    check=True,
                    capture_output=True,
                )
                require_private_state_directory(state)

                # Any write-like allow grant fails closed.
                for grant in ("add_subdirectory", "add_file", "delete", "writeattr"):
                    with self.subTest(grant=grant):
                        subprocess.run(["/bin/chmod", "-N", str(root)], check=True, capture_output=True)
                        subprocess.run(
                            ["/bin/chmod", "+a", f"everyone allow {grant}", str(root)],
                            check=True,
                            capture_output=True,
                        )
                        with self.assertRaises(StateDirectoryError):
                            require_private_state_directory(state)

                subprocess.run(["/bin/chmod", "-N", str(root)], check=True, capture_output=True)

                # Execute-only (0100) ancestor directory still passes (matches /bin/ls -dleq).
                exec_parent = root / "exec_only"
                exec_parent.mkdir(mode=0o700)
                nested = exec_parent / "state"
                nested.mkdir(mode=0o700)
                exec_parent.chmod(0o100)
                try:
                    require_private_state_directory(nested)
                finally:
                    exec_parent.chmod(0o700)

                # Non-ENOENT errno from acl_get_file must fail closed.
                class _FakeACLAPI:
                    def acl_get_file(self, _path, _kind):
                        ctypes.set_errno(errno.EACCES)
                        return None

                with patch("live.local_files._darwin_acl_api", return_value=_FakeACLAPI()):
                    with self.assertRaises(StateDirectoryError):
                        require_private_state_directory(state)
            finally:
                subprocess.run(["/bin/chmod", "-N", str(root)], check=False, capture_output=True)

    def test_artifact_writer_defers_sqlite_wal_until_first_temporary_registration(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            meetings = root / "meetings"
            reg = root / "state" / "temp-reg.sqlite3"
            writer = ArtifactWriter(meetings, registry_path=reg)
            self.addCleanup(writer.close)

            # Registry path is reserved with 0600 permissions, but SQLite/WAL is not opened yet.
            self.assertTrue(reg.is_file())
            self.assertEqual(stat.S_IMODE(reg.lstat().st_mode), 0o600)
            self.assertEqual(reg.lstat().st_size, 0)
            self.assertIsNone(writer._registry_db)
            self.assertFalse(Path(str(reg) + "-wal").exists())

            # clean_temporaries on an empty uninitialized registry returns 0 without opening SQLite.
            self.assertEqual(writer.clean_temporaries("missing-dir"), 0)
            self.assertIsNone(writer._registry_db)

            # First write lazily initializes SQLite WAL, publishes file, and cleans temp file.
            digest = writer.write("m1/note.md", "# Synthetic\n")
            self.assertEqual(len(digest), 64)
            self.assertIsNotNone(writer._registry_db)
            self.assertGreater(reg.lstat().st_size, 0)
            self.assertTrue((meetings / "m1/note.md").is_file())

            # Reopening a fresh writer on a non-empty registry recovers crashed temporary files.
            sub = meetings / "m1"
            stale = sub / ".zsjh-crashed.tmp"
            with open(stale, "wb") as handle:
                handle.write(b"partial")
                writer._register_temporary(stale, handle.fileno())
            writer.close()

            reopened = ArtifactWriter(meetings, registry_path=reg)
            self.addCleanup(reopened.close)
            self.assertEqual(reopened.clean_temporaries("m1"), 1)
            self.assertFalse(stale.exists())


if __name__ == "__main__":
    unittest.main()
