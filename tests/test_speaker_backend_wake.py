"""The desktop speaker queue must also wake when the web bridge is absent."""

import contextlib
import hashlib
import json
import os
import sys
import unittest
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import Mock, patch

from live import workbench_cli
from live.speaker_local import MeetingAnalyzeRequest, QUEUED_JOB_TTL_SECONDS
from tests import test_speaker_local as fixtures


class SpeakerBackendWakeTest(unittest.TestCase):
    def setUp(self):
        self.f = fixtures.SpeakerLocalTest()
        self.f.setUp()
        self.addCleanup(self.f.tearDown)
        self.f._enable_feature()
        self.mid = self.f._create_meeting_with_segments(input_kind="audio_file")

    def _pending(self):
        res = self.f.client.get("/internal/live/v2/speaker-local/pending", headers=self.f._native_headers())
        self.assertEqual(res.status_code, 200)
        return res.get_json()

    def test_wake_observes_committed_queue_only(self):
        f = self.f
        wakes = []
        f.sl.on_work_available = lambda: wakes.append(len(self._pending()["analyses"]))
        view = f._speaker_view(self.mid)
        request = MeetingAnalyzeRequest(include_history=True, expected_consent_token=view["consent_token"])
        actor = f.wb.store.authenticate(f.owner_token)
        with patch.object(f.sl, "_project_meeting_view", side_effect=RuntimeError("fixture rollback")):
            with self.assertRaisesRegex(RuntimeError, "fixture rollback"):
                f.sl.trigger_analysis(actor, self.mid, request)
        self.assertEqual(self._pending()["analyses"], [])
        self.assertEqual(wakes, [])
        self.assertEqual(f._request_analysis(self.mid).status_code, 200)
        self.assertEqual(wakes, [1])
        self.assertEqual(f._request_analysis(self.mid).status_code, 409)
        self.assertEqual(wakes, [1])

    def test_sample_enrollment_and_cleanup_wake_once_per_transaction(self):
        f = self.f
        wakes = []
        f.sl.on_work_available = lambda: wakes.append(1)
        pid, _ = f._enroll_and_activate(f._create_meeting_with_segments(), "seg-1")
        f._enroll_and_activate(f._create_meeting_with_segments(), "seg-1", profile_id=pid)
        self.assertEqual(len(wakes), 2)
        res = f.client.patch(f"/live/v2/speaker-local/profiles/{pid}",
                             headers=f._owner_headers(), json={"action": "forget"})
        self.assertEqual(res.status_code, 200)
        self.assertEqual(len(self._pending()["removals"]), 2)
        self.assertEqual(len(wakes), 3)

    def _serve(self, desktop, serve, *, cleanup=False):
        f = self.f
        if not (f.root / "credentials.json").exists():
            workbench_cli.private_write(f.root / "credentials.json", json.dumps({"members": [
                {"role": "owner", "token": f.owner_token}, {"role": "agent", "token": f.agent_token},
            ]}))
        args = ["workbench", "serve", "--env-file", str(f.root / "isolated.env")]
        if desktop:
            args.append("--desktop")
        if cleanup:
            args.append("--existing-speaker-cleanup")

        def make_server(port, app):
            # Use the CLI-created Flask app and real store, without opening a socket or starting workers.
            app.extensions["feishu_worker"] = Mock()
            f.app, f.client = app, app.test_client()
            f.wb = app.extensions["workbench"]
            f.sl = app.extensions.get("speaker_local")
            if f.sl is not None:
                f.sl.now = lambda: f.clock
            return Mock(server_port=port, serve_forever=lambda **kwargs: serve(reader))

        read_fd, write_fd = os.pipe()
        os.set_blocking(read_fd, False)
        with (
            os.fdopen(read_fd, "rb", buffering=0) as reader,
            os.fdopen(write_fd, "w", encoding="utf8") as pipe,
            contextlib.redirect_stdout(pipe),
            patch.dict(os.environ, clear=True, HOME=str(f.root), VERA_WORKBENCH_STATE_DIR=str(f.root),
                       VERA_WORKBENCH_OUTPUT_ROOT=str(f.output_root)),
            patch.object(sys, "argv", args),
            patch.object(workbench_cli, "_raise_nofile_limit"),
            patch.object(workbench_cli.signal, "signal"),
            patch.object(workbench_cli, "make_loopback_server", make_server),
            patch("live.workbench_runtime.WorkbenchRuntime.configured"),
        ):
            workbench_cli._main()
            return None if reader.closed else reader.read()

    def test_desktop_handshake_is_scoped_to_one_boot_and_rechecks_revocation(self):
        f = self.f
        previous = [f.owner_token, f.agent_token]

        def serve(reader):
            ready = json.loads(reader.read())
            for token in previous:
                response = f.client.get("/live/v2/home", headers={"Authorization": "Bearer " + token})
                self.assertEqual(response.status_code, 401)
            f.owner_token, f.agent_token = ready["owner_token"], ready["agent_token"]
            f.local_token = ready["speaker_local_token"]
            self.assertEqual(f.client.get("/live/v2/home", headers=f._owner_headers()).status_code, 200)
            self.assertFalse(self._pending()["analyses"])
            self.assertEqual(f.client.get("/internal/live/v2/speaker-local/pending",
                                          headers=f._owner_headers()).status_code, 403)
            previous.extend([f.owner_token, f.agent_token])

        self._serve(True, serve)
        self._serve(True, serve)
        with f.wb.store.transaction() as db:
            db.execute("DELETE FROM records WHERE kind='credential' AND id=?",
                       (hashlib.sha256(previous[0].encode()).hexdigest(),))
        self.assertEqual(f.client.get("/live/v2/home", headers=f._owner_headers()).status_code, 401)

    def test_desktop_cli_emits_private_wake_before_expiry_without_ui(self):
        f = self.f
        self.assertEqual(QUEUED_JOB_TTL_SECONDS, 60.0)

        def serve(reader):
            ready = json.loads(reader.read())
            self.assertEqual(ready["type"], "ready")
            self.assertIs(ready.get("speaker_local_wake"), True)
            f.owner_token, f.agent_token = ready["owner_token"], ready["agent_token"]
            f.local_token = ready["speaker_local_token"]
            self.assertFalse(self._pending()["analyses"])
            f.clock += .05
            self.assertEqual(f._request_analysis(self.mid).status_code, 200)
            self.assertTrue(reader.read() == b'{"type":"speaker_local_wake"}\n')
            job = self._pending()["analyses"][0]["job_id"]
            f.clock += .12
            res = f.client.post(f"/internal/live/v2/speaker-local/analyze/{job}/claim",
                                headers=f._native_headers(), json={})
            self.assertEqual(res.status_code, 200)
            self.assertEqual(f._speaker_view(self.mid)["analysis"]["state"], "running")

        self.assertFalse(self._serve(True, serve))
        self.assertIsNone(self.f.sl.on_work_available)

    def test_non_desktop_cli_does_not_emit_wake(self):
        def serve(_reader):
            self.assertIsNone(self.f.sl)

        self.assertFalse(b"speaker_local" in self._serve(False, serve))

    def test_full_pipe_coalesces_wakes_and_recovers_after_drain(self):
        f = self.f
        second = f._create_meeting_with_segments(input_kind="audio_file")
        wake = b'{"type":"speaker_local_wake"}\n'
        read_fd, write_fd = os.pipe()
        with os.fdopen(read_fd, "rb", buffering=0) as reader, os.fdopen(write_fd, "wb", buffering=0) as writer:
            # Fill an isolated fixture before making it the CLI's blocking stdout.
            os.set_blocking(read_fd, False)
            os.set_blocking(write_fd, False)
            frames = 0
            with self.assertRaises(BlockingIOError):
                while True:
                    self.assertEqual(os.write(write_fd, wake), len(wake))
                    frames += 1
            os.set_blocking(write_fd, True)
            with (
                contextlib.redirect_stdout(writer),
                patch.object(f.sl, "on_work_available", workbench_cli._wake_speaker_local),
                ThreadPoolExecutor(max_workers=1) as pool,
            ):
                request = pool.submit(f._request_analysis, self.mid)
                try:
                    self.assertEqual(request.result(timeout=2).status_code, 200)
                    self.assertEqual(len(self._pending()["analyses"]), 1)
                    self.assertTrue(os.get_blocking(write_fd))
                finally:
                    # A regression must release the writer before joining its thread.
                    queued = reader.read()
                self.assertEqual(queued, wake * frames)
                self.assertEqual(f._request_analysis(second).status_code, 200)
                self.assertEqual(reader.read(), wake)
                self.assertTrue(os.get_blocking(write_fd))

    def test_cleanup_only_handshake_has_no_speaker_processing_capability(self):
        def serve(reader):
            self.assertIsNone(self.f.sl)
            ready = json.loads(reader.read())
            self.assertTrue(ready.get("speaker_cleanup_token"))
            self.assertFalse("speaker_local_wake" in ready or "speaker_local_token" in ready)

        config = {"WORKBENCH_SPEAKER_CLEANUP_TOKEN": "x" * 43}
        with patch.object(workbench_cli, "_existing_speaker_cleanup_config", return_value=config):
            self.assertFalse(self._serve(True, serve, cleanup=True))

    def test_closed_pipe_does_not_undo_a_committed_job_or_log_contents(self):
        def serve(reader):
            ready = json.loads(reader.read())
            self.f.owner_token, self.f.agent_token = ready["owner_token"], ready["agent_token"]
            self.f.local_token = ready["speaker_local_token"]
            reader.close()
            with self.assertLogs("live.store", level="WARNING") as warnings:
                self.assertEqual(self.f._request_analysis(self.mid).status_code, 200)
            self.assertTrue(any(line.endswith("Worker wakeup failed: BrokenPipeError") for line in warnings.output))
            self.assertEqual(len(self._pending()["analyses"]), 1)

        self._serve(True, serve)
