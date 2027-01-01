"""V3.1 Stage B (F4 / §9.3 / M32 / M33) mid-meeting local-only switch & native stop receipt tests.

All fixtures are 100% synthetic. All loopback HTTP stubs use tests/loopback_http.py.
"""

from __future__ import annotations

import hashlib
from http.server import BaseHTTPRequestHandler
import json
import os
from pathlib import Path
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

import requests

from live.speech_settings import TEST_SAMPLE_VERSION
from live.store import LiveError
from live.workbench_contracts import (
    AudioEvent,
    AudioImport,
    AudioImportFinish,
    AudioImportResume,
    MeetingPermissionsUpdate,
    NewMeeting,
    NewQuestion,
    SpeechAuthorization,
    Utterance,
)
from live.workbench_runtime import WorkbenchRuntime
from live_api import create_app
from tests.loopback_http import LoopbackThreadingHTTPServer


class _OutboundAuditHandler(BaseHTTPRequestHandler):
    """Records every external model/search HTTP request hitting the loopback stub."""

    def log_message(self, fmt, *args):  # noqa: D401
        return

    def do_POST(self):
        length = int(self.headers.get("Content-Length", "0"))
        raw = self.rfile.read(length) if length > 0 else b""
        with self.server.audit_lock:
            self.server.recorded_requests.append({
                "path": self.path,
                "body": raw.decode("utf-8", errors="replace"),
            })
        if "/search" in self.path:
            payload = {"results": [{"url": "https://example.org/spec", "title": "合成规范", "content": "合成公开正文。" * 6}]}
        else:
            reply = getattr(self.server, "reply", {"entries": [], "ok": True})
            if callable(reply):
                reply = reply(json.loads(json.loads(raw)["messages"][-1]["content"]))
            payload = {
                "id": "chatcmpl-synthetic",
                "object": "chat.completion",
                "choices": [{
                    "index": 0,
                    "finish_reason": "stop",
                    "message": {"role": "assistant", "content": json.dumps(reply)},
                }],
                "usage": {"prompt_tokens": 12, "completion_tokens": 8, "total_tokens": 20},
            }
        encoded = json.dumps(payload).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(encoded)))
        self.end_headers()
        self.wfile.write(encoded)


