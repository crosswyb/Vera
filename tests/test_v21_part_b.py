"""V2.1 Part B regressions: single rule owner and explicit authorization_generation checks."""

import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from live.speech_workbench import SpeechWorkbench
from live.workbench import Workbench
from live_api import create_app


class V21PartBRegressionTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        with patch.dict(os.environ, {}, clear=True):
            self.app = create_app(self.root / "state.sqlite3", {
                "TESTING": True,
                "WORKBENCH_ROOT": self.root / "meetings",
                "WORKBENCH_CAPABILITIES": {"audio_enabled": True},
                "WORKBENCH_SPEECH_TOKEN": "fixture-speech-token",
                "WORKBENCH_SETTINGS_PATH": self.root / "providers.json",
            })
        self.wb = self.app.extensions["workbench"]

    def test_duplicate_restricted_segment_rules_removed(self):
        self.assertNotIn("_has_unapproved_local_only_segments", vars(SpeechWorkbench))
        self.assertNotIn("_is_local_only_restricted_segment", vars(SpeechWorkbench))
        self.assertIn("_has_unapproved_local_only_segments", vars(Workbench))
        self.assertIn("_is_local_only_restricted_segment", vars(Workbench))
        self.assertFalse(hasattr(SpeechWorkbench, "_has_unapproved_local_only_segments"))
        self.assertFalse(hasattr(SpeechWorkbench, "_is_local_only_restricted_segment"))

    def test_authorization_generation_matrix(self):
        base = {"id": "m1", "data_scope": "real", "permissions": {"model": True, "search": True}}
        cases = [
            ("both_missing_compat", {}, {}, True),
            ("zero_matches_missing", {"authorization_generation": 0}, {}, True),
            ("explicit_zero_match", {"authorization_generation": 0}, {"authorization_generation": 0}, True),
            ("positive_match", {"authorization_generation": 3}, {"authorization_generation": 3}, True),
            ("mismatch", {"authorization_generation": 2}, {"authorization_generation": 3}, False),
            ("none_live", {"authorization_generation": None}, {}, False),
            ("none_claimed", {}, {"authorization_generation": None}, False),
            ("both_none", {"authorization_generation": None}, {"authorization_generation": None}, False),
            ("bool_rejected", {"authorization_generation": True}, {"authorization_generation": 1}, False),
            ("negative_rejected", {"authorization_generation": -1}, {"authorization_generation": -1}, False),
            ("string_rejected", {"authorization_generation": "2"}, {"authorization_generation": "2"}, False),
            ("float_rejected", {"authorization_generation": 1.0}, {"authorization_generation": 1.0}, False),
        ]
        for label, extra_live, extra_claimed, expected in cases:
            with self.subTest(case=label):
                live_m = {**base, **extra_live}
                claimed_m = {**base, **extra_claimed}
                self.assertIs(
                    self.wb._local_only_allows_external_grant(live_m, claimed_m),
                    expected,
                )
                # Both entrypoints must short-circuit BEFORE reading recipient cache or DB.
                if not expected:
                    cache = {}
                    self.assertFalse(self.wb.meeting_model_allowed(None, live_m, claimed_m, _recipient_cache=cache))
                    self.assertFalse(self.wb.meeting_search_allowed(None, live_m, claimed_m, _recipient_cache=cache))
                    self.assertEqual(cache, {})

    def test_restricted_segment_open_range_and_resume_fence(self):
        meeting = {
            "local_only": {
                "active": False,
                "has_resumed_from_local_only": True,
                "text_model_resume_gen": 2,
                "restricted_seq_ranges": [[10, None]],
                "text_model_sendable_segment_ids": ["allowed-seg"],
            }
        }
        # Open range blocks seq >= 10 even if resume_gen matches.
        self.assertTrue(
            Workbench._is_local_only_restricted_segment(
                meeting,
                {"event_seq": 12, "created_after_resume": True, "resume_gen": 2, "allowed_for_text_model": True},
            )
        )
        # Missing source/id under resumed local_only defaults fail-closed.
        self.assertTrue(Workbench._is_local_only_restricted_segment(meeting, {"event_seq": 2}))
        # Explicitly allowed post-resume segment below open range passes.
        self.assertFalse(
            Workbench._is_local_only_restricted_segment(
                meeting,
                {"id": "allowed-seg", "event_seq": 2},
            )
        )
        # Old resume_gen=1 segment cannot pass gen=2.
        self.assertTrue(
            Workbench._is_local_only_restricted_segment(
                meeting,
                {"id": "old-gen", "event_seq": 3, "created_after_resume": True, "resume_gen": 1, "allowed_for_text_model": True},
            )
        )

    def test_business_memory_guard_holds_for_standalone_speech_workbench(self):
        from live.business_memory import BusinessMemory

        stub_speech_wb = SpeechWorkbench.__new__(SpeechWorkbench)
        mem = object.__new__(BusinessMemory)
        mem.wb = stub_speech_wb
        pending_m = {"state": "ended", "local_only": {"state": "pending_verification"}}
        self.assertFalse(SpeechWorkbench._is_meeting_local_only_active(pending_m))
        self.assertTrue(Workbench._is_meeting_local_only_active(pending_m))
        self.assertTrue(mem._meeting_local_only_blocked(pending_m))


if __name__ == "__main__":
    unittest.main()
