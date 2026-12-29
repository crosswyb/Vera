"""Local workspace readiness must not mutate meetings, permissions or service settings."""

import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from live.workbench_contracts import NewMeeting, RecordingStart
from live_api import create_app


URL = "/live/v2/readiness"
PROGRESS = {"version": 1, "step": "speech", "mode": "both", "deferred": True, "seen_example": True}


class ReadinessTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name).resolve()
        self.root = self.base / "output"
        self.settings = self.base / "providers.json"
        self.open_app()
        members = self.wb.store.seed(fixture=True)["members"]
        self.owner = self.wb.store.authenticate(members[0]["token"])
        self.agent = self.wb.store.authenticate(members[-1]["token"])
        self.headers = {"Authorization": "Bearer " + members[0]["token"]}
        self.other = {"Authorization": "Bearer " + members[1]["token"]}

    def open_app(self, **env):
        with patch.dict(os.environ, env, clear=True):
            app = create_app(self.base / "test.sqlite3", {
                "TESTING": True, "WORKBENCH_ROOT": self.root, "WORKBENCH_SETTINGS_PATH": self.settings,
            })
        self.client = app.test_client()
        self.wb = app.extensions["workbench"]

    def check(self):
        response = self.client.get(URL, headers=self.headers)
        self.assertEqual(response.status_code, 200, response.json)
        return response.json

    def probe(self, root=None):
        return self.client.post(URL + "/storage", headers=self.headers, json={"output_root": str(root or self.root)})

    def test_local_owner_required_and_progress_is_strict_and_scoped(self):
        for verb, suffix, payload in (("get", "", None), ("put", "/progress", PROGRESS),
                                      ("post", "/storage", {"output_root": str(self.root)})):
            send = getattr(self.client, verb)
            self.assertEqual(send(URL + suffix, headers=self.other, json=payload).status_code, 403)
            self.assertEqual(send(URL + suffix, headers=self.headers, json=payload,
                                  environ_overrides={"REMOTE_ADDR": "192.0.2.10"}).status_code, 403)
        for invalid in ({"version": True}, {"version": 2}, {"step": "finished"}, {"mode": "other"},
                        {"seen_example": "true"}, {"deferred": 1}, {"file": "private"}, {"approved": True}):
            response = self.client.put(URL + "/progress", headers=self.headers, json=PROGRESS | invalid)
            self.assertEqual(response.status_code, 400, invalid)
        self.assertEqual(self.check()["progress"]["step"], "welcome")
        saved = self.client.put(URL + "/progress", headers=self.headers, json=PROGRESS)
        self.assertEqual(saved.json, {"progress": PROGRESS})
        self.open_app()
        self.assertEqual(self.check()["progress"], PROGRESS)
        credentials = self.wb.store.seed(synthetic=True)["members"]
        self.headers = {"Authorization": "Bearer " + credentials[0]["token"]}
        self.assertEqual(self.check()["progress"]["step"], "welcome")
        self.assertFalse(self.settings.exists())

    def test_read_only_discovery_and_old_workspaces(self):
        with self.wb.store.read_transaction(fenced=True) as db:
            old = db.execute("SELECT * FROM records ORDER BY kind, id").fetchall()
        with patch("os.fsync", side_effect=AssertionError("silent write")):
            info = self.check()
        self.assertTrue(info["new_workspace"])
        self.assertEqual(info["memory_status"], "disabled")
        self.assertEqual(info["storage_status"], "unchecked")
        self.assertEqual(info["output_root"], str(self.root))
        self.assertGreater(info["free_bytes"], 0)
        with self.wb.store.read_transaction(fenced=True) as db:
            self.assertEqual(db.execute("SELECT * FROM records ORDER BY kind, id").fetchall(), old)
        self.wb.create(self.owner, NewMeeting(title="Synthetic history", data_scope="synthetic"))
        self.open_app()
        self.assertFalse(self.check()["new_workspace"])
        self.assertTrue(self.check()["has_history"])
        self.assertNotIn("Synthetic history", str(self.check()))

    def test_existing_services_without_meetings_are_unchanged(self):
        self.settings.write_text(self.wb.provider_settings.current.model_dump_json())
        self.settings.chmod(0o600)
        existing = self.settings.read_bytes()
        self.open_app()
        self.assertTrue(self.check()["has_configuration"])
        self.assertFalse(self.check()["new_workspace"])
        self.client.put(URL + "/progress", headers=self.headers, json=PROGRESS)
        self.assertEqual(self.settings.read_bytes(), existing)

    def test_voice_settings_and_unknown_progress_do_not_leak(self):
        with self.wb.store.transaction() as db:
            self.wb.store._put(db, "wb_voice_local_settings", "default", {"enabled": True, "version": 1})
            self.wb.store._put(db, "wb_first_run_progress", self.owner["project_id"],
                               {**PROGRESS, "version": 2, "unexpected": "synthetic future field"})
        info = self.check()
        self.assertFalse(info["new_workspace"])
        self.assertEqual(info["progress"]["step"], "welcome")
        self.assertNotIn("unexpected", str(info))
        with self.wb.store.read_transaction() as db:
            self.assertEqual(self.wb.store._get(db, "wb_first_run_progress", self.owner["project_id"])["version"], 2)

    def test_probe_only_current_root_no_cached_success_or_redirect(self):
        sentinel = self.root / "untouched.txt"
        sentinel.write_text("synthetic")
        self.assertEqual(self.probe().json["storage_status"], "verified")
        self.assertEqual(self.check()["storage_status"], "unchecked")
        with patch("os.fsync", side_effect=PermissionError):
            self.assertEqual(self.probe().json["storage_status"], "unavailable")
        self.assertEqual(list(self.root.iterdir()), [sentinel])
        self.assertEqual(sentinel.read_text(), "synthetic")
        other = self.base / "other"
        self.assertEqual(self.probe(other).status_code, 409)
        self.assertFalse(other.exists())
        self.root.rename(other)
        self.assertEqual(self.probe().json["storage_status"], "missing")
        self.assertFalse(self.root.exists())
        self.root.symlink_to(other, target_is_directory=True)
        self.assertEqual(self.probe().json["storage_status"], "unavailable")
        self.assertEqual(self.wb.storage(self.owner)["output_root"], str(self.root))

    def test_insufficient_space_failed_readback_and_active_recording(self):
        with patch("os.fstatvfs", return_value=SimpleNamespace(f_bavail=1, f_frsize=4096)):
            self.assertEqual(self.check()["storage_status"], "low")
            self.assertEqual(self.probe().json["storage_status"], "low")
        with patch("live.readiness.os.read", return_value=b""):
            self.assertEqual(self.probe().json["storage_status"], "unavailable")
        self.assertFalse(any(self.root.iterdir()))
        meeting = self.wb.create(self.owner, NewMeeting(title="Synthetic recording", data_scope="synthetic"))
        self.wb.start_recording(self.agent, meeting["id"], RecordingStart(recording_id="e1", sources=["microphone"]))
        self.assertEqual(self.probe().status_code, 409)
        self.assertEqual(self.check()["storage_status"], "unchecked")

    def test_memory_readability_is_not_an_opt_in_or_a_repair(self):
        memory = self.wb.business_memory
        project = self.owner["project_id"]
        memory.edit(self.owner, {"kind": "rule", "subject": "样例设备", "key": "验收",
                                 "text": "合成设备需复核", "aliases": ["Test"]})
        self.assertEqual(self.check()["memory_status"], "disabled")
        with self.wb.store.transaction() as db:
            config = memory._config(db, project)
            self.wb.store._put(db, "wb_business_memory_settings", project, {**config, "enabled": True})
        self.assertEqual(self.check()["memory_status"], "available")
        with self.wb.store.transaction() as db:
            db.execute("DELETE FROM wb_business_memory_terms WHERE project=?", (project,))
        self.assertEqual(self.check()["memory_status"], "unavailable")
        with self.wb.store.read_transaction() as db:
            self.assertIsNone(db.execute("SELECT 1 FROM wb_business_memory_terms").fetchone())
            self.assertTrue(memory._config(db, project)["enabled"])
            self.assertIsNotNone(db.execute("SELECT 1 FROM records WHERE kind='wb_business_memory_entry'").fetchone())
        with self.wb.store.transaction() as db:
            db.execute("DROP INDEX idx_bm_terms_entry")
        self.assertEqual(self.check()["memory_status"], "unavailable")

    def test_changed_storage_invalidates_probe_even_when_old_path_still_exists(self):
        chosen = self.base / "chosen"
        self.wb.set_storage(self.owner, {"output_root": str(chosen)})
        self.assertTrue(self.check()["has_configuration"])
        self.assertEqual(self.probe().status_code, 409)
        self.assertEqual(self.probe(chosen).json["storage_status"], "verified")
        self.assertFalse(any(chosen.iterdir()))

    def test_switches_control_actions_independently(self):
        self.open_app(VERA_FIRST_RUN_ENABLED="0")
        self.assertFalse(self.check()["wizard_enabled"])
        self.assertTrue(self.check()["checks_enabled"])
        self.assertEqual(self.client.put(URL + "/progress", headers=self.headers, json=PROGRESS).status_code, 403)
        self.assertEqual(self.probe().status_code, 200)
        self.open_app(VERA_READINESS_ENABLED="0")
        self.assertFalse(self.check()["checks_enabled"])
        self.assertTrue(self.check()["wizard_enabled"])
        self.assertEqual(self.client.put(URL + "/progress", headers=self.headers, json=PROGRESS).status_code, 200)
        self.open_app(VERA_FIRST_RUN_ENABLED="0", VERA_READINESS_ENABLED="0")
        self.assertEqual(self.probe().status_code, 403)

    def test_saving_meeting_defaults_marks_workspace_configured(self):
        self.assertTrue(self.check()["new_workspace"])
        resp = self.client.put("/live/v2/settings/meeting-defaults", headers=self.headers, json={
            "audio_source": "both", "model": False, "search": False, "auto_search": False, "auto_summary": False,
        })
        self.assertEqual(resp.status_code, 200, resp.json)
        after = self.check()
        self.assertTrue(after["has_configuration"])
        self.assertFalse(after["new_workspace"])
