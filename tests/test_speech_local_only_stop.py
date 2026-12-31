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
import time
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
        sw_same = client.post(f"/live/v2/meetings/{mid}/local-only", headers=owner_headers, json={"capture_epoch": "ep-same-1"})
        self.assertEqual(sw_same.status_code, 200)
        same_target = sw_same.get_json()["cloud_speech_target"]
        res_cloud = client.post(
            f"/live/v2/meetings/{mid}/local-only/resume",
            headers=owner_headers,
            json={
                "resume_text_model": True,
                "resume_cloud_audio": True,
                "capture_epoch": same_target["capture_epoch"],
                "speech_provider": same_target["provider"],
                "speech_destination": same_target["destination"],
                "speech_settings_revision": same_target["settings_revision"],
                "speech_sources": same_target["sources"],
            },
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

    def test_b2_late_local_only_transcript_final_fail_closed_isolation(self):
        """Blocker B2 regression:
        A `transcript.final` captured during `local_only` that arrives at `/internal/live/v2/meetings/<mid>/audio-events`
        for the FIRST time AFTER resuming BOTH `resume_text_model=True` and `resume_cloud_audio=True` (whether carrying
        the local-only `authorization_generation`, pre-resume `capture_started_at`, or missing provenance fields)
        MUST be fail-closed isolated into `restricted_segment_ids` and excluded from `text_model_sendable_segment_ids`,
        `cloud_audio_sendable_segment_ids`, and `coordinator_work`.
        """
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
        create_resp = client.post("/live/v2/meetings", headers=owner_headers, json={
            "title": "星桥B2迟到仅本机终稿隔离测试",
            "data_scope": "real",
            "permissions": {"model": True, "model_recipient": model_rec, "auto_summary": True},
        })
        self.assertEqual(create_resp.status_code, 201)
        mid = create_resp.get_json()["id"]
        rev = wb.provider_settings.current.revision
        self.assertEqual(
            client.put(
                f"/live/v2/meetings/{mid}/speech-authorization",
                headers=owner_headers,
                json={"provider": "dashscope", "kind": "live", "sources": ["system"], "revision": rev, "source_revision": 1},
            ).status_code,
            200,
        )
        self.assertEqual(
            client.post(
                f"/internal/live/v2/meetings/{mid}/recordings",
                headers=native_headers,
                json={"provider": "dashscope", "recording_id": "ep-b2", "sources": ["system"], "settings_revision": rev, "source_revision": 1},
            ).status_code,
            200,
        )

        # Enter `local_only` (say authorization_generation == 1).
        sw = client.post(f"/live/v2/meetings/{mid}/local-only", headers=owner_headers, json={"capture_epoch": "ep-b2"}).get_json()
        lo_gen = sw["authorization_generation"]
        lo_time = float(sw["switched_at"])
        b2_target = sw["cloud_speech_target"]

        # Resume BOTH text_model=True AND cloud_audio=True (authorization_generation advances to lo_gen + 1).
        res = client.post(
            f"/live/v2/meetings/{mid}/local-only/resume",
            headers=owner_headers,
            json={
                "resume_text_model": True,
                "resume_cloud_audio": True,
                "capture_epoch": b2_target["capture_epoch"],
                "speech_provider": b2_target["provider"],
                "speech_destination": b2_target["destination"],
                "speech_settings_revision": b2_target["settings_revision"],
                "speech_sources": b2_target["sources"],
                "model_recipient": model_rec,
            },
        )
        self.assertEqual(res.status_code, 200, res.get_json())
        res_body = res.get_json()
        resumed_gen = res_body["authorization_generation"]
        restored_at = float(res_body["restored_at"])
        self.assertGreater(resumed_gen, lo_gen)
        post_iso = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(restored_at + 2.0))

        # 1) Late outbox event lacking provenance fields (`authorization_generation` / `capture_started_at` omitted):
        r_unproven = client.post(
            f"/internal/live/v2/meetings/{mid}/audio-events",
            headers=agent_headers,
            json={
                "meeting_id": mid,
                "capture_epoch": "ep-b2",
                "source": "system",
                "stream_id": "system-ep-b2",
                "seq": 1,
                "occurred_at": post_iso,
                "type": "transcript.final",
                "segment_id": "late-unproven-1",
                "revision": 1,
                "audio_start_ms": 200,
                "audio_end_ms": 1100,
                "provider": "qwen_local",
                "text": "仅本机迟到未携带代次机密报价五十一万",
            },
        )
        self.assertEqual(r_unproven.status_code, 200, r_unproven.get_json())

        # 2) Late outbox event carrying `local_only` generation (`lo_gen < resumed_gen`):
        r_old_gen = client.post(
            f"/internal/live/v2/meetings/{mid}/audio-events",
            headers=agent_headers,
            json={
                "meeting_id": mid,
                "capture_epoch": "ep-b2",
                "source": "system",
                "stream_id": "system-ep-b2",
                "seq": 2,
                "occurred_at": post_iso,
                "type": "transcript.final",
                "segment_id": "late-oldgen-2",
                "revision": 1,
                "audio_start_ms": 1200,
                "audio_end_ms": 2100,
                "provider": "qwen_local",
                "text": "仅本机迟到旧代次机密底价五十二万",
                "authorization_generation": lo_gen,
                "capture_started_at": lo_time + 0.1,
                "capture_ended_at": lo_time + 0.9,
            },
        )
        self.assertEqual(r_old_gen.status_code, 200, r_old_gen.get_json())

        # 3) Late outbox event with `authorization_generation == resumed_gen` but `capture_started_at < restored_at`
        #    (e.g., Qwen 2nd-pass finished after resume for audio spoken before `restored_at`!):
        r_old_ts = client.post(
            f"/internal/live/v2/meetings/{mid}/audio-events",
            headers=agent_headers,
            json={
                "meeting_id": mid,
                "capture_epoch": "ep-b2",
                "source": "system",
                "stream_id": "system-ep-b2",
                "seq": 3,
                "occurred_at": post_iso,
                "type": "transcript.final",
                "segment_id": "late-oldts-3",
                "revision": 1,
                "audio_start_ms": 2200,
                "audio_end_ms": 3100,
                "provider": "qwen_local",
                "text": "仅本机跨边界精修机密折扣五十三万",
                "authorization_generation": resumed_gen,
                "capture_started_at": restored_at - 0.25,
                "capture_ended_at": restored_at + 0.10,
            },
        )
        self.assertEqual(r_old_ts.status_code, 200, r_old_ts.get_json())

        # 3b) Spoofed/corrupt future generation (`resumed_gen + 20`, Codex R2 B2 probe):
        #     MUST ALSO be fail-closed isolated into `restricted_segment_ids` (strictly `== current_auth_gen`)!
        r_future_gen = client.post(
            f"/internal/live/v2/meetings/{mid}/audio-events",
            headers=agent_headers,
            json={
                "meeting_id": mid,
                "capture_epoch": "ep-b2",
                "source": "system",
                "stream_id": "system-ep-b2",
                "seq": 4,
                "occurred_at": post_iso,
                "type": "transcript.final",
                "segment_id": "late-futuregen-4",
                "revision": 1,
                "audio_start_ms": 3200,
                "audio_end_ms": 3900,
                "provider": "qwen_local",
                "text": "伪造未来代次受限发言五十四万",
                "authorization_generation": resumed_gen + 20,
                "capture_started_at": restored_at + 0.2,
                "capture_ended_at": restored_at + 0.9,
            },
        )
        self.assertEqual(r_future_gen.status_code, 200, r_future_gen.get_json())

        st_after_lates = wb.local_only_status(owner, mid)
        for late_short in ("late-unproven-1", "late-oldgen-2", "late-oldts-3", "late-futuregen-4"):
            full_sid = f"ep-b2:system-ep-b2:{late_short}"
            self.assertIn(full_sid, st_after_lates["restricted_segment_ids"])
            self.assertNotIn(full_sid, st_after_lates["text_model_sendable_segment_ids"])
            self.assertNotIn(full_sid, st_after_lates["cloud_audio_sendable_segment_ids"])
        self.assertEqual(st_after_lates["text_model_sendable_segment_ids"], [])
        self.assertEqual(st_after_lates["cloud_audio_sendable_segment_ids"], [])
        self.assertIsNone(wb.coordinator_work(agent))
        self.assertIsNone(wb.refiner_work(agent))

        # 4) Genuine post-resume segment (`authorization_generation == resumed_gen` & `capture_started_at >= restored_at`):
        #    MUST enter both sendable sets AND `coordinator_work` WITHOUT leaking any of the 4 restricted segments!
        r_valid = client.post(
            f"/internal/live/v2/meetings/{mid}/audio-events",
            headers=agent_headers,
            json={
                "meeting_id": mid,
                "capture_epoch": "ep-b2",
                "source": "system",
                "stream_id": "system-ep-b2",
                "seq": 5,
                "occurred_at": post_iso,
                "type": "transcript.final",
                "segment_id": "post-resume-valid-5",
                "revision": 1,
                "audio_start_ms": 4000,
                "audio_end_ms": 5200,
                "provider": "dashscope",
                "text": "恢复后新采集公开交付节点周五",
                "authorization_generation": resumed_gen,
                "capture_started_at": restored_at + 0.4,
                "capture_ended_at": restored_at + 1.6,
            },
        )
        self.assertEqual(r_valid.status_code, 200, r_valid.get_json())
        valid_sid = "ep-b2:system-ep-b2:post-resume-valid-5"
        st_valid = wb.local_only_status(owner, mid)
        self.assertEqual(st_valid["text_model_sendable_segment_ids"], [valid_sid])
        self.assertEqual(st_valid["cloud_audio_sendable_segment_ids"], [valid_sid])
        coord = wb.coordinator_work(agent)
        self.assertIsNotNone(coord)
        coord_blob = json.dumps(coord["segments"], ensure_ascii=False)
        self.assertIn("公开交付节点周五", coord_blob)
        for secret in ("五十一万", "五十二万", "五十三万", "五十四万"):
            self.assertNotIn(secret, coord_blob)

    def test_b3_stale_capture_epoch_and_speech_target_binding_409_guards(self):
        """Blocker B3 regression:
        - Passing stale `capture_epoch='ep-old'` when `ep-current` (dual-track) is active MUST reject with HTTP 409!
        - `_public_local_only_status` exposes `cloud_speech_target` (`provider`, `destination`, `settings_revision`, `capture_epoch`, `sources`).
        - Mismatched `speech_provider`, `speech_destination`, `speech_settings_revision`, or `speech_sources` MUST reject with HTTP 409;
          matching all bound parameters succeeds with HTTP 200.
        """
        verified = {
            "text": "语音转写，完整识别",
            "duration_ms": 1200,
            "tested_at": 1.0,
            "sample_version": TEST_SAMPLE_VERSION,
        }
        wb, client, owner, _agent, owner_headers, _agent_headers, native_headers, model_rec = self._boot_isolated_env(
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
        create_resp = client.post("/live/v2/meetings", headers=owner_headers, json={
            "title": "星桥B3轮次与目标绑定校验测试",
            "data_scope": "real",
            "permissions": {"model": True, "model_recipient": model_rec},
        })
        self.assertEqual(create_resp.status_code, 201)
        mid = create_resp.get_json()["id"]
        rev = wb.provider_settings.current.revision
        self.assertEqual(
            client.put(
                f"/live/v2/meetings/{mid}/speech-authorization",
                headers=owner_headers,
                json={"provider": "dashscope", "kind": "live", "sources": ["system", "microphone"], "revision": rev, "source_revision": 3},
            ).status_code,
            200,
        )
        self.assertEqual(
            client.post(
                f"/internal/live/v2/meetings/{mid}/recordings",
                headers=native_headers,
                json={"provider": "dashscope", "recording_id": "ep-current", "sources": ["system", "microphone"], "settings_revision": rev, "source_revision": 3},
            ).status_code,
            200,
        )
        sw_resp = client.post(f"/live/v2/meetings/{mid}/local-only", headers=owner_headers, json={"capture_epoch": "ep-current"})
        self.assertEqual(sw_resp.status_code, 200)
        sw_body = sw_resp.get_json()
        target = sw_body["cloud_speech_target"]
        self.assertIsNotNone(target)
        self.assertEqual(target["provider"], "dashscope")
        self.assertTrue(target["destination"].startswith("wss://"))
        self.assertEqual(target["settings_revision"], rev)
        self.assertEqual(target["capture_epoch"], "ep-current")
        self.assertEqual(target["sources"], ["microphone", "system"])

        # 0) Codex R2 B3 probe: Omitting ALL 5 binding fields OR omitting ANY single one of the 5 binding fields
        #    when `resume_cloud_audio=True` MUST reject with HTTP 409 and `/speech-session` MUST remain 409!
        r_omit_all = client.post(
            f"/live/v2/meetings/{mid}/local-only/resume",
            headers=owner_headers,
            json={"resume_text_model": False, "resume_cloud_audio": True},
        )
        self.assertEqual(r_omit_all.status_code, 409, r_omit_all.get_json())
        full_bound_payload = {
            "resume_text_model": False,
            "resume_cloud_audio": True,
            "capture_epoch": target["capture_epoch"],
            "speech_provider": target["provider"],
            "speech_destination": target["destination"],
            "speech_settings_revision": target["settings_revision"],
            "speech_sources": ["system", "microphone"],
        }
        for required_key in (
            "capture_epoch",
            "speech_provider",
            "speech_destination",
            "speech_settings_revision",
            "speech_sources",
        ):
            missing_one = dict(full_bound_payload)
            missing_one.pop(required_key)
            r_missing_one = client.post(
                f"/live/v2/meetings/{mid}/local-only/resume",
                headers=owner_headers,
                json=missing_one,
            )
            self.assertEqual(
                r_missing_one.status_code,
                409,
                f"Omitting required binding field '{required_key}' must return 409, got {r_missing_one.status_code}: {r_missing_one.get_json()}",
            )
        sess_still_blocked = client.post(
            f"/live/v2/meetings/{mid}/speech-session",
            headers=native_headers,
            json={"kind": "live", "task_id": "ep-current", "sources": ["system", "microphone"]},
        )
        self.assertEqual(sess_still_blocked.status_code, 409, sess_still_blocked.get_json())

        # 1) Stale `capture_epoch='ep-old'` MUST reject with 409 (and NEVER authorize `ep-current`!).
        r_stale_ep = client.post(
            f"/live/v2/meetings/{mid}/local-only/resume",
            headers=owner_headers,
            json={"resume_text_model": False, "resume_cloud_audio": True, "capture_epoch": "ep-old"},
        )
        self.assertEqual(r_stale_ep.status_code, 409, r_stale_ep.get_json())

        # 2) Mismatched `speech_provider` -> 409!
        r_bad_prov = client.post(
            f"/live/v2/meetings/{mid}/local-only/resume",
            headers=owner_headers,
            json={
                "resume_text_model": False,
                "resume_cloud_audio": True,
                "capture_epoch": "ep-current",
                "speech_provider": "deepseek",
            },
        )
        self.assertEqual(r_bad_prov.status_code, 409, r_bad_prov.get_json())

        # 3) Mismatched `speech_destination` -> 409!
        r_bad_dest = client.post(
            f"/live/v2/meetings/{mid}/local-only/resume",
            headers=owner_headers,
            json={
                "resume_text_model": False,
                "resume_cloud_audio": True,
                "capture_epoch": "ep-current",
                "speech_provider": target["provider"],
                "speech_destination": "wss://unexpected-tenant.example.invalid/ws",
            },
        )
        self.assertEqual(r_bad_dest.status_code, 409, r_bad_dest.get_json())

        # 4) Mismatched `speech_settings_revision` -> 409!
        r_bad_rev = client.post(
            f"/live/v2/meetings/{mid}/local-only/resume",
            headers=owner_headers,
            json={
                "resume_text_model": False,
                "resume_cloud_audio": True,
                "capture_epoch": "ep-current",
                "speech_provider": target["provider"],
                "speech_destination": target["destination"],
                "speech_settings_revision": rev + 99,
            },
        )
        self.assertEqual(r_bad_rev.status_code, 409, r_bad_rev.get_json())

        # 5) Mismatched `speech_sources` (e.g. confirming single-track `["system"]` while dual-track is active!) -> 409!
        r_bad_srcs = client.post(
            f"/live/v2/meetings/{mid}/local-only/resume",
            headers=owner_headers,
            json={
                "resume_text_model": False,
                "resume_cloud_audio": True,
                "capture_epoch": "ep-current",
                "speech_provider": target["provider"],
                "speech_destination": target["destination"],
                "speech_settings_revision": rev,
                "speech_sources": ["system"],
            },
        )
        self.assertEqual(r_bad_srcs.status_code, 409, r_bad_srcs.get_json())
        # Confirm meeting stayed locked in `local_only` after all 5 rejected attempts!
        self.assertTrue(wb.local_only_status(owner, mid)["active"])
        self.assertEqual(wb.snapshot(owner, mid)["meeting"]["speech_authorization"]["state"], "revoked")

        # 6) Exact match on all bound fields -> 200 OK!
        r_ok = client.post(
            f"/live/v2/meetings/{mid}/local-only/resume",
            headers=owner_headers,
            json={
                "resume_text_model": True,
                "resume_cloud_audio": True,
                "model_recipient": model_rec,
                "capture_epoch": target["capture_epoch"],
                "speech_provider": target["provider"],
                "speech_destination": target["destination"],
                "speech_settings_revision": target["settings_revision"],
                "speech_sources": ["system", "microphone"],
            },
        )
        self.assertEqual(r_ok.status_code, 200, r_ok.get_json())
        ok_body = r_ok.get_json()
        self.assertFalse(ok_body["active"])
        self.assertTrue(ok_body["cloud_audio_resumed"])
        self.assertTrue(ok_body["text_model_resumed"])

    def test_b3_r1_idle_live_meeting_rejects_cloud_audio_resume_and_unshown_sources_with_409(self):
        """Blocker B3-R1 (Codex Round-3 probe):
        When a live meeting has NO active capture epoch (`capture_epoch is None`), `resume_cloud_audio=True`
        MUST reject with HTTP 409 (whether `capture_epoch` is omitted, set to `'idle'`, or paired with
        arbitrary `speech_sources=['microphone']` / `['system']`), keep `local_only.active == True` and
        `speech_authorization.state == 'revoked'`, and ensure any subsequent microphone recording still fails
        `POST /speech-session` with HTTP 409!
        """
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
        create_resp = client.post("/live/v2/meetings", headers=owner_headers, json={
            "title": "星桥B3-R1空闲会议防绕过轮次与音源预授权测试",
            "data_scope": "real",
            "permissions": {"model": True, "model_recipient": model_rec},
        })
        self.assertEqual(create_resp.status_code, 201)
        mid = create_resp.get_json()["id"]
        rev = wb.provider_settings.current.revision
        expected_dest = wb.provider_settings.current.speech.session("dashscope", "live")["endpoint"]

        # Case 1: Brand-new idle meeting enters `local_only` without ever starting a capture epoch.
        sw_idle = client.post(f"/live/v2/meetings/{mid}/local-only", headers=owner_headers, json={})
        self.assertEqual(sw_idle.status_code, 200)
        idle_target = sw_idle.get_json()["cloud_speech_target"]
        self.assertIsNotNone(idle_target)
        self.assertIsNone(idle_target["capture_epoch"])
        self.assertEqual(idle_target["sources"], [])

        # (a) Exact Codex B3-R1 reproducer: omit `capture_epoch` and pass `speech_sources=["microphone"]` -> MUST 409!
        r_omit_ep_mic = client.post(
            f"/live/v2/meetings/{mid}/local-only/resume",
            headers=owner_headers,
            json={
                "resume_text_model": False,
                "resume_cloud_audio": True,
                "speech_provider": "dashscope",
                "speech_destination": expected_dest,
                "speech_settings_revision": rev,
                "speech_sources": ["microphone"],
            },
        )
        self.assertEqual(r_omit_ep_mic.status_code, 409, r_omit_ep_mic.get_json())

        # (b) Passing `capture_epoch="idle"` or `speech_sources=["system"]` while idle -> MUST ALSO 409!
        for bad_idle_payload in (
            {
                "resume_text_model": False,
                "resume_cloud_audio": True,
                "capture_epoch": "idle",
                "speech_provider": "dashscope",
                "speech_destination": expected_dest,
                "speech_settings_revision": rev,
                "speech_sources": ["microphone"],
            },
            {
                "resume_text_model": True,
                "resume_cloud_audio": True,
                "model_recipient": model_rec,
                "speech_provider": "dashscope",
                "speech_destination": expected_dest,
                "speech_settings_revision": rev,
                "speech_sources": ["system"],
            },
        ):
            r_bad_idle = client.post(
                f"/live/v2/meetings/{mid}/local-only/resume",
                headers=owner_headers,
                json=bad_idle_payload,
            )
            self.assertEqual(r_bad_idle.status_code, 409, r_bad_idle.get_json())

        st_still_locked = wb.local_only_status(owner, mid)
        self.assertTrue(st_still_locked["active"])
        self.assertFalse(st_still_locked["cloud_audio_resumed"])
        self.assertEqual(wb.snapshot(owner, mid)["meeting"]["speech_authorization"]["state"], "revoked")

        # Subsequent microphone recording registration on cloud provider rejects with 409, and even after
        # registering a local microphone recording (`ep-mic-after-idle`), `/speech-session` MUST return 409!
        cloud_rec_blocked = client.post(
            f"/internal/live/v2/meetings/{mid}/recordings",
            headers=native_headers,
            json={
                "provider": "dashscope",
                "recording_id": "ep-mic-cloud-blocked",
                "sources": ["microphone"],
                "settings_revision": rev,
                "source_revision": 1,
            },
        )
        self.assertEqual(cloud_rec_blocked.status_code, 409, cloud_rec_blocked.get_json())

        local_mic_rec = client.post(
            f"/internal/live/v2/meetings/{mid}/recordings",
            headers=native_headers,
            json={
                "provider": "qwen_local",
                "recording_id": "ep-mic-after-idle",
                "sources": ["microphone"],
                "settings_revision": rev,
                "source_revision": 1,
            },
        )
        self.assertEqual(local_mic_rec.status_code, 200, local_mic_rec.get_json())
        mic_sess_blocked = client.post(
            f"/live/v2/meetings/{mid}/speech-session",
            headers=native_headers,
            json={"kind": "live", "task_id": "ep-mic-after-idle", "sources": ["microphone"]},
        )
        self.assertEqual(mic_sess_blocked.status_code, 409, mic_sess_blocked.get_json())

        # Case 2: Finish `ep-mic-after-idle` so meeting returns to idle after a prior epoch existed;
        # calling `resume_cloud_audio=True` while idle again MUST STILL reject with 409!
        snap_m = wb.snapshot(owner, mid)["meeting"]
        rec_entry = next(r for r in snap_m["recordings"] if r["epoch"] == "ep-mic-after-idle" and r["source"] == "microphone")
        rec_file = wb.writer_for(snap_m).path(rec_entry["path"])
        rec_file.parent.mkdir(parents=True, exist_ok=True)
        rec_file.write_bytes(b"synthetic-mic-pcm")
        self.assertEqual(
            client.post(
                f"/internal/live/v2/meetings/{mid}/audio-events",
                headers=agent_headers,
                json={
                    "meeting_id": mid,
                    "capture_epoch": "ep-mic-after-idle",
                    "source": "microphone",
                    "stream_id": "microphone-ep-mic-after-idle",
                    "seq": 1,
                    "occurred_at": self.now,
                    "type": "audio.recording",
                    "state": "saved",
                    "frames_received": 16_000,
                    "audio_end_ms": 1000,
                },
            ).status_code,
            200,
        )
        self.assertEqual(
            client.post(
                f"/live/v2/meetings/{mid}/capture/finish",
                headers=native_headers,
                json={"capture_epoch": "ep-mic-after-idle", "saved": True, "no_audio": False},
            ).status_code,
            200,
        )
        r_after_finish = client.post(
            f"/live/v2/meetings/{mid}/local-only/resume",
            headers=owner_headers,
            json={
                "resume_text_model": False,
                "resume_cloud_audio": True,
                "speech_provider": "dashscope",
                "speech_destination": expected_dest,
                "speech_settings_revision": rev,
                "speech_sources": ["microphone"],
            },
        )
        self.assertEqual(r_after_finish.status_code, 409, r_after_finish.get_json())


if __name__ == "__main__":
    unittest.main()
