"""Layout, theme, and density preference contracts for the React + Liquid Glass workbench."""

import os
from pathlib import Path
import shutil
import subprocess
import unittest


ROOT = Path(__file__).resolve().parents[1]


class WorkbenchLayoutTests(unittest.TestCase):
    def test_visual_preferences_survive_storage_failure_and_respect_native_defaults(self):
        prefs_src = (ROOT / "frontend/src/lib/preferences.ts").read_text()
        self.assertIn("__ZSJH_THEME_PREFERENCE__", prefs_src)
        self.assertIn("__ZSJH_LAYOUT_PREFERENCE__", prefs_src)
        self.assertIn("__ZSJH_DENSITY_PREFERENCE__", prefs_src)
        self.assertIn("setLayoutPreference", prefs_src)
        self.assertIn("setThemePreference", prefs_src)
        self.assertIn("setDensityPreference", prefs_src)
        if os.environ.get("VERA_SKIP_VITEST_SUBPROCESS") == "1":
            return
        pnpm = shutil.which("pnpm")
        if pnpm:
            proc = subprocess.run(
                [pnpm, "--dir", str(ROOT / "frontend"), "test", "-t", "respects native preference defaults"],
                capture_output=True,
                text=True,
                timeout=60,
            )
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
