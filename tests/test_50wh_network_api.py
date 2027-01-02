"""50WH regression & harsh-condition tests for network, HTTP API, ETag/304, gzip, SSE & locks."""

from concurrent.futures import ThreadPoolExecutor
import gzip
import http.server
from tests.loopback_http import LoopbackThreadingHTTPServer
import json
import os
import socket
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import requests

from live import minutes_service
from live import model_stream
from live.business_memory import FINISHED_MEMORY_ASK_DISABLE_ENV
from live.model_budget import ModelBudget
from live.obsidian_files import VaultFS, fingerprint
from live.obsidian_share import Shares
from live.provider_settings import ModelService, SearchService, Services
from live.search_providers import DeepSeekSearch, KeepAliveHTTPAdapter, SearchOutcomeUnknown
from live.speaker_local import SpeakerLocalSettingsUpdate
from live.speech_settings import DashScopeVocabularySync
from live.workbench_contracts import AudioEvent, MeetingPermissions, NewMeeting, NewQuestion, QuestionAction, Utterance
from live.workbench_runtime import TextModel
from tests.workbench_search_fixture import create_app


def _sse_frame(delta=None, finish=None, usage=None):
    if finish is not None:
        obj = {"choices": [{"index": 0, "delta": {}, "finish_reason": finish}]}
        if usage:
            obj["usage"] = usage
    else:
        obj = {"choices": [{"index": 0, "delta": delta or {}}]}
    return ("data: " + json.dumps(obj, ensure_ascii=False) + "\n\n").encode("utf-8")


class _FakeSSEResponse:
    def __init__(self, chunks):
        self.headers = {"Content-Type": "text/event-stream"}
        self._chunks = chunks
        self.raw = None

    def iter_content(self, chunk_size=None):
        yield from self._chunks


