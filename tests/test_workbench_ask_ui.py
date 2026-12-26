"""Vera Ask & Business Memory UI contract checks."""

import os
from pathlib import Path
import shutil
import subprocess
import unittest


ROOT = Path(__file__).resolve().parents[1]


class AskUIRegressionTests(unittest.TestCase):
    def test_auth_generation_fences_late_unauthorized_responses(self):
        if os.environ.get("VERA_SKIP_VITEST_SUBPROCESS") == "1":
            return
        pnpm = shutil.which("pnpm")
        if pnpm:
            proc = subprocess.run(
                [pnpm, "--dir", str(ROOT / "frontend"), "test", "-t", "fences late 401 responses"],
                capture_output=True,
                text=True,
                timeout=60,
            )
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
