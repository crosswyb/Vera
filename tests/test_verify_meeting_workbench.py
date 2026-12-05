import io
import json
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from tools import verify_meeting_workbench


class VerifyMeetingWorkbenchTests(unittest.TestCase):
    def test_no_executed_tests_fail_the_gate(self):
        @unittest.skip("synthetic skipped check")
        def skipped():
            self.fail("Skipped test ran")

        for tests, expected in (([], 0), ([unittest.FunctionTestCase(skipped)], 1)):
            with self.subTest(discovered=expected), tempfile.TemporaryDirectory() as directory:
                suite = unittest.TestSuite(tests)
                arguments = ["verify_meeting_workbench.py", "--output", directory]
                with patch.object(sys, "argv", arguments), patch.object(
                    unittest.defaultTestLoader, "discover", return_value=suite
                ), patch.object(
                    verify_meeting_workbench.subprocess, "run",
                    return_value=SimpleNamespace(stdout="", stderr="", returncode=0),
                ), redirect_stdout(io.StringIO()):
                    self.assertEqual(verify_meeting_workbench.main(), 1)
                report = json.loads((Path(directory) / "report.json").read_text())
                self.assertEqual(report["engineering_status"], "failed")
                self.assertEqual(report["checks"][0]["tests"], expected)