class Network50WHTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        self.db_path = self.root / "state.sqlite3"
        self.app = create_app(
            self.db_path,
            {
                "TESTING": True,
                "WORKBENCH_ROOT": self.root / "meetings",
                "WORKBENCH_SPEAKER_LOCAL_TOKEN": "synthetic-speaker-local-token-123456",
                "WORKBENCH_CAPABILITIES": {
                    "model_enabled": True,
                    "search_enabled": True,
                    "minutes_v2": True,
                    "audio_enabled": True,
                },
            },
        )
        self.store = self.app.extensions["live_store"]
        self.wb = self.app.extensions["workbench"]
        self.seed = self.store.seed(fixture=True)
        self.owner_token = self.seed["members"][0]["token"]
        self.member_token = self.seed["members"][1]["token"]
        self.agent_token = self.seed["members"][3]["token"]
        self.owner = self.store.authenticate(self.owner_token)
        self.agent = self.store.authenticate(self.agent_token)
        self.client = self.app.test_client()
        self.owner_h = {"Authorization": f"Bearer {self.owner_token}"}
        self.member_h = {"Authorization": f"Bearer {self.member_token}"}
        self.agent_h = {"Authorization": f"Bearer {self.agent_token}"}

    # ------------------------------------------------------------------
    # 1. SSE Streaming O(N) performance & draft fidelity (4,000 tokens)
    # ------------------------------------------------------------------
    def test_model_stream_4k_tokens_linear_time_and_split_key_draft(self):
        # Case A: 4,000 tokens WITHOUT short_answer (e.g. minutes/audit extraction) -> 0 partial JSON parses!
        body_no_sa = '{"facts":[' + ",".join(
            f'{{"id":"f{i}","text":"合成纪要条目{i:04d}用于验证流式线性解析性能"}}' for i in range(900)
        ) + "]}"
        step = max(1, len(body_no_sa) // 4000)
        frames_no_sa = [_sse_frame({"content": body_no_sa[i:i + step]}) for i in range(0, len(body_no_sa), step)]
        frames_no_sa.extend([_sse_frame(finish="stop", usage={"completion_tokens": 4000}), b"data: [DONE]\n\n"])

        parse_calls = 0
        orig_parse = model_stream._short_answer_state

        def counted_parse(text):
            nonlocal parse_calls
            parse_calls += 1
            return orig_parse(text)

        with patch.object(model_stream, "_short_answer_state", side_effect=counted_parse):
            t0 = time.perf_counter()
            res = model_stream.read_completion(_FakeSSEResponse(frames_no_sa), lambda _n: None, progress=lambda *_: None)
            elapsed_ms = (time.perf_counter() - t0) * 1000

        self.assertEqual(res["choices"][0]["message"]["content"], body_no_sa)
        self.assertEqual(parse_calls, 0)
        self.assertLess(elapsed_ms, 500.0)

        # Case B: split "short_answer" key across token boundaries still emits draft accurately
        split_chunks = [
            '{"brief":{"short_',
            'answer"',
            ' : ',
            '"',
            '合成短答：第一句。',
            '第二句结论。',
            '","caveat":"无"},"claims":[' + ",".join(f'{{"id":{i},"text":"条目{i}"}}' for i in range(400)) + "]}",
        ]
        frames_split = [_sse_frame({"content": ch}) for ch in split_chunks]
        frames_split.extend([_sse_frame(finish="stop"), b"data: [DONE]\n\n"])
        drafts = []
        parse_calls = 0
        with patch.object(model_stream, "_short_answer_state", side_effect=counted_parse):
            res2 = model_stream.read_completion(
                _FakeSSEResponse(frames_split),
                lambda _n: None,
                progress=lambda kind, details: drafts.append(details.get("draft")) if kind == "model_delta" else None,
            )
        self.assertEqual(res2["choices"][0]["message"]["content"], "".join(split_chunks))
        self.assertTrue(any("合成短答：第一句。" in (d or "") for d in drafts), drafts)
        self.assertEqual(drafts[-1], "合成短答：第一句。第二句结论。")
        self.assertLessEqual(parse_calls, 4)

    # ------------------------------------------------------------------
    # 2. Global UTF-8 JSON + Gzip-1 wire reduction & header preservation
    # ------------------------------------------------------------------
    def test_utf8_json_and_gzip_compression_and_streaming_bypass(self):
        self.assertFalse(self.app.json.ensure_ascii)
        self.assertFalse(self.app.json.sort_keys)

        m = self.wb.create(self.owner, NewMeeting(title="合成中文压测会议", data_scope="synthetic"))
        mid = m["id"]
        for i in range(40):
            self.wb.utterance(
                self.owner,
                mid,
                Utterance(text=f"第{i}段中文合成发言：验证网关响应 UTF-8 输出与 Gzip-1 压缩效果。", segment_id=f"seg-{i}"),
            )

        raw_resp = self.client.get(f"/live/v2/meetings/{mid}/snapshot", headers=self.owner_h)
        self.assertEqual(raw_resp.status_code, 200)
        self.assertNotIn("Content-Encoding", raw_resp.headers)
        # Direct UTF-8 Chinese characters without \uXXXX escaping
        self.assertIn("合成中文压测会议".encode("utf-8"), raw_resp.data)
        self.assertNotIn(b"\\u5408\\u6210", raw_resp.data)
        self.assertGreaterEqual(len(raw_resp.data), 4096)

        gz_resp = self.client.get(
            f"/live/v2/meetings/{mid}/snapshot",
            headers={**self.owner_h, "Accept-Encoding": "gzip, deflate"},
        )
        self.assertEqual(gz_resp.status_code, 200)
        self.assertEqual(gz_resp.headers.get("Content-Encoding"), "gzip")
        self.assertIn("Accept-Encoding", gz_resp.headers.get("Vary", ""))
        self.assertEqual(gz_resp.headers.get("Cache-Control"), "no-store")
        self.assertTrue(gz_resp.headers.get("ETag"))
        self.assertLess(len(gz_resp.data), len(raw_resp.data) // 4)
        decompressed = json.loads(gzip.decompress(gz_resp.data))
        raw_payload = dict(raw_resp.json)
        decompressed.pop("server_time", None)
        raw_payload.pop("server_time", None)
        self.assertEqual(decompressed, raw_payload)

        # gzip;q=0 must NOT compress
        q0_resp = self.client.get(
            f"/live/v2/meetings/{mid}/snapshot",
            headers={**self.owner_h, "Accept-Encoding": "gzip;q=0"},
        )
        self.assertEqual(q0_resp.status_code, 200)
        self.assertNotIn("Content-Encoding", q0_resp.headers)

        # Small responses (<4096B) and 304 must NOT compress
        small_resp = self.client.get(
            f"/internal/live/v2/meetings/{mid}/capture-state",
            headers={**self.agent_h, "Accept-Encoding": "gzip"},
        )
        self.assertEqual(small_resp.status_code, 200)
        self.assertNotIn("Content-Encoding", small_resp.headers)

        not_mod = self.client.get(
            f"/live/v2/meetings/{mid}/snapshot",
            headers={**self.owner_h, "Accept-Encoding": "gzip", "If-None-Match": gz_resp.headers["ETag"]},
        )
        self.assertEqual(not_mod.status_code, 304)
        self.assertNotIn("Content-Encoding", not_mod.headers)
        self.assertEqual(len(not_mod.data), 0)

    # ------------------------------------------------------------------
    # 3. ETag killers fixed: audio.level, transcript.interim, capture-state
    # ------------------------------------------------------------------
    def test_audio_level_does_not_bust_snapshot_and_interim_does_not_bust_home(self):
        m = self.wb.create(self.owner, NewMeeting(title="瞬态事件 ETag 隔离测试", data_scope="synthetic"))
        mid = m["id"]
        self.wb.audio(
            self.agent,
            mid,
            AudioEvent(
                meeting_id=mid,
                capture_epoch="ep1",
                stream_id="sys",
                seq=1,
                type="audio.ready",
                source="system",
                occurred_at="2026-12-26T00:00:00Z",
            ),
        )

        snap0 = self.client.get(f"/live/v2/meetings/{mid}/snapshot", headers=self.owner_h)
        snap_etag = snap0.headers["ETag"]
        home0 = self.client.get("/live/v2/home", headers=self.owner_h)
        home_etag = home0.headers["ETag"]

        # 10 audio.level events must NOT bust /snapshot OR /home ETag
        for i in range(10):
            self.wb.audio(
                self.agent,
                mid,
                AudioEvent(
                    meeting_id=mid,
                    capture_epoch="ep1",
                    stream_id="sys",
                    seq=2 + i,
                    type="audio.level",
                    source="system",
                    occurred_at="2026-12-26T00:00:01Z",
                    rms=0.35,
                ),
            )
            r_snap = self.client.get(
                f"/live/v2/meetings/{mid}/snapshot",
                headers={**self.owner_h, "If-None-Match": snap_etag},
            )
            self.assertEqual(r_snap.status_code, 304)
            r_home = self.client.get("/live/v2/home", headers={**self.owner_h, "If-None-Match": home_etag})
            self.assertEqual(r_home.status_code, 304)

        # 10 transcript.interim events must NOT bust /home ETag, while /snapshot DOES update to show live text
        for i in range(10):
            self.wb.audio(
                self.agent,
                mid,
                AudioEvent(
                    meeting_id=mid,
                    capture_epoch="ep1",
                    stream_id="sys",
                    seq=100 + i,
                    type="transcript.interim",
                    source="system",
                    occurred_at="2026-12-26T00:00:02Z",
                    segment_id="live-seg-1",
                    revision=i + 1,
                    audio_start_ms=0,
                    audio_end_ms=500 + i * 50,
                    text=f"正在说话的临时转写 {i}",
                ),
            )
            r_home = self.client.get("/live/v2/home", headers={**self.owner_h, "If-None-Match": home_etag})
            self.assertEqual(r_home.status_code, 304)

        snap_after_interim = self.client.get(
            f"/live/v2/meetings/{mid}/snapshot",
            headers={**self.owner_h, "If-None-Match": snap_etag},
        )
        self.assertEqual(snap_after_interim.status_code, 200)
        self.assertEqual(snap_after_interim.json["segments"][-1]["text"], "正在说话的临时转写 9")
        self.assertAlmostEqual(snap_after_interim.json["meeting"]["capture"]["level"], 0.35)

        # A real transcript.final or rename DOES invalidate /home ETag
        self.wb.rename_meeting(self.owner, mid, "更名后失效测试")
        home_after_rename = self.client.get("/live/v2/home", headers={**self.owner_h, "If-None-Match": home_etag})
        self.assertEqual(home_after_rename.status_code, 200)
        self.assertNotEqual(home_after_rename.headers["ETag"], home_etag)

    def test_capture_state_endpoint_acl_and_transitions(self):
        m = self.wb.create(self.owner, NewMeeting(title="轻量状态接口测试", data_scope="synthetic"))
        mid = m["id"]

        # Owner/member cannot call /internal/ route
        self.assertEqual(self.client.get(f"/internal/live/v2/meetings/{mid}/capture-state", headers=self.owner_h).status_code, 403)
        self.assertEqual(self.client.get(f"/internal/live/v2/meetings/{mid}/capture-state", headers=self.member_h).status_code, 403)

        # Agent gets compact state payload
        r1 = self.client.get(f"/internal/live/v2/meetings/{mid}/capture-state", headers=self.agent_h)
        self.assertEqual(r1.status_code, 200)
        self.assertEqual(r1.json, {"id": mid, "state": "active"})
        self.assertLess(len(r1.data), 80)

        # State transitions to ended immediately
        self.wb.control(self.owner, mid, "end")
        r2 = self.client.get(f"/internal/live/v2/meetings/{mid}/capture-state", headers=self.agent_h)
        self.assertEqual(r2.status_code, 200)
        self.assertEqual(r2.json, {"id": mid, "state": "ended"})

        # Missing meeting returns 404
        self.assertEqual(self.client.get("/internal/live/v2/meetings/wb-missing/capture-state", headers=self.agent_h).status_code, 404)

    # ------------------------------------------------------------------
    # 4. ETag/304 on speaker-local, business-memory, minutes + single snapshot()
    # ------------------------------------------------------------------
    def test_speaker_etag_expires_at_sample_and_job_deadlines_without_database_writes(self):
        from live.speaker_local import DEFAULT_MODEL_GENERATION, MEETING_KIND, PROFILE_KIND, SAMPLE_KIND

        meeting = self.wb.create(self.owner, NewMeeting(title="合成时钟测试", data_scope="synthetic"))
        mid = meeting["id"]
        sl = self.wb.speaker_local
        sl.update_settings(self.owner, SpeakerLocalSettingsUpdate(enabled=True))
        now = 1_800_000_000.0
        profile = "1" * 32
        meta = {"project_id": self.owner["project_id"], "owner_id": self.owner["id"], "state": "active"}
        with self.store.transaction() as db:
            state = sl._meeting_state_in(db, meeting, self.owner["id"], sl._settings_in(db))
            state.update(enabled=True, match_enabled=True, analysis_job={"state": "running", "lease_expires_at": now + 2})
            self.store._put(db, MEETING_KIND, mid, state)
            self.store._put(db, PROFILE_KIND, profile, {**meta, "display_name": "测试"})
            self.store._put(db, SAMPLE_KIND, "2" * 32, {
                **meta, "profile_id": profile, "model_generation": DEFAULT_MODEL_GENERATION, "expires_at": now + 1,
            })

        url = f"/live/v2/meetings/{mid}/speaker-local"
        with patch.object(sl, "now", side_effect=lambda: now):
            first = self.client.get(url, headers=self.owner_h)
            self.assertEqual(1, first.get_json()["active_profile_count"])
            self.assertEqual("running", first.get_json()["analysis"]["state"])
            old = {**self.owner_h, "If-None-Match": first.headers["ETag"]}
            self.assertEqual(304, self.client.get(url, headers=old).status_code)
            now += 1
            second = self.client.get(url, headers=old)
            self.assertEqual(200, second.status_code)
            self.assertEqual(0, second.get_json()["active_profile_count"])
            self.assertNotEqual(first.headers["ETag"], second.headers["ETag"])
            recent = {**self.owner_h, "If-None-Match": second.headers["ETag"]}
            self.assertEqual(304, self.client.get(url, headers=recent).status_code)
            now += 1
            final = self.client.get(url, headers=recent)
            self.assertEqual(200, final.status_code)
            self.assertEqual("failed", final.get_json()["analysis"]["state"])
            self.assertNotEqual(second.headers["ETag"], final.headers["ETag"])

    def test_minutes_does_not_label_an_old_snapshot_with_a_concurrent_title_change(self):
        mid = self.wb.create(self.owner, NewMeeting(title="原始标题", data_scope="synthetic"))["id"]
        self.wb.utterance(self.owner, mid, Utterance(text="合成记录。", segment_id="s1"))
        self.wb.control(self.owner, mid, "end")
        route = f"/live/v2/meetings/{mid}"
        path = route + "/minutes?section=focus"
        before = self.client.get(path, headers=self.owner_h)
        self.assertEqual(before.json["title"], "原始标题")
        original_check = minutes_service.check_current
        renamed = False

        def rename():
            result = self.app.test_client().patch(route, headers=self.owner_h, json={"title": "更新标题"})
            self.assertEqual(result.status_code, 200)

        def after_read(store, db):
            nonlocal renamed
            original_check(store, db)
            if not renamed:
                renamed = True
                with ThreadPoolExecutor(max_workers=1) as pool:
                    pool.submit(rename).result(timeout=10)

        headers = {**self.owner_h, "If-None-Match": before.headers["ETag"]}
        with patch.object(minutes_service, "check_current", side_effect=after_read):
            overlap = self.client.get(path, headers=headers)
        self.assertTrue(renamed)
        self.assertEqual(overlap.status_code, 200)
        self.assertEqual(overlap.json["title"], "原始标题")
        self.assertNotIn("ETag", overlap.headers)
        latest = self.client.get(path, headers=headers)
        self.assertEqual(latest.status_code, 200)
        self.assertEqual(latest.json["title"], "更新标题")
        headers["If-None-Match"] = latest.headers["ETag"]
        self.assertEqual(self.client.get(path, headers=headers).status_code, 304)

    def test_memory_view_follows_finished_ask_setting_even_on_cache_hit(self):
        path = "/live/v2/settings/business-memory"
        headers = dict(self.owner_h)
        with patch.dict(os.environ, {FINISHED_MEMORY_ASK_DISABLE_ENV: "0"}):
            for flag, available in (("0", True), ("1", False), ("0", True)):
                os.environ[FINISHED_MEMORY_ASK_DISABLE_ENV] = flag
                result = self.client.get(path, headers=headers)
                self.assertEqual(result.status_code, 200)
                self.assertIs(result.json["artifact_ask_available"], available)
                headers["If-None-Match"] = result.headers["ETag"]
                self.assertEqual(self.client.get(path, headers=headers).status_code, 304)

    def test_new_etags_on_speaker_local_business_memory_and_minutes_single_snapshot(self):
        m = self.wb.create(self.owner, NewMeeting(title="多端点 ETag 与单次快照测试", data_scope="synthetic"))
        mid = m["id"]
        self.wb.utterance(self.owner, mid, Utterance(text="我们确认由负责人甲在本周五前完成网关压测。", segment_id="s1"))
        self.wb.control(self.owner, mid, "end")

        # --- speaker-local ETag + 304 + no-store + invalidation ---
        self.wb.speaker_local.update_settings(self.owner, SpeakerLocalSettingsUpdate(enabled=True))
        sl1 = self.client.get(f"/live/v2/meetings/{mid}/speaker-local", headers=self.owner_h)
        self.assertEqual(sl1.status_code, 200)
        self.assertEqual(sl1.headers.get("Cache-Control"), "no-store")
        sl_etag = sl1.headers.get("ETag")
        self.assertTrue(sl_etag)

        sl2 = self.client.get(
            f"/live/v2/meetings/{mid}/speaker-local",
            headers={**self.owner_h, "If-None-Match": sl_etag},
        )
        self.assertEqual(sl2.status_code, 304)
        self.assertEqual(sl2.headers.get("Cache-Control"), "no-store")

        # Non-loopback must still get 404 even with valid ETag
        sl_remote = self.client.get(
            f"/live/v2/meetings/{mid}/speaker-local",
            headers={**self.owner_h, "If-None-Match": sl_etag},
            environ_overrides={"REMOTE_ADDR": "192.0.2.10"},
        )
        self.assertEqual(sl_remote.status_code, 404)

        # Mutation invalidates speaker-local ETag
        self.client.post(f"/live/v2/meetings/{mid}/speaker-local/consent", headers=self.owner_h, json={"enabled": True})
        sl3 = self.client.get(
            f"/live/v2/meetings/{mid}/speaker-local",
            headers={**self.owner_h, "If-None-Match": sl_etag},
        )
        self.assertEqual(sl3.status_code, 200)
        self.assertNotEqual(sl3.headers.get("ETag"), sl_etag)

        # --- business-memory ETag + 304 + mutation invalidation ---
        bm1 = self.client.get("/live/v2/settings/business-memory", headers=self.owner_h)
        self.assertEqual(bm1.status_code, 200)
        self.assertEqual(bm1.headers.get("Cache-Control"), "no-store")
        bm_etag = bm1.headers.get("ETag")
        self.assertTrue(bm_etag)

        bm2 = self.client.get(
            "/live/v2/settings/business-memory",
            headers={**self.owner_h, "If-None-Match": bm_etag},
        )
        self.assertEqual(bm2.status_code, 304)
        self.assertEqual(bm2.headers.get("Cache-Control"), "no-store")

        # POST mutation calling workbench_business_memory() must return 201 (never 304) and invalidate ETag
        add_bm = self.client.post(
            "/live/v2/settings/business-memory/entries",
            headers={**self.owner_h, "If-None-Match": bm_etag},
            json={"kind": "term", "subject": "星桥网关", "key": "说明", "text": "星桥网关支持连接复用。", "scope": ""},
        )
        self.assertEqual(add_bm.status_code, 201)
        bm3 = self.client.get(
            "/live/v2/settings/business-memory",
            headers={**self.owner_h, "If-None-Match": bm_etag},
        )
        self.assertEqual(bm3.status_code, 200)
        self.assertNotEqual(bm3.headers.get("ETag"), bm_etag)

        # --- minutes ETag + 304 + single snapshot() per GET ---
        with self.store.transaction() as db:
            m_row = self.store._get(db, "wb_meeting", mid)
            _, _, cur_digest = minutes_service.snapshot(self.wb, db, m_row)
            fact = {
                "id": "f-1",
                "kind": "action",
                "text": "完成网关压测",
                "fields": {"due": "本周五"},
                "roles": {"lead": "负责人甲"},
                "status": "assigned",
                "emphasized": True,
                "source_refs": [{
                    "segment_id": "manual:" + self.owner["id"] + ":s1",
                    "revision": 1,
                    "start": 0,
                    "end": 10,
                    "start_ms": 0,
                    "quote": "完成网关压测",
                }],
            }
            db.execute(
                "INSERT INTO wb_minutes_run VALUES (?,?,?,?,?,?)",
                (m_row["project_id"], mid, "run-1", cur_digest, json.dumps({"expected": 1, "extract": 1, "review": 1}), time.time()),
            )
            db.execute(
                "INSERT INTO wb_minutes_fact VALUES (?,?,?,?,?,?)",
                (m_row["project_id"], mid, "run-1", "f-1", 0, json.dumps(fact, ensure_ascii=False)),
            )
            db.execute(
                "INSERT OR REPLACE INTO wb_minutes_head VALUES (?,?,?,?)",
                (m_row["project_id"], mid, "run-1", 1),
            )

        snap_calls = 0
        orig_snap = minutes_service._snapshot_cached

        def counted_snap(*args, **kwargs):
            nonlocal snap_calls
            snap_calls += 1
            return orig_snap(*args, **kwargs)

        with patch.object(minutes_service, "_snapshot_cached", side_effect=counted_snap):
            min1 = self.client.get(f"/live/v2/meetings/{mid}/minutes?section=focus", headers=self.owner_h)
            self.assertEqual(min1.status_code, 200)
            self.assertEqual(snap_calls, 1, "GET /minutes must read the snapshot index only once")
            min_etag = min1.headers.get("ETag")
            self.assertTrue(min_etag)
            self.assertEqual(min1.headers.get("Cache-Control"), "no-store")

            min2 = self.client.get(
                f"/live/v2/meetings/{mid}/minutes?section=focus",
                headers={**self.owner_h, "If-None-Match": min_etag},
            )
            self.assertEqual(min2.status_code, 304)
            self.assertEqual(snap_calls, 1, "304 on /minutes must not read the snapshot")

            search_r = self.client.get(f"/live/v2/meetings/{mid}/minutes/search?q=网关", headers=self.owner_h)
            self.assertEqual(search_r.status_code, 200)
            self.assertEqual(snap_calls, 1, "Warm search should reuse the same projection")
            self.store._minutes_query_cache.clear()
            cold = self.client.get(f"/live/v2/meetings/{mid}/minutes/search?q=网关", headers=self.owner_h)
            self.assertEqual(cold.status_code, 200)
            self.assertEqual(cold.json, search_r.json)
            self.assertEqual(snap_calls, 2, "Cold search must read the snapshot index only once")

        # An installed snapshot provider must still observe both queries, even
        # when the standard projection was just cached by the preceding reads.
        with patch.object(minutes_service, "snapshot", wraps=minutes_service.snapshot) as provider:
            minutes_url = f"/live/v2/meetings/{mid}/minutes?section=focus"
            first = self.client.get(minutes_url, headers=self.owner_h)
            self.assertEqual(first.status_code, 200)
            self.assertEqual(first.json, min1.json)
            self.assertEqual(provider.call_count, 1)
            current = self.client.get(minutes_url, headers={**self.owner_h, "If-None-Match": first.headers["ETag"]})
            self.assertEqual(current.status_code, 304)
            self.assertEqual(provider.call_count, 1)
            lookup = self.client.get(f"/live/v2/meetings/{mid}/minutes/search?q=网关", headers=self.owner_h)
            self.assertEqual(lookup.status_code, 200)
            self.assertEqual(lookup.json, cold.json)
            self.assertEqual(provider.call_count, 2)

        # Stale run parameter must NOT match ETag from run=""
        bad_run = self.client.get(
            f"/live/v2/meetings/{mid}/minutes?section=focus&run=run-stale",
            headers={**self.owner_h, "If-None-Match": min_etag},
        )
        self.assertEqual(bad_run.status_code, 409)

    # ------------------------------------------------------------------
    # 5. Slow network: obsidian_share releases BOTH locks + pools HTTP
    # ------------------------------------------------------------------
    def test_obsidian_share_zero_lock_hold_and_keepalive_pooling(self):
        m = self.wb.create(self.owner, NewMeeting(title="慢网锁隔离测试", data_scope="synthetic"))
        mid = m["id"]

        in_request = threading.Event()
        release_request = threading.Event()
        conn_ids = []

        class _SlowKeepAliveHandler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *_args):
                pass

            def do_POST(self):
                length = int(self.headers.get("Content-Length", "0"))
                _ = self.rfile.read(length)
                conn_ids.append(id(self.connection))
                if len(conn_ids) == 1:
                    in_request.set()
                    release_request.wait(timeout=3.0)
                body = json.dumps({"choices": [{"message": {"content": '{"text":"慢网池化响应正常"}'}}]}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        server = LoopbackThreadingHTTPServer(("127.0.0.1", 0), _SlowKeepAliveHandler)
        srv_thread = threading.Thread(target=server.serve_forever, daemon=True)
        srv_thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.addCleanup(release_request.set)

        cfg = ModelService(
            enabled=True,
            provider="openai_compatible",
            base_url=f"http://127.0.0.1:{server.server_port}/v1",
            name="synthetic-model",
            api_key="synthetic-key",
            timeout_seconds=20,
        )
        self.wb.provider_settings.current = Services(search=SearchService(), model=cfg)
        self.wb.meeting_ask.sync_recipient()
        self.wb.permissions(self.owner, mid, MeetingPermissions(model=True))

        tm = TextModel(ModelBudget(path=str(self.root / "obs-budget.sqlite3"), limit=8), cfg)
        self.addCleanup(tm.close)
        self.wb.runtime = SimpleNamespace(model=tm, stop_event=threading.Event())

        vault_root = (self.root / "vault").resolve()
        (vault_root / ".obsidian").mkdir(parents=True)
        (vault_root / "notes").mkdir(parents=True)
        note_line = "合成个人笔记正文：用于验证慢网期间不持 SQLite 写锁。"
        (vault_root / "notes" / "n.md").write_text(note_line + "\n", encoding="utf-8")
        ident = VaultFS.identify(vault_root)
        vid = "vault-slow-1"
        grant = {
            "id": vid,
            "root": str(vault_root),
            "identity": ident,
            "epoch": 1,
            "paused": False,
            "read_folders": ["notes"],
            "purposes": ["ask"],
        }

        class _Svc:
            def __init__(self, wb, store):
                self.wb = wb
                self.store = store

            def grant(self, _db, _p, _vid):
                return dict(grant)

        shares = Shares(_Svc(self.wb, self.store))
        self.addCleanup(shares._sessions.close)
        hit = {
            "path": "notes/n.md",
            "line": 1,
            "vault_lineage": {"block_id": "blk-slow-1", "digest": fingerprint(note_line.encode())},
        }

        def make_ticket():
            shares.remember(self.owner, grant, "ask", hit)
            return shares.preview(
                self.owner,
                mid,
                vid,
                {
                    "purpose": "ask",
                    "question": "摘要要点",
                    "selection": [{"block_id": "blk-slow-1", "path": "notes/n.md", "line": 1}],
                },
            )["ticket"]

        t1 = make_ticket()
        out1 = {}

        def send_first():
            out1["res"] = shares.send(self.owner, mid, vid, {"ticket": t1, "consent": True})

        worker = threading.Thread(target=send_first, daemon=True)
        worker.start()
        self.assertTrue(in_request.wait(timeout=3.0))

        # While remote peer is stalled inside HTTP POST, BOTH SQLite write tx AND settings.lock must be unblocked!
        t0 = time.perf_counter()
        with self.store.transaction() as db:
            self.store._put(db, "wb_probe_lock", "k1", {"ok": True})
        sql_ms = (time.perf_counter() - t0) * 1000

        t1_lock = time.perf_counter()
        with self.wb.provider_settings.lock:
            pass
        settings_ms = (time.perf_counter() - t1_lock) * 1000

        self.assertLess(sql_ms, 100.0, f"SQLite write lock was held during HTTP I/O ({sql_ms:.1f}ms)")
        self.assertLess(settings_ms, 100.0, f"provider_settings.lock was held during HTTP I/O ({settings_ms:.1f}ms)")

        release_request.set()
        worker.join(timeout=5.0)
        self.assertEqual(out1["res"]["text"], "慢网池化响应正常")

        # Second send succeeds cleanly via pooled session
        t2 = make_ticket()
        out2 = shares.send(self.owner, mid, vid, {"ticket": t2, "consent": True})
        self.assertEqual(out2["text"], "慢网池化响应正常")

    # ------------------------------------------------------------------
    # 6. Mid-flight disconnect: silent TCP drop hits idle read timeout
    # ------------------------------------------------------------------
    def test_mid_flight_silent_tcp_drop_fails_fast_in_search_and_stream(self):
        srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        srv.bind(("127.0.0.1", 0))
        port = srv.getsockname()[1]
        srv.listen(8)
        stop_ev = threading.Event()
        open_conns = []

        def blackhole():
            srv.settimeout(0.2)
            while not stop_ev.is_set():
                try:
                    c, _ = srv.accept()
                except socket.timeout:
                    continue
                except OSError:
                    break
                open_conns.append(c)
                try:
                    c.settimeout(0.5)
                    req = c.recv(4096)
                    if b"stream" in req:
                        c.sendall(
                            b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\n"
                            b"Content-Length: 4096\r\n\r\n"
                            + _sse_frame({"content": '{"brief":{"short_answer":"半截'})
                        )
                    else:
                        c.sendall(
                            b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n"
                            b"Content-Length: 4096\r\n\r\n{\"results\":["
                        )
                except OSError:
                    pass

        thread = threading.Thread(target=blackhole, daemon=True)
        thread.start()

        def cleanup_sock():
            stop_ev.set()
            for c in open_conns:
                try:
                    c.close()
                except OSError:
                    pass
            srv.close()
            thread.join(timeout=1.0)

        self.addCleanup(cleanup_sock)

        # (a) SearchHTTP hits idle read timeout (0.35s) instead of waiting 25s total deadline
        budget = ModelBudget(self.root / "search-drop.sqlite3", limit=8)
        self.addCleanup(budget.close)
        search = DeepSeekSearch("synthetic-key", budget, endpoint=f"http://127.0.0.1:{port}")
        self.addCleanup(search.close)
        search._TOTAL_TIMEOUT_SECONDS = 25.0
        search._READ_IDLE_TIMEOUT_SECONDS = 0.35
        # Capture the pooled session used by the failing request. A replacement
        # has not dispatched yet, so it has no reason to have an adapter mounted.
        with search.sessions.acquire() as original:
            pass

        t0 = time.perf_counter()
        with self.assertRaises(SearchOutcomeUnknown):
            search.search("silent drop probe")
        dt = time.perf_counter() - t0
        self.assertLess(dt, 2.0, f"SearchHTTP hung instead of hitting idle timeout ({dt:.2f}s)")

        self.assertIsInstance(original.get_adapter("https://example.invalid"), KeepAliveHTTPAdapter)
        with search.sessions.acquire() as sess:
            self.assertIsNot(sess, original)
            self.assertNotIn(original, search.sessions.sessions)

        # (b) model_stream.read_completion lowers 180s socket timeout to STREAM_IDLE_TIMEOUT (0.35s)
        with patch.object(model_stream, "STREAM_IDLE_TIMEOUT", 0.35):
            with requests.Session() as sess:
                sess.trust_env = False
                resp = sess.post(f"http://127.0.0.1:{port}/stream", json={"stream": True}, stream=True, timeout=(2, 180))
                with resp:
                    t1 = time.perf_counter()
                    with self.assertRaises(requests.exceptions.ReadTimeout):
                        model_stream.read_completion(resp, lambda _n: None, progress=lambda *_: None)
                    dt_stream = time.perf_counter() - t1
        self.assertLess(dt_stream, 2.0, f"SSE stream hung instead of hitting idle timeout ({dt_stream:.2f}s)")

    # ------------------------------------------------------------------
    # 7. DashScopeVocabularySync pooled session & keepalive adapter
    # ------------------------------------------------------------------
    def test_dashscope_vocabulary_sync_uses_pooled_keepalive_session(self):
        sync = DashScopeVocabularySync()
        self.addCleanup(sync.close)
        seen_sessions = []

        class _OkResp:
            status_code = 200

            def json(self):
                return {"output": {"vocabulary_id": "vocab-pooled-01"}}

        orig_post = requests.Session.post

        def spy_post(session, *args, **kwargs):
            seen_sessions.append(session)
            return _OkResp()

        with patch.object(requests.Session, "post", spy_post):
            v1 = sync.sync("https://dashscope.aliyuncs.com", "k", "fun-asr-realtime", ["星桥网关"])
            v2 = sync.sync("https://dashscope.aliyuncs.com", "k", "fun-asr-realtime", ["海若模型"])
        self.assertEqual((v1, v2), ("vocab-pooled-01", "vocab-pooled-01"))
        self.assertEqual(len(seen_sessions), 2)
        self.assertIs(seen_sessions[0], seen_sessions[1], "DashScopeVocabularySync must reuse pooled Session")
        self.assertIsInstance(seen_sessions[0].get_adapter("https://dashscope.aliyuncs.com"), KeepAliveHTTPAdapter)


if __name__ == "__main__":
    unittest.main()
