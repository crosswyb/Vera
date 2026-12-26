"""Software update UI state machine checks."""

import os
from pathlib import Path
import shutil
import subprocess
import unittest


ROOT = Path(__file__).resolve().parents[1]


class WorkbenchUpdatesUITests(unittest.TestCase):
    def test_update_controls_and_state_descriptions(self):
        general = (ROOT / "frontend/src/components/settings/GeneralSettingsTab.tsx").read_text()
        self.assertIn('id="install-update"', general)
        self.assertIn('id="open-update-release"', general)
        self.assertIn("发现新版会自动下载", general)
        if os.environ.get("VERA_SKIP_VITEST_SUBPROCESS") == "1":
            return
        pnpm = shutil.which("pnpm")
        if pnpm:
            proc = subprocess.run(
                [pnpm, "--dir", str(ROOT / "frontend"), "test", "-t", "describes all native update states"],
                capture_output=True,
                text=True,
                timeout=60,
            )
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
