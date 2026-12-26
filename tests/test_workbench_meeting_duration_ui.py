"""Meeting duration helpers, live clock ticking, ended totals, and recording fallbacks."""

import os
from pathlib import Path
import shutil
import subprocess
import unittest


ROOT = Path(__file__).resolve().parents[1]


class WorkbenchMeetingDurationUITests(unittest.TestCase):
    def test_meeting_duration_helpers_and_render_clock(self):
        fmt_src = (ROOT / "frontend/src/lib/format.ts").read_text()
        self.assertIn("export function meetingClock(", fmt_src)
        self.assertIn("export function meetingDurationText(", fmt_src)
        self.assertIn("export function meetingDurationInfo(", fmt_src)
        self.assertIn("export function meetingRecordingDurationSeconds(", fmt_src)
        if os.environ.get("VERA_SKIP_VITEST_SUBPROCESS") == "1":
            return
        pnpm = shutil.which("pnpm")
        if pnpm:
            proc = subprocess.run(
                [pnpm, "--dir", str(ROOT / "frontend"), "test", "-t", "Meeting duration helpers"],
                capture_output=True,
                text=True,
                timeout=60,
            )
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
