"""Public/native synthetic route regressions for the mounted authority fence.

No actual microphone, speaker, provisioned profile, keychain, network or release.
"""
from contextlib import closing
from pathlib import Path
import sqlite3
import time
import unittest

from live.speaker_restore_fence import speaker_state_current
from tests import test_speaker_profiles as profile_fixture


class SpeakerAuthorityAppTest(unittest.TestCase):
    def setUp(self):
        self.profile = profile_fixture.SpeakerProfilesTest(
            "test_native_receipt_must_follow_prepare_in_this_boot_and_not_generic_audio_token")
        self.addCleanup(self.profile.doCleanups)
        self.profile.setUp()
        self.qa = self.profile.qa
        self.wb = self.qa.wb

    def evidence(self, action, data, *, base=None, status=200):
        return self.qa.call((base or self.qa.base) + "/speaker-evidence/" + action, data, status=status)

    def link(self, ref, *, profile=None, person=None, version=0, label_version=1):
        change = {"reference": ref, "confirmed": True, "expected_link_version": version,
                  "expected_attribution_version": label_version, "expected_authorization_version": 1}
        if person:
            change["person_id"] = person
        else:
            change["create_person"] = True
            if profile:
                change["profile_id"] = profile
        return self.evidence("link", change)

    def test_user_rename_retains_approved_samples_but_change_of_person_and_unlink_fence_late_receipts(self):
        refs, _, _ = self.qa._archived_named_fixture()
        first = self.profile.enroll(self.profile.entry(refs[0], selected=True))["results"][0]
        self.profile.finish(first)
        pid = first["profile_id"]
        second = self.profile.enroll(self.profile.entry(refs[1], selected=True, profile_id=pid,
                                                        expected_profile_version=1))["results"][0]
        pending = self.profile.advance(second)
        self.profile.receipt(second, pending, "prepared")
        person = self.link(refs[0], profile=pid)["person_id"]
        peer = self.link(refs[1], person=person)["person_id"]
        self.assertEqual(person, peer)
        self.qa.apply(self.qa.preview(refs[:1], label="同一人的新显示称呼"), "fence-display-rename-001")
        self.assertEqual(self.profile.lookup(first)["state"], "active")
        self.assertEqual(self.profile.lookup(second)["state"], "prepared")
        self.link(refs[0], label_version=2, version=1)
        self.assertEqual(self.profile.lookup(first)["state"], "cleanup_pending")
        self.assertEqual(self.profile.lookup(second)["state"], "prepared")
        self.evidence("unlink", {"segment_id": refs[1]["segment_id"], "expected_link_version": 1, "confirmed": True})
        self.assertEqual(self.profile.lookup(second)["state"], "cleanup_pending")
        self.profile.receipt(second, pending, "activated", status=409)

    def test_ordinary_db_backups_cannot_resurrect_profiles_history_or_managed_reading_after_withdrawal(self):
        refs, named_route, _ = self.qa._archived_named_fixture()
        earlier, earlier_base = self.qa.mid, self.qa.base
        p = self.profile.enroll(self.profile.entry(refs[0], selected=True))["results"][0]
        self.profile.finish(p)
        person = self.link(refs[0], profile=p["profile_id"])["person_id"]
        named = self.qa.call(named_route, {"expected_authorization_version": 1})
        self.assertEqual(named["state"], "ready")
        permission = {"person_id": person, "expected_version": 0, "enabled": True,
                      "expires_at": int(time.time()) + 600, "confirmed": True,
                      "refs": [{**refs[0], "expected_attribution_version": 1, "expected_link_version": 1,
                                "expected_authorization_version": 1}]}
        self.evidence("history-permission", permission, base=earlier_base)
        self.profile.fresh()
        current = {"person_id": person, "history_meeting_ids": [earlier]}
        self.assertEqual(self.evidence("lookup", current)["state"], "confirmed_quotes")
        self.wb.boot_id += "test-clean-restart-lease"
        self.assertEqual(self.evidence("lookup", current)["state"], "confirmed_quotes")
        path = Path(self.wb.store.path)
        with closing(sqlite3.connect(path)) as original, closing(sqlite3.connect(path.parent / "pre-withdraw.sqlite3")) as copy:
            original.backup(copy)
        self.evidence("history-permission", {**permission, "enabled": False, "refs": [], "expires_at": 0,
                                             "expected_version": 1}, base=earlier_base)
        self.qa.call(self.profile.api + "/" + p["profile_id"] + "/control",
                     {"expected_profile_version": 1, "action": "forget_voice"})
        self.qa.call(earlier_base + "/speaker-attribution/permissions", {"expected_version": 1, "enabled": False})
        self.assertEqual(self.evidence("lookup", current)["state"], "no_evidence")
        self.wb.store.close()  # real SQLite restore, no test override in the route
        with closing(sqlite3.connect(path.parent / "pre-withdraw.sqlite3")) as copy, closing(sqlite3.connect(path)) as current_db:
            copy.backup(current_db)
        with self.wb.store.read_transaction() as db:
            self.assertFalse(speaker_state_current(self.wb.store, db))
        for route in (self.profile.api, named_route, self.qa.base + "/speaker-attribution/profile-use"):
            self.qa.call(route, status=404)
        self.evidence("lookup", current, status=404)
        self.qa.call(self.qa.base + "/snapshot")  # ordinary UI remains accessible
