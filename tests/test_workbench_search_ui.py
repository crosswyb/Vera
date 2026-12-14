"""In-meeting search accessibility and transcript focus restoration checks."""

from pathlib import Path
import unittest


ROOT = Path(__file__).resolve().parents[1]


class SearchUIRegressionTests(unittest.TestCase):
    def test_searchbox_aria_and_escape_focus_restore(self):
        topbar = (ROOT / "frontend/src/components/layout/TopBar.tsx").read_text()
        self.assertIn('id="library-search"', topbar)
        self.assertIn('type="search"', topbar)
        self.assertIn('aria-controls="meeting-search-popover"', topbar)
        self.assertIn("previousFocusRef", topbar)
        self.assertIn("ArrowDown", topbar)
        self.assertIn("ArrowUp", topbar)
        self.assertIn("Escape", topbar)

    def test_return_to_latest_segments_restores_follow_mode(self):
        app_src = (ROOT / "frontend/src/App.tsx").read_text()
        self.assertIn("onReturnToLatestSegments", app_src)
        self.assertIn("setFollowLatest(true)", app_src)
