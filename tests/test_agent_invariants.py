"""Unit tests for tools/check_agent_invariants.py."""

from __future__ import annotations

import pathlib
import tempfile
import unittest

from tools import check_agent_invariants


class TestAgentInvariantsChecker(unittest.TestCase):
    def test_repo_has_zero_invariant_violations(self):
        violations = check_agent_invariants.run_all(check_agent_invariants.ROOT)
        self.assertEqual(violations, [], f"Unexpected invariant violations: {violations}")

    def test_catches_bare_http_server_and_allows_loopback_helper(self):
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            tdir = root / "tests"
            tdir.mkdir()
            (tdir / "test_bad.py").write_text(
                "import http.server\n"
                "s = http.server.ThreadingHTTPServer(('127.0.0.1', 0), None)\n",
                encoding="utf-8",
            )
            (tdir / "test_good.py").write_text(
                "from tests.loopback_http import LoopbackThreadingHTTPServer\n"
                "s = LoopbackThreadingHTTPServer(('127.0.0.1', 0), None)\n",
                encoding="utf-8",
            )
            violations = check_agent_invariants.check_python_tests(root)
            self.assertEqual(len(violations), 1)
            self.assertIn("test_bad.py", violations[0])

    def test_allows_custom_subclass_with_server_bind_override(self):
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            tdir = root / "tests"
            tdir.mkdir()
            (tdir / "test_custom.py").write_text(
                "import http.server\n"
                "class SafeSrv(http.server.ThreadingHTTPServer):\n"
                "    def server_bind(self):\n"
                "        pass\n",
                encoding="utf-8",
            )
            self.assertEqual(check_agent_invariants.check_python_tests(root), [])


if __name__ == "__main__":
    unittest.main()