class LocalOnlyStopReceiptTest(unittest.TestCase):
    speech_token = "fixture-speech-token-v31"
    now = "2026-12-30T04:20:00Z"

    def setUp(self):
        if "draft" in self._testMethodName or "post_minutes" in self._testMethodName:
            self.enterContext(patch.dict(os.environ, {"VERA_MINUTES_V2": "1"}))
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

        self.stub = LoopbackThreadingHTTPServer(("127.0.0.1", 0), _OutboundAuditHandler)
        self.stub.request_queue_size = 128
        self.stub.audit_lock = threading.Lock()
        self.stub.recorded_requests = []
        self.stub_thread = threading.Thread(target=self.stub.serve_forever, daemon=True)
        self.stub_thread.start()
        self.addCleanup(self._stop_stub)

        self.stub_base = f"http://127.0.0.1:{self.stub.server_port}"
        self.settings_path = self.root / "providers.json"
        verified = {
            "text": "语音转写，完整识别",
            "duration_ms": 1200,
            "tested_at": 1.0,
            "sample_version": TEST_SAMPLE_VERSION,
        }
        self.settings_path.write_text(json.dumps({
            "revision": 1,
            "model": {},
            "search": {},
            "speech": {
                "live_provider": "dashscope",
                "file_provider": "deepseek",
                "fallback_to_apple": True,
                "providers": {
                    "dashscope": {"base_url": "https://dashscope.aliyuncs.com", "api_key": "fixture-dash-key"},
                    "deepseek": {"api_key": "fixture-ds-key"},
                },
                "verification": {
                    "dashscope": {"live": verified, "file": verified},
                    "deepseek": {"file": verified},
                },
            },
        }), encoding="utf-8")

        self.db_path = self.root / "state.sqlite3"
        self.meetings_dir = self.root / "meetings"

        orig_send = requests.Session.send
        stub_base = self.stub_base

        def _redirect_external_to_loopback(session, prepared, **kwargs):
            url = prepared.url or ""
            if url.startswith("https://api.tavily.com"):
                prepared = prepared.copy()
                prepared.url = f"{stub_base}/search"
                return orig_send(session, prepared, **kwargs)
            if url.startswith(stub_base):
                return orig_send(session, prepared, **kwargs)
            raise AssertionError(f"Blocked non-loopback external request in test: {url}")

        send_patch = patch("requests.Session.send", _redirect_external_to_loopback)
        send_patch.start()
        self.addCleanup(send_patch.stop)

        self.app, self.wb, self.client, self.owner, self.agent = self._boot_app(seed=True)
        self.owner_headers = {"Authorization": f"Bearer {self.owner_token}"}
        self.agent_headers = {"Authorization": f"Bearer {self.agent_token}"}
        self.native_headers = {**self.agent_headers, "X-ZSJH-Speech-Token": self.speech_token}
        draft = self.app.extensions["workbench_settings"].current.model_dump()
        draft["model"].update(
            enabled=True,
            provider="openai_compatible",
            base_url=f"{self.stub_base}/v1",
            name="synthetic-chat-v1",
            api_key="fixture-model-key",
        )
        draft["search"].update(
            enabled=True,
            provider="tavily",
            base_url="https://api.tavily.com",
            use_model_key=False,
            api_key="fixture-search-key",
        )
        save_resp = self.client.put("/live/v2/settings", headers=self.owner_headers, json=draft)
        self.assertEqual(save_resp.status_code, 200, save_resp.get_json())

    def _stop_stub(self):
        self.stub.shutdown()
        self.stub.server_close()
        self.stub_thread.join(timeout=2)

    def _boot_app(self, *, seed: bool):
        with patch.dict(os.environ, {}, clear=False):
            app = create_app(self.db_path, {
                "TESTING": True,
                "WORKBENCH_SETTINGS_PATH": self.settings_path,
                "WORKBENCH_ROOT": self.meetings_dir,
                "WORKBENCH_SPEECH_TOKEN": self.speech_token,
                "WORKBENCH_CAPABILITIES": {
                    "audio_enabled": True,
                    "live_asr_refinement": True,
                    "debounce_seconds": 0,
                    "memory_learning_quality_trial": True,
                },
            })
        wb = app.extensions["workbench"]
        store = wb.store
        if seed:
            members = store.seed(fixture=True)["members"]
            self.owner_token = members[0]["token"]
            self.agent_token = members[-1]["token"]
        owner = store.authenticate(self.owner_token)
        agent = store.authenticate(self.agent_token)
        return app, wb, app.test_client(), owner, agent

    def _recipients(self, client=None):
        c = client or self.client
        caps = c.get("/live/v2/home", headers=self.owner_headers).get_json()["capabilities"]
        return caps["model_consent"]["recipient_id"], caps["search_consent"]["recipient_id"]

    def _create_external_meeting(self, title="星桥合成评审会"):
        model_rec, search_rec = self._recipients()
        resp = self.client.post("/live/v2/meetings", headers=self.owner_headers, json={
            "title": title,
            "data_scope": "real",
            "permissions": {
                "model": True,
                "model_recipient": model_rec,
                "search": True,
                "auto_search": True,
                "search_recipient": search_rec,
                "auto_summary": True,
            },
        })
        self.assertEqual(resp.status_code, 201, resp.get_json())
        return resp.get_json()["id"], model_rec, search_rec

    def _start_cloud_live_capture(self, mid: str, epoch: str = "run-cloud-1"):
        rev = self.wb.provider_settings.current.revision
        auth = self.client.put(
            f"/live/v2/meetings/{mid}/speech-authorization",
            headers=self.owner_headers,
            json={"provider": "dashscope", "kind": "live", "sources": ["system"], "revision": rev, "source_revision": 0},
        )
        self.assertEqual(auth.status_code, 200, auth.get_json())
        rec = self.client.post(
            f"/internal/live/v2/meetings/{mid}/recordings",
            headers=self.native_headers,
            json={
                "provider": "dashscope",
                "recording_id": epoch,
                "sources": ["system"],
                "settings_revision": rev,
                "source_revision": 0,
            },
        )
        self.assertEqual(rec.status_code, 200, rec.get_json())
        sess = self.client.post(
            f"/live/v2/meetings/{mid}/speech-session",
            headers=self.native_headers,
            json={"kind": "live", "task_id": epoch, "sources": ["system"]},
        )
        self.assertEqual(sess.status_code, 200, sess.get_json())

    def _post_choice(self, enabled=True):
        defaults = self.client.get("/live/v2/settings", headers=self.owner_headers).json["meeting_defaults"]
        pref = defaults["post_minutes"]
        return {"enabled": enabled, "version": pref["version"], "recipient": pref["recipient"] if enabled else None}

    def _new_post_meeting(self, *, model=True, enabled=True):
        choice = self._post_choice(enabled)
        result = self.client.post("/live/v2/meetings", headers=self.owner_headers, json={
            "title": "合成自动整理", "post_minutes": choice,
            "permissions": {"model": model, "model_recipient": self._recipients()[0] if model else None,
                            "auto_summary": False},
        })
        self.assertEqual(result.status_code, 201, result.json)
        self.assertNotIn("post_minutes", result.json)
        return result.json["id"]

    def _toggle_post(self, enabled):
        response = self.client.put("/live/v2/settings/post-minutes", headers=self.owner_headers,
                                   json=self._post_choice(enabled))
        self.assertEqual(response.status_code, 200, response.json)
        self.assertEqual(response.json["meeting_defaults"]["post_minutes"]["enabled"], enabled)

    def _ended_with_restricted_text(self, *, restore, before=False, managed=None):
        if managed is not None:
            mid = self._new_post_meeting(enabled=managed)
            recipient = self._recipients()[0]
        else:
            mid, recipient, _ = self._create_external_meeting()
        base = f"/live/v2/meetings/{mid}"
        if before:
            self.wb.utterance(self.owner, mid, Utterance(segment_id="before", text="合成前段。"))
        response = self.client.post(base + "/local-only", headers=self.owner_headers, json={})
        self.assertEqual(response.status_code, 200)
        receipt = self.client.post(base + "/local-only/receipt", headers=self.native_headers, json={
            "meeting_id": mid, "capture_epoch": "idle", "cloud_stopped": True,
            "buffer_cleared": True, "fallback_provider": "qwen_local",
        })
        self.assertEqual(receipt.status_code, 200, receipt.json)
        self.wb.utterance(self.owner, mid, Utterance(segment_id="local", text="保密样例。"))
        if restore:
            restored = self.client.post(base + "/local-only/resume", headers=self.owner_headers,
                                        json={"resume_text_model": True, "model_recipient": recipient})
            self.assertEqual(restored.status_code, 200, restored.json)
            self.wb.utterance(self.owner, mid, Utterance(segment_id="open", text="公开样例。"))
        self.wb.control(self.owner, mid, "end")
        return base

    def test_post_minutes_full_transcript_on_end_and_no_second_run(self):
        self.enterContext(patch.dict(os.environ, {"ZSJH_WB_MODEL_REQUEST_LIMIT": "unlimited"}))
        runtime = WorkbenchRuntime.configured(self.wb)
        self.addCleanup(runtime.close)
        for mode in ("local", "plain", "stop", "resume"):
            with self.subTest(mode=mode):
                self.stub.recorded_requests.clear()
                if mode in ("stop", "resume"):
                    base = self._ended_with_restricted_text(restore=mode == "resume", before=True, managed=True)
                    mid = base.split("/")[-1]
                else:
                    mid = self._new_post_meeting(model=mode == "plain")
                    base = f"/live/v2/meetings/{mid}"
                    self.wb.utterance(self.owner, mid, Utterance(segment_id="a", text="合成前段。"))
                    self.wb.control(self.owner, mid, "end")
                self.assertFalse(self.stub.recorded_requests)
                def reply(data):
                    if mode in ("plain", "local"):
                        return {"markdown": "## 合成前段整理\n\n合成前段。"}
                    if "items" in data:
                        return {"overview": "合成前段整理。", "revisions": []}
                    if "topics" in data:
                        return {"checked": [1], "gaps": []}
                    return {"topics": [{"title": "合成议题", "body": "合成前段和保密样例。",
                                        "evidence_ids": [1, 2, 3] if mode == "resume" else [1, 2]}]}
                self.stub.reply = reply
                work = self.wb.summary_work(self.agent)
                self.assertIsNotNone(work)
                self.assertEqual(work["meeting"]["summary"]["attempt"]["trigger"], "automatic")
                runtime._summarize(self.agent, work)
                requests = [str(json.loads(v["body"])) for v in self.stub.recorded_requests]
                self.assertTrue(requests)
                self.assertIn("合成前段", requests[0])
                if mode in ("stop", "resume"):
                    self.assertIn("保密样例", requests[0])
                if mode == "resume":
                    self.assertIn("公开样例", requests[0])
                page = self.client.get(base + "/minutes", headers=self.owner_headers).json
                self.assertIn("合成前段整理", page.get("draft", {}).get("markdown", ""))
                self.assertEqual(bool(page.get("private_draft")), mode != "plain")
                self.wb.archive_meeting(mid)
                self.assertIsNone(self.wb.summary_work(self.agent))

    def test_post_minutes_revoke_before_claim_no_resurrection_and_manual_retry(self):
        base = self._ended_with_restricted_text(restore=False, managed=True)
        stale = self._post_choice()
        self._toggle_post(False)
        self.assertEqual(self.client.put("/live/v2/settings/post-minutes", headers=self.owner_headers,
                                         json=stale).status_code, 409)
        self._toggle_post(True)
        self.assertIsNone(self.wb.summary_work(self.agent))
        self._toggle_post(False)
        page = self.client.get(base + "/minutes", headers=self.owner_headers).json
        response = self.client.post(base + "/minutes/runs", headers=self.owner_headers, json={
            "mode": "draft", "scope": "all", "scope_version": page["draft_scope"]["version"]})
        self.assertEqual(response.status_code, 202, response.json)
        self.assertTrue(self.wb.summary_work(self.agent)["draft_only"])

    def test_post_minutes_revoke_after_claim_blocks_dispatch_and_late_write(self):
        base = self._ended_with_restricted_text(restore=False, managed=True)
        work = self.wb.summary_work(self.agent)
        self.wb.check_summary_work(self.agent, work, dispatch="unknown")
        self._toggle_post(False)
        with self.assertRaises(LiveError):
            self.wb.check_summary_work(self.agent, work, dispatch="unknown")
        with self.assertRaises(LiveError):
            self.wb.finish_summary(self.agent, work, {"draft": "迟到的结果。"})
        self.assertNotIn("draft", self.client.get(base + "/minutes", headers=self.owner_headers).json)

    def test_post_minutes_enable_live_text_for_same_recipient_preserves_both_segments(self):
        mid = self._new_post_meeting(model=False)
        self.wb.utterance(self.owner, mid, Utterance(segment_id="first", text="合成发言甲。"))
        response = self.client.post(f"/live/v2/meetings/{mid}/permissions", headers=self.owner_headers,
                                    json={"model": True, "model_recipient": self._recipients()[0],
                                          "search": False, "auto_search": False, "auto_summary": False})
        self.assertEqual(response.status_code, 200, response.json)
        self.assertTrue(response.json["post_minutes_enabled"])
        self.wb.utterance(self.owner, mid, Utterance(segment_id="second", text="合成发言乙。"))
        self.wb.control(self.owner, mid, "end")
        work = self.wb.summary_work(self.agent)
        self.assertEqual(work["meeting"]["summary"]["attempt"]["trigger"], "automatic")
        self.assertEqual([s["text"] for s in work["segments"]], ["合成发言甲。", "合成发言乙。"])

    def test_post_minutes_first_suggestion_uses_effective_legacy_mode_after_rotation(self):
        response = self.client.put("/live/v2/settings/meeting-defaults", headers=self.owner_headers, json={
            "model": True, "model_recipient": self._recipients()[0], "auto_summary": True})
        self.assertTrue(response.json["meeting_defaults"]["post_minutes"]["suggested"])
        config = self.wb.provider_settings.current.model_dump()
        config["model"]["api_key"] = "another-fixture-key"
        updated = self.client.put("/live/v2/settings", headers=self.owner_headers, json=config)
        home = self.client.get("/live/v2/home", headers=self.owner_headers)
        for source in (updated.json, home.json["capabilities"]):
            defaults = source["meeting_defaults"]
            self.assertTrue(defaults["model_recipient_changed"])
            post = defaults["post_minutes"]
            self.assertFalse(post["configured"])
            self.assertFalse(post["suggested"])
            self.assertFalse(post["enabled"])

    def test_post_minutes_changed_recipient_and_old_anonymous_clients(self):
        mid = self._new_post_meeting(model=False)
        self.wb.utterance(self.owner, mid, Utterance(segment_id="p", text="合成本机发言。"))
        old = self._post_choice()
        config = self.wb.provider_settings.current.model_dump()
        config["model"]["api_key"] = "another-fixture-key"
        response = self.client.put("/live/v2/settings", headers=self.owner_headers, json=config)
        self.assertTrue(response.json["meeting_defaults"]["post_minutes"]["changed"])
        self.assertEqual(self.client.put("/live/v2/settings/post-minutes", headers=self.owner_headers,
                                         json=old).status_code, 409)
        self.wb.control(self.owner, mid, "end")
        self._toggle_post(True)
        self.assertIsNone(self.wb.summary_work(self.agent))
        self._ended_with_restricted_text(restore=False)
        self.assertIsNone(self.wb.summary_work(self.agent))
        self.assertFalse(self.stub.recorded_requests)

    def test_post_minutes_first_setup_respects_saved_off_and_owner_boundaries(self):
        model = self._recipients()[0]
        resp = self.client.put("/live/v2/settings/meeting-defaults", headers=self.owner_headers, json={
            "model": True, "model_recipient": model, "auto_summary": False})
        self.assertFalse(resp.json["meeting_defaults"]["post_minutes"]["suggested"])
        choice = self._post_choice()
        self.assertEqual(self.client.put("/live/v2/settings/post-minutes", headers=self.agent_headers,
                                         json=choice).status_code, 403)
        for extra in ({"input_kind": "audio_file"}, {"data_scope": "synthetic"}):
            result = self.client.post("/live/v2/meetings", headers=self.owner_headers,
                                      json={"title": "合成例外", "post_minutes": choice, **extra})
            self.assertIn(result.status_code, (400, 409))
        self.assertEqual(self._post_choice(), choice)

    def _end_before_stop_receipt(self):
        mid = self._new_post_meeting()
        base = f"/live/v2/meetings/{mid}"
        self.wb.utterance(self.owner, mid, Utterance(segment_id="before", text="合成停发。"))
        self.assertEqual(self.client.post(base + "/local-only", headers=self.owner_headers, json={}).status_code, 200)
        self.wb.control(self.owner, mid, "end")
        self.assertIsNone(self.wb.summary_work(self.agent))
        self.assertFalse(self.stub.recorded_requests)
        return mid

    def _post_receipt(self, mid):
        response = self.client.post(f"/live/v2/meetings/{mid}/local-only/receipt",
            headers=self.native_headers, json={"meeting_id": mid, "capture_epoch": "idle",
                "cloud_stopped": True, "buffer_cleared": True, "fallback_provider": "qwen_local"})
        self.assertEqual(response.status_code, 200, response.json)

    def test_post_minutes_delayed_stop_receipt_consumed_once(self):
        mid = self._end_before_stop_receipt()
        self._post_receipt(mid)
        work = self.wb.summary_work(self.agent)
        self.assertIsNotNone(work)
        self._post_receipt(mid)
        self.wb.check_summary_work(self.agent, work)
        self.assertIsNone(self.wb.summary_work(self.agent))

    def test_post_minutes_stop_timeout_or_restart_never_replays(self):
        mid = self._end_before_stop_receipt()
        self.wb.mark_local_only_unverified(self.agent, mid)
        self._post_receipt(mid)
        self.assertIsNone(self.wb.summary_work(self.agent))
        mid = self._end_before_stop_receipt()
        with patch.object(self.wb, "boot_id", "other-boot"):
            self._post_receipt(mid)
            self.assertIsNone(self.wb.summary_work(self.agent))
        self.assertFalse(self.stub.recorded_requests)

    def test_post_minutes_existing_document_fences_queued_job(self):
        base = self._ended_with_restricted_text(restore=True, managed=True)
        mid = base.split("/")[-1]
        with self.wb.store.transaction() as db:
            db.execute("INSERT INTO wb_minutes_draft(project,mid,owner,rev,input,body,manual) VALUES(?,?,?,1,?,?,1)",
                       (self.owner["project_id"], mid, self.owner["id"], "synthetic", "合成手改正文"))
        self.assertIsNone(self.wb.summary_work(self.agent))
        self.assertFalse(self.stub.recorded_requests)
        with self.wb.store.read_transaction(fenced=True) as db:
            self.assertEqual(db.execute("SELECT body FROM wb_minutes_draft WHERE mid=?", (mid,)).fetchone()[0],
                             "合成手改正文")

    def test_post_minutes_off_survives_restore_and_passive_archive(self):
        base = self._ended_with_restricted_text(restore=True, managed=False)
        self._toggle_post(True)
        self.wb.archive_meeting(base.split("/")[-1])
        self.assertIsNone(self.wb.summary_work(self.agent))
        self.assertFalse(self.stub.recorded_requests)

    def test_deferred_post_minutes_end_revoke_and_delayed_stop(self):
        self.wb.background_archives = object()
        mid = self._new_post_meeting(model=False)
        self.wb.utterance(self.owner, mid, Utterance(segment_id="d1", text="延迟归档合成发言。"))
        self.wb.control(self.owner, mid, "end")
        self.assertIsNone(self.wb.summary_work(self.agent))
        self.wb.archive_meeting(mid, pending="reading")
        work = self.wb.summary_work(self.agent)
        self.assertIsNotNone(work)
        self.assertEqual(work["meeting"]["summary"]["attempt"]["trigger"], "automatic")
        self.wb.archive_meeting(mid)
        self.assertIsNone(self.wb.summary_work(self.agent))

        mid2 = self._new_post_meeting(model=False)
        self.wb.utterance(self.owner, mid2, Utterance(segment_id="d2", text="撤权前合成发言。"))
        self.wb.control(self.owner, mid2, "end")
        self._toggle_post(False)
        self.wb.archive_meeting(mid2, pending="reading")
        self.assertIsNone(self.wb.summary_work(self.agent))
        self._toggle_post(True)

        mid3 = self._new_post_meeting()
        self.wb.utterance(self.owner, mid3, Utterance(segment_id="d3", text="停发后归档。"))
        self.assertEqual(self.client.post(f"/live/v2/meetings/{mid3}/local-only", headers=self.owner_headers, json={}).status_code, 200)
        self.wb.control(self.owner, mid3, "end")
        self.wb.archive_meeting(mid3, pending="reading")
        self.assertIsNone(self.wb.summary_work(self.agent))
        self._post_receipt(mid3)
        self.assertIsNotNone(self.wb.summary_work(self.agent))

        mid4 = self._new_post_meeting()
        self.wb.utterance(self.owner, mid4, Utterance(segment_id="d4", text="先收执后归档。"))
        self.assertEqual(self.client.post(f"/live/v2/meetings/{mid4}/local-only", headers=self.owner_headers, json={}).status_code, 200)
        self.wb.control(self.owner, mid4, "end")
        self._post_receipt(mid4)
        self.assertIsNone(self.wb.summary_work(self.agent))
        self.wb.archive_meeting(mid4, pending="reading")
        self.assertIsNotNone(self.wb.summary_work(self.agent))

    def test_draft_scope_wire_and_owner_only_descendants(self):
        base = self._ended_with_restricted_text(restore=False, before=True)
        def view(suffix=""):
            return self.client.get(base + "/minutes" + suffix, headers=self.owner_headers).json
        scope = view()["draft_scope"]
        self.assertEqual(scope["total"], 2)
        def reply(data):
            if "items" in data:
                return {"overview": "合成前段整理。", "revisions": []}
            if "topics" in data:
                return {"checked": [1], "gaps": []}
            return {"topics": [{"title": "合成议题", "body": "合成前段和保密样例。", "evidence_ids": [1, 2]}]}
        self.stub.reply = reply
        runtime = WorkbenchRuntime.configured(self.wb)
        self.addCleanup(runtime.close)
        response = self.client.post(base + "/minutes/runs", headers=self.owner_headers, json={
            "mode": "draft", "scope": "all", "scope_version": scope["version"]})
        self.assertEqual(response.status_code, 202)
        work = self.wb.summary_work(self.agent)
        runtime._summarize(self.agent, work)
        requests = [str(json.loads(v["body"])) for v in self.stub.recorded_requests]
        self.assertEqual(len(requests), 3)
        for request in requests:
            self.assertIn("合成前段", request)
            self.assertIn("保密样例", request)
        page = view()
        self.assertEqual(page["draft_delivery"]["state"], "dispatched")
        self.assertTrue(page["private_draft"])
        self.assertIn("合成前段整理", page["draft"]["markdown"])
        self.assertNotIn("draft", view("?display_shared=1"))
        self.assertNotIn("draft_scope", view("?display_shared=1"))
        saved = self.client.put(base + "/minutes/draft", headers=self.owner_headers,
                                json={"revision": page["draft"]["revision"], "markdown": "合成手改。"})
        self.assertEqual(saved.status_code, 200, saved.json)
        self.assertEqual(view()["draft"]["markdown"], "合成手改。")
        with self.wb.store.read_transaction(fenced=True) as db:
            self.assertIsNone(db.execute("SELECT body FROM wb_minutes_draft WHERE mid=? AND owner=?",
                                        (work["meeting"]["id"], self.owner["id"])).fetchone())

    def test_draft_only_disputed_turn_is_marked_not_dropped(self):
        base = self._ended_with_restricted_text(restore=False)
        mid = base.split("/")[-1]
        with self.wb.store.transaction() as db:
            key = f"{mid}:manual:{self.owner['id']}:local"
            turn = self.wb.store._get(db, "wb_segment", key)
            turn["transcript_disputed"] = True
            self.wb.store._put(db, "wb_segment", key, turn)
        scope = self.client.get(base + "/minutes", headers=self.owner_headers).json["draft_scope"]
        response = self.client.post(base + "/minutes/runs", headers=self.owner_headers, json={
            "mode": "draft", "scope": "all", "scope_version": scope["version"]})
        self.assertEqual(response.status_code, 202, response.json)
        work = self.wb.summary_work(self.agent)
        self.assertTrue(work["segments"][0]["transcript_disputed"])
        self.wb.check_summary_work(self.agent, work)

    def test_draft_cancel_after_handoff_requires_confirmation_and_rejects_late_write(self):
        base = self._ended_with_restricted_text(restore=True)
        def view():
            return self.client.get(base + "/minutes", headers=self.owner_headers).json
        def start():
            return self.client.post(base + "/minutes/runs", headers=self.owner_headers, json={
                "scope": "all", "mode": "draft", "scope_version": view()["draft_scope"]["version"]})
        self.assertEqual(start().status_code, 202)
        work = self.wb.summary_work(self.agent)
        self.wb.check_summary_work(self.agent, work, dispatch="unknown")
        m = work["meeting"]
        self.assertEqual(self.wb.cancel_minutes(self.owner, m["id"], m["summary"]["generation"]), "outcome_unknown")
        with self.assertRaises(LiveError):
            self.wb.check_summary_work(self.agent, work, dispatch="unknown")
        with self.assertRaises(LiveError):
            self.wb.finish_summary(self.agent, work, {"draft": "迟到的结果。"})
        self.assertNotIn("draft", view())
        self.assertEqual(view()["draft_delivery"]["state"], "unknown")
        self.assertEqual(start().status_code, 409)
        self.assertEqual(self.stub.recorded_requests, [])

    def test_one_draft_scope_does_not_restore_channels_or_bypass_restart(self):
        base = self._ended_with_restricted_text(restore=False)
        scope = self.client.get(base + "/minutes", headers=self.owner_headers).json["draft_scope"]
        self.assertEqual(scope["total"], 1)
        body = {"mode": "draft", "scope": "all", "scope_version": scope["version"]}
        def run(**changes):
            return self.client.post(base + "/minutes/runs", headers=self.owner_headers, json={**body, **changes})
        self.assertEqual(run(mode="verify").status_code, 400)
        self.assertEqual(run(scope="authorized").status_code, 400)
        self.assertEqual(run(scope_version="stale").status_code, 409)
        self.assertEqual(run().status_code, 202)
        work = self.wb.summary_work(self.agent)
        self.assertEqual([s["text"] for s in work["segments"]], ["保密样例。"])
        self.wb.check_summary_work(self.agent, work)
        self.assertTrue(self.client.get(base + "/local-only", headers=self.owner_headers).json["active"])
        with patch.object(self.wb, "boot_id", "another-boot"):
            with self.assertRaises(LiveError):
                self.wb.check_summary_work(self.agent, work)
        self.wb.finish_summary(self.agent, work, {"draft": "仅本场纪要。"})
        self.assertEqual(run().status_code, 409)
        self.assertTrue(self.client.get(base + "/local-only", headers=self.owner_headers).json["active"])

    def test_all_transcript_regeneration_preserves_manual_draft(self):
        base = self._ended_with_restricted_text(restore=True)
        def page():
            return self.client.get(base + "/minutes", headers=self.owner_headers).json
        def generate(text):
            scope = page()["draft_scope"]
            result = self.client.post(base + "/minutes/runs", headers=self.owner_headers, json={
                "mode": "draft", "scope": "all", "scope_version": scope["version"],
            })
            self.assertEqual(result.status_code, 202, result.json)
            work = self.wb.summary_work(self.agent)
            self.assertEqual([s["text"] for s in work["segments"]], ["保密样例。", "公开样例。"])
            self.wb.finish_summary(self.agent, work, {"draft": text})
        def update(**values):
            resp = self.client.put(base + "/minutes/draft", headers=self.owner_headers,
                                   json={"revision": page()["draft"]["revision"], **values})
            self.assertEqual(resp.status_code, 200, resp.json)
        generate("首稿。")
        update(markdown="手改正文。")
        # Simulate an ordinary manual baseline from an earlier build.
        with self.wb.store.transaction() as db:
            from live.minutes_document import set_document_privacy
            m = self.wb._meeting(db, self.owner, base.split("/")[-1], True)
            set_document_privacy(db, m, self.owner["id"], current=False, suggestion=False)
            self.wb._save(db, m)
        generate("新受限稿。")
        self.assertEqual(page()["draft"]["markdown"], "手改正文。")
        self.assertEqual(page()["draft"]["suggestion"], "新受限稿。")
        self.assertTrue(self.client.get(base + "/local-only", headers=self.owner_headers).json["post_meeting_restricted_locked"])
        update(dismiss_suggestion=True)
        self.assertFalse(page().get("private_draft"))
        self.assertIsNone(page()["draft"]["suggestion"])
        generate("受限新建议。")
        revision = page()["draft"]["revision"]
        with self.wb.store.transaction() as db:
            db.execute("UPDATE wb_minutes_draft SET suggestion_input='stale' WHERE mid=?", (base.split("/")[-1],))
        self.assertIsNone(page()["draft"]["suggestion"])
        for text in ("受限新建议。", "手改后的建议。"):
            r = self.client.put(base + "/minutes/draft", headers=self.owner_headers,
                                json={"revision": revision, "markdown": text, "from_suggestion": True})
            self.assertEqual(r.status_code, 409)
        self.assertEqual(page()["draft"]["markdown"], "手改正文。")
        generate("受限新建议。")
        update(markdown="手改后的建议。", from_suggestion=True)
        self.assertTrue(page()["private_draft"])
        self.assertEqual(page()["draft"]["markdown"], "手改后的建议。")

    def test_receipt_gate_state_machine_and_native_token_boundary(self):
        mid, _, _ = self._create_external_meeting()
        self._start_cloud_live_capture(mid, epoch="epoch-1")

        # 1. Initial switch enters stopping_external ("正在停止外部处理") and bumps authorization_generation.
        sw = self.client.post(f"/live/v2/meetings/{mid}/local-only", headers=self.owner_headers, json={})
        self.assertEqual(sw.status_code, 200, sw.get_json())
        body = sw.get_json()
        self.assertTrue(body["active"])
        self.assertFalse(body["verified"])
        self.assertEqual(body["state"], "stopping_external")
        self.assertEqual(body["ui_label"], "正在停止外部处理")
        self.assertEqual(body["authorization_generation"], 1)
        self.assertEqual(body["expected_capture_epoch"], "epoch-1")

        snap = self.wb.snapshot(self.owner, mid)["meeting"]
        self.assertEqual(snap["local_only"]["state"], "stopping_external")
        self.assertFalse(snap["permissions"]["model"])
        self.assertFalse(snap["permissions"]["search"])
        self.assertEqual(snap["speech_authorization"]["state"], "revoked")

        # 2. Receipt endpoint requires native X-ZSJH-Speech-Token (browser/owner alone cannot forge native stop).
        forged = self.client.post(
            f"/live/v2/meetings/{mid}/local-only/receipt",
            headers=self.owner_headers,
            json={
                "meeting_id": mid,
                "capture_epoch": "epoch-1",
                "cloud_stopped": True,
                "buffer_cleared": True,
                "fallback_provider": "qwen_local",
            },
        )
        self.assertEqual(forged.status_code, 403)

        # 3. Cross-meeting receipt is rejected with 409 without marking verified.
        wrong_mid = self.client.post(
            f"/live/v2/meetings/{mid}/local-only/receipt",
            headers=self.native_headers,
            json={
                "meeting_id": "other-meeting-id",
                "capture_epoch": "epoch-1",
                "cloud_stopped": True,
                "buffer_cleared": True,
                "fallback_provider": "qwen_local",
            },
        )
        self.assertEqual(wrong_mid.status_code, 409)

        # 4. Epoch mismatch or buffer_cleared=False transitions to pending_verification ("停止状态待核实"), NOT local_only.
        bad_epoch = self.client.post(
            f"/live/v2/meetings/{mid}/local-only/receipt",
            headers=self.native_headers,
            json={
                "meeting_id": mid,
                "capture_epoch": "stale-epoch",
                "cloud_stopped": True,
                "buffer_cleared": True,
                "fallback_provider": "qwen_local",
            },
        )
        self.assertEqual(bad_epoch.status_code, 200, bad_epoch.get_json())
        self.assertEqual(bad_epoch.get_json()["state"], "pending_verification")
        self.assertEqual(bad_epoch.get_json()["ui_label"], "停止状态待核实")
        self.assertFalse(bad_epoch.get_json()["verified"])
        self.assertEqual(bad_epoch.get_json()["verification_reason"], "capture_epoch_mismatch")

        unflushed = self.client.post(
            f"/live/v2/meetings/{mid}/local-only/receipt",
            headers=self.native_headers,
            json={
                "meeting_id": mid,
                "capture_epoch": "epoch-1",
                "cloud_stopped": True,
                "buffer_cleared": False,
                "fallback_provider": "qwen_local",
            },
        )
        self.assertEqual(unflushed.status_code, 200)
        self.assertEqual(unflushed.get_json()["state"], "pending_verification")
        self.assertEqual(unflushed.get_json()["verification_reason"], "buffer_not_cleared")

        # 5. Verified native receipt transitions to local_only ("仅本机").
        verified = self.client.post(
            f"/live/v2/meetings/{mid}/local-only/receipt",
            headers=self.native_headers,
            json={
                "meeting_id": mid,
                "capture_epoch": "epoch-1",
                "cloud_stopped": True,
                "buffer_cleared": True,
                "fallback_provider": "qwen_local",
            },
        )
        self.assertEqual(verified.status_code, 200, verified.get_json())
        vbody = verified.get_json()
        self.assertEqual(vbody["state"], "local_only")
        self.assertEqual(vbody["ui_label"], "仅本机")
        self.assertTrue(vbody["verified"])
        self.assertEqual(vbody["receipt"]["fallback_provider"], "qwen_local")

        # Idempotent duplicate /local-only call must NOT downgrade local_only back to stopping_external.
        dup = self.client.post(f"/live/v2/meetings/{mid}/local-only", headers=self.owner_headers, json={})
        self.assertEqual(dup.status_code, 200)
        self.assertEqual(dup.get_json()["state"], "local_only")
        self.assertEqual(dup.get_json()["authorization_generation"], 1)

        # 6. Out-of-order race: native receipt arrives BEFORE frontend HTTP /local-only request.
        mid2, _, _ = self._create_external_meeting("星桥乱序回执验证")
        self._start_cloud_live_capture(mid2, epoch="epoch-race")
        first_rec = self.client.post(
            f"/live/v2/meetings/{mid2}/local-only/receipt",
            headers=self.native_headers,
            json={
                "meeting_id": mid2,
                "capture_epoch": "epoch-race",
                "cloud_stopped": True,
                "buffer_cleared": True,
                "fallback_provider": "local_asr_unavailable",
            },
        )
        self.assertEqual(first_rec.status_code, 200)
        self.assertEqual(first_rec.get_json()["state"], "local_only")
        second_sw = self.client.post(f"/live/v2/meetings/{mid2}/local-only", headers=self.owner_headers, json={})
        self.assertEqual(second_sw.status_code, 200)
        self.assertEqual(second_sw.get_json()["state"], "local_only")
        snap2 = self.wb.snapshot(self.owner, mid2)["meeting"]
        self.assertEqual(snap2["transcription"]["system"]["code"], "local_asr_unavailable")

    def test_m32_atomic_rejection_of_concurrent_outbound_handoffs_chunks_and_late_results(self):
        mid, model_rec, _ = self._create_external_meeting("星桥并发队列阻断测试")
        self._start_cloud_live_capture(mid, epoch="run-m32")

        # Seed initial speech & claim in-flight text + search + coordinator jobs BEFORE switching to local_only.
        self.wb.utterance(self.owner, mid, Utterance(text="请核对星桥生产服务器三台及公开验收标准。"))
        coord_work = self.wb.coordinator_work(self.agent)
        self.assertIsNotNone(coord_work)

        q = self.wb.question(
            self.owner,
            mid,
            NewQuestion(title="合成公开标准查证", public_query="ISO synthetic standard", web_search_requested=True),
        )
        research_work = self.wb.claim(self.agent)
        self.assertEqual(research_work["question"]["id"], q["id"])
        self.wb.validate_search_request(self.agent, research_work)

        # Also prepare a resumable cloud file import meeting to test chunk-resume rejection.
        file_meeting = self.wb.create(self.owner, NewMeeting(title="星桥录音导入续传测试", input_kind="audio_file"))
        fmid = file_meeting["id"]
        rev = self.wb.provider_settings.current.revision
        audio_bytes = b"synthetic-archived-audio-payload"
        adigest = hashlib.sha256(audio_bytes).hexdigest()
        self.wb.speech_authorize(
            self.owner, fmid,
            SpeechAuthorization(provider="deepseek", kind="file", sources=["file"], revision=rev, audio_digest=adigest),
        )
        self.wb.begin_import(
            self.agent, fmid,
            AudioImport(
                import_id="imp-m32", file_name="synthetic.m4a", duration_ms=120_000,
                bytes=len(audio_bytes), provider="deepseek", settings_revision=rev, audio_digest=adigest,
            ),
        )
        fcurrent = self.wb.snapshot(self.owner, fmid)["meeting"]
        fpath = self.wb.writer_for(fcurrent).path(fcurrent["audio_import"]["original_path"])
        fpath.parent.mkdir(parents=True, exist_ok=True)
        fpath.write_bytes(audio_bytes)
        self.wb.audio(self.agent, fmid, AudioEvent(
            meeting_id=fmid, capture_epoch="imp-m32", stream_id="archive-imp-m32", seq=1,
            type="audio.recording", source="file", occurred_at=self.now, state="saved",
            audio_end_ms=120_000, frames_received=1_920_000,
        ))
        self.wb.audio(self.agent, fmid, AudioEvent(
            meeting_id=fmid, capture_epoch="imp-m32", stream_id="file-imp-m32", seq=1,
            type="import.progress", source="file", occurred_at=self.now, audio_end_ms=60_000,
        ))
        self.wb.finish_import(self.agent, fmid, AudioImportFinish(import_id="imp-m32", state="failed", error="模拟断流"))

        # Stage queued Feishu delivery, Obsidian retry, v10 chaptered learning job, and v11 fact job in SQLite.
        with self.wb.store.transaction() as db:
            pid = self.owner["project_id"]
            self.wb.store._put(db, "wb_feishu_job", "feishu-m32", {
                "id": "feishu-m32",
                "project_id": pid,
                "meeting_id": mid,
                "question_id": q["id"],
                "state": "queued",
                "mode": "auto",
                "stage": "document",
                "created_at": 1.0,
                "updated_at": 1.0,
            })
            self.wb.store._put(db, "wb_obsidian_grant", "vault-m32", {
                "id": "vault-m32",
                "project_id": pid,
                "owner": self.owner["id"],
                "enabled": True,
                "paused": False,
                "epoch": 3,
                "outputs": ["minutes", "transcript"],
            })
            self.wb.store._put(db, "wb_obsidian_retry", "obs-retry-m32", {
                "id": "obs-retry-m32",
                "project_id": pid,
                "owner": self.owner["id"],
                "meeting_id": mid,
                "vault_id": "vault-m32",
                "epoch": 3,
                "kind": "minutes",
                "item": "draft",
                "attempts": 0,
                "due": 0.0,
                "state": "waiting",
            })
            self.wb.store._put(db, "wb_business_memory_job", f"{pid}:{mid}", {
                "meeting_id": mid,
                "recipient_id": model_rec,
                "status": "running",
                "leased_phase": "chapter_extract",
                "chapter_index": 0,
                "chapter_ranges": [[0, 1], [1, 2]],
                "lease": "lease-ch0",
                "dispatched": False,
                "deadline": 9_999_999_999.0,
                "created_at": 1,
                "learning_revision": 10,
                "review_pipeline": 10,
            })
            self.wb.store._put(db, "wb_memory_fact_job", f"{pid}:{mid}:v11", {
                "id": f"{pid}:{mid}:v11",
                "project_id": pid,
                "meeting_id": mid,
                "recipient_id": model_rec,
                "status": "queued",
                "chapter_index": 1,
                "lease": "",
                "dispatched": False,
            })

        with self.stub.audit_lock:
            self.stub.recorded_requests.clear()

        # Trigger local-only switch on BOTH live meeting and file-import meeting!
        self.assertEqual(self.client.post(f"/live/v2/meetings/{mid}/local-only", headers=self.owner_headers, json={}).status_code, 200)
        self.assertEqual(self.client.post(f"/live/v2/meetings/{fmid}/local-only", headers=self.owner_headers, json={}).status_code, 200)

        # 1) Cloud speech lease renewal, new cloud session, and cloud chunk resume MUST all reject with 409.
        renew = self.client.post(
            f"/live/v2/meetings/{mid}/speech-session/lease",
            headers=self.native_headers,
            json={"kind": "live", "task_id": "run-m32", "sources": ["system"]},
        )
        self.assertEqual(renew.status_code, 409)
        resume = self.client.post(
            f"/internal/live/v2/meetings/{fmid}/audio-import/resume",
            headers=self.native_headers,
            json={"import_id": "imp-m32"},
        )
        self.assertEqual(resume.status_code, 409)

        # 2) In-flight search & model dispatch checks MUST reject immediately (0 outbound loopback requests!).
        with self.assertRaises(LiveError):
            self.wb.validate_search_request(self.agent, research_work)
        with self.assertRaises(LiveError):
            self.wb.progress(self.agent, research_work, "model_dispatch_check", {})

        runtime = WorkbenchRuntime.configured(self.wb)
        self.addCleanup(runtime.close)
        runtime._coordinate(self.agent, coord_work)
        runtime._research(self.agent, research_work)
        with self.assertRaises(LiveError):
            self.wb.business_memory.check_work(
                self.agent,
                {
                    "meeting_id": mid,
                    "lease": "lease-ch0",
                    "before": [],
                    "segments": [],
                    "after": [],
                },
                model_rec,
                dispatch=True,
            )
        with self.stub.audit_lock:
            self.assertEqual(len(self.stub.recorded_requests), 0, self.stub.recorded_requests)

        # 3) Ask endpoints MUST reject external model handoff while local_only is active.
        ask_sess = self.client.post(f"/live/v2/meetings/{mid}/ask/session", headers=self.owner_headers, json={}).get_json()
        ask_resp = self.client.post(
            f"/live/v2/meetings/{mid}/ask",
            headers=self.owner_headers,
            json={"session_id": ask_sess["session_id"], "question": "刚才说了几台？"},
        )
        self.assertEqual(ask_resp.status_code, 409)

        # 4) Feishu job cancelled, Obsidian retry deleted & grant epoch bumped, v10 & v11 learning jobs cancelled.
        with self.wb.store.read_transaction(fenced=True) as db:
            pid = self.owner["project_id"]
            feishu_job = self.wb.store._get(db, "wb_feishu_job", "feishu-m32")
            self.assertEqual(feishu_job["state"], "cancelled")
            obs_retry = db.execute("SELECT 1 FROM records WHERE kind='wb_obsidian_retry' AND id='obs-retry-m32'").fetchone()
            self.assertIsNone(obs_retry)
            obs_grant = self.wb.store._get(db, "wb_obsidian_grant", "vault-m32")
            # Bumped once for mid (3 -> 4) and once for fmid (4 -> 5).
            self.assertEqual(obs_grant["epoch"], 5)
            bm_src = self.wb.store._get(db, "wb_business_memory_source", f"{pid}:{mid}")
            self.assertTrue(bm_src["excluded"])
            v11_job = self.wb.store._get(db, "wb_memory_fact_job", f"{pid}:{mid}:v11")
            self.assertEqual(v11_job["status"], "cancelled")

        # 5) Late cloud ASR transcript result MUST NOT be persisted to SQLite,
        #    while hot-takeover qwen_local transcript in the same epoch IS persisted!
        late_cloud = self.client.post(
            f"/internal/live/v2/meetings/{mid}/audio-events",
            headers=self.agent_headers,
            json={
                "meeting_id": mid,
                "capture_epoch": "run-m32",
                "source": "system",
                "stream_id": "system-run-m32",
                "seq": 10,
                "occurred_at": self.now,
                "type": "transcript.final",
                "segment_id": "ds-late-99",
                "revision": 1,
                "audio_start_ms": 1000,
                "audio_end_ms": 2000,
                "provider": "dashscope",
                "text": "迟到的云端转写绝不能落库",
            },
        )
        self.assertEqual(late_cloud.status_code, 200)
        self.assertFalse(late_cloud.get_json().get("accepted", True))

        hot_local = self.client.post(
            f"/internal/live/v2/meetings/{mid}/audio-events",
            headers=self.agent_headers,
            json={
                "meeting_id": mid,
                "capture_epoch": "run-m32",
                "source": "system",
                "stream_id": "system-run-m32",
                "seq": 11,
                "occurred_at": self.now,
                "type": "transcript.final",
                "segment_id": "asr1-qvad1",
                "revision": 1,
                "audio_start_ms": 1000,
                "audio_end_ms": 2200,
                "provider": "qwen_local",
                "text": "本机热接管正常落库发言",
            },
        )
        self.assertEqual(hot_local.status_code, 200)
        live_texts = self.wb.transcript(self.owner, mid)["content"]
        self.assertNotIn("迟到的云端转写绝不能落库", live_texts)
        self.assertIn("本机热接管正常落库发言", live_texts)

    def test_m33_persistence_across_restart_and_no_backfill_of_restricted_segments(self):
        mid, model_rec, search_rec = self._create_external_meeting("星桥断网重启防回传测试")
        self._start_cloud_live_capture(mid, epoch="run-m33")

        # Pre-switch public segment S1 (consume its coordinator cursor first).
        self.wb.utterance(self.owner, mid, Utterance(segment_id="s1-public", text="第一阶段：公开排期暂定下周二。"))
        pre_work = self.wb.coordinator_work(self.agent)
        self.assertIsNotNone(pre_work)
        with self.wb.store.transaction() as db:
            m = self.wb._meeting(db, self.owner, mid, True)
            m["coordinator_cursor"] = pre_work["cursor"]
            m["coordinator_state"] = "idle"
            self.wb._save(db, m)

        # Switch to local_only and confirm native stop receipt.
        self.assertEqual(self.client.post(f"/live/v2/meetings/{mid}/local-only", headers=self.owner_headers, json={}).status_code, 200)
        self.assertEqual(self.client.post(
            f"/live/v2/meetings/{mid}/local-only/receipt",
            headers=self.native_headers,
            json={
                "meeting_id": mid,
                "capture_epoch": "run-m33",
                "cloud_stopped": True,
                "buffer_cleared": True,
                "fallback_provider": "qwen_local",
            },
        ).status_code, 200)

        # Speak restricted confidential segments S2a & S2b during local_only!
        secret_phrase = "仅本机内部底价七十二万零八百"
        self.client.post(
            f"/internal/live/v2/meetings/{mid}/audio-events",
            headers=self.agent_headers,
            json={
                "meeting_id": mid,
                "capture_epoch": "run-m33",
                "source": "system",
                "stream_id": "system-run-m33",
                "seq": 1,
                "occurred_at": self.now,
                "type": "transcript.final",
                "segment_id": "s2-secret-audio",
                "revision": 1,
                "audio_start_ms": 2000,
                "audio_end_ms": 4500,
                "provider": "qwen_local",
                "text": secret_phrase,
            },
        )
        self.wb.utterance(self.owner, mid, Utterance(segment_id="s2-secret-manual", text="补充机密：内部保留备用金十五万。"))

        # Simulate network drop & full backend restart on the same SQLite database!
        self.wb.store.close()
        app2, wb2, client2, owner2, agent2 = self._boot_app(seed=False)
        self.addCleanup(wb2.store.close)

        # 1) After restart, local_only restriction remains persistently active.
        status_after = client2.get(f"/live/v2/meetings/{mid}/local-only", headers=self.owner_headers).get_json()
        self.assertTrue(status_after["active"])
        self.assertEqual(status_after["state"], "local_only")
        self.assertEqual(status_after["authorization_generation"], 1)
        self.assertEqual(status_after["restricted_segment_count"], 2)
        self.assertIsNone(wb2.coordinator_work(agent2))
        self.assertIsNone(wb2.refiner_work(agent2))

        # 2) Restoring external permissions WITHOUT explicit recipient confirmation must fail with 409.
        missing_rec = client2.post(
            f"/live/v2/meetings/{mid}/permissions",
            headers=self.owner_headers,
            json={"model": True, "search": False},
        )
        self.assertEqual(missing_rec.status_code, 409)

        # 3) Owner explicitly restores external processing with verified recipients.
        model_rec2, search_rec2 = self._recipients(client=client2)
        restored = client2.post(
            f"/live/v2/meetings/{mid}/permissions",
            headers=self.owner_headers,
            json={
                "model": True,
                "model_recipient": model_rec2,
                "search": True,
                "auto_search": True,
                "search_recipient": search_rec2,
                "auto_summary": True,
            },
        )
        self.assertEqual(restored.status_code, 200, restored.get_json())
        st_restored = client2.get(f"/live/v2/meetings/{mid}/local-only", headers=self.owner_headers).get_json()
        self.assertFalse(st_restored["active"])
        self.assertEqual(st_restored["state"], "restored_external")
        self.assertEqual(st_restored["authorization_generation"], 2)
        self.assertTrue(st_restored["post_meeting_restricted_locked"])

        # Buffer / backlog check: S2a & S2b must NEVER be auto-queued when external processing resumes!
        self.assertIsNone(wb2.coordinator_work(agent2))
        self.assertIsNone(wb2.refiner_work(agent2))

        # 4) Preceding context check ("前文"): new post-restore utterance S3 is processed,
        #    and neither coordinator_work, refiner_work, nor question claim includes S2a / S2b!
        wb2.utterance(owner2, mid, Utterance(segment_id="s3-post-restore", text="第三阶段：请查证公开交付验收模板。"))
        ref_work = wb2.refiner_work(agent2)
        if ref_work is not None:
            self.assertNotIn("七十二万", json.dumps(ref_work, ensure_ascii=False))
            self.assertNotIn("十五万", json.dumps(ref_work, ensure_ascii=False))

        post_coord = wb2.coordinator_work(agent2)
        self.assertIsNotNone(post_coord)
        coord_texts = [s["text"] for s in post_coord["segments"]]
        self.assertTrue(any("第三阶段" in t for t in coord_texts))
        self.assertFalse(any("七十二万" in t or "十五万" in t for t in coord_texts), coord_texts)

        q3 = wb2.question(
            owner2, mid,
            NewQuestion(
                title="核对第三阶段交付模板",
                public_query="delivery template spec",
                web_search_requested=True,
                source_refs=[{"segment_id": f"manual:{owner2['id']}:s3-post-restore", "revision": 1}],
            ),
        )
        claim3 = wb2.claim(agent2)
        self.assertEqual(claim3["question"]["id"], q3["id"])
        claim_blob = json.dumps(claim3["question"], ensure_ascii=False)
        self.assertNotIn("七十二万", claim_blob)
        self.assertNotIn("十五万", claim_blob)

        # Seal the capture epoch cleanly on disk before ending the meeting.
        snap_before_end = wb2.snapshot(owner2, mid)["meeting"]
        rec_entry = next(r for r in snap_before_end["recordings"] if r["epoch"] == "run-m33" and r["source"] == "system")
        rec_file = wb2.writer_for(snap_before_end).path(rec_entry["path"])
        rec_file.parent.mkdir(parents=True, exist_ok=True)
        rec_file.write_bytes(b"synthetic-local-only-recording-frames")
        rec_saved = client2.post(
            f"/internal/live/v2/meetings/{mid}/audio-events",
            headers=self.agent_headers,
            json={
                "meeting_id": mid,
                "capture_epoch": "run-m33",
                "source": "system",
                "stream_id": "system-run-m33",
                "seq": 2,
                "occurred_at": self.now,
                "type": "audio.recording",
                "state": "saved",
                "frames_received": 72_000,
                "audio_end_ms": 4500,
            },
        )
        self.assertEqual(rec_saved.status_code, 200, rec_saved.get_json())
        fin_resp = client2.post(
            f"/live/v2/meetings/{mid}/capture/finish",
            headers=self.native_headers,
            json={"capture_epoch": "run-m33", "saved": True, "no_audio": False},
        )
        self.assertEqual(fin_resp.status_code, 200, fin_resp.get_json())

        # Retry check ("重试"): detection task targeting restricted segment S2 rejects with 409;
        # detection task targeting S3 strips S2 from neighboring context_refs!
        s2_sid = "run-m33:system-run-m33:s2-secret-audio"
        s3_sid = f"manual:{owner2['id']}:s3-post-restore"
        with wb2.store.transaction() as db:
            wb2.store._put(db, "wb_detection_task", "det-secret", {
                "id": "det-secret",
                "kind": "proposal",
                "project_id": owner2["project_id"],
                "meeting_id": mid,
                "state": "needs_review",
                "attempts": 1,
                "max_attempts": 1,
                "issues": [],
                "bounded_context": True,
                "proposal": {"kind": "new_question", "title": "合成受限识别"},
                "source_refs": [{"segment_id": s2_sid, "revision": 1}],
                "context_refs": [],
            })
            wb2.store._put(db, "wb_detection_task", "det-public", {
                "id": "det-public",
                "kind": "proposal",
                "project_id": owner2["project_id"],
                "meeting_id": mid,
                "state": "needs_review",
                "attempts": 1,
                "max_attempts": 1,
                "issues": [],
                "bounded_context": True,
                "proposal": {"kind": "new_question", "title": "合成公开识别"},
                "source_refs": [{"segment_id": s3_sid, "revision": 1}],
                "context_refs": [],
            })
        self.assertEqual(
            client2.post(f"/live/v2/meetings/{mid}/detection-tasks/det-secret/retry", headers=self.owner_headers, json={}).status_code,
            409,
        )
        det_ok = client2.post(f"/live/v2/meetings/{mid}/detection-tasks/det-public/retry", headers=self.owner_headers, json={})
        self.assertEqual(det_ok.status_code, 200, det_ok.get_json())
        with wb2.store.read_transaction() as db:
            saved_det = wb2.store._get(db, "wb_detection_task", "det-public")
            ctx_sids = {r["segment_id"] for r in saved_det.get("context_refs", ())}
            self.assertNotIn(s2_sid, ctx_sids)
            self.assertNotIn(f"manual:{owner2['id']}:s2-secret-manual", ctx_sids)

        # 5) Post-meeting tasks ("会后任务"): ending the meeting must NOT auto-upload restricted segments
        #    via summary_work, retry_summary, claim_audit, ask, or automatic business_memory learning!
        end_resp = client2.post(
            f"/live/v2/meetings/{mid}/controls",
            headers=self.owner_headers,
            json={"action": "end"},
        )
        self.assertEqual(end_resp.status_code, 200, end_resp.get_json())
        self.assertIsNone(wb2.summary_work(agent2))

        retry_sum = client2.post(
            f"/live/v2/meetings/{mid}/summary",
            headers=self.owner_headers,
            json={"regenerate": True},
        )
        self.assertEqual(retry_sum.status_code, 409)

        # Both per-meeting /meetings/<mid>/ask AND global /live/v2/ask targeting mid (by meeting_id or session_id)
        # MUST reject with 409 while unapproved local_only restricted segments exist!
        m_ask_sess = client2.post(f"/live/v2/meetings/{mid}/ask/session", headers=self.owner_headers, json={}).get_json()
        self.assertEqual(
            client2.post(
                f"/live/v2/meetings/{mid}/ask",
                headers=self.owner_headers,
                json={"session_id": m_ask_sess["session_id"], "question": "总结一下？"},
            ).status_code,
            409,
        )
        g_ask_sess = client2.post(
            "/live/v2/ask/session",
            headers=self.owner_headers,
            json={"meeting_id": mid},
        ).get_json()
        self.assertEqual(
            client2.post(
                "/live/v2/ask",
                headers=self.owner_headers,
                json={"session_id": g_ask_sess["session_id"], "question": "总结一下？"},
            ).status_code,
            409,
        )
        g_free_sess = client2.post("/live/v2/ask/session", headers=self.owner_headers, json={}).get_json()
        self.assertEqual(
            client2.post(
                "/live/v2/ask",
                headers=self.owner_headers,
                json={"session_id": g_free_sess["session_id"], "scope_meeting_id": mid, "question": "总结一下？"},
            ).status_code,
            409,
        )

        # Meanwhile, local on-device transcript preserves 100% of segments including S2a & S2b!
        local_tx = wb2.meeting_file(owner2, mid, "transcript")["content"]
        self.assertIn(secret_phrase, local_tx)
        self.assertIn("第三阶段", local_tx)

        # Explicit post-meeting scope unlock (§9.3.4) allows post-meeting summary retry when owner deliberately opts in.
        unlock = client2.post(
            f"/live/v2/meetings/{mid}/local-only/post-meeting-scope",
            headers=self.owner_headers,
            json={"allow_restricted_segments": True, "model_recipient": model_rec2},
        )
        self.assertEqual(unlock.status_code, 200, unlock.get_json())
        self.assertFalse(unlock.get_json()["post_meeting_restricted_locked"])
        retry_after_unlock = client2.post(
            f"/live/v2/meetings/{mid}/summary",
            headers=self.owner_headers,
            json={"regenerate": True},
        )
        self.assertEqual(retry_after_unlock.status_code, 200, retry_after_unlock.get_json())

    def test_r4_m1_per_channel_resume_monotonic_resume_gen_and_zero_historical_backfill(self):
        mid, model_rec, _ = self._create_external_meeting("星桥分通道恢复与单调代次隔离测试")
        self._start_cloud_live_capture(mid, epoch="run-r4-0")

        # 0) Pre-switch public segment S0.
        self.wb.utterance(self.owner, mid, Utterance(segment_id="s0-pre", text="开场公开排期下周一。"))

        # 1) Cycle 1: Switch to local_only and confirm native receipt.
        sw1 = self.client.post(f"/live/v2/meetings/{mid}/local-only", headers=self.owner_headers, json={}).get_json()
        self.assertTrue(sw1["active"])
        self.assertEqual(sw1["resume_gen"], 0)
        self.assertEqual(sw1["text_model_resume_gen"], 0)
        self.assertEqual(sw1["cloud_audio_resume_gen"], 0)
        self.assertEqual(
            self.client.post(
                f"/live/v2/meetings/{mid}/local-only/receipt",
                headers=self.native_headers,
                json={
                    "meeting_id": mid,
                    "capture_epoch": "run-r4-0",
                    "cloud_stopped": True,
                    "buffer_cleared": True,
                    "fallback_provider": "qwen_local",
                },
            ).status_code,
            200,
        )

        # Speak Cycle 1 restricted local_only segment S1.
        self.client.post(
            f"/internal/live/v2/meetings/{mid}/audio-events",
            headers=self.agent_headers,
            json={
                "meeting_id": mid,
                "capture_epoch": "run-r4-0",
                "source": "system",
                "stream_id": "system-run-r4-0",
                "seq": 1,
                "occurred_at": self.now,
                "type": "transcript.final",
                "segment_id": "s1-local-secret",
                "revision": 1,
                "audio_start_ms": 1000,
                "audio_end_ms": 2500,
                "provider": "qwen_local",
                "text": "第一轮仅本机敏感底价八十八万",
            },
        )
        # Close run-r4-0 cleanly so we can test new epoch authorization after cloud-audio resume.
        snap0 = self.wb.snapshot(self.owner, mid)["meeting"]
        rec0 = next(r for r in snap0["recordings"] if r["epoch"] == "run-r4-0" and r["source"] == "system")
        rec0_file = self.wb.writer_for(snap0).path(rec0["path"])
        rec0_file.parent.mkdir(parents=True, exist_ok=True)
        rec0_file.write_bytes(b"synthetic-r4-0-audio")
        self.client.post(
            f"/internal/live/v2/meetings/{mid}/audio-events",
            headers=self.agent_headers,
            json={
                "meeting_id": mid,
                "capture_epoch": "run-r4-0",
                "source": "system",
                "stream_id": "system-run-r4-0",
                "seq": 2,
                "occurred_at": self.now,
                "type": "audio.recording",
                "state": "saved",
                "frames_received": 40_000,
                "audio_end_ms": 2500,
            },
        )
        self.assertEqual(
            self.client.post(
                f"/live/v2/meetings/{mid}/capture/finish",
                headers=self.native_headers,
                json={"capture_epoch": "run-r4-0", "saved": True, "no_audio": False},
            ).status_code,
            200,
        )

        # Reject empty resume (neither channel selected).
        with self.assertRaises(LiveError) as ctx_empty:
            self.wb.speech.resume_local_only(
                mid, resume_text_model=False, resume_cloud_audio=False, actor=self.owner,
            )
        self.assertEqual(ctx_empty.exception.status, 400)

        # B3-R1 guard: while idle (run-r4-0 finished and no active live capture epoch), `resume_cloud_audio=True` MUST reject with 409!
        idle_target_r4 = self.wb.local_only_status(self.owner, mid)["cloud_speech_target"]
        self.assertIsNone(idle_target_r4["capture_epoch"])
        self.assertEqual(idle_target_r4["sources"], [])
        with self.assertRaises(LiveError) as ctx_idle_cloud:
            self.wb.speech.resume_local_only(
                mid,
                resume_text_model=False,
                resume_cloud_audio=True,
                actor=self.owner,
                speech_provider=idle_target_r4["provider"],
                speech_destination=idle_target_r4["destination"],
                speech_settings_revision=idle_target_r4["settings_revision"],
                speech_sources=["system"],
            )
        self.assertEqual(ctx_idle_cloud.exception.status, 409)

        # Start local capture epoch `run-r4-gen1` while in `local_only`, then resume ONLY `cloud_audio=True, text_model=False` on active `run-r4-gen1`!
        self.assertEqual(
            self.client.post(
                f"/internal/live/v2/meetings/{mid}/recordings",
                headers=self.native_headers,
                json={
                    "provider": "qwen_local",
                    "recording_id": "run-r4-gen1",
                    "sources": ["system"],
                    "settings_revision": self.wb.provider_settings.current.revision,
                    "source_revision": 0,
                },
            ).status_code,
            200,
        )

        # 2) Cycle 1 Resume via wb.speech.resume_local_only: ONLY cloud_audio=True, text_model=False!
        target_r4 = self.wb.local_only_status(self.owner, mid)["cloud_speech_target"]
        self.assertEqual(target_r4["capture_epoch"], "run-r4-gen1")
        res1 = self.wb.speech.resume_local_only(
            mid,
            resume_text_model=False,
            resume_cloud_audio=True,
            actor=self.owner,
            capture_epoch=target_r4["capture_epoch"],
            speech_provider=target_r4["provider"],
            speech_destination=target_r4["destination"],
            speech_settings_revision=target_r4["settings_revision"],
            speech_sources=target_r4["sources"],
        )
        self.assertFalse(res1["active"])
        self.assertEqual(res1["resume_gen"], 1)
        self.assertEqual(res1["text_model_resume_gen"], 0)
        self.assertEqual(res1["cloud_audio_resume_gen"], 1)
        self.assertFalse(res1["text_model_resumed"])
        self.assertTrue(res1["cloud_audio_resumed"])
        # Initial sendable sets immediately after resume MUST be empty!
        self.assertEqual(res1["text_model_sendable_segment_ids"], [])
        self.assertEqual(res1["cloud_audio_sendable_segment_ids"], [])
        self.assertEqual(self.wb.get_channel_post_resume_segments(self.owner, mid, "text_model"), [])
        self.assertEqual(self.wb.get_channel_post_resume_segments(self.owner, mid, "cloud_audio"), [])

        # Because cloud_audio was resumed on active `run-r4-gen1`, claiming `/speech-session` succeeds with 200!
        sess_gen1 = self.client.post(
            f"/live/v2/meetings/{mid}/speech-session",
            headers=self.native_headers,
            json={"kind": "live", "task_id": "run-r4-gen1", "sources": ["system"]},
        )
        self.assertEqual(sess_gen1.status_code, 200, sess_gen1.get_json())
        self.assertEqual(sess_gen1.get_json()["provider"], "dashscope")
        # Speak S2 during gen=1 (cloud_audio ONLY; text_model is OFF!).
        res1_ts = float(res1["restored_at"])
        res1_iso = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(res1_ts + 1.0))
        self.client.post(
            f"/internal/live/v2/meetings/{mid}/audio-events",
            headers=self.agent_headers,
            json={
                "meeting_id": mid,
                "capture_epoch": "run-r4-gen1",
                "source": "system",
                "stream_id": "system-run-r4-gen1",
                "seq": 1,
                "occurred_at": res1_iso,
                "type": "transcript.final",
                "segment_id": "s2-gen1-cloud-only",
                "revision": 1,
                "audio_start_ms": 500,
                "audio_end_ms": 1800,
                "provider": "dashscope",
                "text": "第一轮仅恢复云音频期间的发言九十九万",
                "authorization_generation": res1["authorization_generation"],
                "capture_started_at": res1_ts + 0.5,
                "capture_ended_at": res1_ts + 1.8,
            },
        )
        s2_sid = "run-r4-gen1:system-run-r4-gen1:s2-gen1-cloud-only"
        st_gen1 = self.wb.local_only_status(self.owner, mid)
        self.assertEqual(st_gen1["cloud_audio_sendable_segment_ids"], [s2_sid])
        self.assertEqual(st_gen1["text_model_sendable_segment_ids"], [])
        self.assertIsNone(self.wb.coordinator_work(self.agent))
        self.assertIsNone(self.wb.refiner_work(self.agent))

        # 3) Cycle 2: Switch BACK to local_only -> resume_gen MUST stay 1 (monotonic), active per-channel gens reset to 0!
        sw2 = self.wb.switch_to_local_only(self.owner, mid, capture_epoch="run-r4-gen1")
        self.assertTrue(sw2["active"])
        self.assertEqual(sw2["resume_gen"], 1)
        self.assertEqual(sw2["text_model_resume_gen"], 0)
        self.assertEqual(sw2["cloud_audio_resume_gen"], 0)
        self.assertEqual(sw2["text_model_sendable_segment_ids"], [])
        self.assertEqual(sw2["cloud_audio_sendable_segment_ids"], [])

        # Speak Cycle 2 restricted local_only segment S3.
        self.client.post(
            f"/internal/live/v2/meetings/{mid}/audio-events",
            headers=self.agent_headers,
            json={
                "meeting_id": mid,
                "capture_epoch": "run-r4-gen1",
                "source": "system",
                "stream_id": "system-run-r4-gen1",
                "seq": 2,
                "occurred_at": self.now,
                "type": "transcript.final",
                "segment_id": "s3-local2-secret",
                "revision": 1,
                "audio_start_ms": 2000,
                "audio_end_ms": 3500,
                "provider": "qwen_local",
                "text": "第二轮仅本机机密折扣六五折",
            },
        )

        # 4) Cycle 2 Resume: ONLY text_model=True, cloud_audio=False!
        res2 = self.wb.speech.resume_local_only(
            mid, resume_text_model=True, resume_cloud_audio=False, actor=self.owner, model_recipient=model_rec,
        )
        self.assertFalse(res2["active"])
        self.assertEqual(res2["resume_gen"], 2)
        self.assertEqual(res2["text_model_resume_gen"], 2)
        self.assertEqual(res2["cloud_audio_resume_gen"], 0)
        self.assertTrue(res2["text_model_resumed"])
        self.assertFalse(res2["cloud_audio_resumed"])
        # CRITICAL R4-M1 invariant: initial sendable sets right after Cycle 2 resume MUST both be empty!
        self.assertEqual(res2["text_model_sendable_segment_ids"], [])
        self.assertEqual(res2["cloud_audio_sendable_segment_ids"], [])
        self.assertEqual(self.wb.get_channel_post_resume_segments(self.owner, mid, "text_model"), [])
        self.assertEqual(self.wb.get_channel_post_resume_segments(self.owner, mid, "cloud_audio"), [])
        self.assertIsNone(self.wb.coordinator_work(self.agent))
        self.assertIsNone(self.wb.refiner_work(self.agent))

        # Cloud speech authorization MUST remain blocked with 409 because resume_cloud_audio=False!
        rev = self.wb.provider_settings.current.revision
        cloud_blocked = self.client.put(
            f"/live/v2/meetings/{mid}/speech-authorization",
            headers=self.owner_headers,
            json={"provider": "dashscope", "kind": "live", "sources": ["system"], "revision": rev, "source_revision": 0},
        )
        self.assertEqual(cloud_blocked.status_code, 409)

        # A late local ASR revision to S2 (from gen=1) MUST NOT upgrade S2 into gen=2!
        self.client.post(
            f"/internal/live/v2/meetings/{mid}/audio-events",
            headers=self.agent_headers,
            json={
                "meeting_id": mid,
                "capture_epoch": "run-r4-gen1",
                "source": "system",
                "stream_id": "system-run-r4-gen1",
                "seq": 3,
                "occurred_at": self.now,
                "type": "transcript.final",
                "segment_id": "s2-gen1-cloud-only",
                "revision": 2,
                "audio_start_ms": 500,
                "audio_end_ms": 1800,
                "provider": "qwen_local",
                "text": "第一轮仅恢复云音频期间的发言九十九万精修",
            },
        )
        self.assertEqual(self.wb.local_only_status(self.owner, mid)["text_model_sendable_segment_ids"], [])
        self.assertIsNone(self.wb.coordinator_work(self.agent))

        # 5) Speak brand-new S4 during gen=2 (text_model=True): ONLY S4 is sendable to text_model;
        #    S0, S1 (local 1), S2 (gen 1 cloud-only), and S3 (local 2) are all isolated!
        self.wb.utterance(self.owner, mid, Utterance(segment_id="s4-gen2-public", text="第二轮恢复文字模型后的新公开排期周五。"))
        s4_sid = f"manual:{self.owner['id']}:s4-gen2-public"
        st_gen2 = self.wb.local_only_status(self.owner, mid)
        self.assertEqual(st_gen2["text_model_sendable_segment_ids"], [s4_sid])
        self.assertEqual(st_gen2["cloud_audio_sendable_segment_ids"], [])
        self.assertEqual(
            [s["segment_id"] for s in self.wb.get_channel_post_resume_segments(self.owner, mid, "text_model")],
            [s4_sid],
        )

        coord2 = self.wb.coordinator_work(self.agent)
        self.assertIsNotNone(coord2)
        coord2_blob = json.dumps(coord2["segments"], ensure_ascii=False)
        self.assertIn("新公开排期周五", coord2_blob)
        for forbidden in ("八十八万", "九十九万", "六五折", "开场公开排期"):
            self.assertNotIn(forbidden, coord2_blob)

        # Detection retry targeting gen=1 segment S2 must reject with 409!
        with self.wb.store.transaction() as db:
            self.wb.store._put(db, "wb_detection_task", "det-gen1-isolated", {
                "id": "det-gen1-isolated",
                "kind": "proposal",
                "project_id": self.owner["project_id"],
                "meeting_id": mid,
                "state": "needs_review",
                "attempts": 1,
                "max_attempts": 1,
                "issues": [],
                "bounded_context": True,
                "proposal": {"kind": "new_question", "title": "跨代次隔离校验"},
                "source_refs": [{"segment_id": s2_sid, "revision": 2}],
                "context_refs": [],
            })
        self.assertEqual(
            self.client.post(
                f"/live/v2/meetings/{mid}/detection-tasks/det-gen1-isolated/retry",
                headers=self.owner_headers,
                json={},
            ).status_code,
            409,
        )

    def test_stage3_b3abc_and_b4_companion_regressions(self):
        """Stage 3 Interrogate regressions:
        - B3a: Concurrent `permissions(model=True)` vs `switch_to_local_only()` never commits `local_only.active=True`
               alongside `permissions.model=True` (no TOCTOU split).
        - B3b: After single-channel cloud-audio-only resume (`has_resumed_from_local_only=True, text_model_resumed=False`),
               `POST /permissions` with `model=True` is rejected with 409 so `permissions.model` and `text_model_resumed` never split.
        - B3c: Revising a pre-switch historical segment (created BEFORE `local_only`, lacking `local_only_restricted`/`resume_gen`)
               after `resume_local_only` NEVER upgrades it into `created_after_resume=True` or `text_model_sendable_segment_ids`.
        - B4 companion: Switching a `had_model=False` meeting to `local_only` unconditionally bumps `memory_revision`
               and clears `business_memory._lookup_target_cache`.
        """
        # --- B4 companion: had_model == False meeting still bumps memory_revision & clears _lookup_target_cache ---
        no_model_resp = self.client.post(
            "/live/v2/meetings",
            headers=self.owner_headers,
            json={
                "title": "星桥无外部模型切仅本机缓存失效测试",
                "data_scope": "real",
                "permissions": {
                    "model": False,
                    "search": False,
                    "auto_search": False,
                    "auto_summary": False,
                },
            },
        )
        self.assertEqual(no_model_resp.status_code, 201, no_model_resp.get_json())
        mid_b4 = no_model_resp.get_json()["id"]
        pid = self.owner["project_id"]
        with self.wb.store.read_transaction() as db:
            rev_before = self.wb.business_memory._config(db, pid).get("memory_revision")
        bm = self.wb.business_memory
        if hasattr(bm, "_lookup_target_cache") and hasattr(bm, "_lookup_target_cache_lock"):
            with bm._lookup_target_cache_lock:
                bm._lookup_target_cache[("synthetic-cache-probe", pid)] = {"stale": True}

        sw_b4 = self.wb.switch_to_local_only(self.owner, mid_b4)
        self.assertTrue(sw_b4["active"])
        with self.wb.store.read_transaction() as db:
            rev_after = self.wb.business_memory._config(db, pid).get("memory_revision")
        self.assertNotEqual(rev_before, rev_after, "B4: memory_revision must advance even when had_model == False")
        if hasattr(bm, "_lookup_target_cache") and hasattr(bm, "_lookup_target_cache_lock"):
            with bm._lookup_target_cache_lock:
                self.assertEqual(len(bm._lookup_target_cache), 0, "B4: _lookup_target_cache must be cleared")

        # --- B3b & B3c: Cloud-only resume blocks /permissions bypass; pre-switch ASR revision never upgrades ---
        mid, model_rec, search_rec = self._create_external_meeting("星桥B3b与B3c回归测试")
        self._start_cloud_live_capture(mid, epoch="ep-pre-b3")
        # Pre-switch segment created BEFORE ever entering local_only (no local_only_restricted or resume_gen keys!).
        pre_ev = self.client.post(
            f"/internal/live/v2/meetings/{mid}/audio-events",
            headers=self.agent_headers,
            json={
                "meeting_id": mid,
                "capture_epoch": "ep-pre-b3",
                "source": "system",
                "stream_id": "system-ep-pre-b3",
                "seq": 1,
                "occurred_at": self.now,
                "type": "transcript.final",
                "segment_id": "seg-pre-switch",
                "revision": 1,
                "audio_start_ms": 100,
                "audio_end_ms": 1200,
                "provider": "qwen_local",
                "text": "切仅本机之前的历史敏感初稿",
            },
        )
        self.assertEqual(pre_ev.status_code, 200, pre_ev.get_json())
        pre_sid = "ep-pre-b3:system-ep-pre-b3:seg-pre-switch"

        # Enter local_only, then resume ONLY cloud_audio (`resume_text_model=False, resume_cloud_audio=True`).
        sw_b3b = self.wb.switch_to_local_only(self.owner, mid, capture_epoch="ep-pre-b3")
        tgt_b3b = sw_b3b["cloud_speech_target"]
        res_cloud_only = self.wb.speech.resume_local_only(
            mid,
            resume_text_model=False,
            resume_cloud_audio=True,
            actor=self.owner,
            capture_epoch=tgt_b3b["capture_epoch"],
            speech_provider=tgt_b3b["provider"],
            speech_destination=tgt_b3b["destination"],
            speech_settings_revision=tgt_b3b["settings_revision"],
            speech_sources=tgt_b3b["sources"],
        )
        self.assertFalse(res_cloud_only["text_model_resumed"])
        self.assertTrue(res_cloud_only["cloud_audio_resumed"])

        # B3b: Attempting to turn on `permissions.model=True` via `/permissions` while `text_model_resumed=False`
        # MUST reject with 409 instead of splitting `permissions.model=True` and `text_model_resumed=False`!
        bypass_resp = self.client.post(
            f"/live/v2/meetings/{mid}/permissions",
            headers=self.owner_headers,
            json={
                "model": True,
                "model_recipient": model_rec,
                "search": False,
                "auto_search": False,
                "auto_summary": True,
            },
        )
        self.assertEqual(bypass_resp.status_code, 409, bypass_resp.get_json())
        snap_after_b3b = self.wb.snapshot(self.owner, mid)["meeting"]
        self.assertFalse(snap_after_b3b["permissions"]["model"])
        self.assertFalse(snap_after_b3b["local_only"]["text_model_resumed"])

        # Now legitimately switch to local_only and resume text_model=True (`resume_gen=2`),
        # then send a revision (revision=2) to the PRE-SWITCH segment `seg-pre-switch`!
        self.wb.switch_to_local_only(self.owner, mid, capture_epoch="ep-pre-b3")
        res_text = self.wb.speech.resume_local_only(
            mid, resume_text_model=True, resume_cloud_audio=False, actor=self.owner, model_recipient=model_rec,
        )
        self.assertEqual(res_text["resume_gen"], 2)
        self.assertEqual(res_text["text_model_resume_gen"], 2)

        rev_pre_ev = self.client.post(
            f"/internal/live/v2/meetings/{mid}/audio-events",
            headers=self.agent_headers,
            json={
                "meeting_id": mid,
                "capture_epoch": "ep-pre-b3",
                "source": "system",
                "stream_id": "system-ep-pre-b3",
                "seq": 2,
                "occurred_at": self.now,
                "type": "transcript.final",
                "segment_id": "seg-pre-switch",
                "revision": 2,
                "audio_start_ms": 100,
                "audio_end_ms": 1200,
                "provider": "qwen_local",
                "text": "切仅本机之前的历史敏感初稿（本机复听修订）",
            },
        )
        self.assertEqual(rev_pre_ev.status_code, 200, rev_pre_ev.get_json())

        # B3c assertion: `pre_sid` MUST NOT appear in `text_model_sendable_segment_ids`,
        # `get_channel_post_resume_segments`, or `coordinator_work`!
        st_b3c = self.wb.local_only_status(self.owner, mid)
        self.assertNotIn(pre_sid, st_b3c["text_model_sendable_segment_ids"])
        self.assertEqual(st_b3c["text_model_sendable_segment_ids"], [])
        self.assertEqual(self.wb.get_channel_post_resume_segments(self.owner, mid, "text_model"), [])
        self.assertIsNone(self.wb.coordinator_work(self.agent))
        with self.wb.store.read_transaction() as db:
            saved_pre = self.wb.store._get(db, "wb_segment", f"{mid}:{pre_sid}")
            self.assertFalse(saved_pre.get("created_after_resume", False))
            self.assertEqual(saved_pre.get("resume_gen", 0), 0)
            self.assertFalse(saved_pre.get("allowed_for_text_model", False))

        # --- B3a: Concurrent `permissions(model=True)` vs `switch_to_local_only()` race stress ---
        for round_idx in range(12):
            race_mid, r_model_rec, r_search_rec = self._create_external_meeting(f"星桥并发竞态-{round_idx}")
            barrier = threading.Barrier(2)
            perm_update = MeetingPermissionsUpdate(
                model=True,
                model_recipient=r_model_rec,
                search=True,
                search_recipient=r_search_rec,
                auto_search=False,
                auto_summary=True,
            )
            errors: list[Exception] = []

            def _run_perm():
                try:
                    barrier.wait(timeout=5)
                    self.wb.permissions(self.owner, race_mid, perm_update, require_recipient=False)
                except LiveError:
                    pass
                except Exception as exc:  # pragma: no cover
                    errors.append(exc)

            def _run_switch():
                try:
                    barrier.wait(timeout=5)
                    self.wb.switch_to_local_only(self.owner, race_mid)
                except Exception as exc:  # pragma: no cover
                    errors.append(exc)

            t1 = threading.Thread(target=_run_perm)
            t2 = threading.Thread(target=_run_switch)
            t1.start()
            t2.start()
            t1.join(timeout=5)
            t2.join(timeout=5)
            self.assertEqual(errors, [])

            with self.wb.store.read_transaction(fenced=True) as db:
                raw_m = self.wb.store._get(db, "wb_meeting", race_mid)
                lo_active = bool((raw_m.get("local_only") or {}).get("active"))
                perm_model = bool((raw_m.get("permissions") or {}).get("model"))
                perm_search = bool((raw_m.get("permissions") or {}).get("search"))
                # B3a invariant: `local_only.active == True` and `permissions.model/search == True` MUST NEVER coexist!
                self.assertFalse(
                    lo_active and (perm_model or perm_search),
                    f"TOCTOU violation on round {round_idx}: local_only={raw_m.get('local_only')}, permissions={raw_m.get('permissions')}",
                )


if __name__ == "__main__":
    unittest.main()
