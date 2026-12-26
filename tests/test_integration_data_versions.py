"""Regressions where an old SQLite snapshot can outlive a consent change."""

import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from live.business_memory import BusinessMemory
from live.speaker_local import (
    DEFAULT_MODEL_GENERATION, MEETING_KIND, PROFILE_KIND, SAMPLE_KIND,
    NativeVaultHealthReport, SpeakerLocalSettingsUpdate,
)
from live.store import LiveStore
from live.workbench_contracts import NewMeeting


class MemoryVersionTests(unittest.TestCase):
    def test_equal_data_version_on_new_reader_cannot_reuse_forgotten_text(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "memory.sqlite3"
            with closing(LiveStore(path)) as store:
                project = store.seed(fixture=True)["project_id"]
                owner = store.authenticate("fixture-owner-0")
                memory = BusinessMemory(SimpleNamespace(store=store, capabilities={}))
                entry = memory.edit(owner, {"kind": "term", "subject": "合成词", "key": "说明", "text": "合成内容"})
                version = store.sync_external_version()
                with closing(sqlite3.connect(path)) as first:
                    first.execute("BEGIN")
                    counter = first.execute("PRAGMA data_version").fetchone()[0]
                    epoch = memory._hotwords_epoch(first)
                    initial = memory._view(first, project, "recipient", expected_version=version)
                    self.assertEqual(initial["entries"][0]["text"], "合成内容")
                    with patch.object(memory, "_preload_project_validation_caches") as scan:
                        self.assertEqual(memory._view(first, project, "recipient", expected_version=version), initial)
                        scan.assert_not_called()

                # Simulate a legacy writer between version capture and opening
                # the next SQLite snapshot, without advancing the epoch.
                with closing(sqlite3.connect(path)) as writer, writer:
                    writer.execute(
                        """UPDATE records SET data=json_set(data,'$.status','forgotten','$.text','')
                           WHERE kind='wb_business_memory_entry' AND id=?""",
                        (f"{project}:{entry['id']}",),
                    )
                    writer.execute("UPDATE wb_business_memory_epoch SET token=? WHERE id=1", (epoch,))
                with closing(sqlite3.connect(path)) as second:
                    second.execute("BEGIN")
                    self.assertEqual(second.execute("PRAGMA data_version").fetchone()[0], counter)
                    self.assertEqual(memory._hotwords_epoch(second), epoch)
                    self.assertEqual(store.write_version, version)
                    latest = memory._view(second, project, "recipient", expected_version=version)
                    self.assertEqual(latest["entries"][0]["status"], "forgotten")
                    self.assertEqual(latest["entries"][0]["text"], "")


class SpeakerVersionTests(unittest.TestCase):
    def setUp(self):
        from live_api import create_app

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.path = root / "state.sqlite3"
        app = create_app(self.path, {
            "TESTING": True,
            "WORKBENCH_ROOT": root / "meetings",
            "WORKBENCH_SPEAKER_LOCAL_TOKEN": "synthetic-local-audio-fixture",
        })
        self.client = app.test_client()
        self.store = app.extensions["live_store"]
        self.addCleanup(self.store.close)
        wb = app.extensions["workbench"]
        seed = self.store.seed(fixture=True)
        self.owner = self.store.authenticate(seed["members"][0]["token"])
        self.agent = self.store.authenticate(seed["members"][3]["token"])
        self.headers = {"Authorization": f"Bearer {seed['members'][0]['token']}"}
        meeting = wb.create(self.owner, NewMeeting(title="合成分人测试", data_scope="synthetic"))
        self.route = f"/live/v2/meetings/{meeting['id']}/speaker-local"
        self.service = wb.speaker_local
        self.now = 1_800_000_000.0
        self.service.now = lambda: self.now
        self.service.update_settings(self.owner, SpeakerLocalSettingsUpdate(enabled=True))
        with self.store.transaction() as db:
            state = self.service._meeting_state_in(db, meeting, self.owner["id"], self.service._settings_in(db))
            state.update(enabled=True, match_enabled=True,
                         analysis_job={"state": "queued", "queued_expires_at": self.now + 3})
            self.store._put(db, MEETING_KIND, meeting["id"], state)
            meta = {"project_id": self.owner["project_id"], "owner_id": self.owner["id"], "state": "active"}
            self.store._put(db, PROFILE_KIND, "a" * 32, {**meta, "display_name": "合成档案"})
            self.store._put(db, SAMPLE_KIND, "b" * 32, {
                **meta, "profile_id": "a" * 32, "expires_at": self.now + 6,
                "model_generation": DEFAULT_MODEL_GENERATION,
            })

    def get(self, validator=None):
        headers = dict(self.headers)
        if validator:
            headers["If-None-Match"] = validator
        return self.client.get(self.route, headers=headers)

    def test_weak_validator_and_clock_rollback_across_queue_and_sample_expiry(self):
        initial = self.get()
        self.assertEqual(initial.json["active_profile_count"], 1)
        self.assertEqual(initial.json["analysis"]["state"], "queued")
        weak = "W/" + initial.headers["ETag"]
        hit = self.get('"unrelated", ' + weak)
        self.assertEqual(hit.status_code, 304)
        self.assertEqual(hit.headers["ETag"], weak)
        self.now += 6
        expired = self.get(weak)
        self.assertEqual(expired.status_code, 200)
        self.assertEqual(expired.json["analysis"]["state"], "failed")
        self.assertEqual(expired.json["active_profile_count"], 0)
        self.now -= 4
        rewound = self.get(expired.headers["ETag"])
        self.assertEqual(rewound.status_code, 200)
        self.assertEqual(rewound.json, initial.json)

    def test_external_pause_during_projection_does_not_tag_an_old_view(self):
        original = self.service.meeting_view

        def pause_after_snapshot(*args, **kwargs):
            view = original(*args, **kwargs)
            with closing(sqlite3.connect(self.path)) as writer, writer:
                writer.execute("UPDATE records SET data=json_set(data,'$.state','paused') WHERE kind=?", (PROFILE_KIND,))
            return view

        with patch.object(self.service, "meeting_view", side_effect=pause_after_snapshot):
            overlap = self.get()
        self.assertEqual(overlap.json["active_profile_count"], 1)
        self.assertNotIn("ETag", overlap.headers)
        fresh = self.get()
        self.assertEqual(fresh.json["active_profile_count"], 0)
        self.assertEqual(self.get(fresh.headers["ETag"]).status_code, 304)

    def test_vault_health_change_during_projection_does_not_tag_an_old_view(self):
        original = self.service.meeting_view

        def report_after_snapshot(*args, **kwargs):
            view = original(*args, **kwargs)
            self.service.record_vault_health(self.agent, NativeVaultHealthReport(
                vault_cohort_digest="d" * 32, status="key_unavailable",
                unsigned_standard_workspace=False, colliding_profiles=[],
            ))
            return view

        with patch.object(self.service, "meeting_view", side_effect=report_after_snapshot):
            overlap = self.get()
        self.assertEqual(overlap.status_code, 200)
        self.assertNotIn("ETag", overlap.headers)
        fresh = self.get()
        self.assertEqual(self.get(fresh.headers["ETag"]).status_code, 304)
