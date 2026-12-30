"""V3.1 F4 / M33 / R4-M1 Carbon-audit regressions for per-channel `resume_local_only` cloud-audio resume.

Verifies:
1. `resume_cloud_audio=True` fails closed with HTTP 409 whenever cloud speech is not configured/enabled/verified
   (zero false-positive `cloud_audio_resumed=True`);
2. When cloud speech IS configured & verified, `resume_cloud_audio=True` atomically restores
   `meeting['speech_authorization']` (`state == 'authorized'`) and clears active-epoch local-only lease blocks
   so `POST /live/v2/meetings/<mid>/speech-session` immediately issues a fresh cloud lease within the same epoch,
   while restricted/pre-switch/prior-generation segments maintain 0 backfill (`cloud_audio_sendable_segment_ids == []`);
3. Text-model-only resume (`resume_cloud_audio=False`) keeps `speech_authorization.state == 'revoked'` and
   `POST /live/v2/meetings/<mid>/speech-session` continues to reject with HTTP 409;
4. Subsequent speech revocation (`PUT /speech-authorization` `{"revoke": true}`) immediately drops
   `cloud_audio_resumed` & `channels_enabled.cloud_audio` to `False` (zero false-positive drift).

All fixtures are 100% synthetic. All loopback HTTP stubs use `tests/loopback_http.py`.
"""

from __future__ import annotations

from http.server import BaseHTTPRequestHandler
import json
import os
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch

import requests

from live.speech_settings import TEST_SAMPLE_VERSION
from live.workbench_contracts import Utterance
from live_api import create_app
from tests.loopback_http import LoopbackThreadingHTTPServer


class _SyntheticModelStubHandler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):  # noqa: D401
        return

    def do_POST(self):
        length = int(self.headers.get("Content-Length", "0"))
        if length > 0:
            _ = self.rfile.read(length)
        payload = {
            "id": "chatcmpl-synthetic",
            "object": "chat.completion",
            "choices": [{
                "index": 0,
                "finish_reason": "stop",
                "message": {"role": "assistant", "content": json.dumps({"entries": [], "ok": True})},
            }],
            "usage": {"prompt_tokens": 8, "completion_tokens": 6, "total_tokens": 14},
        }
        encoded = json.dumps(payload).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(encoded)))
        self.end_headers()
        self.wfile.write(encoded)


