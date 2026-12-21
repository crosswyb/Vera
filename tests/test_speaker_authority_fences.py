"""Normal local backup/restore and authorized identity-change regressions.

Use only disposable synthetic SQLite records (no actual keys or templates).
"""
from pathlib import Path
import sqlite3
import shutil
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from live.speaker_profiles import PROFILE, SAMPLE, SpeakerProfiles
from live.speaker_restore_fence import (
    install_speaker_restore_fence, require_current_speaker_state, speaker_state_current,
)
from live.speaker_subject_binding import (
    BINDING, bind_enrollment, bind_person, current_voice_binding, invalidate_source, remove_meeting_bindings,
)
from live.store import LiveError, LiveStore


class RestoreFenceTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.folder = Path(tmp.name).resolve()
        self.app_data = self.folder / "app"
        self.authority = self.folder / "trusted-authority"
        self.path = self.app_data / "state" / "synthetic.sqlite3"
        self.store = LiveStore(self.path)
        self.addCleanup(lambda: self.store.close())
        self.fence = install_speaker_restore_fence(self.store, authority_root=self.authority, backup_root=self.app_data)
        self.assertTrue(self.fence.initialized)
        self.anchor = self.authority / self.fence.file_name
        self.data = {"profile_id": "synthetic", "state": "active"}
        self.permissions = {"enabled": True, "purpose": "local_historical_evidence"}
        with self.store.transaction() as db:
            self.store._put(db, PROFILE, "p", self.data)
            self.store._put(db, "wb_speaker_profile_match_scope", "m", self.permissions)
            self.store._put(db, "wb_speaker_evidence_history", "m:p", self.permissions)
            self.store._put(db, "wb_speaker_named_reading", "m:n", {"state": "ready"})
            require_current_speaker_state(self.store, db)

    def backup(self, destination):
        with sqlite3.connect(self.path) as source, sqlite3.connect(destination) as target:
            source.backup(target)

    def restore(self, backup):
        self.store.close()
        with sqlite3.connect(backup) as source, sqlite3.connect(self.path) as target:
            source.backup(target)

    def restart(self):
        self.store.close()
        self.store = LiveStore(self.path)
        self.fence = install_speaker_restore_fence(self.store, authority_root=self.authority, backup_root=self.app_data)

    def check_current(self, expected=True):
        with self.store.read_transaction() as db:
            self.assertEqual(speaker_state_current(self.store, db), expected)
            if not expected:
                with self.assertRaises(LiveError):
                    require_current_speaker_state(self.store, db)

    def test_clean_restart_keeps_current_then_stale_sqlite_copy_is_never_reapproved(self):
        self.restart()
        self.check_current()
        old = self.folder / "old-copy.sqlite3"
        self.backup(old)
        with self.store.transaction() as db:
            self.store._put(db, PROFILE, "p", {"state": "forgotten"})
            self.store._put(db, "wb_speaker_profile_match_scope", "m", {"enabled": False})
            self.store._put(db, "wb_speaker_evidence_history", "m:p", {"enabled": False})
            self.store._put(db, "wb_speaker_named_reading", "m:n", {"state": "retired"})
        latest = self.folder / "latest.sqlite3"
        self.backup(latest)
        self.check_current()
        self.restore(old)
        self.check_current(False)  # same running Store instance, next connection
        self.restart()
        self.check_current(False)  # same control record, next app
        with self.store.read_transaction() as db:
            self.assertEqual(self.store._get(db, PROFILE, "p")["state"], "active")
            self.assertEqual(self.store._get(db, "wb_speaker_named_reading", "m:n")["state"], "ready")
        # Restoring the current, non-reviving SQLite is allowed with its marker.
        self.restore(latest)
        self.restart()
        self.check_current()
        with self.store.read_transaction() as db:
            self.assertEqual(self.store._get(db, PROFILE, "p")["state"], "forgotten")
            self.assertFalse(self.store._get(db, "wb_speaker_profile_match_scope", "m")["enabled"])

    def test_complete_application_directory_restore_keeps_independent_current_anchor(self):
        self.store.close()
        previous_directory = self.folder / "app-backup"
        shutil.copytree(self.app_data, previous_directory)
        with self.store.transaction() as db:
            self.store._put(db, PROFILE, "p", {"state": "forgotten"})
            self.store._put(db, "wb_speaker_evidence_history", "m:p", {"enabled": False})
        expected = self.anchor.read_bytes()
        self.store.close()
        self.app_data.rename(self.folder / "app-after-revocation")
        shutil.copytree(previous_directory, self.app_data)
        self.restart()
        self.check_current(False)
        self.assertEqual(self.anchor.read_bytes(), expected)
        another_path = self.app_data / "renamed-database.sqlite3"
        self.backup(another_path)
        other = LiveStore(another_path)
        self.addCleanup(other.close)
        install_speaker_restore_fence(other, authority_root=self.authority, backup_root=self.app_data)
        with other.read_transaction() as db:
            self.assertFalse(speaker_state_current(other, db))

    def test_missing_control_root_configuration_or_same_tree_is_not_trusted(self):
        self.assertFalse(install_speaker_restore_fence(self.store).initialized)
        self.check_current(False)
        nested = self.app_data / "nested-authority"
        unsafe = install_speaker_restore_fence(self.store, authority_root=nested, backup_root=self.app_data)
        self.assertFalse(unsafe.initialized)
        self.assertFalse(nested.exists())
        self.check_current(False)

    def test_missing_unreadable_or_older_external_control_never_reinitializes(self):
        old = self.anchor.read_bytes()
        with self.store.transaction() as db:
            self.store._put(db, PROFILE, "p", {"state": "paused"})
        new = self.anchor.read_bytes()
        self.assertNotEqual(old, new)
        for version in (old, b"invalid marker\n"):
            self.anchor.write_bytes(version)
            self.restart()
            self.check_current(False)
            self.assertEqual(self.anchor.read_bytes(), version)
        self.anchor.unlink()
        self.restart()
        self.check_current(False)
        self.assertFalse(self.anchor.exists())
        with self.store.transaction() as db:
            self.store._put(db, "ordinary", "transcript", {"state": "saved"})
        self.check_current(False)

    def test_committing_sqlite_late_or_writing_companion_unavailable_fails_closed(self):
        saved_primary = self.folder / "precommit.sqlite3"
        self.backup(saved_primary)
        db = self.store._acquire_conn(write=True)[0]
        try:
            db.execute("BEGIN IMMEDIATE")
            self.fence.begin(db)
            self.store._put(db, PROFILE, "p", {"state": "forgotten"})
            self.fence.seal(db)
            db.execute("ROLLBACK")  # simulate stop between journal fsync and primary commit
        finally:
            self.fence.end(db)
            db.close()
        self.restart()
        self.check_current(False)
        with self.store.read_transaction() as db:
            self.assertEqual(self.store._get(db, PROFILE, "p")["state"], "active")
        # A separate fresh authority confirms a local disk failure never
        # returns success for a private data permission.
        other = LiveStore(self.app_data / "other.sqlite3")
        self.addCleanup(other.close)
        fence = install_speaker_restore_fence(other, authority_root=self.authority, backup_root=self.app_data)
        with patch.object(fence, "_write", side_effect=OSError("simulated local disk failure")):
            with self.assertRaises(LiveError):
                with other.transaction() as db:
                    other._put(db, PROFILE, "rejected", {"state": "active"})
        with other.read_transaction() as db:
            self.assertTrue(speaker_state_current(other, db))
            self.assertEqual(other._all(db, PROFILE), [])

    def test_prestore_schema_and_unsupported_legacy_authority_are_not_blessed(self):
        empty = self.folder / "a.sqlite3"
        old = LiveStore(empty)
        old.close()
        self.restore(empty)
        self.restart()
        self.assertFalse(self.fence.initialized)
        self.check_current(False)
        legacy = LiveStore(self.app_data / "legacy.sqlite3")
        self.addCleanup(legacy.close)
        with legacy.transaction() as db:
            legacy._put(db, PROFILE, "does-not-have-independent-authority", self.data)
        self.assertFalse(install_speaker_restore_fence(
            legacy, authority_root=self.authority, backup_root=self.app_data).initialized)
        with legacy.read_transaction() as db:
            self.assertFalse(speaker_state_current(legacy, db))

    def test_linked_source_update_advances_fence_but_ordinary_writes_continue_if_authority_lost(self):
        segment = {"text": "合成内容旧版", "revision": 1, "type": "transcript.final"}
        key = "m:source"
        with self.store.transaction() as db:
            self.store._put(db, "wb_segment", key, segment)
            self.store._put(db, BINDING, key, {"project_id": "synthetic"})
        marker = self.anchor.read_bytes()
        with self.store.transaction() as db:
            self.store._put(db, "wb_segment", key, {**segment, "revision": 2})
        self.assertNotEqual(self.anchor.read_bytes(), marker)
        self.check_current()
        with patch.object(self.fence, "_write", side_effect=OSError("commit marker could not be written")):
            with self.assertRaises(LiveError):
                with self.store.transaction() as db:
                    self.store._put(db, "wb_segment", key, {**segment, "revision": 3})
        with self.store.read_transaction() as db:
            self.assertEqual(self.store._get(db, "wb_segment", key)["revision"], 2)
        self.anchor.unlink()
        with self.store.transaction() as db:
            self.store._put(db, "wb_segment", key, {**segment, "revision": 3})
        self.check_current(False)
        with self.store.read_transaction() as db:
            self.assertEqual(self.store._get(db, "wb_segment", key)["revision"], 3)


class SubjectBindingTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.store = LiveStore(Path(tmp.name) / "synthetic.sqlite3")
        self.addCleanup(self.store.close)
        self.wb = SimpleNamespace(store=self.store)
        self.wb.speaker_profiles = SpeakerProfiles(SimpleNamespace(wb=self.wb))
        self.owner = {"project_id": "p", "id": "owner"}
        with self.store.transaction() as db:
            for pid in ("profile-a", "profile-b"):
                self.store._put(db, PROFILE, pid, {"owner_id": "owner", "project_id": "p", "state": "available",
                                                  "version": 1, "inventory_version": 1})

    def _add_sample(self, db, segment, state, *, mid="m", profile="profile-a"):
        subject = bind_enrollment(db, self.wb, self.owner, mid, segment, profile)
        self.store._put(db, SAMPLE, mid + ":" + segment, {"state": state, "version": 1, "profile_id": profile,
             "meeting_id": mid, "project_id": "p", "owner_id": "owner", "lease": {"boot": "old"},
             "source": {"segment_id": segment, "subject_generation": subject}})
        return subject

    def test_same_profile_explicit_person_keeps_generation_other_person_freezes_only_affected(self):
        with self.store.transaction() as db:
            original = self._add_sample(db, "a", "active")
            reference = self._add_sample(db, "b", "prepared")
            outside = self._add_sample(db, "c", "waiting_vault", mid="other")
            # Existing display label may change without any identity mutation.
            self.store._put(db, "wb_speaker_local_label", "m:a", {"display_name": "同样的称呼"})
            linked = bind_person(db, self.wb, self.owner, "m", "a", "person-a", "profile-a")
            self.assertEqual(original, linked)
            self.assertEqual(self.store._get(db, SAMPLE, "m:a")["state"], "active")
            self.assertEqual(current_voice_binding(db, self.owner, "m", "a", "profile-a"), original)
            # Even though the visible label and all audio are unchanged, the
            # explicit person and approved voice scope are now different.
            self.assertNotEqual(original, bind_person(db, self.wb, self.owner, "m", "a", "person-b", "profile-b"))
            self.assertIsNone(current_voice_binding(db, self.owner, "m", "a", "profile-a"))
            prior = self.store._get(db, SAMPLE, "m:a")
            self.assertEqual((prior["state"], prior["version"]), ("cleanup_pending", 2))
            self.assertNotIn("lease", prior)
            self.assertEqual(self.store._get(db, SAMPLE, "m:b")["state"], "prepared")
            self.assertEqual(current_voice_binding(db, self.owner, "m", "b", "profile-a"), reference)
            self.assertEqual(current_voice_binding(db, self.owner, "other", "c", "profile-a"), outside)

    def test_remove_association_invalidates_waiting_prepared_and_ready_even_on_label_reuse(self):
        with self.store.transaction() as db:
            for index, state in enumerate(("waiting_vault", "prepared", "active")):
                segment = str(index)
                original = self._add_sample(db, segment, state)
                invalidate_source(db, self.wb, "p", "m", segment)
                invalidate_source(db, self.wb, "p", "m", segment)   # idempotent late cleanup
                self.assertIsNone(current_voice_binding(db, self.owner, "m", segment, "profile-a"))
                sample = self.store._get(db, SAMPLE, "m:" + segment)
                self.assertEqual((sample["state"], sample["version"]), ("cleanup_pending", 2))
                self.assertNotIn("lease", sample)
                self.assertNotEqual(original, bind_enrollment(db, self.wb, self.owner, "m", segment, "profile-a"))
            self._add_sample(db, "remains", "active", mid="other")
            self.wb.speaker_profiles.delete_meeting(db, "m", "p")
            remove_meeting_bindings(db, "p", "m")
            self.assertIsNone(current_voice_binding(db, self.owner, "m", "1", "profile-a"))
            self.assertEqual(self.store._get(db, SAMPLE, "other:remains")["state"], "active")

    def test_explicit_enrollment_of_linked_person_without_profile_has_one_owner(self):
        with self.store.transaction() as db:
            self.store._put(db, "wb_speaker_evidence_person", "owner-chosen-person",
                {"owner_id": "owner", "project_id": "p", "state": "active", "profile_id": None, "version": 1})
            bind_person(db, self.wb, self.owner, "m", "one", "owner-chosen-person", None)
            accepted = bind_enrollment(db, self.wb, self.owner, "m", "one", "profile-a")
            self.assertEqual(current_voice_binding(db, self.owner, "m", "one", "profile-a"), accepted)
            person = self.store._get(db, "wb_speaker_evidence_person", "owner-chosen-person")
            self.assertEqual((person["profile_id"], person["version"]), ("profile-a", 2))
            with self.assertRaises(LiveError):
                bind_enrollment(db, self.wb, {"id": "not-owner", "project_id": "p"}, "m", "one", "profile-a")
