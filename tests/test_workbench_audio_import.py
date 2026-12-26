"""File input follows the existing research pipeline; no external calls here."""

import hashlib
import json
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from live.source_reader import Researcher
from live.store import LiveError
from live.workbench_contracts import AudioEvent, AudioImport, AudioImportFinish, Decisions, MeetingPermissions, NewMeeting, NewQuestion, TranscriptCorrection
from live.workbench_retention import purge
from live.workbench_runtime import WorkbenchRuntime
from tests.workbench_search_fixture import create_app


class AudioImportTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.app = create_app(self.root / "test.sqlite3", {"TESTING": True, "WORKBENCH_ROOT": self.root / "meetings",
            "WORKBENCH_CAPABILITIES": {"audio_enabled": True, "model_enabled": True, "search_enabled": True, "debounce_seconds": 0}})
        self.store = self.app.extensions["live_store"]
        seed = self.store.seed(fixture=True)
        self.owner, self.member, _, self.agent = [self.store.authenticate(m["token"]) for m in seed["members"]]
        self.wb = self.app.extensions["workbench"]
        self.meeting = self.wb.create(self.owner, NewMeeting(title="导入测试", input_kind="audio_file"))
        self.mid = self.meeting["id"]
        self.job = AudioImport(import_id="file-test", file_name="会议.m4a", duration_ms=180000, bytes=1024)
        self.client = self.app.test_client()
        self.owner_headers = {"Authorization": "Bearer fixture-owner-0"}
        self.agent_headers = {"Authorization": "Bearer " + seed["members"][-1]["token"]}

    def begin(self):
        return self.wb.begin_import(self.agent, self.mid, self.job)

    def event(self, n=1, text="请查一下工作流的定义，提供原文来源。", **changes):
        value = dict(meeting_id=self.mid, capture_epoch="file-test", stream_id="file-file-test", seq=n,
                     type="transcript.final", source="file", occurred_at="2026-11-15T05:00:00Z",
                     segment_id=f"f{n}", revision=1, audio_start_ms=n * 1000, audio_end_ms=n * 1000 + 500, text=text)
        value.update(changes)
        return AudioEvent(**value)

    def finish(self, state="completed"):
        return self.wb.finish_import(self.agent, self.mid, AudioImportFinish(import_id="file-test", state=state))

    def saved_recording(self, text):
        content = b"local audio fixture" * 8
        self.job = self.job.model_copy(update={"bytes": len(content), "audio_digest": hashlib.sha256(content).hexdigest()})
        meeting = self.begin()
        self.wb.writer.path(meeting["audio_import"]["original_path"]).write_bytes(content)
        self.wb.audio(self.agent, self.mid, self.event(type="audio.recording", stream_id="archive",
            state="saved", audio_end_ms=self.job.duration_ms))
        self.wb.audio(self.agent, self.mid, self.event(text=text))
        self.finish()
        self.wb.control(self.owner, self.mid, "end")
        return self.wb.snapshot(self.owner, self.mid)

    def test_retranscription_freezes_pending_voice_sample_before_poll(self):
        from live.speaker_local import MEETING_KIND, SAMPLE_KIND, SpeakerLocalService, _segment_basis

        original = self.saved_recording("先核对合同。")
        sid = original["segments"][0]["segment_id"]
        with self.store.transaction() as db:
            meeting = self.store._get(db, "wb_meeting", self.mid)
            segment = self.store._get(db, "wb_segment", f"{self.mid}:{sid}")
            service = self.wb.speaker_local = SpeakerLocalService(self.wb)
            state = service._empty_meeting_state(meeting, self.owner["id"], service._settings_in(db))
            self.store._put(db, MEETING_KIND, self.mid, state)
            self.store._put(db, SAMPLE_KIND, "pending", {
                "project_id": meeting["project_id"], "meeting_id": self.mid, "segment_id": sid,
                "state": "waiting_vault", "basis": _segment_basis(segment),
            })
        self.retranscription("recheck")
        self.stage("recheck", "先核对预算。")
        self.finish_attempt("recheck")
        with self.store.read_transaction() as db:
            sample = self.store._get(db, SAMPLE_KIND, "pending")
            self.assertEqual(sample["state"], "cleanup_pending")
            self.assertNotIn("basis", sample)

    def retranscription(self, attempt):
        renamed = self.job.model_copy(update={"import_id": attempt, "file_name": "另一文件名.m4a"})
        return self.wb.begin_retranscription(self.agent, self.mid, renamed)

    def stage(self, attempt, text, **changes):
        event = self.event(text=text, capture_epoch=attempt, stream_id="file-" + attempt, **changes)
        return self.wb.audio(self.agent, self.mid, event)

    def finish_attempt(self, attempt, state="completed"):
        return self.wb.finish_import(self.agent, self.mid, AudioImportFinish(import_id=attempt, state=state))

    def assert_saved_transcripts(self, expected, stale):
        meeting = self.wb.snapshot(self.owner, self.mid)["meeting"]
        sources = [self.wb.transcript(self.owner, self.mid)["content"]]
        for path in (meeting["base_files"]["transcript"]["path"], meeting["audio_import"]["transcript_path"]):
            sources.append(self.wb.writer.path(path).read_text())
        for content in sources:
            self.assertIn(expected, content)
            self.assertNotIn(stale, content)

    def test_same_recording_renamed_and_resegmented_preserves_evidence(self):
        original = self.saved_recording("先核对合同，再确认范围。")
        self.assertEqual(self.wb.audio_source(self.owner, self.job.audio_digest)["meeting_id"], self.mid)
        other_digest = hashlib.sha256(b"another recording").hexdigest()
        self.assertEqual(self.wb.audio_source(self.owner, other_digest), {})
        with self.assertRaises(LiveError):
            self.wb.begin_retranscription(self.agent, self.mid,
                self.job.model_copy(update={"import_id": "wrong-audio", "audio_digest": other_digest}))
        memory = self.wb.business_memory
        recipient = "offline-model"
        memory.configure(self.owner, recipient, True)
        memory.backfill(self.owner, recipient, [self.mid])
        work = memory.claim(self.agent, recipient)
        self.assertEqual(work["meeting_id"], self.mid)
        memory.check_work(self.agent, work, recipient, dispatch=True)
        self.assertTrue(memory.finish(self.agent, work, recipient, entries=[]))
        for attempt in ("identical", "resegmented"):
            with self.subTest(attempt=attempt):
                self.retranscription(attempt)
                if attempt == "identical":
                    self.stage(attempt, "先核对合同，再确认范围。")
                else:
                    self.stage(attempt, "先核对合同", audio_end_ms=1250)
                    self.stage(attempt, "再确认范围！", n=2, audio_start_ms=1250, audio_end_ms=1500)
                self.finish_attempt(attempt)
                latest = self.wb.snapshot(self.owner, self.mid)
                self.assertEqual(latest["segments"], original["segments"])
                self.assertEqual(latest["meeting"]["semantic_seq"], original["meeting"]["semantic_seq"])
                self.assertEqual(latest["meeting"]["summary"], original["meeting"]["summary"])
                self.assertEqual(latest["meeting"]["recordings"], original["meeting"]["recordings"])
                self.assertIsNone(memory.claim(self.agent, recipient))
        other = self.wb.create(self.owner, NewMeeting(title="另一场", input_kind="audio_file"))
        with self.assertRaises(LiveError):
            self.wb.begin_import(self.agent, other["id"], self.job.model_copy(update={"file_name": "改名.m4a"}))
        self.wb.begin_import(self.agent, other["id"], self.job.model_copy(update={"audio_digest": other_digest}))

    def test_aborted_staging_and_silent_retry_preserve_previous_transcript(self):
        original = self.saved_recording("先核对合同。")
        for reason in ("cancelled", "failed", "interrupted"):
            with self.subTest(reason=reason):
                self.retranscription(reason)
                self.stage(reason, "这个临时结果应当丢弃。")
                with self.assertRaises(LiveError):
                    self.retranscription("competing")
                if reason == "interrupted":
                    self.wb.recover()
                else:
                    self.finish_attempt(reason, reason)
                latest = self.wb.snapshot(self.owner, self.mid)
                self.assertEqual(latest["meeting"]["audio_retranscription"]["state"], reason)
                self.assertEqual(latest["segments"], original["segments"])
                with self.assertRaises(LiveError):
                    self.stage(reason, "迟到的结果")
        self.retranscription("silent")
        self.finish_attempt("silent")
        latest = self.wb.snapshot(self.owner, self.mid)
        self.assertEqual(latest["meeting"]["audio_retranscription"]["state"], "failed")
        self.assertEqual(latest["segments"], original["segments"])
        self.retranscription("final")
        self.stage("final", "先核对预算。")
        completed = self.finish_attempt("final")
        self.assertEqual(completed["audio_retranscription"]["state"], "completed")
        self.assertEqual(completed["audio_retranscription"]["disputed_count"], 1)
        seed = original["segments"][0]
        source = self.wb.transcript_source(self.owner, self.mid, seed["segment_id"])
        self.assertTrue(source["transcript_disputed"])
        self.wb.correct_transcript(self.owner, self.mid, seed["segment_id"],
            TranscriptCorrection(expected_revision=source["revision"], text="先核对预算。"))
        self.assert_saved_transcripts("先核对预算。", "先核对合同。")
        self.assertEqual(self.wb.transcript(self.owner, self.mid)["segment_count"], 1)

    def test_duplicate_import_fails_before_creating_a_meeting_or_directory(self):
        self.job = self.job.model_copy(update={"audio_digest": hashlib.sha256(b"selected file").hexdigest()})
        self.begin()
        payload = {"title": "重复导入", "input_kind": "audio_file", "audio_digest": self.job.audio_digest}
        root = self.root / "meetings"
        before = set(root.iterdir())
        response = self.client.post("/live/v2/meetings", json=payload, headers=self.owner_headers)
        self.assertEqual(response.status_code, 409)
        self.assertIn("原会议", response.get_data(as_text=True))
        self.assertEqual(set(root.iterdir()), before)
        self.assertEqual([m["id"] for m in self.wb.home(self.owner)["meetings"]], [self.mid])

        self.finish("failed")
        retry = self.client.post("/live/v2/meetings", json=payload, headers=self.owner_headers)
        self.assertEqual(retry.status_code, 201)
        self.assertNotIn(self.job.audio_digest, retry.get_data(as_text=True))
        self.assertNotIn("audio_import", retry.get_json())
        self.wb.begin_import(self.agent, retry.get_json()["id"], self.job)

    def test_saved_recording_routes_back_to_original_meeting_before_new_import(self):
        self.saved_recording("第一次转写。")
        payload = {"title": "从同一来源导入", "input_kind": "audio_file", "audio_digest": self.job.audio_digest}
        self.assertEqual(self.client.post("/live/v2/meetings", json=payload, headers=self.owner_headers).status_code, 409)
        self.retranscription("in-original")

    def test_bind_checks_source_before_writing_permissions_and_never_claims_the_digest(self):
        self.job = self.job.model_copy(update={"audio_digest": hashlib.sha256(b"in progress").hexdigest()})
        self.begin()
        pending = self.wb.create(self.owner, NewMeeting(title="待绑定", input_kind="audio_file"))
        url = f"/live/v2/meetings/{pending['id']}/permissions"
        rejected = self.client.post(url, json={"audio_digest": self.job.audio_digest}, headers=self.owner_headers)
        self.assertEqual(rejected.status_code, 409)
        after = self.wb.snapshot(self.owner, pending["id"])["meeting"]
        self.assertEqual(after["permissions"], pending["permissions"])
        self.assertEqual(after["generation"], pending["generation"])

        fresh = hashlib.sha256(b"other file").hexdigest()
        accepted = self.client.post(url, json={"audio_digest": fresh}, headers=self.owner_headers)
        self.assertEqual(accepted.status_code, 200)
        self.assertNotIn(fresh, accepted.get_data(as_text=True))
        self.assertEqual(self.wb.audio_source(self.owner, fresh), {})
        self.assertNotIn("audio_digest", self.wb.snapshot(self.owner, pending["id"])["meeting"]["permissions"])
        self.assertEqual(self.client.post(f"/live/v2/meetings/{self.mid}/permissions",
            json={"audio_digest": fresh}, headers=self.owner_headers).status_code, 409)

    def test_import_preflight_is_optional_and_only_for_file_input(self):
        digest = hashlib.sha256(b"file").hexdigest()
        url = "/live/v2/meetings"
        legacy = self.client.post(url, json={"title": "旧版新建"}, headers=self.owner_headers)
        self.assertEqual(legacy.status_code, 201)
        mid = legacy.get_json()["id"]
        response = self.client.post(url, json={"title": "直播", "audio_digest": digest}, headers=self.owner_headers)
        self.assertEqual(response.status_code, 400)
        consent = f"{url}/{mid}/permissions"
        self.assertEqual(self.client.post(consent, json={"audio_digest": digest}, headers=self.owner_headers).status_code, 409)
        self.assertEqual(self.client.post(consent, json={}, headers=self.owner_headers).status_code, 200)

    def test_failed_copy_does_not_claim_the_only_usable_audio_identity(self):
        self.job = self.job.model_copy(update={"audio_digest": hashlib.sha256(b"failed copy").hexdigest()})
        self.begin()
        self.finish("failed")
        self.assertEqual(self.wb.audio_source(self.owner, self.job.audio_digest), {})
        retry = self.wb.create(self.owner, NewMeeting(title="重试导入", input_kind="audio_file"))
        accepted = self.wb.begin_import(self.agent, retry["id"], self.job)
        self.assertEqual(accepted["audio_import"]["state"], "processing")

    def test_human_correction_wins_over_late_results_and_subsequent_attempts(self):
        original = self.saved_recording("按合同执行。")
        seed = original["segments"][0]
        self.retranscription("racing")
        self.stage("racing", "按计划执行。")
        corrected = self.wb.correct_transcript(self.owner, self.mid, seed["segment_id"],
            TranscriptCorrection(expected_revision=seed["revision"], text="按签字稿执行。"))
        self.assertTrue(corrected["manually_corrected"])
        with self.assertRaises(LiveError):
            self.finish_attempt("racing")
        self.retranscription("later")
        self.stage("later", "按计划执行。")
        self.finish_attempt("later")
        self.assertEqual(self.wb.transcript_source(self.owner, self.mid, seed["segment_id"]), corrected)
        self.assert_saved_transcripts("按签字稿执行。", "按合同执行。")

    def test_source_correction_is_only_available_after_the_meeting(self):
        self.begin()
        self.wb.audio(self.agent, self.mid, self.event(text="会议正在进行。"))
        segment, = self.wb.snapshot(self.owner, self.mid)["segments"]
        sid = segment["segment_id"]
        url = f"/live/v2/meetings/{self.mid}/transcript/{sid}"
        payload = {"expected_revision": segment["revision"], "text": "人工更正后的原话。"}
        source = self.client.get(url, headers=self.owner_headers).get_json()
        self.assertFalse(source["can_correct"])
        self.assertEqual(self.client.put(url, headers=self.owner_headers, json=payload).status_code, 409)
        self.finish()
        self.wb.control(self.owner, self.mid, "end")
        source = self.client.get(url, headers=self.owner_headers).get_json()
        self.assertTrue(source["can_correct"])
        self.assertEqual(self.client.put(url, headers=self.owner_headers, json=payload).status_code, 200)

    def researcher(self):
        quote = "工作流通过预先设定的步骤组织处理过程。"
        class Search:
            def search(_, query):
                return [{"url": "https://fixture.invalid/workflow", "title": "离线测试资料", "content": ("这是合成测试正文，不能用于业务判断。" + quote) * 8}]
        class Model:
            def answer(_, meeting, question, sources):
                return {"answer": "合成参考回答，仅验证导入到文档的流程。", "claims": [
                    {"text": "合成材料描述预设步骤。", "source_id": sources[0]["id"], "quote": quote}],
                    "uncertainty": ["未执行真实搜索或模型调用。"], "evidence_status": "supported"}
        return Researcher(Search(), Model())

    def test_import_routes_require_agent_origin_and_audio_capability(self):
        url = f"/internal/live/v2/meetings/{self.mid}/audio-import"
        self.assertEqual(self.client.post(url, json=self.job.model_dump()).status_code, 401)
        self.assertEqual(self.client.post(url, json=self.job.model_dump(), headers=self.owner_headers).status_code, 403)
        self.assertEqual(self.client.post(url, json=self.job.model_dump(), headers={**self.agent_headers, "Origin": "https://evil.invalid"}).status_code, 403)
        self.wb.capabilities["audio_enabled"] = False
        self.assertEqual(self.client.post(url, json=self.job.model_dump(), headers=self.agent_headers).status_code, 409)
        self.wb.capabilities["audio_enabled"] = True
        self.assertEqual(self.client.post(url, json=self.job.model_dump(), headers=self.agent_headers).status_code, 200)

    def test_metadata_validation_and_import_mode_fence(self):
        for changes in ({"duration_ms": 0}, {"duration_ms": 21600001}, {"bytes": 2000000001},
                        {"import_id": "../escape"}, {"path": "/private/recording.wav"}):
            response = self.client.post(f"/internal/live/v2/meetings/{self.mid}/audio-import",
                json={**self.job.model_dump(), **changes}, headers=self.agent_headers)
            self.assertEqual(response.status_code, 400, changes)
        for name in ("../会议.m4a", "c:\\会议.wav", "secret\nmeeting.wav", "\tmeeting.wav", "  "):
            with self.assertRaises(LiveError):
                self.wb.begin_import(self.agent, self.mid, self.job.model_copy(update={"file_name": name}))
        live = self.wb.create(self.owner, NewMeeting(title="正在收听"))
        with self.assertRaises(LiveError):
            self.wb.begin_import(self.agent, live["id"], self.job)

    def test_file_binding_time_bounds_deduplication_and_progress(self):
        self.begin()
        event = self.event()
        accepted = self.wb.audio(self.agent, self.mid, event)
        self.assertEqual(accepted, self.wb.audio(self.agent, self.mid, event))
        for changes in ({"capture_epoch": "another"}, {"source": "system"}, {"audio_end_ms": 180001}):
            with self.assertRaises(LiveError):
                self.wb.audio(self.agent, self.mid, self.event(2, **changes))
        self.wb.audio(self.agent, self.mid, self.event(3, type="import.progress", audio_end_ms=90000))
        self.assertEqual(self.wb.snapshot(self.owner, self.mid)["meeting"]["audio_import"]["processed_ms"], 90000)
        for end in (89000, 180001):
            with self.assertRaises(LiveError):
                self.wb.audio(self.agent, self.mid, self.event(4, type="import.progress", audio_end_ms=end))

    def test_finish_persists_full_transcript_and_does_not_end_meeting(self):
        original = self.root / "original.wav"
        original.write_bytes(b"original file is not owned by the workbench")
        self.begin()
        self.wb.audio(self.agent, self.mid, self.event())
        meeting = self.finish()
        self.assertEqual(meeting["state"], "active")
        self.assertEqual(meeting["audio_import"]["processed_ms"], 180000)
        content = self.wb.writer.path(meeting["audio_import"]["transcript_path"]).read_text()
        self.assertIn("00:00:01", content)
        self.assertIn("工作流的定义", content)
        self.assertIn("会议转写", self.wb.writer.path(meeting["index_path"]).read_text())
        self.assertEqual(original.read_bytes(), b"original file is not owned by the workbench")
        self.assertNotIn("original.wav", json.dumps(meeting))
        with self.assertRaises(LiveError):
            self.begin()
        with self.assertRaises(LiveError):
            self.wb.audio(self.agent, self.mid, self.event(2))

    def test_cancelled_failed_and_silent_imports_keep_readable_transcript(self):
        for state in ("cancelled", "failed", "completed"):
            with self.subTest(state=state):
                self.mid = self.wb.create(self.owner, NewMeeting(title=state, input_kind="audio_file"))["id"]
                self.begin()
                if state != "completed":
                    self.wb.audio(self.agent, self.mid, self.event())
                m = self.finish(state)
                saved = self.wb.writer.path(m["audio_import"]["transcript_path"]).read_text()
                self.assertIn(state, saved)
                self.assertEqual(m["state"], "active")
                self.assertEqual(self.wb.transcript(self.owner, self.mid)["segment_count"], int(state != "completed"))

    def test_snapshot_limit_does_not_truncate_export(self):
        self.begin()
        for n in range(1, 126):
            self.wb.audio(self.agent, self.mid, self.event(n, text=f"录音段落{n}"))
        snapshot = self.wb.snapshot(self.owner, self.mid)
        self.assertEqual((len(snapshot["segments"]), snapshot["segment_count"]), (120, 125))
        self.finish()
        exported = self.client.get(f"/live/v2/meetings/{self.mid}/transcript", headers=self.owner_headers).get_json()
        self.assertEqual(exported["segment_count"], 125)
        self.assertIn("录音段落1\n", exported["content"])
        self.assertIn("录音段落125", exported["content"])

    def test_transcript_file_failure_keeps_database_export_available(self):
        self.begin()
        self.wb.audio(self.agent, self.mid, self.event())
        with patch.object(self.wb.writer, "write", side_effect=OSError("test permission failure")):
            meeting = self.finish()
        self.assertEqual(meeting["audio_import"]["transcript_state"], "save_failed")
        self.assertEqual(meeting["audio_import"]["state"], "completed")
        self.assertIn("工作流的定义", self.wb.transcript(self.owner, self.mid)["content"])

    def test_project_isolation_including_transcript_export(self):
        other = self.store.seed()
        owner = self.store.authenticate(other["members"][0]["token"])
        agent = self.store.authenticate(other["members"][-1]["token"])
        self.begin()
        for function in (lambda: self.wb.transcript(owner, self.mid), lambda: self.wb.begin_import(agent, self.mid, self.job),
                         lambda: self.wb.finish_import(agent, self.mid, AudioImportFinish(import_id="file-test", state="completed"))):
            with self.assertRaises(LiveError):
                function()

    def test_permissions_are_owner_only_and_require_available_services(self):
        value = MeetingPermissions(model=True, search=True)
        with self.assertRaises(LiveError):
            self.wb.permissions(self.member, self.mid, value)
        self.wb.capabilities["model_enabled"] = False
        with self.assertRaises(LiveError):
            self.wb.permissions(self.owner, self.mid, value)
        self.wb.capabilities["model_enabled"] = True
        with self.assertRaises(LiveError):
            self.wb.permissions(self.owner, self.mid, MeetingPermissions(search=True))
        denied = self.wb.permissions(self.owner, self.mid, MeetingPermissions())
        self.assertIn("尚未批准", self.wb.blocked_reason(denied))
        allowed = self.wb.permissions(self.owner, self.mid, value)
        self.assertEqual(self.wb.blocked_reason(allowed), "")
        self.assertIn("公开", self.wb.blocked_reason(allowed, {"title": "内部问题"}))
        self.assertEqual(self.wb.blocked_reason(allowed, {"public_query": "公开工作流定义"}), "")

    def test_revoking_permissions_fences_coordinator_and_running_results(self):
        self.begin()
        self.wb.audio(self.agent, self.mid, self.event())
        self.finish()  # Release the deliberately coalesced short import tail.
        self.wb.permissions(self.owner, self.mid, MeetingPermissions(model=True, search=True))
        coordinator = self.wb.coordinator_work(self.agent)
        self.wb.question(self.owner, self.mid, NewQuestion(title="定义", public_query="workflow definition"))
        work = self.wb.claim(self.agent)
        self.wb.capabilities["model_meeting_ids"] = [self.mid]
        self.wb.capabilities["search_meeting_ids"] = [self.mid]
        m = self.wb.permissions(self.owner, self.mid, MeetingPermissions())
        self.assertIn("尚未批准", self.wb.blocked_reason(m))
        with self.assertRaises(LiveError):
            self.wb.commit_decisions(self.agent, coordinator, Decisions(actions=[]))
        with self.assertRaises(LiveError):
            self.wb.finish(self.agent, work, self.researcher().run(work["meeting"], work["question"], lambda _: None))
        self.assertEqual(self.wb.snapshot(self.owner, self.mid)["questions"][0]["state"], "paused")

    def test_eof_still_runs_question_discovery_research_and_markdown_offline(self):
        # Model and research are deterministic fixtures; this proves plumbing,
        # never the quality/availability of a paid provider.
        self.begin()
        self.wb.audio(self.agent, self.mid, self.event())
        self.finish()
        self.wb.permissions(self.owner, self.mid, MeetingPermissions(model=True, search=True))
        calls = []
        class Model:
            def decisions(_, work):
                calls.append("question-discovery")
                s = work["segments"][0]
                return Decisions.model_validate({"actions": [{"kind": "create_question", "title": "工作流如何定义",
                    "source_refs": [{"segment_id": s["id"], "revision": s["revision"]}]}]})
        runtime = WorkbenchRuntime(self.wb, Model(), self.researcher())
        try:
            with patch("requests.Session.post", side_effect=AssertionError("unexpected network")), patch("requests.Session.get", side_effect=AssertionError("unexpected network")):
                runtime.tick()
                runtime.background_coordinator_job.result(timeout=5)
                q = self.wb.snapshot(self.owner, self.mid)["questions"][0]
                from live.workbench_contracts import QuestionAction
                self.wb.action(self.owner, q["id"], QuestionAction(action="approve", expected_version=1, public_query="workflow definition"))
                runtime.tick()
                for job in runtime.research_jobs:
                    job.result(timeout=5)
            snapshot = self.wb.snapshot(self.owner, self.mid)
            self.assertEqual(calls, ["question-discovery"])
            self.assertEqual(snapshot["meeting"]["state"], "active")
            self.assertEqual(snapshot["documents"][0]["state"], "saved")
            self.assertIn("工作流如何定义", self.wb.writer.path(snapshot["documents"][0]["path"]).read_text())
        finally:
            runtime.close()

    def test_restart_marks_incomplete_import_without_replaying(self):
        self.begin()
        self.wb.audio(self.agent, self.mid, self.event())
        self.wb.recover()
        snapshot = self.wb.snapshot(self.owner, self.mid)
        self.assertEqual(snapshot["meeting"]["audio_import"]["state"], "interrupted")
        self.assertEqual(self.wb.transcript(self.owner, self.mid)["segment_count"], 1)
        with self.assertRaises(LiveError):
            self.wb.audio(self.agent, self.mid, self.event(2))

    def test_import_transcript_and_original_have_no_expiry(self):
        original = self.root / "original.wav"
        original.write_bytes(b"do not delete")
        self.begin()
        self.wb.audio(self.agent, self.mid, self.event())
        meeting = self.finish()
        transcript_path = self.wb.writer.path(meeting["audio_import"]["transcript_path"])
        purge(self.wb, now=time.time() + 8 * 86400, apply=True)
        self.assertTrue(transcript_path.exists())
        self.assertTrue(original.exists())
        self.assertTrue(self.wb.transcript(self.owner, self.mid)["content"])
