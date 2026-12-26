"""Vera Ask & Business Memory UI contract checks."""

import os
from pathlib import Path
import shutil
import subprocess
import unittest


ROOT = Path(__file__).resolve().parents[1]


class AskUIRegressionTests(unittest.TestCase):
    def test_vera_chat_and_memory_views_wire_all_endpoints_and_consent(self):
        chat = (ROOT / "frontend/src/components/views/VeraChatView.tsx").read_text()
        mem = (ROOT / "frontend/src/components/settings/MemorySettingsTab.tsx").read_text()
        confirm = (ROOT / "frontend/src/components/dialogs/BusinessMemoryConfirmDialog.tsx").read_text()
        for endpoint in ("/live/v2/ask/sessions", "/live/v2/ask/models", "/live/v2/ask"):
            self.assertIn(endpoint, chat)
        self.assertIn("sourceMeetingId", chat)
        self.assertIn("only_meeting", mem)
        self.assertIn("/live/v2/settings/business-memory/learning", mem)
        self.assertIn("/live/v2/settings/business-memory/backfill", confirm)
        self.assertIn("recipient_id", confirm)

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
