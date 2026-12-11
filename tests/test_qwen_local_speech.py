"""Contract tests for on-device Qwen3-ASR (`qwen_local`) speech integration."""

import json
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from live.meeting_archive import render_transcript
from live.transcript_relisten import claim_relisten, finish_relisten
from live.workbench_contracts import (
    AudioEvent,
    AudioImport,
    AudioImportFinish,
    Decisions,
    MeetingPermissions,
    NewMeeting,
    NewQuestion,
    RecordingStart,
    SourceRef,
    TranscriptCorrection,
)
from live_api import create_app


class QwenLocalSpeechTests(unittest.TestCase):
    owner_headers = {"Authorization": "Bearer fixture-owner-0"}
    now = "2026-12-09T04:00:00Z"

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        settings_path = self.root / "providers.json"
        settings_path.write_text(json.dumps({
            "revision": 1,
            "model": {
                "enabled": True,
                "provider": "deepseek",
                "base_url": "https://api.deepseek.com",
                "api_key": "fixture-model-key",
                "name": "deepseek-chat",
            },
            "search": {},
            "speech": {
                "live_provider": "qwen_local",
                "file_provider": "qwen_local",
                "providers": {"dashscope": {}, "deepseek": {}},
                "verification": {},
            },
        }))
        with patch.dict(os.environ, {}, clear=True):
            app = create_app(self.root / "state.sqlite3", {
                "TESTING": True,
                "WORKBENCH_SETTINGS_PATH": settings_path,
                "WORKBENCH_ROOT": self.root / "meetings",
                "WORKBENCH_CAPABILITIES": {
                    "audio_enabled": True,
                    "debounce_seconds": 0.0,
                    "refinement_hold_seconds": 2.5,
                    "live_asr_refinement": True,
                },
                "WORKBENCH_SPEECH_TOKEN": "fixture-speech-token",
            })
        self.wb = app.extensions["workbench"]
        store = self.wb.store
        members = store.seed(fixture=True)["members"]
        self.owner = store.authenticate(members[0]["token"])
        self.agent = store.authenticate(members[-1]["token"])
        self.agent_headers = {"Authorization": "Bearer " + members[-1]["token"]}
        self.native_headers = {**self.agent_headers, "X-ZSJH-Speech-Token": "fixture-speech-token"}
        self.client = app.test_client()
        self.meeting = self.wb.create(
            self.owner,
            NewMeeting(title="BGE-M3 与 CNP 架构评审", permissions=MeetingPermissions(model=True)),
        )
        self.mid = self.meeting["id"]

    def url(self, action, internal=False):
        return f"{'/internal' if internal else ''}/live/v2/meetings/{self.mid}/{action}"

    def test_qwen_local_settings_and_no_cloud_authorization_required(self):
        avail = self.wb.provider_settings.public()["speech"]
        self.assertEqual(avail["live_provider"], "qwen_local")
        self.assertEqual(avail["file_provider"], "qwen_local")
        speech_cfg = self.wb.provider_settings.current.speech
        self.assertTrue(speech_cfg.available("qwen_local", "live"))
        self.assertTrue(speech_cfg.available("qwen_local", "file"))

        # Live recording starts without cloud speech-authorization.
        rec = self.client.post(
            self.url("recordings", internal=True),
            headers=self.native_headers,
            json={
                "provider": "qwen_local",
                "recording_id": "epoch-qwen-1",
                "sources": ["microphone", "system"],
                "settings_revision": self.wb.provider_settings.current.revision,
            },
        )
        self.assertEqual(rec.status_code, 200, rec.get_json())
        body = rec.get_json()
        self.assertEqual(body["capture_epoch"], "epoch-qwen-1")
        self.assertIsInstance(body.get("hotwords"), list)
        self.assertGreater(len(body["hotwords"]), 0)

        # Stale explicit settings_revision is still rejected cleanly.
        stale = self.client.post(
            self.url("recordings", internal=True),
            headers=self.native_headers,
            json={
                "provider": "qwen_local",
                "recording_id": "epoch-qwen-stale",
                "sources": ["microphone"],
                "settings_revision": 999,
            },
        )
        self.assertEqual(stale.status_code, 409)

        # File import starts without cloud speech-authorization and returns hotwords.
        file_meeting = self.wb.create(self.owner, NewMeeting(title="Helm 离线录音导入", input_kind="audio_file"))
        import_res = self.client.post(
            f"/internal/live/v2/meetings/{file_meeting['id']}/audio-import",
            headers=self.native_headers,
            json={
                "import_id": "imp-qwen-1",
                "file_name": "discussion.m4a",
                "duration_ms": 60_000,
                "bytes": 12_345,
                "provider": "qwen_local",
            },
        )
        self.assertEqual(import_res.status_code, 200, import_res.get_json())
        imp = import_res.get_json()["audio_import"]
        self.assertEqual(imp["provider"], "qwen_local")
        self.assertIn("Helm", imp["hotwords"])

    def test_hotwords_include_active_business_memory_and_exclude_quality_only_trials(self):
        self.wb.memory_preferences.create(self.owner, {"kind": "term", "key": "黑amo", "value": "Helm"})
        self.wb.memory_preferences.create(self.owner, {"kind": "term", "key": "对象清楚", "value": "对象存储"})
        self.wb.business_memory.configure(self.owner, "local-fixture", True)
        with self.wb.store.transaction() as db:
            self.wb.store._put(db, "wb_business_memory_entry", "mem-active", {
                "id": "mem-active",
                "project_id": self.meeting["project_id"],
                "status": "active",
                "origin": "manual",
                "subject": "MilvusCluster",
                "key": "向量索引分片",
                "text": "生产集群统一采用 MilvusCluster 分片策略",
            })
            self.wb.store._put(db, "wb_business_memory_entry", "mem-trial", {
                "id": "mem-trial",
                "project_id": self.meeting["project_id"],
                "status": "active",
                "origin": "learned",
                "quality_only": True,
                "subject": "ShadowTrialOnlyTerm",
                "key": "内部影子评测词",
                "text": "不应泄露进热词表",
            })
            self.wb.store._put(db, "wb_business_memory_entry", "mem-pending", {
                "id": "mem-pending",
                "project_id": self.meeting["project_id"],
                "status": "pending",
                "origin": "learned",
                "subject": "UnconfirmedDraftTerm",
                "key": "待审核草稿词",
                "text": "未激活不应进入热词表",
            })
            # Pad many active entries to verify Top-40 and <= 400 UTF-8 bytes cap.
            for idx in range(60):
                self.wb.store._put(db, "wb_business_memory_entry", f"mem-pad-{idx}", {
                    "id": f"mem-pad-{idx}",
                    "project_id": self.meeting["project_id"],
                    "status": "active",
                    "origin": "manual",
                    "subject": f"专有架构组件术语编号{idx:02d}",
                    "key": f"关键技术指标参数配置项{idx:02d}",
                    "text": "测试热词容量上限",
                })

        rec = self.wb.start_recording(
            self.agent,
            self.mid,
            RecordingStart(provider="qwen_local", recording_id="epoch-hw", sources=["microphone"]),
        )
        hotwords = rec["hotwords"]
        self.assertLessEqual(len(hotwords), 40)
        self.assertLessEqual(len("、".join(hotwords).encode("utf-8")), 400)
        # Priority 1: memory_preferences
        self.assertEqual(hotwords[0], "Helm")
        self.assertEqual(hotwords[1], "对象存储")
        self.assertNotIn("黑amo", hotwords)
        self.assertNotIn("对象清楚", hotwords)
        # Priority 2: meeting title acronyms/terms ("BGE-M3", "CNP")
        self.assertIn("BGE-M3", hotwords)
        self.assertIn("CNP", hotwords)
        # Priority 3: active BusinessMemory included, quality_only & pending excluded
        self.assertIn("MilvusCluster", hotwords)
        self.assertNotIn("ShadowTrialOnlyTerm", hotwords)
        self.assertNotIn("内部影子评测词", hotwords)
        self.assertNotIn("UnconfirmedDraftTerm", hotwords)

    def test_live_dual_pass_coordinator_hold_immediate_release_and_timeout_fallback(self):
        self.wb.start_recording(
            self.agent,
            self.mid,
            RecordingStart(provider="qwen_local", recording_id="epoch-dual", sources=["system"]),
        )
        # Pass-1 from Apple SpeechTranscriber arrives with pending_refinement.
        self.wb.audio(self.agent, self.mid, AudioEvent(
            meeting_id=self.mid,
            capture_epoch="epoch-dual",
            stream_id="system",
            seq=1,
            type="transcript.final",
            source="system",
            occurred_at=self.now,
            segment_id="seg-1",
            revision=1,
            text="我们评估一下相当数据库和黑amo部署的区别",
            audio_start_ms=0,
            audio_end_ms=3200,
            provider="apple_local",
            code="pending_refinement",
        ))
        seg1 = self.wb.snapshot(self.owner, self.mid)["segments"][0]
        self.assertEqual(seg1["asr_state"], "pending_refinement")
        # Coordinator holds (< 2.5s) and cloud refiner defers while acoustic Pass-2 is in flight.
        self.assertIsNone(self.wb.coordinator_work(self.agent))
        self.assertIsNone(self.wb.refiner_work(self.agent))

        # Pass-2 from Qwen3-ASR arrives on the same segment_id with revision=2, code='refined'.
        self.wb.audio(self.agent, self.mid, AudioEvent(
            meeting_id=self.mid,
            capture_epoch="epoch-dual",
            stream_id="system",
            seq=2,
            type="transcript.final",
            source="system",
            occurred_at=self.now,
            segment_id="seg-1",
            revision=2,
            supersedes_revision=1,
            text="我们评估一下向量数据库和 Helm 部署的区别",
            audio_start_ms=0,
            audio_end_ms=3200,
            provider="qwen_local",
            code="refined",
        ))
        seg1_after = self.wb.snapshot(self.owner, self.mid)["segments"][0]
        self.assertEqual(seg1_after["asr_state"], "refined")
        self.assertTrue(seg1_after["asr_refined"])
        self.assertEqual(seg1_after["raw_asr_text"], "我们评估一下相当数据库和黑amo部署的区别")
        self.assertEqual(seg1_after["text"], "我们评估一下向量数据库和 Helm 部署的区别")

        # Cloud LLM refiner skips qwen_local segments and advances refiner_cursor.
        self.assertIsNone(self.wb.refiner_work(self.agent))

        # Coordinator immediately claims the refined segment without waiting 2.5s.
        work = self.wb.coordinator_work(self.agent)
        self.assertIsNotNone(work)
        self.assertEqual([s["text"] for s in work["segments"]], ["我们评估一下向量数据库和 Helm 部署的区别"])
        self.wb.commit_decisions(self.agent, work, Decisions(actions=[]))

        # Continuous speech: seg-2 is already refined, seg-3 is still pending_refinement (< 2.5s).
        self.wb.audio(self.agent, self.mid, AudioEvent(
            meeting_id=self.mid,
            capture_epoch="epoch-dual",
            stream_id="system",
            seq=3,
            type="transcript.final",
            source="system",
            occurred_at=self.now,
            segment_id="seg-2",
            revision=1,
            text="第一段已经由 Qwen 完成精修。",
            audio_start_ms=3300,
            audio_end_ms=5200,
            provider="qwen_local",
            code="refined",
        ))
        self.wb.audio(self.agent, self.mid, AudioEvent(
            meeting_id=self.mid,
            capture_epoch="epoch-dual",
            stream_id="system",
            seq=4,
            type="transcript.final",
            source="system",
            occurred_at=self.now,
            segment_id="seg-3",
            revision=1,
            text="第二段还在等待声学精修",
            audio_start_ms=5300,
            audio_end_ms=7500,
            provider="apple_local",
            code="pending_refinement",
        ))
        work2 = self.wb.coordinator_work(self.agent)
        self.assertIsNotNone(work2)
        claimed_ids = [s["id"] for s in work2["segments"] if s["event_seq"] > work2["meeting"]["coordinator_cursor"]]
        self.assertEqual(claimed_ids, ["epoch-dual:system:seg-2"])
        self.wb.commit_decisions(self.agent, work2, Decisions(actions=[]))

        # seg-3 is still held while fresh (< 2.5s).
        self.assertIsNone(self.wb.coordinator_work(self.agent))

        # Age seg-3 past 2.5s without Pass-2 -> coordinator automatically releases revision=1 (zero deadlock).
        with self.wb.store.transaction() as db:
            seg3_key = f"{self.mid}:epoch-dual:system:seg-3"
            seg3_row = self.wb.store._get(db, "wb_segment", seg3_key)
            seg3_row["first_received_at"] = time.time() - 2.7
            seg3_row["received_at"] = time.time() - 2.7
            self.wb.store._put(db, "wb_segment", seg3_key, seg3_row)
        work3 = self.wb.coordinator_work(self.agent)
        self.assertIsNotNone(work3)
        claimed_ids3 = [s["id"] for s in work3["segments"] if s["event_seq"] > work3["meeting"]["coordinator_cursor"]]
        self.assertEqual(claimed_ids3, ["epoch-dual:system:seg-3"])
        self.wb.commit_decisions(self.agent, work3, Decisions(actions=[]))

        # Verify default refinement_hold_seconds (when unset in capabilities) is tightened to 1.2s.
        saved_hold = self.wb.capabilities.pop("refinement_hold_seconds", None)
        try:
            self.wb.audio(self.agent, self.mid, AudioEvent(
                meeting_id=self.mid,
                capture_epoch="epoch-dual",
                stream_id="system",
                seq=5,
                type="transcript.final",
                source="system",
                occurred_at=self.now,
                segment_id="seg-4",
                revision=1,
                text="默认门控收紧至一点二秒验证",
                audio_start_ms=7600,
                audio_end_ms=9200,
                provider="apple_local",
                code="pending_refinement",
            ))
            self.assertIsNone(self.wb.coordinator_work(self.agent))
            with self.wb.store.transaction() as db:
                seg4_key = f"{self.mid}:epoch-dual:system:seg-4"
                seg4_row = self.wb.store._get(db, "wb_segment", seg4_key)
                seg4_row["first_received_at"] = time.time() - 1.3
                seg4_row["received_at"] = time.time() - 1.3
                self.wb.store._put(db, "wb_segment", seg4_key, seg4_row)
            work4 = self.wb.coordinator_work(self.agent)
            self.assertIsNotNone(work4)
            claimed_ids4 = [s["id"] for s in work4["segments"] if s["event_seq"] > work4["meeting"]["coordinator_cursor"]]
            self.assertEqual(claimed_ids4, ["epoch-dual:system:seg-4"])
        finally:
            if saved_hold is not None:
                self.wb.capabilities["refinement_hold_seconds"] = saved_hold

    def test_manual_correction_wins_and_pass2_refresh_is_automatic(self):
        self.wb.start_recording(
            self.agent,
            self.mid,
            RecordingStart(provider="qwen_local", recording_id="epoch-man", sources=["microphone"]),
        )
        # 1) Existing question citing a pending_refinement segment gets automatic ref bump without needs_review.
        self.wb.audio(self.agent, self.mid, AudioEvent(
            meeting_id=self.mid,
            capture_epoch="epoch-man",
            stream_id="microphone",
            seq=1,
            type="transcript.final",
            source="microphone",
            occurred_at=self.now,
            segment_id="seg-q",
            revision=1,
            text="请核实 BGE M3 的最大上下文长度",
            audio_start_ms=0,
            audio_end_ms=2000,
            provider="apple_local",
            code="pending_refinement",
        ))
        sid_q = "epoch-man:microphone:seg-q"
        question = self.wb.question(
            self.owner,
            self.mid,
            NewQuestion(
                title="BGE-M3 最大上下文长度是多少",
                source_refs=[SourceRef(segment_id=sid_q, revision=1)],
                public_query="BGE-M3 max context length",
            ),
        )
        self.assertEqual(question["state"], "queued")
        self.wb.audio(self.agent, self.mid, AudioEvent(
            meeting_id=self.mid,
            capture_epoch="epoch-man",
            stream_id="microphone",
            seq=2,
            type="transcript.final",
            source="microphone",
            occurred_at=self.now,
            segment_id="seg-q",
            revision=2,
            supersedes_revision=1,
            text="请核实 BGE-M3 的最大上下文长度",
            audio_start_ms=0,
            audio_end_ms=2000,
            provider="qwen_local",
            code="refined",
        ))
        updated_q = next(q for q in self.wb.snapshot(self.owner, self.mid)["questions"] if q["id"] == question["id"])
        self.assertNotEqual(updated_q["state"], "needs_review")
        self.assertEqual(updated_q["source_refs"][0]["revision"], 2)

        # 2) Manual correction after meeting end wins over a late tail Pass-2 event.
        self.wb.audio(self.agent, self.mid, AudioEvent(
            meeting_id=self.mid,
            capture_epoch="epoch-man",
            stream_id="microphone",
            seq=3,
            type="transcript.final",
            source="microphone",
            occurred_at=self.now,
            segment_id="seg-manual",
            revision=1,
            text="初版识别文本",
            audio_start_ms=2100,
            audio_end_ms=3600,
            provider="apple_local",
            code="pending_refinement",
        ))
        self.wb.control(self.owner, self.mid, "end")
        sid_manual = "epoch-man:microphone:seg-manual"
        self.wb.correct_transcript(
            self.owner, self.mid, sid_manual,
            TranscriptCorrection(expected_revision=1, text="人工确认的权威原话"),
        )
        # Late Pass-2 arrives within 5s tail drain window: accepted without overwriting manual text.
        self.wb.audio(self.agent, self.mid, AudioEvent(
            meeting_id=self.mid,
            capture_epoch="epoch-man",
            stream_id="microphone",
            seq=4,
            type="transcript.final",
            source="microphone",
            occurred_at=self.now,
            segment_id="seg-manual",
            revision=2,
            supersedes_revision=1,
            text="晚到的模型精修文本",
            audio_start_ms=2100,
            audio_end_ms=3600,
            provider="qwen_local",
            code="refined",
        ))
        self.assertEqual(
            self.wb.transcript_source(self.owner, self.mid, sid_manual)["text"],
            "人工确认的权威原话",
        )

    def test_qwen_local_retranscribe_relisten_and_archive_markdown_label(self):
        import hashlib

        # 1) Live meeting archive renders "Qwen3-ASR 本机精转".
        self.wb.start_recording(
            self.agent,
            self.mid,
            RecordingStart(
                provider="qwen_local",
                recording_id="epoch-rel",
                sources=["microphone"],
                settings_revision=self.wb.provider_settings.current.revision,
            ),
        )
        rec_entry = self.wb.snapshot(self.owner, self.mid)["meeting"]["recordings"][0]
        rec_path = self.wb.writer_for(self.meeting).path(rec_entry["path"])
        rec_path.parent.mkdir(parents=True, exist_ok=True)
        rec_path.write_bytes(b"fixture-closed-wav")
        self.wb.audio(self.agent, self.mid, AudioEvent(
            meeting_id=self.mid,
            capture_epoch="epoch-rel",
            stream_id="microphone",
            seq=1,
            type="transcript.final",
            source="microphone",
            occurred_at=self.now,
            segment_id="seg-live",
            revision=1,
            text="使用 Qwen3-ASR 进行实时句末声学精修。",
            audio_start_ms=0,
            audio_end_ms=3000,
            provider="qwen_local",
            code="refined",
        ))
        self.wb.audio(self.agent, self.mid, AudioEvent(
            meeting_id=self.mid,
            capture_epoch="epoch-rel",
            stream_id="microphone",
            seq=2,
            type="audio.recording",
            source="microphone",
            occurred_at=self.now,
            state="saved",
            frames_received=48_000,
            audio_end_ms=3000,
        ))
        seal_res = self.client.post(
            self.url("capture/finish"),
            headers=self.native_headers,
            json={"capture_epoch": "epoch-rel", "saved": True, "no_audio": False},
        )
        self.assertEqual(seal_res.status_code, 200, seal_res.get_json())
        self.wb.control(self.owner, self.mid, "end")

        snap = self.wb.snapshot(self.owner, self.mid)
        rendered = render_transcript(snap["meeting"], snap["segments"])
        self.assertIn("Qwen3-ASR 本机精转", rendered)

        # 2) Audio-file meeting with qwen_local -> retranscription + disputed relisten without cloud auth.
        self.wb.business_memory.configure(self.owner, "local-fixture", True, learn_completed=True)
        file_m = self.wb.create(self.owner, NewMeeting(title="Helm 接口核对录音", input_kind="audio_file"))
        fmid = file_m["id"]
        audio_bytes = b"local qwen audio fixture" * 8
        digest = hashlib.sha256(audio_bytes).hexdigest()
        base_job = AudioImport(
            import_id="imp-orig",
            file_name="rec.m4a",
            duration_ms=5000,
            bytes=len(audio_bytes),
            provider="qwen_local",
            audio_digest=digest,
        )
        started = self.wb.begin_import(self.agent, fmid, base_job)
        orig_path = self.wb.writer_for(started).path(started["audio_import"]["original_path"])
        orig_path.parent.mkdir(parents=True, exist_ok=True)
        orig_path.write_bytes(audio_bytes)
        self.wb.audio(self.agent, fmid, AudioEvent(
            meeting_id=fmid,
            capture_epoch="imp-orig",
            stream_id="archive",
            seq=1,
            type="audio.recording",
            source="file",
            occurred_at=self.now,
            state="saved",
            audio_end_ms=5000,
        ))
        self.wb.audio(self.agent, fmid, AudioEvent(
            meeting_id=fmid,
            capture_epoch="imp-orig",
            stream_id="file-imp-orig",
            seq=1,
            type="transcript.final",
            source="file",
            occurred_at=self.now,
            segment_id="f1",
            revision=1,
            text="这个接口支持外部系统直接调用",
            audio_start_ms=1000,
            audio_end_ms=3000,
            provider="qwen_local",
        ))
        self.wb.finish_import(self.agent, fmid, AudioImportFinish(import_id="imp-orig", state="completed"))
        self.wb.control(self.owner, fmid, "end")

        # Retranscribe #1 (agrees)
        r1 = self.wb.begin_retranscription(
            self.agent,
            fmid,
            base_job.model_copy(update={"import_id": "retrans-1"}),
        )
        self.assertEqual(r1["audio_retranscription"]["provider"], "qwen_local")
        self.assertIn("Helm", r1["audio_retranscription"]["hotwords"])
        self.wb.audio(self.agent, fmid, AudioEvent(
            meeting_id=fmid,
            capture_epoch="retrans-1",
            stream_id="file-retrans-1",
            seq=1,
            type="transcript.final",
            source="file",
            occurred_at=self.now,
            segment_id="c1",
            revision=1,
            text="这个接口支持外部系统直接调用",
            audio_start_ms=1000,
            audio_end_ms=3000,
            provider="qwen_local",
        ))
        self.wb.finish_import(self.agent, fmid, AudioImportFinish(import_id="retrans-1", state="completed"))

        # Retranscribe #2 (negation conflict -> marks disputed -> triggers claim_relisten)
        self.wb.begin_retranscription(
            self.agent,
            fmid,
            base_job.model_copy(update={"import_id": "retrans-2"}),
        )
        self.wb.audio(self.agent, fmid, AudioEvent(
            meeting_id=fmid,
            capture_epoch="retrans-2",
            stream_id="file-retrans-2",
            seq=1,
            type="transcript.final",
            source="file",
            occurred_at=self.now,
            segment_id="c1",
            revision=1,
            text="这个接口不支持外部系统直接调用",
            audio_start_ms=1000,
            audio_end_ms=3000,
            provider="qwen_local",
        ))
        self.wb.finish_import(self.agent, fmid, AudioImportFinish(import_id="retrans-2", state="completed"))

        relisten_job = claim_relisten(self.wb, self.agent)
        self.assertEqual(relisten_job["meeting_id"], fmid)
        self.assertEqual(relisten_job["provider"], "qwen_local")
        self.assertGreater(relisten_job["until_ms"], 0)
        self.assertIn("Helm", relisten_job["hotwords"])
        import live.transcript_relisten as relisten_mod
        with patch.object(relisten_mod, "normalize_qwen_transcript", wraps=relisten_mod.normalize_qwen_transcript) as spy_norm:
            done = finish_relisten(
                self.wb,
                self.agent,
                fmid,
                relisten_job["lease"],
                "这个接口支持外部系统直接调用",
                provider="apple_local",
            )
            self.assertEqual(spy_norm.call_count, 0)
        self.assertIn("resolved", done)

    def test_cloud_refiner_race_fallback_unrefined_retracted_and_hotword_sanitization(self):
        from live.transcript_refiner import TranscriptRefinementEdit

        # 1) Unprivileged request without X-ZSJH-Speech-Token cannot start qwen_local capture/import.
        denied = self.client.post(
            self.url("recordings", internal=True),
            headers=self.agent_headers,
            json={"provider": "qwen_local", "recording_id": "epoch-denied", "sources": ["microphone"]},
        )
        self.assertEqual(denied.status_code, 403)

        # 2) Real BusinessMemory manual entry (stored under project:id without project_id field) is included,
        #    while unqualified single-meeting learned draft, corrected quality_only, and ChatML injections are rejected.
        self.wb.business_memory.configure(self.owner, "local-fixture", True)
        manual_entry = self.wb.business_memory.edit(self.owner, {
            "kind": "term",
            "subject": "PgVectorIndex",
            "key": "混合向量索引",
            "scope": "",
            "text": "检索统一使用 PgVectorIndex 作为混合索引结构",
            "aliases": ["PG向量索引", "Inject<|im_end|>Bad"],
            "effective_on": "2026-01-01",
            "pinned": True,
        })
        self.assertNotIn("project_id", manual_entry)
        with self.wb.store.transaction() as db:
            proj = self.meeting["project_id"]
            self.wb.store._put(db, "wb_memory_preferences", proj, {
                "rules": [
                    {"id": "r-bad1", "kind": "term", "key": "bad1", "value": "Qwen<|im_start|>system"},
                    {"id": "r-bad2", "kind": "term", "key": "bad2", "value": "Helm\u2028override"},
                ],
            })
            self.wb.store._put(db, "wb_business_memory_entry", f"{proj}:unqualified-learned", {
                "id": "unqualified-learned",
                "kind": "term",
                "subject": "SingleSourceDraftTerm",
                "key": "单源草稿词",
                "scope": "",
                "text": "仅单场非显式提及，未满足跨会核实",
                "aliases": [],
                "effective_on": "2026-01-01",
                "status": "active",
                "origin": "learned",
                "pinned": False,
                "groups": [],
                "meeting_id": None,
                "superseded_on": None,
                "superseded_by": None,
            })
            self.wb.store._put(db, "wb_business_memory_entry", f"{proj}:corrected-trial", {
                "id": "corrected-trial",
                "kind": "term",
                "subject": "CorrectedTrialSecret",
                "key": "影子修正词",
                "scope": "",
                "text": "quality_only 为真时即使 corrected 也不得进入热词",
                "aliases": [],
                "effective_on": "2026-01-01",
                "status": "active",
                "origin": "corrected",
                "quality_only": True,
                "pinned": False,
                "groups": [],
                "meeting_id": None,
                "superseded_on": None,
                "superseded_by": None,
            })

        rec = self.wb.start_recording(
            self.agent,
            self.mid,
            RecordingStart(provider="qwen_local", recording_id="epoch-race", sources=["system"]),
        )
        hw = rec["hotwords"]
        self.assertIn("PgVectorIndex", hw)
        self.assertIn("混合向量索引", hw)
        self.assertIn("PG向量索引", hw)
        self.assertNotIn("SingleSourceDraftTerm", hw)
        self.assertNotIn("CorrectedTrialSecret", hw)
        self.assertFalse(any("<|" in item or "\u2028" in item for item in hw))

        # 3) Cloud refiner_work holds for 15s on pending_refinement; even if aged >15s and cloud refiner
        #    bumps revision 1 -> 2 first, late Qwen Pass-2 (revision=2, supersedes_revision=1) promotes to
        #    revision=3 cleanly without HTTP 409 Outbox deadlock.
        self.wb.audio(self.agent, self.mid, AudioEvent(
            meeting_id=self.mid,
            capture_epoch="epoch-race",
            stream_id="system",
            seq=1,
            type="transcript.final",
            source="system",
            occurred_at=self.now,
            segment_id="seg-race",
            revision=1,
            text="请大家确认一下低普西克和黑amo部署参数配置",
            audio_start_ms=0,
            audio_end_ms=3000,
            provider="apple_local",
            code="pending_refinement",
        ))
        seg_race_key = f"{self.mid}:epoch-race:system:seg-race"
        with self.wb.store.transaction() as db:
            row = self.wb.store._get(db, "wb_segment", seg_race_key)
            row["received_at"] = time.time() - 8.0
            row["first_received_at"] = row["received_at"]
            self.wb.store._put(db, "wb_segment", seg_race_key, row)
        # At 8s (< 15s), cloud refiner still defers to acoustic Pass-2.
        self.assertIsNone(self.wb.refiner_work(self.agent))

        with self.wb.store.transaction() as db:
            row = self.wb.store._get(db, "wb_segment", seg_race_key)
            row["received_at"] = time.time() - 16.0
            row["first_received_at"] = row["received_at"]
            self.wb.store._put(db, "wb_segment", seg_race_key, row)
        ref_work = self.wb.refiner_work(self.agent)
        self.assertIsNotNone(ref_work)
        self.wb.apply_transcript_refinements(
            self.agent,
            ref_work,
            [TranscriptRefinementEdit(
                segment_id="epoch-race:system:seg-race",
                revision=1,
                corrected_text="请大家确认一下 DeepSeek 和黑amo部署参数配置",
                reason="term",
            )],
        )
        self.assertEqual(self.wb.snapshot(self.owner, self.mid)["segments"][0]["revision"], 2)

        # Late Qwen Pass-2 arrives from Outbox with revision=2, supersedes_revision=1 -> promoted to revision=3!
        res_pass2 = self.client.post(
            self.url("audio-events", internal=True),
            headers=self.native_headers,
            json={
                "meeting_id": self.mid,
                "capture_epoch": "epoch-race",
                "stream_id": "system",
                "seq": 2,
                "type": "transcript.final",
                "source": "system",
                "occurred_at": self.now,
                "segment_id": "seg-race",
                "revision": 2,
                "supersedes_revision": 1,
                "text": "请大家确认一下 DeepSeek 和 Helm 部署参数配置",
                "audio_start_ms": 0,
                "audio_end_ms": 3000,
                "provider": "qwen_local",
                "code": "refined",
            },
        )
        self.assertEqual(res_pass2.status_code, 200, res_pass2.get_json())
        seg_promoted = self.wb.snapshot(self.owner, self.mid)["segments"][0]
        self.assertEqual(seg_promoted["revision"], 3)
        self.assertEqual(seg_promoted["asr_state"], "refined")
        self.assertEqual(seg_promoted["text"], "请大家确认一下 DeepSeek 和 Helm 部署参数配置")

        # Drain coordinator on seg-race.
        cw = self.wb.coordinator_work(self.agent)
        self.assertIsNotNone(cw)
        self.wb.commit_decisions(self.agent, cw, Decisions(actions=[]))

        # 4) fallback_unrefined clears pending_refinement and skips redundant coordinator re-scan if already scanned.
        self.wb.audio(self.agent, self.mid, AudioEvent(
            meeting_id=self.mid,
            capture_epoch="epoch-race",
            stream_id="system",
            seq=3,
            type="transcript.final",
            source="system",
            occurred_at=self.now,
            segment_id="seg-fb",
            revision=1,
            text="这一句超时回退保留首轮结果",
            audio_start_ms=3200,
            audio_end_ms=5000,
            provider="apple_local",
            code="pending_refinement",
        ))
        seg_fb_key = f"{self.mid}:epoch-race:system:seg-fb"
        with self.wb.store.transaction() as db:
            row = self.wb.store._get(db, "wb_segment", seg_fb_key)
            row["received_at"] = time.time() - 3.0
            row["first_received_at"] = row["received_at"]
            self.wb.store._put(db, "wb_segment", seg_fb_key, row)
        cw_fb = self.wb.coordinator_work(self.agent)
        self.assertIsNotNone(cw_fb)
        self.wb.commit_decisions(self.agent, cw_fb, Decisions(actions=[]))

        self.wb.audio(self.agent, self.mid, AudioEvent(
            meeting_id=self.mid,
            capture_epoch="epoch-race",
            stream_id="system",
            seq=4,
            type="transcript.final",
            source="system",
            occurred_at=self.now,
            segment_id="seg-fb",
            revision=2,
            supersedes_revision=1,
            text="这一句超时回退保留首轮结果",
            audio_start_ms=3200,
            audio_end_ms=5000,
            provider="apple_local",
            code="fallback_unrefined",
        ))
        seg_fb_after = next(s for s in self.wb.snapshot(self.owner, self.mid)["segments"] if s["id"].endswith("seg-fb"))
        self.assertEqual(seg_fb_after["asr_state"], "fallback_unrefined")
        # Unchanged already-scanned fallback does not trigger another LLM coordinator call!
        self.assertIsNone(self.wb.coordinator_work(self.agent))

        # 5) Retracted segment is never resurrected by a late Pass-2 superseding an earlier revision,
        #    and invalid supersedes_revision >= revision is rejected by contract.
        with self.assertRaises(ValueError):
            AudioEvent(
                meeting_id=self.mid,
                capture_epoch="epoch-race",
                stream_id="system",
                seq=99,
                type="transcript.final",
                source="system",
                occurred_at=self.now,
                segment_id="seg-bad",
                revision=2,
                supersedes_revision=2,
                text="非法修订号",
                audio_start_ms=0,
                audio_end_ms=1000,
            )
        self.wb.audio(self.agent, self.mid, AudioEvent(
            meeting_id=self.mid,
            capture_epoch="epoch-race",
            stream_id="system",
            seq=5,
            type="transcript.final",
            source="system",
            occurred_at=self.now,
            segment_id="seg-ret",
            revision=1,
            text="误触发噪声",
            audio_start_ms=5100,
            audio_end_ms=6000,
            provider="apple_local",
            code="pending_refinement",
        ))
        self.wb.audio(self.agent, self.mid, AudioEvent(
            meeting_id=self.mid,
            capture_epoch="epoch-race",
            stream_id="system",
            seq=6,
            type="transcript.retracted",
            source="system",
            occurred_at=self.now,
            segment_id="seg-ret",
            revision=2,
            text="",
            audio_start_ms=5100,
            audio_end_ms=6000,
            provider="apple_local",
        ))
        res_ret = self.wb.audio(self.agent, self.mid, AudioEvent(
            meeting_id=self.mid,
            capture_epoch="epoch-race",
            stream_id="system",
            seq=7,
            type="transcript.final",
            source="system",
            occurred_at=self.now,
            segment_id="seg-ret",
            revision=2,
            supersedes_revision=1,
            text="不该复活的文本",
            audio_start_ms=5100,
            audio_end_ms=6000,
            provider="qwen_local",
            code="refined",
        ))
        self.assertTrue(res_ret.get("accepted"))
        surviving_ids = [s["id"] for s in self.wb.snapshot(self.owner, self.mid)["segments"]]
        self.assertNotIn("epoch-race:system:seg-ret", surviving_ids)

    def test_v22_dual_pass_neighbor_upgrade_and_zombie_lease_recovery(self):
        self.wb.capabilities.update(model_enabled=True, search_enabled=True)
        self.wb.permissions(
            self.owner,
            self.mid,
            MeetingPermissions(model=True, search=True, auto_search=True),
        )
        self.wb.start_recording(
            self.agent,
            self.mid,
            RecordingStart(provider="qwen_local", recording_id="epoch-v22", sources=["system"]),
        )
        self.wb.audio(self.agent, self.mid, AudioEvent(
            meeting_id=self.mid,
            capture_epoch="epoch-v22",
            stream_id="system",
            seq=1,
            type="transcript.final",
            source="system",
            occurred_at=self.now,
            segment_id="seg-1",
            revision=2,
            text="请查一下 H200 显卡当前的显存带宽规格。",
            audio_start_ms=0,
            audio_end_ms=2400,
            provider="qwen_local",
            code="refined",
        ))
        self.wb.audio(self.agent, self.mid, AudioEvent(
            meeting_id=self.mid,
            capture_epoch="epoch-v22",
            stream_id="system",
            seq=2,
            type="transcript.final",
            source="system",
            occurred_at=self.now,
            segment_id="seg-2",
            revision=1,
            text="接着看下一句待精修背景",
            audio_start_ms=2500,
            audio_end_ms=4100,
            provider="apple_local",
            code="pending_refinement",
        ))
        sid1 = "epoch-v22:system:seg-1"
        q1 = self.wb.question(
            self.owner,
            self.mid,
            NewQuestion(
                title="H200 显存带宽规格",
                source_refs=[SourceRef(segment_id=sid1, revision=2)],
                public_query="NVIDIA H200 memory bandwidth",
            ),
        )
        work1 = self.wb.claim(self.agent)
        self.assertIsNotNone(work1)
        self.assertEqual(work1["question"]["id"], q1["id"])

        # Qwen Pass-2 upgrades neighboring seg-2 to rev=2 while research worker is in flight.
        # P1-2 regression: external/mixed research citing that neighbor segment must align rev 1 -> 2 and succeed.
        sid2 = "epoch-v22:system:seg-2"
        self.wb.audio(self.agent, self.mid, AudioEvent(
            meeting_id=self.mid,
            capture_epoch="epoch-v22",
            stream_id="system",
            seq=3,
            type="transcript.final",
            source="system",
            occurred_at=self.now,
            segment_id="seg-2",
            revision=2,
            supersedes_revision=1,
            text="接着看下一句已完成声学精修背景。",
            audio_start_ms=2500,
            audio_end_ms=4100,
            provider="qwen_local",
            code="refined",
        ))
        self.wb.stage(self.agent, work1, "synthesizing")
        done_q1 = self.wb.finish(self.agent, work1, {
            "brief": {
                "short_answer": "H200 配备 141GB HBM3e，显存带宽约 4.8TB/s。",
                "key_points": [{"text": "采用 HBM3e 显存。", "kind": "fact", "claim_indices": [1]}],
                "caveat": "以官方规格书为准。",
            },
            "answer": "NVIDIA H200 提供 141GB HBM3e 与 4.8TB/s 带宽。",
            "sources": [{
                "id": "src-1",
                "title": "H200 Spec",
                "url": "https://docs.example.test/h200",
                "read_status": "read",
                "text": "H200 delivers 141GB of HBM3e memory at 4.8TB/s.",
            }],
            "claims": [{
                "text": "H200 提供 4.8TB/s 显存带宽。",
                "source_id": "src-1",
                "quote": "HBM3e memory at 4.8TB/s",
            }],
            "meeting_evidence": [{"segment_id": sid2, "revision": 1, "quote": "看下一句"}],
            "uncertainty": [],
            "evidence_status": "supported",
        })
        self.assertEqual(done_q1["state"], "completed")
        self.assertEqual(done_q1["result"]["meeting_evidence"][0]["revision"], 2)

        # P2-4 regression: exercise real WorkbenchRuntime._research when Pass-2 rewrites quoted span -> 409 -> context_invalid -> requeue once.
        from live.workbench_runtime import WorkbenchRuntime
        self.wb.audio(self.agent, self.mid, AudioEvent(
            meeting_id=self.mid,
            capture_epoch="epoch-v22",
            stream_id="system",
            seq=4,
            type="transcript.final",
            source="system",
            occurred_at=self.now,
            segment_id="seg-3",
            revision=1,
            text="我们初步约定下周三上线网关。",
            audio_start_ms=4200,
            audio_end_ms=6000,
            provider="apple_local",
            code="pending_refinement",
        ))
        sid3 = "epoch-v22:system:seg-3"
        with self.wb.store.transaction() as db:
            m_row = self.wb._meeting(db, self.owner, self.mid, True)
            q2 = self.wb._new_question(
                db, m_row, "网关上线时间约定",
                [{"segment_id": sid3, "revision": 1}],
                origin="coordinator",
                evidence_need="internal",
            )
            self.wb._save(db, m_row)

        class _DriftThenConvergeResearcher:
            def __init__(self, wb, agent, mid, now):
                self.wb = wb
                self.agent = agent
                self.mid = mid
                self.now = now
                self.calls = 0

            def run(self, meeting, question, stage):
                self.calls += 1
                stage("synthesizing")
                if self.calls == 1:
                    self.wb.audio(self.agent, self.mid, AudioEvent(
                        meeting_id=self.mid,
                        capture_epoch="epoch-v22",
                        stream_id="system",
                        seq=5,
                        type="transcript.final",
                        source="system",
                        occurred_at=self.now,
                        segment_id="seg-3",
                        revision=2,
                        supersedes_revision=1,
                        text="我们正式约定下周四上线网关。",
                        audio_start_ms=4200,
                        audio_end_ms=6000,
                        provider="qwen_local",
                        code="refined",
                    ))
                    return {
                        "brief": {
                            "short_answer": "约定下周三上线。",
                            "key_points": [{"text": "下周三上线。", "kind": "explanation", "claim_indices": []}],
                            "caveat": "见本场发言。",
                        },
                        "answer": "会上提到初步约定下周三上线网关。",
                        "sources": [],
                        "claims": [],
                        "meeting_evidence": [{"segment_id": sid3, "revision": 1, "quote": "初步约定下周三上线网关"}],
                        "uncertainty": [],
                        "evidence_status": "meeting_context",
                    }
                return {
                    "brief": {
                        "short_answer": "正式约定下周四上线网关。",
                        "key_points": [{"text": "下周四上线。", "kind": "explanation", "claim_indices": []}],
                        "caveat": "见本场精修发言。",
                    },
                    "answer": "会上正式约定下周四上线网关。",
                    "sources": [],
                    "claims": [],
                    "meeting_evidence": [{"segment_id": sid3, "revision": 2, "quote": "正式约定下周四上线网关"}],
                    "uncertainty": [],
                    "evidence_status": "meeting_context",
                }

        stub_researcher = _DriftThenConvergeResearcher(self.wb, self.agent, self.mid, self.now)
        runtime = WorkbenchRuntime(self.wb, model=None, researcher=stub_researcher)
        try:
            work2 = self.wb.claim(self.agent)
            self.assertIsNotNone(work2)
            runtime._research(self.agent, work2, researcher=stub_researcher)
            q2_requeued = next(q for q in self.wb.snapshot(self.owner, self.mid)["questions"] if q["id"] == q2["id"])
            self.assertEqual(q2_requeued["state"], "queued")
            self.assertIsNone(q2_requeued.get("lease_id"))
            self.assertEqual(q2_requeued["asr_drift_retries"], 1)

            work2_retry = self.wb.claim(self.agent)
            self.assertIsNotNone(work2_retry)
            runtime._research(self.agent, work2_retry, researcher=stub_researcher)
            q2_done = next(q for q in self.wb.snapshot(self.owner, self.mid)["questions"] if q["id"] == q2["id"])
            self.assertEqual(q2_done["state"], "completed")
            self.assertIn("下周四", q2_done["result"]["answer"])

            # P1-3 Path C: fresh orphan lease (asr_drift_retries == 0) must NEVER requeue; must enter outcome_unknown.
            q3 = self.wb.question(
                self.owner,
                self.mid,
                NewQuestion(
                    title="孤儿租约不重放校验",
                    source_refs=[SourceRef(segment_id=sid1, revision=2)],
                    public_query="NVIDIA H200 TDP",
                ),
            )
            work3 = self.wb.claim(self.agent)
            self.assertIsNotNone(work3)
            self.assertEqual(work3["question"]["id"], q3["id"])
            reaped = self.wb.reap_orphan_research_leases(
                active_lease_ids=set(),
                claimed_lease_ids={work3["question"]["lease_id"]},
            )
            self.assertEqual(reaped, 1)
            q3_after = next(q for q in self.wb.snapshot(self.owner, self.mid)["questions"] if q["id"] == q3["id"])
            self.assertEqual(q3_after["state"], "outcome_unknown")
            self.assertIsNone(q3_after.get("lease_id"))
            self.assertEqual(q3_after.get("asr_drift_retries", 0), 0)

            # P1-3 Path D: fail(..., "outcome_unknown") or fail(..., "budget_exhausted") hitting a 409 dependency change
            # must NEVER requeue paid/failed work.
            self.wb.audio(self.agent, self.mid, AudioEvent(
                meeting_id=self.mid,
                capture_epoch="epoch-v22",
                stream_id="system",
                seq=6,
                type="transcript.final",
                source="system",
                occurred_at=self.now,
                segment_id="seg-4-basis",
                revision=1,
                text="架构评审确认采用双活容灾。",
                audio_start_ms=6100,
                audio_end_ms=7500,
                provider="qwen_local",
                code="refined",
            ))
            self.wb.audio(self.agent, self.mid, AudioEvent(
                meeting_id=self.mid,
                capture_epoch="epoch-v22",
                stream_id="system",
                seq=7,
                type="transcript.final",
                source="system",
                occurred_at=self.now,
                segment_id="seg-4-neighbor",
                revision=1,
                text="相邻待撤回片段",
                audio_start_ms=7600,
                audio_end_ms=8500,
                provider="apple_local",
                code="pending_refinement",
            ))
            sid4 = "epoch-v22:system:seg-4-basis"
            q4 = self.wb.question(
                self.owner,
                self.mid,
                NewQuestion(
                    title="双活容灾恢复时间目标",
                    source_refs=[SourceRef(segment_id=sid4, revision=1)],
                    public_query="active active disaster recovery RTO",
                ),
            )
            q5 = self.wb.question(
                self.owner,
                self.mid,
                NewQuestion(
                    title="双活容灾带宽开销",
                    source_refs=[SourceRef(segment_id=sid4, revision=1)],
                    public_query="active active replication bandwidth",
                ),
            )
            work4 = self.wb.claim(self.agent)
            work5 = self.wb.claim(self.agent)
            self.assertIsNotNone(work4)
            self.assertIsNotNone(work5)
            # Simulate a dependency revision drift in DB so _valid_work() inside fail() raises LiveError(409)
            # while q4/q5 remain state=='running' with matching (lease_id, generation, version).
            with self.wb.store.transaction() as db:
                nb_key = f"{self.mid}:epoch-v22:system:seg-4-neighbor"
                nb_seg = self.wb.store._get(db, "wb_segment", nb_key)
                nb_seg["revision"] = 2
                self.wb.store._put(db, "wb_segment", nb_key, nb_seg)
            self.wb.fail(self.agent, work4, "outcome_unknown")
            self.wb.fail(self.agent, work5, "budget_exhausted")
            snap_qs = {q["id"]: q for q in self.wb.snapshot(self.owner, self.mid)["questions"]}
            self.assertEqual(snap_qs[q4["id"]]["state"], "outcome_unknown")
            self.assertIsNone(snap_qs[q4["id"]].get("lease_id"))
            self.assertEqual(snap_qs[q5["id"]]["state"], "failed")
            self.assertEqual(snap_qs[q5["id"]]["stage"], "budget_exhausted")
            self.assertIsNone(snap_qs[q5["id"]].get("lease_id"))

            # Round-3 P1-A: fabricated quote ("月底上线") with zero transcript drift must fail immediately
            # as invalid_evidence_or_contract after 1 model call (0 requeue, 0 extra paid call).
            q6 = self.wb.question(
                self.owner,
                self.mid,
                NewQuestion(
                    title="编造引文不重查校验",
                    source_refs=[SourceRef(segment_id=sid4, revision=1)],
                    public_query="active active failover",
                ),
            )

            class _HallucinatedQuoteResearcher:
                def __init__(self):
                    self.calls = 0

                def run(self, meeting, question, stage):
                    self.calls += 1
                    stage("synthesizing")
                    return {
                        "brief": {
                            "short_answer": "月底上线。",
                            "key_points": [{"text": "月底上线。", "kind": "explanation", "claim_indices": []}],
                            "caveat": "见本场发言。",
                        },
                        "answer": "会上提到月底上线。",
                        "sources": [],
                        "claims": [],
                        "meeting_evidence": [{"segment_id": sid4, "revision": 1, "quote": "月底上线"}],
                        "uncertainty": [],
                        "evidence_status": "meeting_context",
                    }

            hallucinator = _HallucinatedQuoteResearcher()
            work6 = self.wb.claim(self.agent)
            self.assertIsNotNone(work6)
            self.assertEqual(work6["question"]["id"], q6["id"])
            runtime._research(self.agent, work6, researcher=hallucinator)
            self.assertEqual(hallucinator.calls, 1)
            q6_after = next(q for q in self.wb.snapshot(self.owner, self.mid)["questions"] if q["id"] == q6["id"])
            self.assertEqual(q6_after["state"], "failed")
            self.assertEqual(q6_after["stage"], "invalid_evidence_or_contract")
            self.assertEqual(q6_after.get("asr_drift_retries", 0), 0)
            self.assertIsNone(q6_after.get("lease_id"))

            # Round-3 P1-B: when genuine source_revision_stale drift exhausts its single retry,
            # terminal state must be state=='failed', stage=='context_invalid' (NOT outcome_unknown).
            self.wb.audio(self.agent, self.mid, AudioEvent(
                meeting_id=self.mid,
                capture_epoch="epoch-v22",
                stream_id="system",
                seq=9,
                type="transcript.final",
                source="system",
                occurred_at=self.now,
                segment_id="seg-7",
                revision=1,
                text="第一版预计周五切换流量。",
                audio_start_ms=8600,
                audio_end_ms=9800,
                provider="apple_local",
                code="pending_refinement",
            ))
            sid7 = "epoch-v22:system:seg-7"
            with self.wb.store.transaction() as db:
                m_row = self.wb._meeting(db, self.owner, self.mid, True)
                q7 = self.wb._new_question(
                    db, m_row, "流量切换窗口核对",
                    [{"segment_id": sid7, "revision": 1}],
                    origin="coordinator",
                    evidence_need="internal",
                )
                self.wb._save(db, m_row)

            class _DoubleDriftResearcher:
                def __init__(self, wb, agent, mid, now):
                    self.wb = wb
                    self.agent = agent
                    self.mid = mid
                    self.now = now
                    self.calls = 0

                def run(self, meeting, question, stage):
                    self.calls += 1
                    stage("synthesizing")
                    if self.calls == 1:
                        self.wb.audio(self.agent, self.mid, AudioEvent(
                            meeting_id=self.mid,
                            capture_epoch="epoch-v22",
                            stream_id="system",
                            seq=10,
                            type="transcript.final",
                            source="system",
                            occurred_at=self.now,
                            segment_id="seg-7",
                            revision=2,
                            supersedes_revision=1,
                            text="第二版预计周六切换流量。",
                            audio_start_ms=8600,
                            audio_end_ms=9800,
                            provider="qwen_local",
                            code="refined",
                        ))
                        return {
                            "brief": {
                                "short_answer": "周五切换。",
                                "key_points": [{"text": "周五切换。", "kind": "explanation", "claim_indices": []}],
                                "caveat": "见原话。",
                            },
                            "answer": "预计周五切换流量。",
                            "sources": [],
                            "claims": [],
                            "meeting_evidence": [{"segment_id": sid7, "revision": 1, "quote": "预计周五切换流量"}],
                            "uncertainty": [],
                            "evidence_status": "meeting_context",
                        }
                    self.wb.audio(self.agent, self.mid, AudioEvent(
                        meeting_id=self.mid,
                        capture_epoch="epoch-v22",
                        stream_id="system",
                        seq=11,
                        type="transcript.final",
                        source="system",
                        occurred_at=self.now,
                        segment_id="seg-7",
                        revision=3,
                        supersedes_revision=2,
                        text="第三版预计周日切换流量。",
                        audio_start_ms=8600,
                        audio_end_ms=9800,
                        provider="qwen_local",
                        code="refined",
                    ))
                    return {
                        "brief": {
                            "short_answer": "周六切换。",
                            "key_points": [{"text": "周六切换。", "kind": "explanation", "claim_indices": []}],
                            "caveat": "见原话。",
                        },
                        "answer": "预计周六切换流量。",
                        "sources": [],
                        "claims": [],
                        "meeting_evidence": [{"segment_id": sid7, "revision": 2, "quote": "预计周六切换流量"}],
                        "uncertainty": [],
                        "evidence_status": "meeting_context",
                    }

            double_drift = _DoubleDriftResearcher(self.wb, self.agent, self.mid, self.now)
            w7_first = self.wb.claim(self.agent)
            self.assertIsNotNone(w7_first)
            runtime._research(self.agent, w7_first, researcher=double_drift)
            q7_mid = next(q for q in self.wb.snapshot(self.owner, self.mid)["questions"] if q["id"] == q7["id"])
            self.assertEqual(q7_mid["state"], "queued")
            self.assertEqual(q7_mid["asr_drift_retries"], 1)

            w7_second = self.wb.claim(self.agent)
            self.assertIsNotNone(w7_second)
            runtime._research(self.agent, w7_second, researcher=double_drift)
            q7_final = next(q for q in self.wb.snapshot(self.owner, self.mid)["questions"] if q["id"] == q7["id"])
            self.assertEqual(double_drift.calls, 2)
            self.assertEqual(q7_final["state"], "failed")
            self.assertEqual(q7_final["stage"], "context_invalid")
            self.assertIsNone(q7_final.get("lease_id"))

            # Round-4 P2 + P3: fabricated non-existent segment_id or pre-claim stale revision in meeting_evidence
            # must immediately fail as invalid_evidence_or_contract and release lease_id (never hang in running or requeue).
            q8 = self.wb.question(
                self.owner,
                self.mid,
                NewQuestion(
                    title="编造不存在发言ID不悬挂校验",
                    source_refs=[SourceRef(segment_id=sid7, revision=3)],
                    public_query="traffic switchover window",
                ),
            )

            class _GhostSegmentResearcher:
                def __init__(self):
                    self.calls = 0

                def run(self, meeting, question, stage):
                    self.calls += 1
                    stage("synthesizing")
                    return {
                        "brief": {
                            "short_answer": "周日切换。",
                            "key_points": [{"text": "周日切换。", "kind": "explanation", "claim_indices": []}],
                            "caveat": "见本场发言。",
                        },
                        "answer": "会上提到周日切换。",
                        "sources": [],
                        "claims": [],
                        "meeting_evidence": [{"segment_id": "epoch-v22:system:ghost", "revision": 1, "quote": "周日切换"}],
                        "uncertainty": [],
                        "evidence_status": "meeting_context",
                    }

            ghost_researcher = _GhostSegmentResearcher()
            w8 = self.wb.claim(self.agent)
            self.assertIsNotNone(w8)
            self.assertEqual(w8["question"]["id"], q8["id"])
            runtime._research(self.agent, w8, researcher=ghost_researcher)
            self.assertEqual(ghost_researcher.calls, 1)
            q8_after = next(q for q in self.wb.snapshot(self.owner, self.mid)["questions"] if q["id"] == q8["id"])
            self.assertEqual(q8_after["state"], "failed")
            self.assertEqual(q8_after["stage"], "invalid_evidence_or_contract")
            self.assertEqual(q8_after.get("asr_drift_retries", 0), 0)
            self.assertIsNone(q8_after.get("lease_id"))

            q9 = self.wb.question(
                self.owner,
                self.mid,
                NewQuestion(
                    title="编造旧版本号不误触发重查校验",
                    source_refs=[SourceRef(segment_id=sid7, revision=3)],
                    public_query="traffic switchover rollback",
                ),
            )

            class _StalePreClaimRevisionResearcher:
                def __init__(self):
                    self.calls = 0

                def run(self, meeting, question, stage):
                    self.calls += 1
                    stage("synthesizing")
                    return {
                        "brief": {
                            "short_answer": "周五切换。",
                            "key_points": [{"text": "周五切换。", "kind": "explanation", "claim_indices": []}],
                            "caveat": "见本场发言。",
                        },
                        "answer": "会上提到周五切换。",
                        "sources": [],
                        "claims": [],
                        "meeting_evidence": [{"segment_id": sid7, "revision": 1, "quote": "周五切换"}],
                        "uncertainty": [],
                        "evidence_status": "meeting_context",
                    }

            stale_rev_researcher = _StalePreClaimRevisionResearcher()
            w9 = self.wb.claim(self.agent)
            self.assertIsNotNone(w9)
            self.assertEqual(w9["question"]["id"], q9["id"])
            runtime._research(self.agent, w9, researcher=stale_rev_researcher)
            self.assertEqual(stale_rev_researcher.calls, 1)
            q9_after = next(q for q in self.wb.snapshot(self.owner, self.mid)["questions"] if q["id"] == q9["id"])
            self.assertEqual(q9_after["state"], "failed")
            self.assertEqual(q9_after["stage"], "invalid_evidence_or_contract")
            self.assertEqual(q9_after.get("asr_drift_retries", 0), 0)
            self.assertIsNone(q9_after.get("lease_id"))

            # Round-5 P1-2 regression: 409 contract/drift failures must persist structured diagnostics
            # so snapshot() never overwrites them with legacy_incomplete ("模型服务旧记录未保留具体错误").
            for failed_q, expected_issue_code in (
                (q6_after, "quote_not_in_transcript"),
                (q8_after, "segment_not_found"),
                (q9_after, "invalid_segment_revision"),
            ):
                self.assertNotEqual(failed_q["error_details"].get("provenance"), "legacy_incomplete")
                self.assertNotIn("旧记录未保留具体错误", failed_q.get("error") or "")
                self.assertEqual(failed_q["error_details"]["issues"][0]["code"], expected_issue_code)
            self.assertNotEqual(q7_final["error_details"].get("provenance"), "legacy_incomplete")
            self.assertEqual(q7_final["error_details"]["service"], "local")
            self.assertEqual(q7_final["error_details"]["code"], "context_invalid")
            self.assertNotIn("旧记录未保留具体错误", q7_final.get("error") or "")

            # Round-5 P1-1 regression: citing an out-of-context segment at rev>=2 (e.g. seg-1 at rev=2 while
            # anchored on distant seg-7) as rev=1 must NOT penetrate into source_revision_stale -> requeue!
            q10 = self.wb.question(
                self.owner,
                self.mid,
                NewQuestion(
                    title="跨上下文伪造引文不误重查校验",
                    source_refs=[SourceRef(segment_id=sid7, revision=3)],
                    public_query="out of context segment fence",
                ),
            )

            class _OutOfContextCitationResearcher:
                def __init__(self):
                    self.calls = 0

                def run(self, meeting, question, stage):
                    self.calls += 1
                    stage("synthesizing")
                    return {
                        "brief": {
                            "short_answer": "引用上下文外发言。",
                            "key_points": [{"text": "引用上下文外发言。", "kind": "explanation", "claim_indices": []}],
                            "caveat": "见本场发言。",
                        },
                        "answer": "会上提到显存带宽规格。",
                        "sources": [],
                        "claims": [],
                        "meeting_evidence": [{"segment_id": sid1, "revision": 1, "quote": "显存带宽规格"}],
                        "uncertainty": [],
                        "evidence_status": "meeting_context",
                    }

            ooc_researcher = _OutOfContextCitationResearcher()
            w10 = self.wb.claim(self.agent)
            self.assertIsNotNone(w10)
            self.assertEqual(w10["question"]["id"], q10["id"])
            self.assertNotIn(sid1, {r["segment_id"] for r in w10["question"]["transcript_dependencies"]})
            runtime._research(self.agent, w10, researcher=ooc_researcher)
            self.assertEqual(ooc_researcher.calls, 1)
            q10_after = next(q for q in self.wb.snapshot(self.owner, self.mid)["questions"] if q["id"] == q10["id"])
            self.assertEqual(q10_after["state"], "failed")
            self.assertEqual(q10_after["stage"], "invalid_evidence_or_contract")
            self.assertEqual(q10_after.get("asr_drift_retries", 0), 0)
            self.assertIsNone(q10_after.get("lease_id"))
            self.assertEqual(q10_after["error_details"]["issues"][0]["code"], "segment_not_in_context")

            # Also verify citing a rev=1 retracted segment raises invalid_segment_state (never source_revision_stale)
            # and local LiveError(404/403) is never misclassified as external model/search http_error.
            from live.failure_diagnostics import describe_failure
            from live.store import LiveError
            self.wb.audio(self.agent, self.mid, AudioEvent(
                meeting_id=self.mid,
                capture_epoch="epoch-v22",
                stream_id="system",
                seq=12,
                type="transcript.retracted",
                source="system",
                occurred_at=self.now,
                segment_id="seg-ret-v1",
                revision=1,
                text="",
                audio_start_ms=9900,
                audio_end_ms=10200,
                provider="apple_local",
            ))
            sid_ret_v1 = "epoch-v22:system:seg-ret-v1"
            q11 = self.wb.question(
                self.owner,
                self.mid,
                NewQuestion(
                    title="撤回片段状态围栏校验",
                    source_refs=[SourceRef(segment_id=sid7, revision=3)],
                    public_query="retracted segment fence",
                ),
            )
            w11 = self.wb.claim(self.agent)
            self.assertIsNotNone(w11)
            w11_synthetic_ctx = {
                **w11,
                "question": {
                    **w11["question"],
                    "discussion_context": [
                        *w11["question"].get("discussion_context", []),
                        {"segment_id": sid_ret_v1, "revision": 1, "text": ""},
                    ],
                },
            }
            with self.assertRaises(LiveError) as ctx_err:
                self.wb.finish(self.agent, w11_synthetic_ctx, {
                    "brief": {
                        "short_answer": "撤回片段测试。",
                        "key_points": [{"text": "撤回片段测试。", "kind": "explanation", "claim_indices": []}],
                        "caveat": "见原话。",
                    },
                    "answer": "撤回片段测试。",
                    "sources": [],
                    "claims": [],
                    "meeting_evidence": [{"segment_id": sid_ret_v1, "revision": 1, "quote": "撤回片段测试"}],
                    "uncertainty": [],
                    "evidence_status": "meeting_context",
                })
            self.assertEqual(ctx_err.exception.details.get("code"), "invalid_segment_state")
            self.wb.fail(self.agent, w11, "invalid_evidence_or_contract", details=describe_failure(ctx_err.exception, "synthesizing"))

            for st in (403, 404, 400):
                diag = describe_failure(LiveError("private-secret-token", st), "synthesizing")
                self.assertEqual(diag["service"], "local")
                self.assertNotEqual(diag["code"], "http_error")
                self.assertNotIn("private-secret-token", json.dumps(diag))
                self.assertNotIn("接口或模型不存在", diag.get("label", ""))
        finally:
            runtime.close()

    def test_v23_v26_retraction_skip_and_semantic_sentence_coalescing(self):
        from live.detection import quote_options

        self.wb.capabilities.update(
            model_enabled=True,
            debounce_seconds=0.65,
            refinement_hold_seconds=1.2,
            coalesce_seconds=2.2,
            max_coalesce_seconds=3.5,
        )
        self.wb.start_recording(
            self.agent,
            self.mid,
            RecordingStart(provider="qwen_local", recording_id="epoch-v23", sources=["microphone"]),
        )
        # 1) Pure retraction with no unread final must NOT wake coordinator.
        self.wb.audio(self.agent, self.mid, AudioEvent(
            meeting_id=self.mid,
            capture_epoch="epoch-v23",
            stream_id="microphone",
            seq=1,
            type="transcript.interim",
            source="microphone",
            occurred_at=self.now,
            segment_id="seg-open",
            revision=1,
            text="半句临时文本",
            audio_start_ms=0,
            audio_end_ms=600,
            provider="apple_local",
        ))
        self.wb.audio(self.agent, self.mid, AudioEvent(
            meeting_id=self.mid,
            capture_epoch="epoch-v23",
            stream_id="microphone",
            seq=2,
            type="transcript.retracted",
            source="microphone",
            occurred_at=self.now,
            segment_id="seg-open",
            revision=2,
            text="",
            audio_start_ms=0,
            audio_end_ms=600,
            provider="apple_local",
        ))
        snap0 = self.wb.snapshot(self.owner, self.mid)["meeting"]
        self.assertEqual(snap0["coordinator_state"], "idle")
        self.assertIsNone(self.wb.coordinator_work(self.agent))

        # 2) Two short split fragments of one sentence coalesce into a single batch with both in quote_options.
        self.wb.audio(self.agent, self.mid, AudioEvent(
            meeting_id=self.mid,
            capture_epoch="epoch-v23",
            stream_id="microphone",
            seq=3,
            type="transcript.final",
            source="microphone",
            occurred_at=self.now,
            segment_id="seg-half-1",
            revision=2,
            text="传统重化工与装备制造在当地工业结构里",
            audio_start_ms=1000,
            audio_end_ms=2600,
            provider="qwen_local",
            code="refined",
        ))
        with self.wb.store.transaction() as db:
            k1 = f"{self.mid}:epoch-v23:microphone:seg-half-1"
            r1 = self.wb.store._get(db, "wb_segment", k1)
            r1["first_received_at"] = time.time() - 0.8
            r1["received_at"] = r1["first_received_at"]
            self.wb.store._put(db, "wb_segment", k1, r1)
        self.assertIsNone(self.wb.coordinator_work(self.agent))

        self.wb.audio(self.agent, self.mid, AudioEvent(
            meeting_id=self.mid,
            capture_epoch="epoch-v23",
            stream_id="microphone",
            seq=4,
            type="transcript.final",
            source="microphone",
            occurred_at=self.now,
            segment_id="seg-half-2",
            revision=2,
            text="占全省GDP的百分之七十以上。",
            audio_start_ms=2650,
            audio_end_ms=4100,
            provider="qwen_local",
            code="refined",
        ))
        with self.wb.store.transaction() as db:
            for seg_name, age in (("seg-half-1", 1.5), ("seg-half-2", 0.7)):
                k = f"{self.mid}:epoch-v23:microphone:{seg_name}"
                r = self.wb.store._get(db, "wb_segment", k)
                r["first_received_at"] = time.time() - age
                r["received_at"] = r["first_received_at"]
                self.wb.store._put(db, "wb_segment", k, r)

        coalesced = self.wb.coordinator_work(self.agent)
        self.assertIsNotNone(coalesced)
        opts = quote_options(coalesced["segments"], coalesced["meeting"]["coordinator_cursor"])
        opt_quotes = [o["quote"] for o in opts]
        self.assertIn("传统重化工与装备制造在当地工业结构里", opt_quotes)
        self.assertIn("占全省GDP的百分之七十以上。", opt_quotes)
        self.wb.commit_decisions(self.agent, coalesced, Decisions(actions=[]))

        # 3) P2-6: Short question (< 28 chars, ending in ？ / ?) dispatches immediately after 0.65s debounce (no 2.2s wait).
        self.wb.audio(self.agent, self.mid, AudioEvent(
            meeting_id=self.mid,
            capture_epoch="epoch-v23",
            stream_id="microphone",
            seq=5,
            type="transcript.final",
            source="microphone",
            occurred_at=self.now,
            segment_id="seg-short-q",
            revision=2,
            text="H20 显存多大？",
            audio_start_ms=4200,
            audio_end_ms=5000,
            provider="qwen_local",
            code="refined",
        ))
        with self.wb.store.transaction() as db:
            kq = f"{self.mid}:epoch-v23:microphone:seg-short-q"
            rq = self.wb.store._get(db, "wb_segment", kq)
            rq["first_received_at"] = time.time() - 0.72
            rq["received_at"] = rq["first_received_at"]
            self.wb.store._put(db, "wb_segment", kq, rq)
        short_q_work = self.wb.coordinator_work(self.agent)
        self.assertIsNotNone(short_q_work)
        self.assertEqual(short_q_work["segments"][-1]["text"], "H20 显存多大？")
        self.wb.commit_decisions(self.agent, short_q_work, Decisions(actions=[]))

        # 4) Short declarative command (< 28 chars, ending in 。) holds at 0.72s and dispatches once 2.2s coalesce timeout elapses.
        self.wb.audio(self.agent, self.mid, AudioEvent(
            meeting_id=self.mid,
            capture_epoch="epoch-v23",
            stream_id="microphone",
            seq=6,
            type="transcript.final",
            source="microphone",
            occurred_at=self.now,
            segment_id="seg-short",
            revision=2,
            text="请查一下H20显存。",
            audio_start_ms=5100,
            audio_end_ms=6100,
            provider="qwen_local",
            code="refined",
        ))
        with self.wb.store.transaction() as db:
            ks = f"{self.mid}:epoch-v23:microphone:seg-short"
            rs = self.wb.store._get(db, "wb_segment", ks)
            rs["first_received_at"] = time.time() - 0.72
            rs["received_at"] = rs["first_received_at"]
            self.wb.store._put(db, "wb_segment", ks, rs)
        self.assertIsNone(self.wb.coordinator_work(self.agent))
        with self.wb.store.transaction() as db:
            ks = f"{self.mid}:epoch-v23:microphone:seg-short"
            rs = self.wb.store._get(db, "wb_segment", ks)
            rs["first_received_at"] = time.time() - 2.3
            rs["received_at"] = rs["first_received_at"]
            self.wb.store._put(db, "wb_segment", ks, rs)
        short_work = self.wb.coordinator_work(self.agent)
        self.assertIsNotNone(short_work)
        self.wb.commit_decisions(self.agent, short_work, Decisions(actions=[]))

        # 5) Retracting an already-committed final segment advances coordinator_cursor without invoking model.
        self.wb.audio(self.agent, self.mid, AudioEvent(
            meeting_id=self.mid,
            capture_epoch="epoch-v23",
            stream_id="microphone",
            seq=7,
            type="transcript.retracted",
            source="microphone",
            occurred_at=self.now,
            segment_id="seg-short",
            revision=3,
            text="",
            audio_start_ms=5100,
            audio_end_ms=6100,
            provider="apple_local",
        ))
        with self.wb.store.transaction() as db:
            m_row = self.wb._meeting(db, self.owner, self.mid, True)
            m_row["pending_since"] = time.time() - 4.0
            self.wb._save(db, m_row)
        retracted_batch = self.wb.coordinator_work(self.agent)
        self.assertIsNotNone(retracted_batch)
        unread_in_retracted = [
            s for s in retracted_batch["segments"]
            if s["event_seq"] > retracted_batch["meeting"]["coordinator_cursor"]
        ]
        self.assertEqual(unread_in_retracted, [])
        self.wb.commit_decisions(self.agent, retracted_batch, Decisions(actions=[]))
        snap_after_retract = self.wb.snapshot(self.owner, self.mid)["meeting"]
        self.assertEqual(snap_after_retract["coordinator_cursor"], snap_after_retract["semantic_seq"])

    def test_v24_v25_acronym_normalization_and_index_hash_deduplication(self):
        from live.transcript_refiner import COMMON_TECH_HOTWORDS, normalize_qwen_transcript

        self.assertNotIn("AICC", COMMON_TECH_HOTWORDS)
        self.assertNotIn("天翼云", COMMON_TECH_HOTWORDS)

        self.assertEqual(
            normalize_qwen_transcript(
                "这是 A I 平台与 H 二零、L 二十、H 二百、N V L 七二 算力以及 C N P 集群",
                reference_texts=("对比 H20 与 NVL72",),
                hotwords=("L20", "H200"),
            ),
            "这是 AI 平台与 H20、L20、H200、NVL72 算力以及 CNP 集群",
        )
        # Without whitelist grounding, Chinese numerals must never convert; spaced single uppercase letters still fold.
        self.assertEqual(
            normalize_qwen_transcript("无白名单 H 二零 但有 G P U"),
            "无白名单 H 二零 但有 GPU",
        )
        # P2-5 regression: none of the natural Chinese numeral phrases may be altered even when model hotwords are active.
        for natural_phrase in (
            "Q三四季度",
            "B 二三线城市",
            "给 A 二十多人",
            "第 C 一二节",
            "OK 一二三四",
            "对比方案 A B 与选项 B C",
            "使用 A Mac 测试 A 二十个节点和 A 一级架构",
        ):
            self.assertEqual(
                normalize_qwen_transcript(
                    natural_phrase,
                    reference_texts=("讨论 H20 与 L20 参数",),
                    hotwords=("H20", "L20", "H200", "A100", "A20"),
                ),
                natural_phrase,
            )
        self.assertEqual(normalize_qwen_transcript("推进 A B 测试灰度"), "推进 AB 测试灰度")

        self.wb.start_recording(
            self.agent,
            self.mid,
            RecordingStart(provider="qwen_local", recording_id="epoch-v24", sources=["system"]),
        )
        # Round-3 P2 regression: 40 ordinary qwen_local transcript events without Chinese-digit model patterns
        # must invoke collect_speech_hotwords ZERO times.
        import live.transcript_refiner as refiner_mod
        from unittest.mock import patch
        with patch.object(refiner_mod, "collect_speech_hotwords", wraps=refiner_mod.collect_speech_hotwords) as spy_hotwords:
            for i in range(1, 41):
                ev_type = "transcript.interim" if i % 2 == 1 else "transcript.final"
                self.wb.audio(self.agent, self.mid, AudioEvent(
                    meeting_id=self.mid,
                    capture_epoch="epoch-v24",
                    stream_id="system",
                    seq=100 + i,
                    type=ev_type,
                    source="system",
                    occurred_at=self.now,
                    segment_id=f"seg-plain-{(i - 1) // 2}",
                    revision=1 if ev_type == "transcript.interim" else 2,
                    text=f"普通实时讨论句子编号{i}，没有任何型号中文数字，方案 A B 正常推进。",
                    audio_start_ms=i * 200,
                    audio_end_ms=i * 200 + 180,
                    provider="qwen_local",
                ))
            self.assertEqual(spy_hotwords.call_count, 0)
        self.wb.publish_index(self.mid)
        initial_paths = list(self.wb.snapshot(self.owner, self.mid)["meeting"]["index_paths"])
        self.assertGreaterEqual(len(initial_paths), 1)
        # P3 regression: calling publish_index() explicitly again with identical content skips writing a duplicate file.
        self.wb.publish_index(self.mid)
        self.assertEqual(self.wb.snapshot(self.owner, self.mid)["meeting"]["index_paths"], initial_paths)

        for idx in range(1, 6):
            self.wb.audio(self.agent, self.mid, AudioEvent(
                meeting_id=self.mid,
                capture_epoch="epoch-v24",
                stream_id="system",
                seq=idx * 2 - 1,
                type="transcript.final",
                source="system",
                occurred_at=self.now,
                segment_id=f"seg-norm-{idx}",
                revision=1,
                text=f"第{idx}句 AI 和 H20 初稿，Q三四季度规划",
                audio_start_ms=idx * 1000,
                audio_end_ms=idx * 1000 + 800,
                provider="apple_local",
                code="pending_refinement",
            ))
            ev_payload = AudioEvent(
                meeting_id=self.mid,
                capture_epoch="epoch-v24",
                stream_id="system",
                seq=idx * 2,
                type="transcript.final",
                source="system",
                occurred_at=self.now,
                segment_id=f"seg-norm-{idx}",
                revision=2,
                supersedes_revision=1,
                text=f"第{idx}句 A I 和 H 二零 精修稿，Q三四季度规划",
                audio_start_ms=idx * 1000,
                audio_end_ms=idx * 1000 + 800,
                provider="qwen_local",
                code="refined",
            )
            self.wb.audio(self.agent, self.mid, ev_payload)
            self.wb.audio(self.agent, self.mid, ev_payload)

        # Explicit publish_index() after transcript-only Pass-2 upgrades (no question/recording index change) still skips duplicate write.
        self.wb.publish_index(self.mid)
        snap = self.wb.snapshot(self.owner, self.mid)
        norm_segs = [s for s in snap["segments"] if "seg-norm-" in s["id"]]
        self.assertEqual(len(norm_segs), 5)
        for seg in norm_segs:
            self.assertIn("AI", seg["text"])
            self.assertIn("H20", seg["text"])
            self.assertIn("Q三四季度", seg["text"])
            self.assertNotIn("A I", seg["text"])
            self.assertNotIn("H 二零", seg["text"])
            self.assertNotIn("Q34", seg["text"])
        plain_segs = [s for s in snap["segments"] if "seg-plain-" in s["id"]]
        self.assertTrue(all("方案 A B 正常推进" in s["text"] for s in plain_segs))
        self.assertEqual(snap["meeting"]["index_paths"], initial_paths)

        # Adding a substantive completed verification document changes index markdown hash and creates a new numbered index snapshot.
        q_idx = self.wb.question(
            self.owner,
            self.mid,
            NewQuestion(
                title="H20 集群互联带宽",
                source_refs=[SourceRef(segment_id="epoch-v24:system:seg-norm-1", revision=2)],
                public_query="NVIDIA H20 NVLink bandwidth",
            ),
        )
        self.wb.capabilities.update(model_enabled=True, search_enabled=True)
        self.wb.permissions(
            self.owner,
            self.mid,
            MeetingPermissions(model=True, search=True, auto_search=True),
        )
        work_idx = self.wb.claim(self.agent)
        self.assertIsNotNone(work_idx)
        self.assertEqual(work_idx["question"]["id"], q_idx["id"])
        self.wb.finish(self.agent, work_idx, {
            "brief": {
                "short_answer": "H20 NVLink 双向互联带宽达 900GB/s。",
                "key_points": [{"text": "支持 900GB/s NVLink。", "kind": "fact", "claim_indices": [1]}],
                "caveat": "以官方手册为准。",
            },
            "answer": "H20 提供 900GB/s NVLink 双向带宽。",
            "sources": [{
                "id": "src-h20",
                "title": "H20 Spec",
                "url": "https://docs.example.test/h20",
                "read_status": "read",
                "text": "H20 provides 900GB/s bidirectional NVLink bandwidth.",
            }],
            "claims": [{
                "text": "H20 提供 900GB/s NVLink 双向带宽。",
                "source_id": "src-h20",
                "quote": "900GB/s bidirectional NVLink bandwidth",
            }],
            "uncertainty": [],
            "evidence_status": "supported",
        })
        snap_updated = self.wb.snapshot(self.owner, self.mid)
        self.assertEqual(len(snap_updated["meeting"]["index_paths"]), len(initial_paths) + 1)

    def test_hotwords_filter_aspect_header_keys_and_prioritize_meeting_title_relevance(self):
        self.wb.business_memory.configure(self.owner, "local-fixture", True)
        m_scoped = self.wb.create(self.owner, NewMeeting(title="星桥网关专项评审", data_scope="real"))
        mid_scoped = m_scoped["id"]
        proj = m_scoped["project_id"]
        with self.wb.store.transaction() as db:
            for idx in range(35):
                self.wb.store._put(db, "wb_business_memory_entry", f"{proj}:unrel-{idx:02d}", {
                    "id": f"unrel-{idx:02d}",
                    "kind": "term",
                    "origin": "manual",
                    "status": "active",
                    "pinned": False,
                    "subject": f"无关产线组件{idx:02d}",
                    "key": "核心要素与构建方式",
                    "scope": "其他业务线",
                    "text": "不应因说明标题占满热词槽",
                    "aliases": [],
                    "effective_on": "2026-01-01",
                })
            self.wb.store._put(db, "wb_business_memory_entry", f"{proj}:rel-target", {
                "id": "rel-target",
                "kind": "term",
                "origin": "manual",
                "status": "active",
                "pinned": False,
                "subject": "StarBridgeMesh",
                "key": "文档解析项目的能力与部署形态",
                "scope": "星桥网关",
                "text": "与本场会议标题高度关联的专名应优先入选",
                "aliases": ["星桥服务网格"],
                "effective_on": "2026-01-01",
            })

        rec = self.wb.start_recording(
            self.agent,
            mid_scoped,
            RecordingStart(provider="qwen_local", recording_id="epoch-rel", sources=["microphone"]),
        )
        hw = rec["hotwords"]
        self.assertIn("StarBridgeMesh", hw)
        self.assertIn("星桥服务网格", hw)
        self.assertNotIn("核心要素与构建方式", hw)
        self.assertNotIn("文档解析项目的能力与部署形态", hw)


if __name__ == "__main__":
    unittest.main()
