"""Regression tests for backend file identity, runtime self-healing, and verification tooling."""

import concurrent.futures
import contextlib
import io
import os
import sqlite3
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from live.artifact_writer import ArtifactWriter
from live.failure_diagnostics import RequestOutcomeUnknown
from live.model_budget import ModelBudgetExhausted
from live.provider_settings import ModelService, ProviderSettings, SearchService, Services
from live.workbench_contracts import NewMeeting
from live.workbench_runtime import TextModel, WorkbenchRuntime
from live_api import create_app
from tools import verify_meeting_workbench


class BackendToolingAudit1225Test(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        self.state_dir = self.root / "state"
        self.state_dir.mkdir(mode=0o700)
        self.meetings_dir = self.root / "meetings"
        self.meetings_dir.mkdir(mode=0o700)

    def test_artifact_writer_clean_temporaries_tolerates_st_dev_drift_and_rejects_symlinks(self):
        writer = ArtifactWriter(self.meetings_dir, registry_path=self.state_dir / "temp-reg.sqlite3")
        self.addCleanup(writer.close)
        sub = self.meetings_dir / "20261225-synthetic-meeting"
        sub.mkdir(mode=0o700)

        # Case 1: Path-based cleanup unlinks crashed plaintext temporary across reboot st_dev shift.
        tmp_a = sub / ".zsjh-draft-a.tmp"
        with open(tmp_a, "wb") as handle:
            handle.write(b"synthetic temporary draft a")
            writer._register_temporary(tmp_a, handle.fileno())
        with writer._registry_lock:
            writer._conn().execute("UPDATE temporary_files SET device = device + 3 WHERE path LIKE '%draft-a%'")
        removed = writer.clean_temporaries(sub.name)
        self.assertEqual(removed, 1)
        self.assertFalse(tmp_a.exists())

        # Case 2: Bound directory_fd cleanup also tolerates persisted st_dev shift.
        tmp_b = sub / ".zsjh-draft-b.tmp"
        with open(tmp_b, "wb") as handle:
            handle.write(b"synthetic temporary draft b")
            writer._register_temporary(tmp_b, handle.fileno())
        with writer._registry_lock:
            writer._conn().execute("UPDATE temporary_files SET device = device + 7 WHERE path LIKE '%draft-b%'")
        dir_fd = os.open(sub, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            rel_b = f"{sub.name}/{tmp_b.name}"
            self.assertEqual(writer.clean_temporaries(sub.name, only=rel_b, durable_unlink=True, directory_fd=dir_fd), 1)
        finally:
            os.close(dir_fd)
        self.assertFalse(tmp_b.exists())

        # Case 3: Symlink or inode replacement at temporary path is never unlinked.
        keep_target = self.root / "outside-keep.txt"
        keep_target.write_text("do not delete", encoding="utf-8")
        tmp_sym = sub / ".zsjh-draft-sym.tmp"
        with open(tmp_sym, "wb") as handle:
            handle.write(b"initial")
            writer._register_temporary(tmp_sym, handle.fileno())
        tmp_sym.unlink()
        tmp_sym.symlink_to(keep_target)
        self.assertEqual(writer.clean_temporaries(sub.name), 0)
        self.assertTrue(keep_target.exists())
        self.assertTrue(tmp_sym.is_symlink())
        tmp_sym.unlink()

        tmp_replaced = sub / ".zsjh-draft-replaced.tmp"
        with open(tmp_replaced, "wb") as handle:
            handle.write(b"old")
            writer._register_temporary(tmp_replaced, handle.fileno())
        with writer._registry_lock:
            writer._conn().execute(
                "UPDATE temporary_files SET inode = inode + 99999 WHERE path LIKE '%draft-replaced%'"
            )
        self.assertEqual(writer.clean_temporaries(sub.name), 0)
        self.assertTrue(tmp_replaced.exists())

    def test_speech_workbench_capture_finish_tolerates_st_dev_drift_and_rejects_tampering(self):
        app = create_app(self.state_dir / "state.sqlite3", {
            "TESTING": True,
            "WORKBENCH_ROOT": self.meetings_dir,
            "WORKBENCH_CAPABILITIES": {"audio_enabled": True},
            "WORKBENCH_SPEECH_TOKEN": "synthetic-speech-token",
            "WORKBENCH_SETTINGS_PATH": self.state_dir / "providers.json",
        })
        wb = app.extensions["workbench"]
        self.addCleanup(wb.store.close)
        members = wb.store.seed(fixture=True)["members"]
        owner_hdr = {"Authorization": "Bearer " + members[0]["token"]}
        agent_hdr = {"Authorization": "Bearer " + members[-1]["token"]}
        speech_hdr = {**agent_hdr, "X-ZSJH-Speech-Token": "synthetic-speech-token"}
        client = app.test_client()

        def setup_sealed_epoch(mutate_identity):
            created = client.post(
                "/live/v2/meetings",
                headers=owner_hdr,
                json={"title": "合成录音收尾", "input_kind": "live", "data_scope": "synthetic", "permissions": {}},
            )
            self.assertEqual(created.status_code, 201)
            mid = created.get_json()["id"]
            reg = client.post(
                f"/internal/live/v2/meetings/{mid}/recordings",
                headers=speech_hdr,
                json={
                    "recording_id": "ep1",
                    "sources": ["microphone"],
                    "provider": "apple_local",
                    "settings_revision": wb.provider_settings.current.revision,
                },
            )
            self.assertEqual(reg.status_code, 200)
            snap = client.get(f"/live/v2/meetings/{mid}/snapshot", headers=owner_hdr).get_json()["meeting"]
            audio_path = self.meetings_dir / snap["recordings"][0]["path"]
            audio_path.write_bytes(b"synthetic sealed caf container")
            client.post(
                f"/internal/live/v2/meetings/{mid}/audio-events",
                headers=agent_hdr,
                json={
                    "meeting_id": mid,
                    "capture_epoch": "ep1",
                    "source": "microphone",
                    "stream_id": "mic-ep1",
                    "seq": 1,
                    "type": "audio.recording",
                    "state": "saved",
                    "frames_received": 16000,
                    "audio_end_ms": 1000,
                    "occurred_at": "2026-12-25T10:00:00Z",
                },
            )
            with wb.store.transaction() as db:
                m = wb.store._get(db, "wb_meeting", mid)
                mutate_identity(m["recordings"][0]["closed_identity"])
                wb._save(db, m)
            finish = client.post(
                f"/live/v2/meetings/{mid}/capture/finish",
                headers=speech_hdr,
                json={"capture_epoch": "ep1", "saved": True},
            )
            self.assertEqual(finish.status_code, 200)
            return finish.get_json()["state"]

        # Reboot APFS st_dev shift stays complete.
        self.assertEqual(setup_sealed_epoch(lambda cid: cid.__setitem__(0, cid[0] ^ 3)), "complete")
        # Inode change fails closed.
        self.assertEqual(setup_sealed_epoch(lambda cid: cid.__setitem__(1, cid[1] + 1)), "failed")

    def test_runtime_model_budget_binds_to_state_dir_and_loop_survives_unexpected_errors(self):
        settings_path = self.state_dir / "providers.json"
        ps = ProviderSettings(settings_path)
        candidate = Services(
            revision=1,
            model=ModelService(provider="deepseek", base_url="https://api.deepseek.com", name="deepseek-chat", api_key="sk-synthetic-test-key-123456"),
            search=SearchService(provider="deepseek", base_url="https://api.deepseek.com", enabled=True, use_model_key=True),
        )
        ps.commit(candidate)

        old_cwd = Path.cwd()
        isolated_cwd = self.root / "unrelated_cwd"
        isolated_cwd.mkdir()
        os.chdir(isolated_cwd)
        self.addCleanup(lambda: os.chdir(old_cwd))

        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("ZSJH_LIVE_MODEL_USAGE_DB", None)
            os.environ.pop("ZSJH_WB_SEARCH_USAGE_DB", None)
            app = create_app(self.state_dir / "state.sqlite3", {
                "TESTING": True,
                "WORKBENCH_ROOT": self.meetings_dir,
                "WORKBENCH_SETTINGS_PATH": settings_path,
            })
            wb = app.extensions["workbench"]
            self.addCleanup(wb.store.close)
            wb.provider_settings = ps
            runtime = WorkbenchRuntime.configured(wb)
            self.addCleanup(runtime.close)

            self.assertEqual(runtime.model.budget.path.resolve(), (self.state_dir / "model-usage.sqlite3").resolve())
            self.assertEqual(runtime.researcher.search.budget.path.resolve(), (self.state_dir / "search-usage.sqlite3").resolve())
            self.assertFalse((isolated_cwd / ".zsjh").exists())

            # Unbound / mock-receiver prepare_configuration calls remain supported.
            with patch("live.workbench_runtime.ModelBudget"):
                unbound_model, _ = WorkbenchRuntime.prepare_configuration(None, candidate)
                unbound_model.close()
                mock_model, _ = WorkbenchRuntime.prepare_configuration(MagicMock(), candidate)
                mock_model.close()

            # Runtime _run() loop survives unexpected KeyError and recovers automatically.
            calls = {"n": 0}
            recovered = threading.Event()

            def flaky_tick():
                calls["n"] += 1
                if calls["n"] == 1:
                    raise KeyError("synthetic malformed record key")
                recovered.set()
                return False

            runtime.error_backoff_seconds = 0.02
            with patch.object(runtime, "tick", side_effect=flaky_tick):
                runtime.thread = threading.Thread(target=runtime._run, daemon=True, name="wb-runtime-test")
                runtime.thread.start()
                self.assertTrue(recovered.wait(timeout=3.0))
                deadline = time.monotonic() + 2.0
                while time.monotonic() < deadline and runtime.health()["status"] != "ok":
                    time.sleep(0.02)
                self.assertTrue(runtime.thread.is_alive())
                self.assertEqual(runtime.health()["status"], "ok")
                runtime.stop_event.set()
                runtime.wake_event.set()
                runtime.thread.join(timeout=2)

    def test_runtime_reaps_unhandled_audio_job_failures_and_scene_gate_propagates_unknown_or_budget(self):
        app = create_app(self.state_dir / "state.sqlite3", {
            "TESTING": True,
            "WORKBENCH_ROOT": self.meetings_dir,
            "WORKBENCH_SETTINGS_PATH": self.state_dir / "providers.json",
        })
        wb = app.extensions["workbench"]
        self.addCleanup(wb.store.close)
        members = wb.store.seed(fixture=True)["members"]
        owner = wb.store.authenticate(members[0]["token"])
        agent = wb.store.authenticate(members[-1]["token"])

        mid = wb.create(owner, NewMeeting(title="合成归档异常收割", data_scope="synthetic"))["id"]
        with wb.store.transaction() as db:
            m = wb.store._get(db, "wb_meeting", mid)
            m["state"] = "ended"
            m["ended_at"] = time.time()
            m["recordings"] = [{
                "id": "r1",
                "source": "microphone",
                "state": "saved",
                "archive_state": "converting",
                "path": f"{m['directory']}/01-原始音频-microphone-ep1.caf",
            }]
            m["merged_audio"] = {"state": "merging"}
            wb._save(db, m)

        runtime = WorkbenchRuntime(wb)
        self.addCleanup(runtime.close)

        with patch.object(wb, "archive_recording", side_effect=RuntimeError("synthetic unexpected encoder crash")):
            runtime.tick()
            if runtime.audio_job is not None:
                concurrent.futures.wait([runtime.audio_job], timeout=2)
            # Simulate one transient SQLite lock error during reaping, then clean recovery on next tick.
            orig_fail = runtime._fail_unhandled_audio_archive
            attempts = {"count": 0}

            def locked_once(m_id, r_id):
                attempts["count"] += 1
                if attempts["count"] == 1:
                    raise sqlite3.OperationalError("database is locked")
                return orig_fail(m_id, r_id)

            with patch.object(runtime, "_fail_unhandled_audio_archive", side_effect=locked_once):
                with self.assertRaises(sqlite3.OperationalError):
                    runtime.tick()
                self.assertEqual(runtime.health()["pending_local_outcomes"], 1)
                runtime.tick()
                self.assertEqual(runtime.health()["pending_local_outcomes"], 0)

        with wb.store.read_transaction() as db:
            m_after = wb.store._get(db, "wb_meeting", mid)
            self.assertEqual(m_after["recordings"][0]["archive_state"], "failed")
            self.assertEqual(m_after["recordings"][0]["archive_error_code"], "internal_error")

        # Realtime _coordinate scene_gate must NOT swallow RequestOutcomeUnknown or ModelBudgetExhausted.
        for exc_cls, expected_code, expected_unknown in (
            (RequestOutcomeUnknown, "outcome_unknown", True),
            (ModelBudgetExhausted, "budget_exhausted", False),
        ):
            fake_model = MagicMock(spec=TextModel)
            fake_model.config = wb.provider_settings.current.model
            fake_model.from_settings = False
            fake_model.scene_gate.side_effect = exc_cls("synthetic gate failure")
            work = {
                "meeting": {"id": mid, "mode": "live", "data_scope": "synthetic", "coordinator_cursor": 0, "rolling_state": {}},
                "segments": [{"id": "s1", "revision": 1, "event_seq": 1, "text": "查一下合成规范条文。"}],
                "questions": [],
                "cursor": 1,
                "lane": "realtime",
                "needs_scene_gate": True,
            }
            with (
                patch.object(wb, "validate_coordinator_request"),
                patch.object(wb, "coordinator_failed") as failed_mock,
            ):
                runtime._coordinate(agent, work, model=fake_model)
            fake_model.scene_gate.assert_called_once()
            fake_model.decisions.assert_not_called()
            failed_mock.assert_called_once()
            self.assertEqual(failed_mock.call_args.args[2], expected_unknown)
            self.assertEqual(failed_mock.call_args.kwargs["code"], expected_code)

    def test_internal_analyze_complete_allows_up_to_10_mib_and_verify_script_isolates_and_scans_chunks(self):
        app = create_app(self.state_dir / "state.sqlite3", {
            "TESTING": True,
            "WORKBENCH_ROOT": self.meetings_dir,
            "WORKBENCH_SPEAKER_LOCAL_TOKEN": "synthetic-speaker-local-token",
            "WORKBENCH_SETTINGS_PATH": self.state_dir / "providers.json",
        })
        self.addCleanup(app.extensions["workbench"].store.close)
        job_id = "a" * 32
        with app.test_request_context(
            f"/internal/live/v2/speaker-local/analyze/{job_id}/complete",
            method="POST",
            content_type="application/json",
            data=b"{}",
        ):
            try:
                app.preprocess_request()
            except Exception:
                pass
            from flask import request
            self.assertEqual(request.max_content_length, 10 * 1024 * 1024)

        # Verify tools/verify_meeting_workbench.py scans chunks/*.js and auto-injects isolated temp env.
        fake_root = self.root / "fake_repo"
        (fake_root / "static/app/chunks").mkdir(parents=True)
        (fake_root / "tests").mkdir(parents=True)
        (fake_root / "static/app/workbench.js").write_text("const a = 1;\n", encoding="utf-8")
        (fake_root / "static/app/chunks/lazy-panel.js").write_text("export const b = 2;\n", encoding="utf-8")
        out_dir = self.root / "verify_out"

        captured_envs = []

        def fake_run(cmd, **kwargs):
            captured_envs.append((cmd, dict(kwargs.get("env") or {})))
            res = MagicMock()
            res.returncode = 0
            res.stdout = ""
            res.stderr = ""
            return res

        fake_suite_result = MagicMock()
        fake_suite_result.wasSuccessful.return_value = True
        fake_suite_result.testsRun = 1
        fake_suite_result.failures = []
        fake_suite_result.errors = []
        fake_suite_result.skipped = []

        with (
            patch.object(verify_meeting_workbench, "ROOT", fake_root),
            patch.object(verify_meeting_workbench.subprocess, "run", side_effect=fake_run),
            patch.object(verify_meeting_workbench.unittest.defaultTestLoader, "discover", return_value=unittest.TestSuite()),
            patch.object(verify_meeting_workbench.unittest.TextTestRunner, "run", return_value=fake_suite_result),
            patch.dict(os.environ, {}, clear=False),
            patch("sys.argv", ["verify_meeting_workbench.py", "--output", str(out_dir)]),
            contextlib.redirect_stdout(io.StringIO()),
        ):
            os.environ.pop("VERA_WORKBENCH_STATE_DIR", None)
            os.environ.pop("ZSJH_WORKBENCH_STATE_DIR", None)
            os.environ.pop("VERA_WORKBENCH_OUTPUT_ROOT", None)
            os.environ.pop("ZSJH_WORKBENCH_OUTPUT_ROOT", None)
            rc = verify_meeting_workbench.main()
            self.assertEqual(rc, 0)
            self.assertIsNone(os.environ.get("VERA_WORKBENCH_STATE_DIR"))
            self.assertIsNone(os.environ.get("VERA_WORKBENCH_OUTPUT_ROOT"))

        ran_cmds = [cmd for cmd, _ in captured_envs]
        self.assertIn(["node", "--check", "static/app/workbench.js"], ran_cmds)
        self.assertIn(["node", "--check", "static/app/chunks/lazy-panel.js"], ran_cmds)
        for _, env in captured_envs:
            self.assertTrue(env["VERA_WORKBENCH_STATE_DIR"].startswith(str(Path(tempfile.gettempdir()).resolve())))
            self.assertTrue(env["VERA_WORKBENCH_OUTPUT_ROOT"].startswith(str(Path(tempfile.gettempdir()).resolve())))
            # Temporary isolation directory must be cleaned up on exit.
            self.assertFalse(Path(env["VERA_WORKBENCH_STATE_DIR"]).exists())


if __name__ == "__main__":
    unittest.main()