class SpeechLocalOnlyCloudResumeTest(unittest.TestCase):
    speech_token = "fixture-speech-token-f4-resume"
    now = "2026-12-31T06:35:00Z"

    def _boot_isolated_env(self, *, speech_config: dict):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)

        stub = LoopbackThreadingHTTPServer(("127.0.0.1", 0), _SyntheticModelStubHandler)
        stub.request_queue_size = 128
        t = threading.Thread(target=stub.serve_forever, daemon=True)
        t.start()
        self.addCleanup(lambda: (stub.shutdown(), stub.server_close(), t.join(timeout=2)))

        stub_base = f"http://127.0.0.1:{stub.server_port}"
        settings_path = root / "providers.json"
        settings_path.write_text(json.dumps({
            "revision": 1,
            "model": {},
            "search": {},
            "speech": speech_config,
        }), encoding="utf-8")

        orig_send = requests.Session.send

        def _loopback_only(session, prepared, **kwargs):
            url = prepared.url or ""
            if url.startswith(stub_base):
                return orig_send(session, prepared, **kwargs)
            raise AssertionError(f"Blocked non-loopback external request in test: {url}")

        send_patch = patch("requests.Session.send", _loopback_only)
        send_patch.start()
        self.addCleanup(send_patch.stop)

        with patch.dict(os.environ, {}, clear=False):
            app = create_app(root / "state.sqlite3", {
                "TESTING": True,
                "WORKBENCH_SETTINGS_PATH": settings_path,
                "WORKBENCH_ROOT": root / "meetings",
                "WORKBENCH_SPEECH_TOKEN": self.speech_token,
                "WORKBENCH_CAPABILITIES": {
                    "audio_enabled": True,
                    "live_asr_refinement": True,
                    "debounce_seconds": 0,
                },
            })
        wb = app.extensions["workbench"]
        self.addCleanup(wb.store.close)
        members = wb.store.seed(fixture=True)["members"]
        owner_token = members[0]["token"]
        agent_token = members[-1]["token"]
        owner = wb.store.authenticate(owner_token)
        agent = wb.store.authenticate(agent_token)
        client = app.test_client()
        owner_headers = {"Authorization": f"Bearer {owner_token}"}
        agent_headers = {"Authorization": f"Bearer {agent_token}"}
        native_headers = {**agent_headers, "X-ZSJH-Speech-Token": self.speech_token}

        draft = app.extensions["workbench_settings"].current.model_dump()
        draft["model"].update(
            enabled=True,
            provider="openai_compatible",
            base_url=f"{stub_base}/v1",
            name="synthetic-chat-v1",
            api_key="fixture-model-key",
        )
        draft["search"].update(
            enabled=False,
            use_model_key=False,
            api_key="",
        )
        save_resp = client.put("/live/v2/settings", headers=owner_headers, json=draft)
        self.assertEqual(save_resp.status_code, 200, save_resp.get_json())
        caps = client.get("/live/v2/home", headers=owner_headers).get_json()["capabilities"]
        model_rec = caps["model_consent"]["recipient_id"]
        return wb, client, owner, agent, owner_headers, agent_headers, native_headers, model_rec

    def test_resume_cloud_audio_fail_closed_when_cloud_speech_unconfigured_or_local_selected(self):
        # Case A: live_provider is local (`qwen_local`), no verified cloud live provider selected.
        wb, client, owner, _agent, owner_headers, _agent_headers, _native_headers, model_rec = self._boot_isolated_env(
            speech_config={
                "live_provider": "qwen_local",
                "file_provider": "apple_local",
                "fallback_to_apple": True,
                "providers": {
                    "dashscope": {"base_url": "", "api_key": ""},
                    "deepseek": {"api_key": ""},
                },
                "verification": {},
            }
        )
        create_resp = client.post("/live/v2/meetings", headers=owner_headers, json={
            "title": "星桥未配云语音防假阳性测试",
            "data_scope": "real",
            "permissions": {"model": True, "model_recipient": model_rec},
        })
        self.assertEqual(create_resp.status_code, 201)
        mid = create_resp.get_json()["id"]

        self.assertEqual(client.post(f"/live/v2/meetings/{mid}/local-only", headers=owner_headers, json={}).status_code, 200)

        # Attempting `resume_cloud_audio=True` MUST fail closed with 409!
        rejected = client.post(
            f"/live/v2/meetings/{mid}/local-only/resume",
            headers=owner_headers,
            json={"resume_text_model": True, "resume_cloud_audio": True},
        )
        self.assertEqual(rejected.status_code, 409, rejected.get_json())

        # Meeting MUST remain safely in local_only with cloud_audio_resumed=False and speech_authorization='revoked'!
        st = wb.local_only_status(owner, mid)
        self.assertTrue(st["active"])
        self.assertFalse(st["cloud_audio_resumed"])
        self.assertFalse(st["channels_enabled"]["cloud_audio"])
        snap = wb.snapshot(owner, mid)["meeting"]
        self.assertEqual(snap["speech_authorization"]["state"], "revoked")

        # Case B: `live_provider` is `dashscope` with api_key, but NOT verified (`verification` empty) -> still 409!
        wb2, client2, owner2, _, owner_headers2, _, _, model_rec2 = self._boot_isolated_env(
            speech_config={
                "live_provider": "dashscope",
                "file_provider": "apple_local",
                "fallback_to_apple": True,
                "providers": {
                    "dashscope": {"base_url": "https://dashscope.aliyuncs.com", "api_key": "fixture-unverified-key"},
                },
                "verification": {},
            }
        )
        mid2 = client2.post("/live/v2/meetings", headers=owner_headers2, json={
            "title": "星桥未验证云语音防假阳性测试",
            "data_scope": "real",
            "permissions": {"model": True, "model_recipient": model_rec2},
        }).get_json()["id"]
        self.assertEqual(client2.post(f"/live/v2/meetings/{mid2}/local-only", headers=owner_headers2, json={}).status_code, 200)
        unverified_rej = client2.post(
            f"/live/v2/meetings/{mid2}/local-only/resume",
            headers=owner_headers2,
            json={"resume_text_model": False, "resume_cloud_audio": True},
        )
        self.assertEqual(unverified_rej.status_code, 409, unverified_rej.get_json())
        self.assertFalse(wb2.local_only_status(owner2, mid2)["cloud_audio_resumed"])

    def test_same_epoch_cloud_audio_resume_restores_speech_authorization_and_issues_fresh_lease_vs_text_only(self):
        verified = {
            "text": "语音转写，完整识别",
            "duration_ms": 1200,
            "tested_at": 1.0,
            "sample_version": TEST_SAMPLE_VERSION,
        }
        wb, client, owner, agent, owner_headers, agent_headers, native_headers, model_rec = self._boot_isolated_env(
            speech_config={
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
            }
        )
        mid = client.post("/live/v2/meetings", headers=owner_headers, json={
            "title": "星桥同轮次云音频恢复真闭环测试",
            "data_scope": "real",
            "permissions": {"model": True, "model_recipient": model_rec},
        }).get_json()["id"]

        # Start an active live cloud capture epoch `ep-same-1`.
        rev = wb.provider_settings.current.revision
        self.assertEqual(
            client.put(
                f"/live/v2/meetings/{mid}/speech-authorization",
                headers=owner_headers,
                json={"provider": "dashscope", "kind": "live", "sources": ["system", "microphone"], "revision": rev, "source_revision": 2},
            ).status_code,
            200,
        )
        self.assertEqual(
            client.post(
                f"/internal/live/v2/meetings/{mid}/recordings",
                headers=native_headers,
                json={
                    "provider": "dashscope",
                    "recording_id": "ep-same-1",
                    "sources": ["system", "microphone"],
                    "settings_revision": rev,
                    "source_revision": 2,
                },
            ).status_code,
            200,
        )
        initial_sess = client.post(
            f"/live/v2/meetings/{mid}/speech-session",
            headers=native_headers,
            json={"kind": "live", "task_id": "ep-same-1", "sources": ["system", "microphone"]},
        )
        self.assertEqual(initial_sess.status_code, 200, initial_sess.get_json())

        # Speak pre-switch segment, switch to `local_only`, and record restricted segment in `ep-same-1`.
        wb.utterance(owner, mid, Utterance(segment_id="s0-pre", text="切换前公开议程。"))
        self.assertEqual(
            client.post(
                f"/live/v2/meetings/{mid}/local-only",
                headers=owner_headers,
                json={"capture_epoch": "ep-same-1"},
            ).status_code,
            200,
        )
        self.assertEqual(
            client.post(
                f"/live/v2/meetings/{mid}/local-only/receipt",
                headers=native_headers,
                json={
                    "meeting_id": mid,
                    "capture_epoch": "ep-same-1",
                    "cloud_stopped": True,
                    "buffer_cleared": True,
                    "fallback_provider": "local_asr_unavailable",
                },
            ).status_code,
            200,
        )
        client.post(
            f"/internal/live/v2/meetings/{mid}/audio-events",
            headers=agent_headers,
            json={
                "meeting_id": mid,
                "capture_epoch": "ep-same-1",
                "source": "system",
                "stream_id": "system-ep-same-1",
                "seq": 1,
                "occurred_at": self.now,
                "type": "transcript.final",
                "segment_id": "s1-restricted",
                "revision": 1,
                "audio_start_ms": 500,
                "audio_end_ms": 1800,
                "provider": "qwen_local",
                "text": "仅本机期间受限敏感报价六十六万",
            },
        )

        # (b) Text-only resume (`resume_text_model=True, resume_cloud_audio=False`):
        #     `speech_authorization` MUST remain `revoked` and `/speech-session` MUST reject with 409!
        res_text_only = client.post(
            f"/live/v2/meetings/{mid}/local-only/resume",
            headers=owner_headers,
            json={"resume_text_model": True, "resume_cloud_audio": False, "capture_epoch": "ep-same-1"},
        )
        self.assertEqual(res_text_only.status_code, 200, res_text_only.get_json())
        body_text = res_text_only.get_json()
        self.assertTrue(body_text["text_model_resumed"])
        self.assertFalse(body_text["cloud_audio_resumed"])
        self.assertFalse(body_text["channels_enabled"]["cloud_audio"])
        snap_text = wb.snapshot(owner, mid)["meeting"]
        self.assertEqual(snap_text["speech_authorization"]["state"], "revoked")
        sess_blocked = client.post(
            f"/live/v2/meetings/{mid}/speech-session",
            headers=native_headers,
            json={"kind": "live", "task_id": "ep-same-1", "sources": ["system", "microphone"]},
        )
        self.assertEqual(sess_blocked.status_code, 409, sess_blocked.get_json())

        # Re-enter local_only, then (a) Resume with `resume_cloud_audio=True` on the SAME active epoch `ep-same-1`!
        self.assertEqual(
            client.post(f"/live/v2/meetings/{mid}/local-only", headers=owner_headers, json={"capture_epoch": "ep-same-1"}).status_code,
            200,
        )
        res_cloud = client.post(
            f"/live/v2/meetings/{mid}/local-only/resume",
            headers=owner_headers,
            json={"resume_text_model": True, "resume_cloud_audio": True, "capture_epoch": "ep-same-1"},
        )
        self.assertEqual(res_cloud.status_code, 200, res_cloud.get_json())
        body_cloud = res_cloud.get_json()
        self.assertEqual(body_cloud["resume_gen"], 2)
        self.assertTrue(body_cloud["cloud_audio_resumed"])
        self.assertTrue(body_cloud["channels_enabled"]["cloud_audio"])
        # Zero historical backfill!
        self.assertEqual(body_cloud["cloud_audio_sendable_segment_ids"], [])
        self.assertEqual(body_cloud["text_model_sendable_segment_ids"], [])
        self.assertIsNone(wb.coordinator_work(agent))
        self.assertIsNone(wb.refiner_work(agent))

        # `speech_authorization` is now atomically `'authorized'` with matching sources & settings_revision!
        snap_cloud = wb.snapshot(owner, mid)["meeting"]
        self.assertEqual(snap_cloud["speech_authorization"]["state"], "authorized")
        self.assertEqual(snap_cloud["speech_authorization"]["provider"], "dashscope")
        self.assertEqual(snap_cloud["speech_authorization"]["sources"], ["microphone", "system"])

        # Native DesktopHost can IMMEDIATELY acquire a brand-new `/speech-session` lease on the SAME active `ep-same-1`
        # AND renew `/speech-session/lease`!
        fresh_sess = client.post(
            f"/live/v2/meetings/{mid}/speech-session",
            headers=native_headers,
            json={"kind": "live", "task_id": "ep-same-1", "sources": ["system", "microphone"]},
        )
        self.assertEqual(fresh_sess.status_code, 200, fresh_sess.get_json())
        self.assertEqual(fresh_sess.get_json()["provider"], "dashscope")
        self.assertGreater(fresh_sess.get_json()["lease_seconds"], 0)

        renew_sess = client.post(
            f"/live/v2/meetings/{mid}/speech-session/lease",
            headers=native_headers,
            json={"kind": "live", "task_id": "ep-same-1", "sources": ["system", "microphone"]},
        )
        self.assertEqual(renew_sess.status_code, 200, renew_sess.get_json())

        # If speech authorization is subsequently revoked (e.g. native cloud session failure downgrade),
        # `cloud_audio_resumed` & `channels_enabled.cloud_audio` immediately drop to `False` (zero false positive).
        revoke_resp = client.put(
            f"/live/v2/meetings/{mid}/speech-authorization",
            headers=owner_headers,
            json={"revoke": True},
        )
        self.assertEqual(revoke_resp.status_code, 200, revoke_resp.get_json())
        st_after_revoke = wb.local_only_status(owner, mid)
        self.assertFalse(st_after_revoke["cloud_audio_resumed"])
        self.assertFalse(st_after_revoke["channels_enabled"]["cloud_audio"])


if __name__ == "__main__":
    unittest.main()
