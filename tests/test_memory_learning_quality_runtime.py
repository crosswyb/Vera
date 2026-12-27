"""Exercise the direct full-meeting and chapter map-reduce learning pipeline against loopback model and SQLite."""

import tempfile
import threading
import time
import unittest
from collections import Counter
from pathlib import Path
from unittest.mock import patch

from live.business_memory import BusinessMemory
from tests.loopback_http import LoopbackThreadingHTTPServer
from live.meeting_archive import SUMMARY_REVISION_RECORD, final_segments, transcript_fingerprint
from live.memory_learning_quality import contains_credential_instruction, surface_conflict
from live.model_transport import ModelHTTPError
from live.provider_settings import ModelService
from live.source_reader import Researcher
from live.store import LiveError
from live.workbench_contracts import NewMeeting, SummaryRevisionEdit, SummaryRevisionVersion, TranscriptCorrection, Utterance
from live.workbench_runtime import LearningQuote, WorkbenchRuntime, learning_entries, learning_nominations
from live_api import create_app
from tests.test_workbench_ask_session import CaptureModel


OPENING = "星桥项目的归档口径确认，星桥项目先做校验，后做归档。"
LATER = "星桥项目的交付流程最终改为先做归档，再做校验。"
MATERIAL = "星桥项目的归档由交付组登记归档清单。"


def draft(text, refs, *, key="归档口径", scope="", subject="星桥项目", kind="rule",
          change="new", confidence="explicit", details=None):
    item = {"kind": kind, "subject": subject, "key": key, "text": text, "scope": scope,
            "confidence": confidence, "change": change, "evidence_ids": refs}
    if details is not None:
        item["details"] = details
    return item


def evidence_id(prompt, text):
    return next((segment["id"] for segment in prompt.get("segments", [])
                 if segment.get("text") == text and "id" in segment), None)


class MemoryQualityRuntimeTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        self.model = LoopbackThreadingHTTPServer(("127.0.0.1", 0), CaptureModel)
        self.model.calls, self.model.on_call = [], self.fixture_reply
        self.model_reply = self.default_reply
        worker = threading.Thread(target=self.model.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        worker.start()
        self.addCleanup(self.model.server_close)
        self.addCleanup(self.model.shutdown)
        env = {"ZSJH_LIVE_MODEL_ENDPOINT": f"http://127.0.0.1:{self.model.server_port}",
               "ZSJH_LIVE_MODEL_PROVIDER": "openai_compatible", "ZSJH_LIVE_MODEL_NAME": "fixture-model",
               "ZSJH_LIVE_MODEL_API_KEY": "fixture-key", "ZSJH_ALLOW_LOOPBACK_PROVIDER": "true",
               "ZSJH_WB_MODEL_APPROVED": "true", "ZSJH_WB_MODEL_REQUEST_LIMIT": "unlimited"}
        self.addCleanup(patch.stopall)
        patch.dict("os.environ", env, clear=True).start()
        app = create_app(root / "test.sqlite", {"TESTING": True, "WORKBENCH_ROOT": root / "meetings",
                         "WORKBENCH_SETTINGS_PATH": root / "providers.json",
                         "WORKBENCH_CAPABILITIES": {"memory_learning_quality_trial": True}})
        self.app = app
        self.wb = app.extensions["workbench"]
        self.store = self.wb.store
        self.store.seed(fixture=True)
        self.owner = self.store.authenticate("fixture-owner-0")
        self.runtime = WorkbenchRuntime.configured(self.wb)
        self.addCleanup(self.runtime.close)
        self.agent = self.runtime.principals()[0]
        self.memory = self.wb.business_memory
        self.recipient = self.runtime._recipient_for(self.runtime.model)
        self.memory.configure(self.owner, self.recipient, True)

    def meeting(self, transcripts):
        mid = self.wb.create(self.owner, NewMeeting(title="合成会议", data_scope="synthetic"))["id"]
        for text in transcripts:
            self.wb.utterance(self.owner, mid, Utterance(text=text))
        with self.store.transaction() as db:
            meeting = self.store._get(db, "wb_meeting", mid)
            meeting.update(state="ended", ended_at=time.time(), summary={"state": "local_only"})
            self.wb._save(db, meeting)
        self.memory.backfill(self.owner, self.recipient, [mid])
        return mid

    def fixture_reply(self, prompt):
        return self.model_reply(prompt)

    @staticmethod
    def default_reply(prompt):
        later_ref = evidence_id(prompt, LATER)
        opening_ref = evidence_id(prompt, OPENING)
        material_ref = evidence_id(prompt, MATERIAL)
        if later_ref:
            details = [{"text": MATERIAL, "evidence_ids": [material_ref]}] if material_ref else None
            return {"entries": [draft(LATER, [later_ref], key="交付流程", details=details)]}
        if opening_ref:
            details = [{"text": MATERIAL, "evidence_ids": [material_ref]}] if material_ref else None
            return {"entries": [draft(OPENING, [opening_ref], key="归档口径", details=details)]}
        return {"entries": []}

    def tick(self):
        work = self.memory.claim(self.agent, self.recipient)
        if work:
            self.runtime._learn(self.agent, work, self.runtime.model)
        return work

    def drain(self):
        for _ in range(32):
            if self.tick() is None:
                return
        self.fail("Learning did not settle")

    def rows(self):
        return self.memory.settings(self.owner, self.recipient)["entries"]

    def learning_diagnostics(self, mid):
        with self.store.transaction() as db:
            job = self.store._get(db, "wb_business_memory_job", self.owner["project_id"] + ":" + mid)
        self.assertEqual(job["status"], "done")
        return job["review_diagnostics"]

    def learning_api(self, mid, token=None, *, status=200, role="owner"):
        path = f"/live/v2/meetings/{mid}/memory-learning"
        headers = {"Authorization": "Bearer fixture-owner-0" if role == "owner" else "Bearer fixture-member-1"}
        with self.app.test_client() as client:
            result = (client.get(path, headers=headers) if token is None else
                      client.post(path + "/retry", headers=headers, json={"retry_token": token, "confirm_resend": True}))
        self.assertEqual(result.status_code, status, result.get_data(as_text=True))
        return result.get_json()

    def failed_auto_learning(self):
        self.memory.configure(self.owner, self.recipient, True, learn_future=True)
        mid = self.wb.create(self.owner, NewMeeting(title="合成归档", data_scope="synthetic"))["id"]
        self.wb.utterance(self.owner, mid, Utterance(text=OPENING))
        with self.store.transaction() as db:
            meeting = self.store._get(db, "wb_meeting", mid)
            meeting.update(state="ended", ended_at=time.time(),
                           summary={"state": "completed", "result": {"overview": "已有纪要"}})
            self.wb._save(db, meeting)
            self.memory.schedule(db, meeting)
            key = self.owner["project_id"] + ":" + mid
            job = self.store._get(db, "wb_business_memory_job", key)
            job["after"] = 0
            self.store._put(db, "wb_business_memory_job", key, job)
        self.assertEqual(self.learning_api(mid), {"state": "queued"})
        work = self.memory.claim(self.agent, self.recipient)
        self.assertEqual(self.learning_api(mid)["state"], "preparing")
        self.memory.check_work(self.agent, work, self.recipient, dispatch=True, request_stage="direct_extract")
        self.assertEqual(self.learning_api(mid)["state"], "running")
        self.memory.finish(self.agent, work, self.recipient, error="outcome_unknown")
        self.assertIsNone(self.tick())
        failed = self.learning_api(mid)
        self.assertEqual(failed["state"], "outcome_unknown")
        self.assertEqual(set(failed), {"state", "retry_token", "recipient_name", "recipient_interface", "uses_archive"})
        return mid, work, failed["retry_token"]

    def test_single_meeting_retry_only_offers_sanitized_interface_and_requires_explicit_confirmation(self):
        mid, _, token = self.failed_auto_learning()
        current = self.wb.meeting_ask.current_recipient()
        for address, display in (
            ("https://demo:secret@gateway.invalid:8443/t/PRIVATE?q=hidden#frag",
             "https://gateway.invalid:8443（自定义路径已隐藏）"),
            ("https://gateway.invalid/v1?param=example#private", "https://gateway.invalid/v1"),
            ("http://[::1]:3400", "http://[::1]:3400"),
        ):
            with self.subTest(display=display), patch.object(
                    self.wb.meeting_ask, "_recipient", return_value={**current, "base_url": address}):
                receipt = self.learning_api(mid)
                self.assertEqual(receipt["recipient_interface"], display)
                self.assertNotIn("secret", str(receipt))
                self.assertNotIn("PRIVATE", str(receipt))
                self.learning_api(mid, token, status=409)
        path = f"/live/v2/meetings/{mid}/memory-learning/retry"
        with self.app.test_client() as client:
            for extra in ({}, {"confirm_resend": False}, {"confirm_resend": 1}):
                result = client.post(path, headers={"Authorization": "Bearer fixture-owner-0"},
                                     json={"retry_token": token, **extra})
                self.assertEqual(result.status_code, 400)
        self.assertIsNone(self.tick())
        self.assertEqual(self.learning_api(mid)["retry_token"], token)

    def test_single_meeting_completed_and_empty_receipts_become_historical_after_source_change(self):
        for entries in (True, False):
            with self.subTest(entries=entries):
                mid = self.meeting([OPENING])
                self.model_reply = self.default_reply if entries else lambda _: {"entries": []}
                self.drain()
                self.assertEqual(self.learning_api(mid)["state"], "done" if entries else "empty")
                with self.store.transaction() as db:
                    meeting = self.store._get(db, "wb_meeting", mid)
                    meeting["transcript_revision_epoch"] = 5
                    self.wb._save(db, meeting)
                self.assertEqual(self.learning_api(mid), {"state": "historical", "published": int(entries)})

    def test_single_meeting_retry_publishes_once_retains_failure_and_never_replaces_summary(self):
        mid, old, token = self.failed_auto_learning()
        self.learning_api(mid, role="member", status=403)
        self.learning_api(mid, token, role="member", status=403)
        live = self.wb.create(self.owner, NewMeeting(title="另一场", data_scope="synthetic"))["id"]
        self.learning_api(live, token, status=409)
        self.assertEqual(self.learning_api(mid, token)["state"], "waiting_live")
        self.assertIsNone(self.tick())
        self.learning_api(mid, token, status=409)
        self.wb.control(self.owner, live, "end")
        self.assertEqual(self.learning_api(mid)["state"], "queued")
        # A second failure of exactly the same kind must invalidate the first retry receipt.
        again = self.memory.claim(self.agent, self.recipient)
        self.memory.check_work(self.agent, again, self.recipient, dispatch=True)
        self.memory.finish(self.agent, again, self.recipient, error="outcome_unknown")
        self.learning_api(mid, token, status=409)
        second = self.learning_api(mid)["retry_token"]
        self.assertNotEqual(second, token)
        self.learning_api(mid, second)
        self.assertFalse(self.memory.finish(self.agent, old, self.recipient, error="request_failed"))
        with patch.object(self.memory, "finish", wraps=self.memory.finish) as finish:
            self.drain()
        self.assertEqual(finish.call_count, 1)
        self.assertFalse(self.memory.finish(*finish.call_args.args, **finish.call_args.kwargs))
        self.assertEqual(len(self.model.calls), 1)
        self.assertEqual([row["text"] for row in self.rows()], [OPENING])
        self.assertEqual(self.learning_api(mid), {"state": "done", "published": 1,
                                                  "initial_failure": "outcome_unknown",
                                                  "previous_attempt_outcome": "outcome_unknown"})
        self.learning_api(mid, second, status=409)
        self.assertFalse(self.memory.finish(self.agent, again, self.recipient, error="outcome_unknown"))
        self.assertIsNone(self.tick())
        self.assertEqual(len(self.model.calls), 1)
        with self.store.read_transaction() as db:
            meeting = self.wb._hydrate_meeting_summary(db, self.store._get(db, "wb_meeting", mid))
            self.assertEqual(meeting["summary"]["state"], "completed")
            self.assertEqual(meeting["summary"]["result"], {"overview": "已有纪要"})

    def test_single_meeting_retry_concurrent_confirmations_and_expired_dispatch(self):
        from concurrent.futures import ThreadPoolExecutor

        mid, _, token = self.failed_auto_learning()
        path = f"/live/v2/meetings/{mid}/memory-learning/retry"

        def attempt(_):
            with self.app.test_client() as client:
                return client.post(path, json={"retry_token": token, "confirm_resend": True},
                                   headers={"Authorization": "Bearer fixture-owner-0"}).status_code

        with ThreadPoolExecutor(max_workers=2) as pool:
            self.assertEqual(sorted(pool.map(attempt, range(2))), [200, 409])
        work = self.memory.claim(self.agent, self.recipient)
        self.memory.check_work(self.agent, work, self.recipient, dispatch=True)
        key = self.owner["project_id"] + ":" + mid
        with self.store.transaction() as db:
            job = self.store._get(db, "wb_business_memory_job", key)
            job["deadline"] = 0
            self.store._put(db, "wb_business_memory_job", key, job)
        expired = self.learning_api(mid)
        self.assertEqual(expired["state"], "outcome_unknown")
        self.assertNotIn("retry_token", expired)
        self.assertIsNone(self.tick())
        self.assertIn("retry_token", self.learning_api(mid))
        self.assertEqual(self.model.calls, [])

    def test_settings_and_detail_use_one_explicit_retry_but_never_resume_the_global_queue(self):
        mid, _, original = self.failed_auto_learning()
        headers = {"Authorization": "Bearer fixture-owner-0"}
        payload = {"recipient_id": self.recipient, "meeting_ids": [mid]}
        with self.app.test_client() as client:
            for suffix in ("recheck", "backfill"):
                response = client.post("/live/v2/settings/business-memory/" + suffix, headers=headers, json=payload)
                self.assertEqual(response.status_code, 409, response.get_data(as_text=True))
            self.memory.control_learning(self.owner, self.recipient, "pause")
            self.learning_api(mid, original, status=409)
            response = client.post("/live/v2/settings/business-memory/backfill", headers=headers, json=payload)
            self.assertEqual(response.status_code, 409)
            self.assertTrue(self.memory.settings(self.owner, self.recipient)["learning_paused"])
            self.memory.control_learning(self.owner, self.recipient, "resume")
            self.assertIsNone(self.tick())
            self.assertEqual(self.model.calls, [])
            confirmed = self.learning_api(mid)
            self.assertEqual(confirmed["state"], "outcome_unknown")
            self.assertEqual(self.learning_api(mid, confirmed["retry_token"])["state"], "queued")

    def test_failed_history_cannot_be_blindly_backfilled_under_new_settings_epoch(self):
        mid, _, old_token = self.failed_auto_learning()
        self.memory.configure(self.owner, self.recipient, False)
        self.memory.configure(self.owner, self.recipient, True, learn_future=True)
        for action in ("resume", "resume"):
            self.memory.control_learning(self.owner, self.recipient, action)
        headers = {"Authorization": "Bearer fixture-owner-0"}
        with self.app.test_client() as client:
            res = client.post("/live/v2/settings/business-memory/backfill", headers=headers,
                              json={"recipient_id": self.recipient, "meeting_ids": [mid]})
            self.assertEqual(res.status_code, 409)
        self.assertIsNone(self.tick())
        self.assertEqual(self.model.calls, [])
        self.learning_api(mid, old_token, status=409)
        receipt = self.learning_api(mid)
        self.assertEqual(receipt["state"], "outcome_unknown")
        new_token = receipt["retry_token"]
        self.assertNotEqual(old_token, new_token)
        self.assertEqual(self.learning_api(mid, new_token)["state"], "queued")
        self.learning_api(mid, new_token, status=409)
        self.drain()
        self.assertEqual(self.learning_api(mid)["state"], "done")
        self.assertEqual(len(self.model.calls), 1)

    def test_new_settings_never_rebind_a_confirmed_retry_waiting_for_meeting_end(self):
        mid, _, token = self.failed_auto_learning()
        live = self.wb.create(self.owner, NewMeeting(title="合成等待", data_scope="synthetic"))["id"]
        self.assertEqual(self.learning_api(mid, token)["state"], "waiting_live")
        self.memory.configure(self.owner, self.recipient, True, realtime=True, learn_future=True)
        self.wb.control(self.owner, live, "end")
        self.memory.control_learning(self.owner, self.recipient, "resume")
        self.assertIsNone(self.tick())
        self.assertEqual(self.model.calls, [])
        self.learning_api(mid, token, status=409)
        state = self.learning_api(mid)
        self.assertEqual(state["state"], "outcome_unknown")
        self.assertTrue(state["authorization_changed"])
        self.assertIn("retry_token", state)

    def test_revised_basis_does_not_inherit_a_queued_retry_confirmation(self):
        mid, _, token = self.failed_auto_learning()
        self.assertEqual(self.learning_api(mid, token)["state"], "queued")
        with self.store.read_transaction() as db:
            meeting = self.store._get(db, "wb_meeting", mid)
            line, = final_segments(self.wb, db, meeting)
        new_text = "星桥项目复核后确定，应先校验，再登记移交流程。"
        with self.app.test_client() as client:
            response = client.put(f"/live/v2/meetings/{mid}/transcript/{line['id']}",
                                  headers={"Authorization": "Bearer fixture-owner-0"},
                                  json={"expected_revision": line["revision"], "text": new_text})
            self.assertEqual(response.status_code, 200, response.get_json())
        self.assertIsNone(self.tick())
        self.assertEqual(self.model.calls, [])
        self.learning_api(mid, token, status=409)
        state = self.learning_api(mid)
        self.assertTrue(state["source_changed"])
        self.assertTrue(state["restart_required"])
        self.assertEqual(self.learning_api(mid, state["retry_token"])["state"], "queued")
        self.drain()
        self.assertEqual(len(self.model.calls), 1)
        self.assertIsNotNone(evidence_id(self.model.calls[0], new_text))
        self.assertIsNone(evidence_id(self.model.calls[0], OPENING))

    def test_stopped_manual_learning_after_project_memory_edit_needs_current_basis_confirmation(self):
        mid = self.meeting([OPENING])
        leased = self.memory.claim(self.agent, self.recipient)
        self.memory.check_work(self.agent, leased, self.recipient, dispatch=True, request_stage="direct_extract")
        headers = {"Authorization": "Bearer fixture-owner-0"}
        base = "/live/v2/settings/business-memory"
        with self.app.test_client() as client:
            for action in ("stop", "resume"):
                response = client.post(base + "/learning", headers=headers,
                                       json={"recipient_id": self.recipient, "action": action})
                self.assertEqual(response.status_code, 200)
                if action == "stop":
                    stopped = self.learning_api(mid)
                    self.assertTrue(stopped["paused"])
                    self.assertNotIn("retry_token", stopped)
            original = self.learning_api(mid)
            self.assertEqual(original["state"], "outcome_unknown")
            edited = client.post(base + "/entries", headers=headers, json={
                "kind": "rule", "subject": "星桥项目", "key": "合成更正", "text": "星桥项目使用本场当前口径。",
            })
            self.assertEqual(edited.status_code, 201, edited.get_json())
        self.learning_api(mid, original["retry_token"], status=409)
        self.assertIsNone(self.tick())
        self.assertEqual(self.model.calls, [])
        new = self.learning_api(mid)
        self.assertTrue(new["restart_required"])
        self.assertEqual(self.learning_api(mid, new["retry_token"])["state"], "queued")
        self.learning_api(mid, new["retry_token"], status=409)
        self.drain()
        completed = self.learning_api(mid)
        self.assertEqual(completed["state"], "done")
        self.assertEqual(completed["previous_attempt_outcome"], "outcome_unknown")
        self.assertNotIn("initial_failure", completed)
        self.assertEqual(len(self.model.calls), 1)

    def test_unexclude_never_restores_a_failed_source_until_current_transcript_confirmed(self):
        mid, _, token = self.failed_auto_learning()
        headers = {"Authorization": "Bearer fixture-owner-0"}
        base = "/live/v2/settings/business-memory"
        with self.app.test_client() as client:
            path = base + "/meetings/" + mid
            self.assertEqual(client.put(path, headers=headers, json={"excluded": True}).status_code, 200)
            self.assertEqual(self.learning_api(mid), {"state": "unauthorized"})
            self.learning_api(mid, token, status=409)
            restored = client.put(path, headers=headers, json={"excluded": False})
            self.assertEqual(restored.status_code, 200)
            self.assertTrue(restored.get_json()["learning_consent"])
            self.assertEqual(restored.get_json()["sources"][0]["status"], "needs_source_authorization")
        with self.store.read_transaction() as db:
            marker = self.memory._read(db, "wb_business_memory_source", self.owner["project_id"] + ":" + mid)
            self.assertTrue(marker["reopen_id"])
            self.assertNotIn("grant_id", marker)
        self.assertIsNone(self.tick())
        self.assertEqual(self.model.calls, [])
        preview = self.learning_api(mid)
        self.assertTrue(preview["requires_source_authorization"])
        self.assertTrue(preview["restart_required"])
        self.assertFalse(preview["uses_archive"])
        self.assertEqual(self.learning_api(mid, preview["retry_token"])["state"], "queued")
        self.drain()
        self.assertEqual(len(self.model.calls), 1)
        self.assertEqual(self.learning_api(mid)["state"], "done")

    def assert_unexclusion_requires_current_scope(self, history):
        self.memory.configure(self.owner, self.recipient, True, learn_completed=True,
                              learn_future=True, allow_archive_sources=True)
        if history == "no_job":
            mid = self.wb.create(self.owner, NewMeeting(title="合成会议", data_scope="synthetic"))["id"]
            self.wb.utterance(self.owner, mid, Utterance(text=LATER))
        else:
            mid = self.meeting([LATER])
            if history == "done":
                self.drain()
                self.assertEqual(self.learning_api(mid)["state"], "done")
            else:
                self.assertEqual(self.learning_api(mid)["state"], "queued")
        self.model.calls.clear()
        headers = {"Authorization": "Bearer fixture-owner-0"}
        base = "/live/v2/settings/business-memory"
        path = base + "/meetings/" + mid
        key = self.owner["project_id"] + ":" + mid

        def state():
            with self.store.read_transaction() as db:
                return (self.memory._read(db, "wb_business_memory_source", key),
                        self.memory._read(db, "wb_business_memory_job", key))

        with self.app.test_client() as client:
            self.assertEqual(client.put(path, headers=headers, json={"excluded": True}).status_code, 200)
            excluded, prior_job = state()
            self.assertTrue(excluded["excluded"])
            self.assertEqual((prior_job or {}).get("status"),
                             {"no_job": None, "done": "done", "cancelled": "cancelled"}[history])
            self.assertEqual(client.put(path, headers=headers, json={"excluded": False}).status_code, 200)
            marker, same_job = state()
            self.assertFalse(marker["excluded"])
            self.assertNotIn("grant_id", marker)
            self.assertNotIn("recipient_id", marker)
            self.assertEqual(same_job, prior_job)
            if history == "no_job":
                # Actual meeting close is a subsequent event, with standing future
                # learning enabled. It cannot silently authorize this source.
                self.assertEqual(client.post(f"/live/v2/meetings/{mid}/controls", headers=headers,
                                             json={"action": "end"}).status_code, 200)
            with self.store.transaction() as db:
                project = self.owner["project_id"]
                fresh = self.store._get(db, "wb_meeting", mid)
                config = self.memory._config(db, project)
                self.memory.schedule(db, fresh)
                config["scan_after"] = ""
                self.memory._scan_history_page(db, project, config)
            refused = client.post(base + "/backfill", headers=headers, json={
                "recipient_id": self.recipient, "meeting_ids": [mid], "allow_archive_sources": True,
            })
            self.assertEqual(refused.status_code, 409)
        self.assertEqual(state(), (marker, prior_job))
        self.assertIsNone(self.tick())
        self.assertEqual(self.model.calls, [])

        preview = self.learning_api(mid)
        self.assertEqual(preview["state"], "needs_source_authorization")
        self.assertTrue(preview["requires_source_authorization"])
        self.assertFalse(preview["uses_archive"])
        self.assertEqual(preview.get("previous_completed", False), history == "done")
        with self.app.test_client() as client:
            # A second exclusion cycle invalidates a still-open receipt without
            # creating work or modifying the recorded historical result.
            self.assertEqual(client.put(path, headers=headers, json={"excluded": True}).status_code, 200)
            self.assertEqual(client.put(path, headers=headers, json={"excluded": False}).status_code, 200)
        self.learning_api(mid, preview["retry_token"], status=409)
        self.assertIsNone(self.tick())
        self.assertEqual(self.model.calls, [])
        before_permission_change = self.learning_api(mid)
        with self.app.test_client() as client:
            current_permission = client.post(f"/live/v2/meetings/{mid}/permissions",
                                              headers=headers, json={"model": False})
            self.assertEqual(current_permission.status_code, 200)
        self.learning_api(mid, before_permission_change["retry_token"], status=409)
        confirm = self.learning_api(mid)
        self.assertEqual(self.learning_api(mid, confirm["retry_token"])["state"], "queued")
        self.learning_api(mid, confirm["retry_token"], status=409)
        granted, pending = state()
        self.assertEqual(granted["recipient_id"], self.recipient)
        self.assertIn("grant_id", granted)
        self.assertNotIn("reopen_id", granted)
        self.assertFalse(granted.get("allow_archive_sources", False))
        self.assertEqual(pending["status"], "queued")
        self.drain()
        self.assertEqual(len(self.model.calls), 1)
        receipt = self.learning_api(mid)
        self.assertEqual(receipt["state"], "done")
        self.assertEqual(receipt.get("previous_completed", False), history == "done")

    def test_unexclude_completed_meeting_keeps_history_without_new_grant_until_confirmed(self):
        self.assert_unexclusion_requires_current_scope("done")

    def test_unexclude_unsent_cancelled_meeting_does_not_enqueue_until_confirmed(self):
        self.assert_unexclusion_requires_current_scope("cancelled")

    def test_unexclude_without_old_job_stays_blocked_at_end_and_after_scanner(self):
        self.assert_unexclusion_requires_current_scope("no_job")

    def test_legacy_unknown_learning_scope_is_not_a_grant_after_upgrade(self):
        already_authorized = self.meeting([LATER])
        self.drain()
        self.model.calls.clear()
        self.memory.configure(self.owner, self.recipient, True, learn_completed=True, learn_future=True)
        active_before_upgrade = self.wb.create(self.owner, NewMeeting(title="升级前进行中", data_scope="synthetic"))["id"]
        self.wb.utterance(self.owner, active_before_upgrade, Utterance(text=LATER))
        excluded = self.wb.create(self.owner, NewMeeting(title="已排除", data_scope="synthetic"))["id"]
        self.memory.exclude(self.owner, excluded, True)
        self.wb.control(self.owner, excluded, "end")
        project = self.owner["project_id"]

        def key(mid):
            return f"{project}:{mid}"

        source_kind = "wb_business_memory_source"
        job_kind = "wb_business_memory_job"
        schema_marker = "memory_unrecorded_source_authorization_v1"
        with self.store.transaction() as db:
            # Restore only the absent version marker and source-less meetings
            # characteristic of the prior schema. No old job gets executed.
            self.memory._delete(db, "wb_schema", schema_marker)
            preserved = self.memory._read(db, source_kind, key(already_authorized))
            self.assertIn("grant_id", preserved)
            self.assertIsNone(self.memory._read(db, source_kind, key(active_before_upgrade)))
            self.assertIsNone(self.memory._read(db, job_kind, key(active_before_upgrade)))

        self.memory = self.wb.business_memory = BusinessMemory(self.wb)
        with self.store.read_transaction() as db:
            current = self.memory._read(db, source_kind, key(active_before_upgrade))
            self.assertEqual(current["reopen_reason"], "legacy_unrecorded")
            self.assertNotIn("grant_id", current)
            self.assertNotIn("recipient_id", current)
            self.assertIsNone(self.memory._read(db, job_kind, key(active_before_upgrade)))
            self.assertEqual(self.memory._read(db, source_kind, key(already_authorized)), preserved)
            self.assertTrue(self.memory._read(db, source_kind, key(excluded))["excluded"])

        self.assertEqual(self.wb.control(self.owner, active_before_upgrade, "end")["state"], "ended")
        self.assertIsNone(self.tick())
        self.assertEqual(self.model.calls, [])
        preview = self.learning_api(active_before_upgrade)
        self.assertEqual(preview["state"], "needs_source_authorization")
        self.assertEqual(preview["source_authorization_reason"], "legacy_unrecorded")
        self.assertFalse(preview["uses_archive"])
        self.assertEqual(self.learning_api(active_before_upgrade, preview["retry_token"])["state"], "queued")
        self.drain()
        self.assertEqual(self.learning_api(active_before_upgrade)["state"], "done")
        self.assertEqual(len(self.model.calls), 1)

        # Re-opening the upgraded database does not gate meetings created
        # after the one-time migration or revoke the new explicit grant.
        fresh = self.wb.create(self.owner, NewMeeting(title="升级后新会", data_scope="synthetic"))["id"]
        self.wb.utterance(self.owner, fresh, Utterance(text=LATER))
        self.memory = self.wb.business_memory = BusinessMemory(self.wb)
        with self.store.read_transaction() as db:
            self.assertIsNone(self.memory._read(db, source_kind, key(fresh)))
        self.assertEqual(self.wb.control(self.owner, fresh, "end")["state"], "ended")
        self.assertEqual(self.learning_api(fresh)["state"], "queued")

    def assert_old_active_requires_its_own_scope(self, *, no_settings):
        project = self.owner["project_id"]
        self.memory.configure(self.owner, self.recipient, False, learn_completed=False, learn_future=False)
        unfinished = self.wb.create(self.owner, NewMeeting(
            title="旧库进行中：从未开启本场模型", data_scope="synthetic",
            permissions={"model": False},
        ))["id"]
        closed = self.wb.create(self.owner, NewMeeting(
            title="旧库已结束：不在历史自动规则", data_scope="synthetic",
            permissions={"model": False},
        ))["id"]
        self.wb.utterance(self.owner, unfinished, Utterance(text=LATER))
        self.wb.utterance(self.owner, closed, Utterance(text=LATER))
        self.wb.control(self.owner, closed, "end")

        def stored_source(db, mid):
            return self.memory._read(db, "wb_business_memory_source", project + ":" + mid)

        with self.store.transaction() as db:
            if no_settings:
                self.memory._delete(db, "wb_business_memory_settings", project)
            self.memory._delete(db, "wb_schema", "memory_unrecorded_source_authorization_v1")
            self.assertIsNone(stored_source(db, unfinished))
            self.assertIsNone(stored_source(db, closed))

        self.memory = self.wb.business_memory = BusinessMemory(self.wb)
        with self.store.read_transaction() as db:
            marker = stored_source(db, unfinished)
            self.assertEqual(marker["reopen_reason"], "legacy_unrecorded")
            self.assertNotIn("recipient_id", marker)
            self.assertNotIn("grant_id", marker)
            self.assertIsNone(stored_source(db, closed))

        # Automatic learning may be enabled while this old meeting is still
        # in progress. It is not an explicit grant for this ambiguous source.
        self.memory.configure(self.owner, self.recipient, True, learn_completed=False, learn_future=True)
        self.wb.control(self.owner, unfinished, "end")
        self.assertIsNone(self.tick())
        self.assertEqual(self.model.calls, [])
        preview = self.learning_api(unfinished)
        self.assertEqual(preview["state"], "needs_source_authorization")
        self.assertEqual(preview["source_authorization_reason"], "legacy_unrecorded")
        self.assertFalse(preview["uses_archive"])
        self.assertEqual(self.learning_api(unfinished, preview["retry_token"])["state"], "queued")
        self.drain()
        self.assertEqual(self.learning_api(unfinished)["state"], "done")
        self.assertEqual(len(self.model.calls), 1)

    def test_upgrade_holds_active_source_when_old_auto_learning_is_disabled(self):
        self.assert_old_active_requires_its_own_scope(no_settings=False)

    def test_upgrade_holds_active_source_without_any_old_memory_configuration(self):
        self.assert_old_active_requires_its_own_scope(no_settings=True)

    def test_confirmed_new_recipient_batch_proceeds_without_old_drafts(self):
        failed, _, old_token = self.failed_auto_learning()
        first = self.meeting([LATER])
        self.assertEqual(self.learning_api(failed, old_token)["state"], "queued")
        key = self.owner["project_id"] + ":" + failed
        old_draft = "之前接收方的合成草稿"
        with self.store.transaction() as db:
            job = self.store._get(db, "wb_business_memory_job", key)
            job["chapter_drafts"] = [{"text": old_draft}]
            self.store._put(db, "wb_business_memory_job", key, job)
        headers = {"Authorization": "Bearer fixture-owner-0"}
        path = "/live/v2/settings/business-memory"
        with self.app.test_client() as client:
            ai = client.get("/live/v2/settings", headers=headers).get_json()
            model = self.wb.provider_settings.current.model
            update = client.put("/live/v2/settings", headers=headers, json={
                "revision": ai["revision"], "keep_original_caf": False,
                "model": {"provider": model.provider, "base_url": model.base_url,
                          "name": "fixture-model-b", "api_key": "fixture-key-b", "enabled": True},
                "search": {"provider": "deepseek", "base_url": "https://api.deepseek.com",
                           "enabled": False, "use_model_key": False},
            })
            self.assertEqual(update.status_code, 200, update.get_json())
            other = client.get(path, headers=headers).get_json()["recipient"]["recipient_id"]
            self.assertNotEqual(other, self.recipient)
            selected = {"recipient_id": other, "meeting_ids": [failed, first]}
            self.assertEqual(client.post(path + "/backfill", headers=headers, json=selected).status_code, 409)
            self.assertEqual(client.put(path, headers=headers, json={
                "recipient_id": other, "enabled": True, "learn_future": False,
            }).status_code, 200)
            self.assertIsNone(self.memory.claim(self.agent, other))
            with self.store.read_transaction() as db:
                parked = self.store._get(db, "wb_business_memory_job", key)
                self.assertEqual((parked["status"], parked["error"]), ("failed", "retry_authorization_changed"))
                self.assertNotIn("chapter_drafts", parked)
            self.learning_api(failed, old_token, status=409)
            approved = client.post(path + "/backfill", headers=headers, json=selected)
            self.assertEqual(approved.status_code, 200, approved.get_json())
        with self.store.read_transaction() as db:
            job = self.store._get(db, "wb_business_memory_job", key)
            self.assertNotIn("chapter_drafts", job)
            self.assertEqual(job["previous_recipient_outcome"], "outcome_unknown")
            self.assertEqual(job["recipient_id"], other)
        served = []
        for _ in range(4):
            work = self.memory.claim(self.agent, other)
            if not work:
                break
            served.append(work["meeting_id"])
            self.runtime._learn(self.agent, work, self.runtime.model)
        self.assertCountEqual(served, [failed, first])
        self.assertEqual(len(self.model.calls), 2)
        self.assertNotIn(old_draft, str(self.model.calls))
        self.assertEqual(self.learning_api(failed)["previous_recipient_outcome"], "outcome_unknown")

    def test_first_backfill_remains_one_job_under_repeat_submission(self):
        mid = self.meeting([OPENING])
        self.memory.backfill(self.owner, self.recipient, [mid, mid])
        self.memory.backfill(self.owner, self.recipient, [mid])
        self.drain()
        self.assertEqual(self.learning_api(mid)["state"], "done")
        self.assertEqual(len(self.model.calls), 1)

    def test_single_meeting_retry_does_not_unpause_or_reauthorize(self):
        mid, _, token = self.failed_auto_learning()
        self.memory.control_learning(self.owner, self.recipient, "pause")
        self.assertNotIn("retry_token", self.learning_api(mid))
        self.learning_api(mid, token, status=409)
        with self.store.read_transaction() as db:
            self.assertTrue(self.memory._config(db, self.owner["project_id"])["learning_paused"])
        self.memory.control_learning(self.owner, self.recipient, "resume")
        self.memory.exclude(self.owner, mid, True)
        self.assertEqual(self.learning_api(mid), {"state": "unauthorized"})
        self.learning_api(mid, token, status=409)
        self.assertIsNone(self.tick())
        self.assertEqual(self.model.calls, [])

    def test_single_meeting_retry_revoked_while_waiting_never_dispatches(self):
        mid, _, token = self.failed_auto_learning()
        live = self.wb.create(self.owner, NewMeeting(title="合成等待", data_scope="synthetic"))["id"]
        self.assertEqual(self.learning_api(mid, token)["state"], "waiting_live")
        self.memory.exclude(self.owner, mid, True)
        self.wb.control(self.owner, live, "end")
        self.assertIsNone(self.tick())
        self.assertEqual(self.learning_api(mid), {"state": "unauthorized"})
        self.assertEqual(self.model.calls, [])

    def test_single_meeting_retry_changed_service_while_waiting_never_dispatches(self):
        mid, _, token = self.failed_auto_learning()
        live = self.wb.create(self.owner, NewMeeting(title="合成等待", data_scope="synthetic"))["id"]
        self.assertEqual(self.learning_api(mid, token)["state"], "waiting_live")
        settings = self.wb.provider_settings
        original = settings.current
        new_model = original.model.model_copy(update={"name": "other-loopback-service"})
        settings.current = original.model_copy(update={"model": new_model})
        self.wb.meeting_ask.sync_recipient()
        self.wb.control(self.owner, live, "end")
        other = self.wb.meeting_ask.current_recipient()["recipient_id"]
        self.assertNotEqual(self.recipient, other)
        self.assertIsNone(self.memory.claim(self.agent, other))
        self.assertEqual(self.learning_api(mid), {"state": "unauthorized"})
        settings.current = original
        self.wb.meeting_ask.sync_recipient()
        self.assertFalse(self.runtime._tick_learning())
        self.assertEqual(self.learning_api(mid), {"state": "unauthorized"})
        self.assertEqual(self.model.calls, [])

    def test_single_meeting_retry_rejects_changed_recipient_snapshot_and_other_meeting(self):
        mid, _, token = self.failed_auto_learning()
        another, _, other_token = self.failed_auto_learning()
        self.learning_api(another, token, status=409)
        self.learning_api(mid, other_token, status=409)
        with self.store.transaction() as db:
            meeting = self.store._get(db, "wb_meeting", mid)
            meeting["transcript_revision_epoch"] = 5
            self.wb._save(db, meeting)
        self.learning_api(mid, token, status=409)
        current = self.learning_api(mid)
        self.assertTrue(current["restart_required"])
        self.assertNotEqual(current["retry_token"], token)
        with patch.object(self.wb.meeting_ask, "_recipient", return_value={"recipient_id": "a" * 64}):
            self.learning_api(another, other_token, status=409)
            self.assertEqual(self.learning_api(another), {"state": "unauthorized"})
        self.assertIsNone(self.tick())
        self.assertEqual(self.model.calls, [])

    def test_learning_normalizes_rewritten_subject_to_the_quoted_project(self):
        quote = LearningQuote(id=1, quote="星桥项目的交付流程确认先做归档，再做校验。")
        raw = {"entries": [draft(quote.quote, [1], key="交付流程") | {"subject": "星桥交付流程"}]}
        entries = learning_entries(raw, {1: quote}, strict=True)
        self.assertEqual([entry.subject for entry in entries], ["星桥项目"])

    def test_learning_preserves_a_quoted_mixed_language_object_span(self):
        quote = LearningQuote(id=1, quote="场景-FDE负责理解交付产品，不负责一般实施对接。")
        raw = {"entries": [draft(quote.quote, [1], key="岗位边界") | {"subject": "场景 FDE"}]}
        entries = learning_entries(raw, {1: quote}, strict=True)
        self.assertEqual([entry.subject for entry in entries], ["场景-FDE"])

    def test_learning_rejects_when_no_core_anchor_is_quoted(self):
        quote = LearningQuote(id=1, quote="星桥项目的交付流程确认先做归档，再做校验。")
        raw = {"entries": [draft(quote.quote, [1], key="发射窗口") | {
            "subject": "月面基地", "aliases": ["火星预算"]
        }]}
        self.assertEqual(learning_entries(raw, {1: quote}, strict=True), [])

    def test_learning_rejects_another_project_with_the_same_topic_or_alias(self):
        quote = LearningQuote(id=1, quote="星桥项目的交付流程确认先做归档，再做校验。")
        for subject, aliases in (("南岬交付流程", []), ("南岬项目", ["星桥项目"])):
            with self.subTest(subject=subject):
                raw = {"entries": [draft(quote.quote, [1], key="交付流程") | {
                    "subject": subject, "aliases": aliases
                }]}
                self.assertEqual(learning_entries(raw, {1: quote}, strict=True), [])

    def test_collection_keeps_a_minimal_nomination_for_reviewer_normalization(self):
        quote = LearningQuote(id=1, quote=OPENING)
        raw = {"entries": [{"kind": "rule", "text": OPENING, "evidence_ids": [1]}]}
        nominations = learning_nominations(raw, {1: quote})
        self.assertEqual(len(nominations), 1)
        self.assertEqual((nominations[0].subject, nominations[0].key), ("", ""))

    def test_one_malformed_nomination_does_not_discard_valid_candidates(self):
        quote = LearningQuote(id=1, quote=OPENING)
        raw = {"entries": [
            {"kind": "term", "text": "星桥项目使用归档口径。", "evidence_ids": [999]},
            {"kind": "rule", "text": OPENING, "evidence_ids": [1]},
        ]}
        counts = Counter()
        nominations = learning_nominations(raw, {1: quote}, counts=counts)
        self.assertEqual([item.text for item in nominations], [OPENING])
        self.assertEqual(counts["returned"], 2)

    def test_future_intent_is_not_published_as_a_confirmed_rule(self):
        self.assertTrue(surface_conflict(
            "海南承担的流程型场景扩大到利润计划。",
            "", "将来这个计划需要重新考虑。", confirmed=True))
        self.assertFalse(surface_conflict(
            "后续将重新考虑利润计划。",
            "", "将来这个计划需要重新考虑。", confirmed=True))

    def test_learning_trial_leaves_active_detection_and_verification_requests_identical(self):
        self.meeting([OPENING])
        self.drain()
        self.assertEqual([entry["text"] for entry in self.rows()], [OPENING])

        mid = self.wb.create(self.owner, NewMeeting(title="合成实时验证", data_scope="synthetic"))["id"]
        utterance = "星桥项目本场需要核对归档记录。"
        self.wb.utterance(self.owner, mid, Utterance(text=utterance))
        self.wb.capabilities["debounce_seconds"] = 0
        detection = self.wb.coordinator_work(self.agent, lane="realtime")
        segment = detection["segments"][0]
        question = {"title": "星桥项目需要查什么记录？", "evidence_need": "internal",
                    "discussion_context": [
                        {"text": utterance, "segment_id": segment["id"], "revision": segment["revision"]}]}
        verification = {"meeting": detection["meeting"], "question": question}
        researcher = Researcher(None, self.runtime.model)
        self.model.payloads = []
        self.model_reply = lambda prompt: CaptureModel.reply(prompt) if "utterances" in prompt else {"actions": []}
        with (patch.object(self.runtime, "_with_memory") as recall,
              patch.object(self.wb, "commit_detection") as commit,
              patch.object(self.wb, "stage"), patch.object(self.wb, "progress"),
              patch.object(self.wb, "finish") as finish):
            for enabled in (False, True):
                self.wb.capabilities["memory_learning_quality_trial"] = enabled
                self.runtime._coordinate(self.agent, detection)
                self.runtime._research(self.agent, verification, researcher)
            recall.assert_not_called()
            self.assertEqual((commit.call_count, finish.call_count), (2, 2))
        first_detection, first_verification, second_detection, second_verification = self.model.payloads
        self.assertEqual(first_detection, second_detection)
        self.assertEqual(first_verification, second_verification)

    def test_direct_extract_blocks_credential_derivation_rules(self):
        examples = (
            ("星桥项目的演示密码为演示编号加测试后缀。", True),
            ("星桥项目的演示密码就是测试账号的编号。", True),
            ("星桥项目密码使用双因素验证。", False),
        )
        for quote, credential in examples:
            with self.subTest(quote=quote):
                mid = self.meeting([quote])
                self.model_reply = lambda prompt, q=quote: (
                    {"entries": [draft(q, [evidence_id(prompt, q)], key="演示登录")]}
                    if evidence_id(prompt, q) else {"entries": []}
                )
                self.drain()
                self.assertEqual(quote in {row["text"] for row in self.rows()}, not credential)
                diagnostics = self.learning_diagnostics(mid)
                if credential:
                    self.assertEqual(diagnostics["rejected"].get("credential_instruction"), 1)
                else:
                    self.assertEqual(diagnostics["accepted"], 1)
        self.assertFalse(contains_credential_instruction("密码由系统管理", "密码为机密"))

    def test_direct_extract_blocks_unresolved_pronoun_references(self):
        mid = self.meeting([OPENING])
        self.model_reply = lambda prompt: {
            "entries": [draft("星桥项目的归档口径由对方先校验，再归档。", [evidence_id(prompt, OPENING)])]
        }
        self.drain()
        self.assertEqual(self.rows(), [])
        self.assertEqual(self.learning_diagnostics(mid)["rejected"].get("unresolved_reference"), 1)

    def test_direct_extract_accepts_equivalent_unit_spelling_in_single_call(self):
        statement = "星桥项目浓度超过30毫克每升时由质检组复测。"
        equivalent = statement.replace("毫克每升", "mg/L")
        self.meeting([statement])
        self.model_reply = lambda prompt: {
            "entries": [draft(equivalent, [evidence_id(prompt, statement)], key="浓度")]
        }
        self.drain()
        self.assertEqual(len(self.model.calls), 1)
        self.assertEqual([row["text"] for row in self.rows()], [equivalent])

    def test_direct_extract_cannot_change_grounded_quantity_unit_or_comparator(self):
        statement = "星桥项目浓度超过 30 毫克每升时由质检组复测。"
        for wrong in (statement.replace("毫克每升", "g/L"), statement.replace("毫克每升", "Mg/L"),
                      statement.replace("毫克每升", "mg/kg"), statement.replace("30", "31"),
                      statement.replace("超过", "低于")):
            with self.subTest(wrong=wrong):
                mid = self.meeting([statement])
                self.model_reply = lambda prompt, w=wrong: {
                    "entries": [draft(w, [evidence_id(prompt, statement)], key="浓度")]
                }
                self.drain()
                self.assertEqual(self.learning_diagnostics(mid)["rejected"].get("quantity_mismatch"), 1)
                self.assertEqual(self.rows(), [])

    def test_project_mismatch_guardrail_allows_generic_project_mentions_when_subject_is_quoted(self):
        quote = "星桥项目确认这个项目第一期由交付组负责归档。"
        mid = self.meeting([quote])
        self.model_reply = lambda prompt: {
            "entries": [draft("星桥项目第一期由交付组负责归档。", [evidence_id(prompt, quote)],
                              subject="星桥项目", key="一期归档")]
        }
        self.drain()
        self.assertEqual(len(self.rows()), 1)
        self.assertEqual(self.learning_diagnostics(mid)["rejected"], {})

        mismatch_mid = self.meeting(["星桥项目确认第一期由交付组负责归档。"])
        self.model_reply = lambda prompt: {
            "entries": [draft("南岬项目第一期由交付组负责归档。",
                              [evidence_id(prompt, "星桥项目确认第一期由交付组负责归档。")],
                              subject="南岬项目", key="一期归档")]
        }
        self.drain()
        self.assertEqual(self.learning_diagnostics(mismatch_mid)["rejected"].get("project_mismatch"), 1)

    def test_direct_extract_rejects_reversed_order_semantic_conflict(self):
        mid = self.meeting([OPENING])
        self.model_reply = lambda prompt: {
            "entries": [draft("星桥项目先归档，再校验。", [evidence_id(prompt, OPENING)])]
        }
        self.drain()
        self.assertEqual(self.rows(), [])
        self.assertEqual(self.learning_diagnostics(mid)["rejected"].get("semantic_conflict"), 1)

    def test_memory_phase_effort_is_request_scoped_for_configured_go_model(self):
        config = ModelService(provider="openai_compatible", base_url="https://opencode.ai/zen/go/v1",
                              name="deepseek-v4.1-flash", thinking="disabled")
        collect = config.payload("system", {}, memory_phase="collect")
        review = config.payload("system", {}, memory_phase="review")
        self.assertEqual(collect["thinking"], {"type": "disabled"})
        self.assertEqual((review["thinking"], review["reasoning_effort"]), ({"type": "enabled"}, "high"))
        detection_payload = config.payload("system", {}, detection=True)
        self.assertEqual(detection_payload["thinking"], {"type": "disabled"})
        self.assertNotIn("reasoning_effort", detection_payload)
        self.assertEqual(config.thinking, "disabled")

    def test_malformed_or_rate_limited_direct_extract_is_not_an_empty_success(self):
        for error, reason in ((None, "invalid_output"), (ModelHTTPError(429), "request_failed")):
            with self.subTest(reason=reason):
                mid = self.meeting([OPENING])

                def respond(_system, _prompt, **kwargs):
                    kwargs["before_dispatch"]()
                    if error:
                        raise error
                    return {"not_entries": "bad"}

                with patch.object(self.runtime.model, "call", side_effect=respond) as call:
                    self.drain()
                self.assertEqual(call.call_count, 1 if error else 2)
                with self.store.transaction() as db:
                    job = self.store._get(db, "wb_business_memory_job", self.owner["project_id"] + ":" + mid)
                self.assertEqual((job["status"], job["error"]), ("failed", reason))
                self.assertEqual(self.learning_api(mid)["state"], "failed")
                self.assertEqual(self.rows(), [])

    def test_publication_reports_unsupported_date_separately(self):
        statement = "星桥项目统一按月归档交付记录。"
        mid = self.meeting([statement])
        self.model_reply = lambda prompt: {
            "entries": [draft(statement, [evidence_id(prompt, statement)]) | {"effective_on": "2099-05-01"}]
        }
        self.drain()
        diagnostics = self.learning_diagnostics(mid)
        self.assertEqual(diagnostics["publication"].get("effective_date_not_supported"), 1)
        self.assertEqual(self.rows(), [])

    def test_old_empty_run_can_be_rechecked_without_automatic_dispatch(self):
        mid = self.meeting([OPENING])
        self.model_reply = lambda _: {"entries": []}
        self.drain()

        def can_relearn():
            return next(row["can_relearn"] for row in self.memory.settings(self.owner, self.recipient)["sources"]
                        if row["meeting_id"] == mid)

        self.assertEqual(self.learning_api(mid), {"state": "empty"})
        self.assertFalse(can_relearn())
        key = self.owner["project_id"] + ":" + mid
        with self.store.transaction() as db:
            old = self.store._get(db, "wb_business_memory_job", key)
            old["review_diagnostics"].pop("collection")
            self.store._put(db, "wb_business_memory_job", key, old)
        preview = self.learning_api(mid)
        self.assertEqual(preview["state"], "unknown")
        self.assertTrue(preview["restart_required"])
        self.assertFalse(preview["uses_archive"])
        self.assertEqual(self.learning_api(mid), preview)
        self.assertTrue(can_relearn())
        self.assertIsNone(self.tick())
        self.model_reply = self.default_reply
        self.memory.backfill(self.owner, self.recipient, [mid])
        self.drain()
        self.assertFalse(can_relearn())
        self.assertEqual([row["text"] for row in self.rows()], [OPENING])

    def test_completed_job_without_a_review_receipt_can_restart_only_once(self):
        mid = self.meeting([OPENING])
        self.model_reply = lambda _: {"entries": []}
        self.drain()
        key = self.owner["project_id"] + ":" + mid
        with self.store.transaction() as db:
            old = self.store._get(db, "wb_business_memory_job", key)
            old.pop("review_completed")
            self.store._put(db, "wb_business_memory_job", key, old)
        preview = self.learning_api(mid)
        self.assertEqual(preview["state"], "unknown")
        self.assertIsNone(self.tick())
        self.model_reply = self.default_reply
        token = preview["retry_token"]
        self.learning_api(mid, token, role="member", status=403)
        self.assertEqual(self.learning_api(mid, token)["state"], "queued")
        self.learning_api(mid, token, status=409)
        self.drain()
        self.assertEqual(self.learning_api(mid)["state"], "done")
        self.assertEqual([row["text"] for row in self.rows()], [OPENING])

    def test_missing_learning_receipt_requires_current_source_and_explicit_confirmation(self):
        mid = self.meeting([OPENING])
        key = self.owner["project_id"] + ":" + mid
        with self.store.transaction() as db:
            db.execute("DELETE FROM records WHERE kind='wb_business_memory_job' AND id=?", (key,))
        preview = self.learning_api(mid)
        self.assertEqual(preview["state"], "unknown")
        self.assertIsNone(self.tick())
        self.assertFalse(self.model.calls)
        with self.store.transaction() as db:
            source = self.store._get(db, "wb_business_memory_source", key)
            source["excluded"] = True
            self.store._put(db, "wb_business_memory_source", key, source)
        self.learning_api(mid, preview["retry_token"], status=409)
        self.assertEqual(self.learning_api(mid), {"state": "unauthorized"})
        self.assertIsNone(self.tick())

    def test_unstarted_older_trial_job_requires_explicit_relearning(self):
        mid = self.meeting([OPENING])
        key = self.owner["project_id"] + ":" + mid
        with self.store.transaction() as db:
            old = self.store._get(db, "wb_business_memory_job", key)
            old.pop("review_pipeline")
            old.update(processed=1, cursor=old["last_seq"], candidates=[{"draft": "legacy draft"}])
            self.store._put(db, "wb_business_memory_job", key, old)
        self.assertNotIn("retry_token", self.learning_api(mid))
        self.assertIsNone(self.tick())
        self.assertEqual(self.model.calls, [])
        self.assertTrue(self.learning_api(mid)["restart_required"])
        self.memory.backfill(self.owner, self.recipient, [mid])
        self.assertEqual(self.tick()["phase"], "direct_extract")
        self.drain()
        self.assertEqual([entry["text"] for entry in self.rows()], [OPENING])

    def test_opposite_orders_for_distinct_projects_do_not_conflict(self):
        first = "星桥甲项目确认交付流程先做校验，再做归档。"
        second = "星桥乙项目确认交付流程先做归档，再做校验。"
        self.meeting([first, second])
        self.model_reply = lambda prompt: {
            "entries": [
                draft(text, [ref], key="交付流程", subject=subject)
                for text, subject in ((first, "星桥甲项目"), (second, "星桥乙项目"))
                if (ref := evidence_id(prompt, text))
            ]
        }
        self.drain()
        self.assertEqual({entry["text"] for entry in self.rows()}, {first, second})

    def test_explicit_replacement_with_changed_equipment_count_supersedes_old_count(self):
        earlier = "星桥项目演示部署确认使用两台虚拟机。"
        later = "星桥项目演示部署最终改为使用三台虚拟机。"
        separate = "星桥项目演示部署值班负责人最终改为交付组。"
        self.meeting([earlier, later, separate])
        self.model_reply = lambda prompt: {
            "entries": [
                draft(earlier, [evidence_id(prompt, earlier)], key="演示部署", change="new"),
                draft(later, [evidence_id(prompt, later)], key="演示部署", change="replace"),
                draft(separate, [evidence_id(prompt, separate)], key="演示部署", change="replace"),
            ]
        }
        self.drain()
        self.assertEqual({entry["text"] for entry in self.rows()}, {later, separate})

    def test_transcript_only_is_not_delayed_by_pending_minutes(self):
        mid = self.meeting([OPENING])
        with self.store.transaction() as db:
            meeting = self.store._get(db, "wb_meeting", mid)
            meeting["summary"] = {"state": "pending"}
            self.wb._save(db, meeting)
        self.assertEqual(self.tick()["phase"], "direct_extract")
        self.assertEqual(self.model.calls[-1]["summary_hints"], [])

    def test_unverified_relearning_binds_current_archive_before_replacing_the_job(self):
        mid = self.meeting([OPENING])
        key = self.owner["project_id"] + ":" + mid
        archive = {"version": "first", "summary_hints": [], "manual_revisions": [], "verification_hints": []}
        with patch.object(self.wb, "memory_learning_sources", return_value=archive):
            self.memory.backfill(self.owner, self.recipient, [mid], allow_archive_sources=True)
            self.model_reply = lambda _: {"entries": []}
            self.drain()
            with self.store.transaction() as db:
                job = self.store._get(db, "wb_business_memory_job", key)
                job["review_diagnostics"].pop("collection")
                self.store._put(db, "wb_business_memory_job", key, job)
            preview = self.learning_api(mid)
            self.assertTrue(preview["uses_archive"])
            archive["version"] = "second"
            with self.store.transaction() as db:
                self.memory.refresh_learning_sources(db, self.store._get(db, "wb_meeting", mid))
            self.learning_api(mid, preview["retry_token"], status=409)
            self.assertIsNone(self.tick())
            current = self.learning_api(mid)
            self.assertEqual("queued", self.learning_api(mid, current["retry_token"])["state"])
            with self.store.read_transaction() as db:
                for kind in ("wb_business_memory_source", "wb_business_memory_job"):
                    self.assertEqual("second", self.store._get(db, kind, key)["archive_version"])

    def test_late_allowed_archive_restarts_definitive_reply_once(self):
        mid = self.meeting([OPENING])
        key = self.owner["project_id"] + ":" + mid
        version = {"version": "initial", "summary_hints": [], "manual_revisions": [], "verification_hints": []}
        with patch.object(self.wb, "memory_learning_sources", return_value=version):
            self.memory.backfill(self.owner, self.recipient, [mid], allow_archive_sources=True)

            def refresh_then_reply(prompt):
                self.model_reply = self.default_reply
                with self.store.transaction() as db:
                    version["version"] = "updated"
                    meeting = self.store._get(db, "wb_meeting", mid)
                    self.memory.refresh_learning_sources(db, meeting)
                return self.default_reply(prompt)

            self.model_reply = refresh_then_reply
            self.assertEqual(self.tick()["phase"], "direct_extract")
            with self.store.transaction() as db:
                job = self.store._get(db, "wb_business_memory_job", key)
                self.assertEqual((job["archive_version"], job["status"], job["processed"]),
                                 ("updated", "queued", 0))
            self.drain()
            self.assertEqual(len(self.rows()), 1)

    def test_related_minutes_withdrawal_blocks_late_reply_and_keeps_unknown_stopped(self):
        mid = self.meeting(["讨论 LumiraX 适配方案。"])
        with self.store.transaction() as db:
            meeting = self.store._get(db, "wb_meeting", mid)
            segments = final_segments(self.wb, db, meeting)
            refs = [{"segment_id": segments[0]["id"], "revision": segments[0]["revision"]}]
            meeting["summary"] = {"state": "completed", "fingerprint": transcript_fingerprint(segments),
                                  "result": {"topics": [{"text": "讨论 LumiraX。", "source_refs": refs}],
                                             "decisions": [{"text": "采用 LumiraX。", "source_refs": refs}]}}
            self.wb._save(db, meeting)
        listing = self.wb.summary_revisions(self.owner, mid)
        topic, decision = listing["points"]
        edit = dict(expected_revision=0, summary_version=listing["summary_version"], text="讨论 LuminaX。")
        preview = self.wb.edit_summary_revision(self.owner, mid, topic["anchor"],
                                                SummaryRevisionEdit(**edit, preview_if_related=True))["preview"][0]
        related = [{k: preview[k] for k in ("anchor", "expected_revision", "preview_id")}]
        self.memory.backfill(self.owner, self.recipient, [mid], allow_archive_sources=True)
        self.wb.edit_summary_revision(self.owner, mid, topic["anchor"], SummaryRevisionEdit(**edit, related=related))
        with patch("time.time", return_value=time.time() + 7):
            leased = self.memory.claim(self.agent, self.recipient)
        self.memory.check_work(self.agent, leased, self.recipient, dispatch=True)
        self.wb.edit_summary_revision(self.owner, mid, decision["anchor"],
                                      SummaryRevisionVersion(expected_revision=1), withdraw=True)
        self.assertFalse(self.memory.finish(self.agent, leased, self.recipient, entries=[]))
        self.assertIsNone(self.memory.claim(self.agent, self.recipient))
        self.assertEqual(self.memory.settings(self.owner, self.recipient)["sources"][0]["error"], "outcome_unknown")
        self.assertEqual(self.rows(), [])
        self.assertEqual(self.model.calls, [])

    def test_withdrawn_revision_invalidates_memory_learned_from_archive(self):
        self.check_revision_pruning(withdraw=True)

    def test_transcript_correction_erases_memory_dependent_on_invalidated_minutes(self):
        self.check_revision_pruning(withdraw=False)

    def check_revision_pruning(self, *, withdraw):
        mid = self.meeting([OPENING, LATER])
        anchor = "minutes-" + "a" * 24
        revised = "归档口径需以交付环节最后的确认内容为准。"
        with self.store.transaction() as db:
            final = next(segment for segment in self.store._all(db, "wb_segment") if segment["text"] == OPENING)
            record = {"anchor": anchor, "revision": 1, "text": revised, "withdrawn": False,
                      "source_refs": [{"segment_id": final["id"], "revision": final["revision"], "quote": OPENING}]}
            self.store._put(db, SUMMARY_REVISION_RECORD, mid + ":" + anchor, record)
        self.memory.backfill(self.owner, self.recipient, [mid], allow_archive_sources=True)

        def final_with_revision(prompt):
            rev_ref = evidence_id(prompt, revised)
            later_ref = evidence_id(prompt, LATER)
            if rev_ref and later_ref:
                return {"entries": [draft(LATER, [later_ref, rev_ref], key="交付流程")]}
            return {"entries": []}

        self.model_reply = final_with_revision
        self.drain()
        self.assertEqual([row["text"] for row in self.rows()], [LATER])
        self.memory.configure(self.owner, self.recipient, False)
        key = self.owner["project_id"] + ":" + mid
        if withdraw:
            self.wb.edit_summary_revision(self.owner, mid, anchor, SummaryRevisionVersion(expected_revision=1), withdraw=True)
        else:
            self.wb.correct_transcript(self.owner, mid, final["id"], TranscriptCorrection(
                expected_revision=final["revision"], text="星桥项目正在讨论交付归档有何要求。"))
        with self.store.transaction() as db:
            self.assertNotIn("candidates", self.store._get(db, "wb_business_memory_job", key))
            self.assertFalse(any(LATER in entry["text"]
                                 for entry in self.store._all(db, "wb_business_memory_entry")))
        self.assertEqual(self.rows(), [])

    def test_archive_authorization_revocation_invalidates_inflight_work_and_preserves_transcript_grant(self):
        mid = self.meeting([OPENING])
        self.memory.backfill(self.owner, self.recipient, [mid], allow_archive_sources=True)
        leased = self.memory.claim(self.agent, self.recipient)
        self.memory.check_work(self.agent, leased, self.recipient, dispatch=True)
        state = self.memory.configure(self.owner, self.recipient, True, allow_archive_sources=False)
        self.assertFalse(state["archive_sources_allowed"])
        job, = state["sources"]
        self.assertEqual(job["error"], "outcome_unknown")
        with self.assertRaises(LiveError):
            self.memory.check_work(self.agent, leased, self.recipient)
        self.assertEqual(self.model.calls, [])
        with self.assertRaisesRegex(LiveError, "确认重发"):
            self.memory.backfill(self.owner, self.recipient, [mid])
        receipt = self.learning_api(mid)
        self.assertEqual(receipt["state"], "outcome_unknown")
        self.assertFalse(receipt["uses_archive"])
        self.assertEqual(self.learning_api(mid, receipt["retry_token"])["state"], "queued")
        self.drain()
        self.assertEqual([row["text"] for row in self.rows()], [OPENING])

    def test_late_archive_cannot_unpause_automatic_opt_out(self):
        mid = self.meeting([OPENING])
        key = self.owner["project_id"] + ":" + mid
        version = {"version": "new", "summary_hints": [], "manual_revisions": [], "verification_hints": []}
        self.memory.configure(self.owner, self.recipient, True, learn_completed=True)
        with self.store.transaction() as db:
            source = self.store._get(db, "wb_business_memory_source", key)
            source.update(automatic=True, allow_archive_sources=True, archive_version="old")
            self.store._put(db, "wb_business_memory_source", key, source)
        self.memory.configure(self.owner, self.recipient, True, learn_completed=False)
        with patch.object(self.wb, "memory_learning_sources", return_value=version):
            with self.store.transaction() as db:
                self.memory.refresh_learning_sources(db, self.store._get(db, "wb_meeting", mid))
                self.assertEqual(self.store._get(db, "wb_business_memory_job", key)["status"], "paused")
            self.assertIsNone(self.tick())
        self.assertEqual(self.model.calls, [])

    def test_exclusion_during_direct_extract_drops_in_flight_reply(self):
        mid = self.meeting([OPENING])

        def exclude_then_reply(prompt):
            self.memory.exclude(self.owner, mid, True)
            return self.default_reply(prompt)

        self.model_reply = exclude_then_reply
        self.assertEqual(self.tick()["phase"], "direct_extract")
        self.drain()
        self.assertEqual(self.rows(), [])
        with self.store.transaction() as db:
            key = self.owner["project_id"] + ":" + mid
            job = self.store._get(db, "wb_business_memory_job", key)
            self.assertNotIn("candidates", job)
            self.assertNotIn("reviewed", job)

    def test_live_meeting_pauses_direct_learning_until_meeting_ends(self):
        mid = self.meeting([OPENING])
        active_mid = self.wb.create(self.owner, NewMeeting(title="合成实时会议", data_scope="synthetic"))["id"]
        self.assertIsNone(self.tick())
        self.assertEqual(self.model.calls, [])
        self.wb.control(self.owner, active_mid, "end")
        self.drain()
        self.assertEqual([row["text"] for row in self.rows()], [OPENING])

    def test_legacy_automatic_is_hidden_until_rechecked_without_a_new_grant(self):
        self.wb.capabilities["memory_learning_quality_trial"] = False
        mid = self.meeting([OPENING])
        self.drain()
        row, = self.rows()
        key = self.owner["project_id"] + ":" + mid
        with self.store.transaction() as db:
            grant = self.store._get(db, "wb_business_memory_source", key)["grant_id"]
        self.wb.capabilities["memory_learning_quality_trial"] = True
        self.assertEqual(self.rows(), [])
        self.assertIsNone(self.tick())  # Opening the upgraded app does not replay a completed meeting.
        self.memory.backfill(self.owner, self.recipient, [mid])
        self.drain()
        refreshed, = self.rows()
        self.assertEqual(refreshed["id"], row["id"])
        with self.store.transaction() as db:
            source = self.store._get(db, "wb_business_memory_source", key)
            self.assertEqual(source["grant_id"], grant)
            source["permission"] = "superseded-permission"
            self.store._put(db, "wb_business_memory_source", key, source)
        # The owner may see a frozen placeholder, never the old rule or an enabled send path.
        self.assertFalse(any(item["text"] or item["status"] != "unavailable" for item in self.rows()))
        self.memory.configure(self.owner, self.recipient, True, artifact_contract=1)
        with self.store.read_transaction() as db:
            self.assertIsNone(self.memory.artifact_selection(db, self.owner["project_id"], self.recipient, "星桥项目归档口径"))
        self.assertIsNone(self.tick())
        with self.store.transaction() as db:
            self.assertEqual(self.store._get(db, "wb_business_memory_source", key)["grant_id"], grant)


if __name__ == "__main__":
    unittest.main()
