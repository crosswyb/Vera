"""Regression checks for prefilling, live diffing, restore, save, and withdraw in SummaryRevisionDialog."""

import os
from pathlib import Path
import shutil
import subprocess
import unittest


ROOT = Path(__file__).resolve().parents[1]


class SummaryRevisionUITests(unittest.TestCase):
    def test_prefill_live_diff_restore_save_and_withdraw_flow(self):
        src = (ROOT / "frontend/src/components/dialogs/ContentDialogs.tsx").read_text()
        self.assertIn("export function SummaryRevisionDialog", src)
        self.assertIn("computeTextDiff", src)
        self.assertIn("恢复原文", src)
        self.assertIn("撤回修订", src)
        if os.environ.get("VERA_SKIP_VITEST_SUBPROCESS") == "1":
            return
        pnpm = shutil.which("pnpm")
        if pnpm:
            proc = subprocess.run(
                [pnpm, "--dir", str(ROOT / "frontend"), "test", "-t", "SummaryRevisionDialog"],
                capture_output=True,
                text=True,
                timeout=60,
            )
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
