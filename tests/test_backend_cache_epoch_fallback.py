"""A rolling upgrade may leave in-process writes without their invalidation triggers."""
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

from live.speaker_local import MEETING_KIND, SpeakerLocalService, SpeakerLocalSettingsUpdate
from live.store import LiveStore
from live.transcript_refiner import collect_speech_hotwords
from tests.workbench_search_fixture import offline_workbench
from live.workbench_contracts import NewMeeting


class BackendCacheEpochFallbackTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        self.store = LiveStore(root / "store.sqlite3")
        self.addCleanup(self.store.close)
        self.wb = offline_workbench(self.store, root / "meetings", capabilities={"model_enabled": True})
        self.store.seed(fixture=True)
        self.owner = self.store.authenticate("fixture-owner-0")

    def test_disable_after_legacy_schema_change_is_visible(self):
        memory = self.wb.business_memory
        recipient = "synthetic-recipient"
        memory.configure(self.owner, recipient, True, realtime=True, history=True)
        self.assertTrue(memory.settings(self.owner, recipient)["enabled"])
        with closing(sqlite3.connect(self.store.path)) as old, old:
            old.execute("DROP TRIGGER trg_bm_epoch_meta_upd")
        # External invalidation covers this read. The following local write
        # still has to invalidate it, even though the epoch no longer changes.
        self.assertTrue(memory.settings(self.owner, recipient)["enabled"])
        self.assertFalse(memory.configure(self.owner, recipient, False)["enabled"])
        self.assertFalse(memory.settings(self.owner, recipient)["enabled"])

    def test_disabled_memory_no_longer_supplies_on_device_hotwords_without_trigger(self):
        memory = self.wb.business_memory
        recipient = "synthetic-recipient"
        memory.configure(self.owner, recipient, True, realtime=True, history=True)
        memory.edit(self.owner, {
            "kind": "term", "subject": "SynthVocabulary", "key": "术语", "text": "合成术语",
        })
        # Exercise the local vocabulary path using only the isolated fixture.
        meeting = {"project_id": self.owner["project_id"], "id": "active", "title": "", "data_scope": "real"}

        def vocabulary():
            with self.store.read_transaction() as db:
                return collect_speech_hotwords(self.wb, db, meeting)

        self.assertIn("SynthVocabulary", vocabulary())
        with closing(sqlite3.connect(self.store.path)) as old, old:
            old.execute("DROP TRIGGER trg_bm_epoch_meta_upd")
        # First read observes the external commit, second can populate a cache.
        self.assertIn("SynthVocabulary", vocabulary())
        self.assertIn("SynthVocabulary", vocabulary())
        memory.configure(self.owner, recipient, False)
        self.assertNotIn("SynthVocabulary", vocabulary())

    def test_same_length_segment_update_without_dependency_trigger(self):
        speaker = SpeakerLocalService(self.wb)
        speaker.update_settings(self.owner, SpeakerLocalSettingsUpdate(enabled=True))
        meeting = self.wb.create(self.owner, NewMeeting(title="合成发言", data_scope="synthetic"))
        mid = meeting["id"]
        segment = {
            "id": "s1", "segment_id": "s1", "meeting_id": mid, "type": "transcript.final",
            "event_seq": 1, "revision": 1, "acoustic_revision": 1, "text": "合成内容",
            "source": "microphone", "capture_epoch": "ep1", "audio_start_ms": 0, "audio_end_ms": 3200,
        }
        with self.store.transaction() as db:
            self.store._put(db, "wb_segment", mid + ":s1", segment)
            state = speaker._empty_meeting_state(meeting, self.owner["id"], speaker._settings_in(db))
            state["enabled"] = True
            state["confirmed_segments"]["s1"] = {
                "display_name": "甲", "profile_id": None, "basis": ["ep1", "microphone", 0, 3200],
                "acoustic_revision": 1, "provenance": "manual",
            }
            self.store._put(db, MEETING_KIND, mid, state)

        def current_label():
            return speaker.meeting_view(self.owner, mid)["segments"]["s1"]["state"]

        self.assertEqual(current_label(), "confirmed")
        with closing(sqlite3.connect(self.store.path)) as old, old:
            old.execute("DROP TRIGGER trg_wb_spk_dep_upd_v2")
        self.assertEqual(current_label(), "confirmed")
        with self.store.transaction() as db:
            segment["acoustic_revision"] = 2
            self.store._put(db, "wb_segment", mid + ":s1", segment)
        self.assertEqual(current_label(), "legacy_review")
