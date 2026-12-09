"""Detection recovery UI retry, dismiss, and question-linking checks."""

from pathlib import Path
import unittest


ROOT = Path(__file__).resolve().parents[1]


class DetectionReviewUITest(unittest.TestCase):
    def test_detection_recovery_controls_wire_retry_dismiss_and_links(self):
        view = (ROOT / "frontend/src/components/meeting/MeetingView.tsx").read_text()
        app_src = (ROOT / "frontend/src/App.tsx").read_text()
        self.assertIn("detection_tasks", view)
        self.assertIn("查看相关问题", view)
        self.assertIn("定位转写", view)
        self.assertIn("handleDetectionAction(task.id, 'retry')", view)
        self.assertIn("handleDetectionAction(task.id, 'dismiss')", view)
        self.assertIn("/detection-tasks/", app_src)
