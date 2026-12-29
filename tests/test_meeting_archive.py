"""Required deliverables survive absent research, model failures, and restarts."""

import shutil
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.parse import quote

from live import summary_revision_export as rev_export
from live.meeting_archive import (SUMMARY_REVISION_RECORD, _term_change, distinct_utterances, final_segments, render_summary,
    render_transcript, transcript_anchor)
from live.store import LiveError
from live.workbench_contracts import (AudioEvent, AudioImport, AudioImportFinish, MeetingPermissions, NewMeeting,
    RecordingStart, TranscriptCorrection, Utterance)
from live.workbench_retention import purge
from live.workbench_runtime import OutcomeUnknown, TextModel, WorkbenchRuntime
from tests.workbench_search_fixture import create_app


class MeetingArchiveTest(unittest.TestCase):
    def test_overlapping_track_copy_is_filtered_without_dropping_a_correction(self):
        base = dict(capture_epoch='fixture', audio_start_ms=2000, audio_end_ms=5000)
        system = dict(base, id='system', event_seq=1, source='system',
                      text='当前测试环境可以使用合成的访问日志来核对请求。')
        duplicate = dict(base, id='echo', event_seq=2, source='microphone',
                         text='当前测试环境可以使用合成的访问日志来核对请求')
        correction = dict(duplicate, id='correction', event_seq=3,
                          text='当前测试环境不可以使用合成的访问日志来核对请求。')
        later = dict(duplicate, id='later', event_seq=4, audio_start_ms=5400, audio_end_ms=8000)
        self.assertEqual([s['id'] for s in distinct_utterances([system, duplicate, correction, later])],
                         ['system', 'correction', 'later'])

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(); self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.app = create_app(self.root / "state.sqlite3", {"TESTING": True, "WORKBENCH_ROOT": self.root / "meetings",
            "WORKBENCH_CAPABILITIES": {"audio_enabled": True, "model_enabled": True, "search_enabled": True}})
        self.wb = self.app.extensions["workbench"]
        seed = self.wb.store.seed(fixture=True)
        self.owner, self.member, _, self.agent = [self.wb.store.authenticate(m["token"]) for m in seed["members"]]
        self.mid = self.wb.create(self.owner, NewMeeting(title="三份基础产物验证"))["id"]
        self.client = self.app.test_client()
        self.owner_headers = {"Authorization": "Bearer fixture-owner-0"}
        self.agent_headers = {"Authorization": "Bearer " + seed["members"][-1]["token"]}

    def event(self, kind="transcript.final", seq=1, **changes):
        values = dict(meeting_id=self.mid, capture_epoch="e1", stream_id="microphone-e1", seq=seq,
                      type=kind, source="microphone", occurred_at="2026-11-16T05:00:00Z")
        if kind.startswith("transcript."):
            values.update(segment_id="s1", revision=1, audio_start_ms=0, audio_end_ms=1000, text="我们决定先完成本机验证，其他安排待定。")
        values.update(changes)
        return AudioEvent(**values)

    def record(self, epoch="e1", source="microphone"):
        result = self.wb.start_recording(self.agent, self.mid, RecordingStart(recording_id=epoch, sources=[source]))
        path = Path(result["recording_directory"]) / f"01-原始音频-{source}-{epoch}.caf"
        path.write_bytes(b"synthetic audio container for metadata test")
        return path

    @staticmethod
    def result(work):
        segment = work["segments"][0]
        point = {"text": "先完成本机验证。", "source_refs": [{"segment_id": segment["id"], "revision": segment["revision"]}]}
        return {"overview": "会议讨论本机验证安排。", "topics": [point], "decisions": [point], "actions": [], "open_questions": []}

    def test_end_without_research_writes_every_final_segment_not_only_ui_window(self):
        for n in range(130):
            self.wb.utterance(self.owner, self.mid, Utterance(text=f"第{n}段有效讨论", segment_id=f"s{n}"))
        self.wb.audio(self.agent, self.mid, self.event("transcript.retracted", text=""))
        m = self.wb.control(self.owner, self.mid, "end")
        self.assertEqual(self.wb.snapshot(self.owner, self.mid)["questions"], [])
        transcript = self.wb.meeting_file(self.owner, self.mid, "transcript")["content"]
        self.assertIn("有效最终片段：130", transcript)
        self.assertIn("第0段有效讨论", transcript); self.assertIn("第129段有效讨论", transcript)
        self.assertEqual(m["summary"]["state"], "pending")
        self.assertIn("AI 总结正在等待", self.wb.meeting_file(self.owner, self.mid, "summary")["content"])

    def test_registered_recording_and_summary_complete_independently_of_search(self):
        path = self.record()
        self.wb.audio(self.agent, self.mid, self.event())
        self.wb.audio(self.agent, self.mid, self.event("audio.recording", seq=2, state="saved", audio_end_ms=1000))
        self.wb.audio(self.agent, self.mid, self.event("audio.status", seq=3, state="stopped"))
        self.wb.control(self.owner, self.mid, "end")
        work = self.wb.summary_work(self.agent)
        self.wb.finish_summary(self.agent, work, self.result(work))
        m = self.wb.snapshot(self.owner, self.mid)["meeting"]
        self.assertTrue(path.is_file()); self.assertEqual(m["recordings"][0]["state"], "saved")
        self.assertEqual(m["summary"]["state"], "completed")
        content = self.wb.meeting_file(self.owner, self.mid, "summary")["content"]
        self.assertIn("明确决定", content)
        self.assertIn("- 先完成本机验证。\n", content)
        self.assertEqual(m["summary"]["result"]["decisions"], self.result(work)["decisions"])
        self.assertNotIn("我们决定先完成本机验证", content)
        self.assertNotIn("依据：", content)
        for kind in ("transcript", "summary"):
            self.assertTrue(self.wb.writer.path(m["base_files"][kind]["path"]).is_file())
        listed = next(row for row in self.wb.home(self.owner)["meetings"] if row["id"] == self.mid)
        self.assertEqual(listed["document_count"], 3)

    def test_rename_preserves_saved_minutes_and_updates_cancelled_status(self):
        self.wb.utterance(self.owner, self.mid, Utterance(text="合成讨论"))
        self.wb.control(self.owner, self.mid, "end")
        self.wb.rename_meeting(self.owner, self.mid, "新标题")
        self.assertIn("生成失败", self.wb.meeting_file(self.owner, self.mid, "summary")["content"])
        self.wb.retry_summary(self.owner, self.mid)
        work = self.wb.summary_work(self.agent)
        self.wb.finish_summary(self.agent, work, self.result(work))
        saved = self.wb.meeting_file(self.owner, self.mid, "summary")
        self.wb.rename_meeting(self.owner, self.mid, "再次改名")
        Path(saved["path"]).write_text("外部修改", encoding="utf-8")
        visible = self.wb.meeting_file(self.owner, self.mid, "summary")
        self.assertEqual(visible["saved_content"], saved["content"])
        self.assertEqual(visible["content"], "外部修改")

    def test_summary_excludes_restored_local_material_before_projecting_question(self):
        self.wb.utterance(self.owner, self.mid, Utterance(text="合成讨论"))
        self.wb.control(self.owner, self.mid, "end")
        with self.wb.store.transaction() as db:
            question = dict(id="local-question", meeting_id=self.mid, title="仅限本机",
                            state="completed", local_material_only=True, result={
                                "evidence_status": "supported", "brief": {"short_answer": "本机附件摘要"}})
            self.wb.store._put(db, "wb_question", question["id"], question)
        self.assertEqual(self.wb.summary_work(self.agent)["verified_references"], [])

    def test_model_failure_keeps_readable_draft_and_requires_explicit_retry(self):
        self.wb.utterance(self.owner, self.mid, Utterance(text="本机验证完成后再确定日期。"))
        self.wb.control(self.owner, self.mid, "end")
        work = self.wb.summary_work(self.agent)
        self.wb.finish_summary(self.agent, work, error="outcome_unknown")
        content = self.wb.meeting_file(self.owner, self.mid, "summary")["content"]
        self.assertIn("本次生成结果未确认，已停止继续尝试。如手动重新生成，会再次请求模型，可能重复计费。", content)
        self.assertNotIn("未自动重复调用", content)
        self.assertIsNone(self.wb.summary_work(self.agent))
        self.wb.retry_summary(self.owner, self.mid)
        self.assertIsNotNone(self.wb.summary_work(self.agent))

    def test_no_permission_means_local_draft_and_no_paid_summary(self):
        self.wb.permissions(self.owner, self.mid, MeetingPermissions())
        self.wb.utterance(self.owner, self.mid, Utterance(text="仅本机讨论，先保留原话。"))
        m = self.wb.control(self.owner, self.mid, "end")
        self.assertEqual(m["summary"]["state"], "local_only")
        self.assertIsNone(self.wb.summary_work(self.agent))
        summary = self.wb.meeting_file(self.owner, self.mid, "summary")
        self.assertIn("本场未启用 AI 总结", summary["content"])
        self.assertNotIn("仅本机讨论", summary["content"])
        self.assertIn("仅本机讨论", self.wb.meeting_file(self.owner, self.mid, "transcript")["content"])

    def test_stopped_capture_exports_draft_then_ending_queues_summary(self):
        self.wb.audio(self.agent, self.mid, self.event())
        self.wb.audio(self.agent, self.mid, self.event("audio.status", seq=2, state="stopped"))
        self.assertIn("会议尚未结束", self.wb.meeting_file(self.owner, self.mid, "summary")["content"])
        self.assertIsNone(self.wb.summary_work(self.agent))
        self.wb.control(self.owner, self.mid, "end")
        self.assertIsNotNone(self.wb.summary_work(self.agent))

    def test_repeated_summary_retry_cannot_replace_pending_or_running_work(self):
        self.wb.utterance(self.owner, self.mid, Utterance(text="验证重试只生成一次。"))
        self.wb.control(self.owner, self.mid, "end")
        work = self.wb.summary_work(self.agent)
        self.wb.finish_summary(self.agent, work, error="failed")
        self.wb.retry_summary(self.owner, self.mid)
        with self.assertRaises(LiveError): self.wb.retry_summary(self.owner, self.mid)
        retried = self.wb.summary_work(self.agent)
        with self.assertRaises(LiveError): self.wb.retry_summary(self.owner, self.mid)
        self.assertIsNone(self.wb.summary_work(self.agent))
        self.wb.finish_summary(self.agent, retried, self.result(retried))
        saved = self.wb.meeting_file(self.owner, self.mid, "summary")
        self.assertEqual(saved["filename"], "03-会议纪要.md")
        self.assertIn("会议概述", saved["content"])

    def test_pause_resume_preserves_separate_raw_files_and_empty_capture_is_visible(self):
        first = self.record()
        self.wb.audio(self.agent, self.mid, self.event("audio.recording", state="saved", audio_end_ms=1000))
        self.wb.start_recording(self.agent, self.mid, RecordingStart(recording_id="e2", sources=["system"]))
        self.wb.audio(self.agent, self.mid, self.event("audio.recording", seq=2, capture_epoch="e2", source="system", state="saved"))
        m = self.wb.control(self.owner, self.mid, "end")
        self.assertEqual([r["state"] for r in m["recordings"]], ["saved", "missing"])
        self.assertTrue(first.is_file())
        self.assertIn("没有已确认", self.wb.meeting_file(self.owner, self.mid, "transcript")["content"])

    def test_recording_registration_requires_agent_and_rejects_arbitrary_paths(self):
        url = f"/internal/live/v2/meetings/{self.mid}/recordings"
        body = {"recording_id": "safe", "sources": ["microphone"]}
        self.assertEqual(self.client.post(url, json=body, headers=self.owner_headers).status_code, 403)
        self.assertEqual(self.client.post(url, json={**body, "directory": "/tmp"}, headers=self.agent_headers).status_code, 400)
        self.assertEqual(self.client.post(url, json={**body, "recording_id": "../x"}, headers=self.agent_headers).status_code, 400)
        self.assertEqual(self.client.post(url, json=body, headers={**self.agent_headers, "Origin": "https://other.invalid"}).status_code, 403)
        self.assertEqual(self.client.post(url, json=body, headers=self.agent_headers).status_code, 200)
        with self.assertRaises(LiveError):
            self.wb.start_recording(self.agent, self.mid, RecordingStart(recording_id="another", sources=["system"]))

    def test_restart_keeps_partial_recording_and_exports_available_text(self):
        path = self.record()
        self.wb.audio(self.agent, self.mid, self.event())
        self.wb.recover()
        m = self.wb.snapshot(self.owner, self.mid)["meeting"]
        self.assertEqual(m["recordings"][0]["state"], "partial")
        self.assertTrue(path.is_file())
        self.assertIn("我们决定", self.wb.meeting_file(self.owner, self.mid, "transcript")["content"])

    def test_restart_does_not_replay_running_summary(self):
        self.wb.utterance(self.owner, self.mid, Utterance(text="继续验证纪要恢复。"))
        self.wb.control(self.owner, self.mid, "end")
        self.wb.summary_work(self.agent); self.wb.recover()
        self.assertIsNone(self.wb.summary_work(self.agent))
        self.assertIn("已停止继续尝试", self.wb.meeting_file(self.owner, self.mid, "summary")["content"])

    def test_legacy_running_summary_without_receipt_stays_unknown_until_owner_retry(self):
        self.wb.utterance(self.owner, self.mid, Utterance(text="合成旧版会议：由验收人确定日期。"))
        self.wb.control(self.owner, self.mid, "end")
        self.wb.summary_work(self.agent)
        with self.wb.store.transaction() as db:
            meeting = self.wb._meeting(db, self.owner, self.mid, True)
            meeting["summary"].pop("attempt")
            self.wb._save(db, meeting)

        self.wb.recover()
        self.wb.archive_meeting(self.mid)
        self.assertIsNone(self.wb.summary_work(self.agent))
        recovered = self.summary_snapshot()
        self.assertEqual(recovered["state"], "outcome_unknown")
        self.assertEqual(recovered["attempt"]["file_state"], "unknown")
        self.assertNotIn("request_no", recovered["attempt"])
        self.assertNotIn("dispatch", recovered["attempt"])
        manual = self.client.post(f"/live/v2/meetings/{self.mid}/summary",
                                  json={"regenerate": True}, headers=self.owner_headers)
        self.assertEqual(manual.status_code, 200)
        self.assertEqual(self.wb.summary_work(self.agent)["meeting"]["summary"]["attempt"]["trigger"], "manual")

    def test_late_correction_regenerates_transcript_and_fences_old_summary(self):
        self.wb.audio(self.agent, self.mid, self.event())
        self.wb.control(self.owner, self.mid, "end")
        work = self.wb.summary_work(self.agent)
        self.wb.audio(self.agent, self.mid, self.event(seq=2, revision=2, text="更正：先讨论方案，没有作出决定。"))
        with self.assertRaises(LiveError):
            self.wb.finish_summary(self.agent, work, self.result(work))
        self.assertIn("没有作出决定", self.wb.meeting_file(self.owner, self.mid, "transcript")["content"])

    def test_invalid_summary_evidence_never_publishes(self):
        self.wb.utterance(self.owner, self.mid, Utterance(text="验证依据引用。"))
        self.wb.control(self.owner, self.mid, "end")
        work = self.wb.summary_work(self.agent); result = self.result(work)
        result["topics"][0]["source_refs"][0]["segment_id"] = "invented"
        with self.assertRaises(LiveError): self.wb.finish_summary(self.agent, work, result)

    def test_summary_omits_references_in_every_section_while_transcript_retains_anchors(self):
        segments = [{"id": "seg:one", "revision": 2, "audio_start_ms": 223000,
                     "capture_epoch": "e1", "source": "microphone", "text": "先完成接口联调，再确认上线窗口。"}]
        meeting = {"id": "m", "title": "引用定位", "created_at": time.time(),
                   "base_files": {"transcript": {"path": "m/02-全量转录.md"}}}
        result = {"overview": "会议围绕接口联调、上线窗口和验收安排进行讨论。",
                  "topics": [{"text": "确认接口联调先行。", "source_refs": [{"segment_id": "seg:one", "revision": 2}]}],
                  "decisions": [{"text": "暂不确定上线窗口。", "source_refs": [{"segment_id": "seg:one", "revision": 2}]}],
                  "actions": [{"text": "继续完成联调。", "source_refs": [{"segment_id": "seg:one", "revision": 2}]}],
                  "open_questions": [{"text": "上线窗口待确认。", "source_refs": ["legacy-ref"]}]}
        transcript = render_transcript(meeting, segments)
        summary = render_summary(meeting, segments, result)
        anchor = transcript_anchor("seg:one", 2)
        self.assertIn(f'<a id="{anchor}"></a>', transcript)
        self.assertIn("S0001 · 00:03:43", transcript)
        self.assertIn(segments[0]["text"], transcript)
        for item in ("确认接口联调先行。", "暂不确定上线窗口。", "继续完成联调。", "上线窗口待确认。"):
            self.assertIn(f"- {item}\n", summary)
        for hidden in (segments[0]["text"], "依据：", "定位原文", "查看全量转录", "legacy-ref", anchor):
            self.assertNotIn(hidden, summary)

    def test_historical_summary_file_api_hides_generated_references_without_rewriting(self):
        self.wb.utterance(self.owner, self.mid, Utterance(text="我们决定先完成本机验证，其他安排待定。"))
        self.wb.control(self.owner, self.mid, "end")
        work = self.wb.summary_work(self.agent)
        self.wb.finish_summary(self.agent, work, self.result(work))
        old_content = (
            "# 三份基础产物验证 · 会议纪要\n\n- 转录片段：1\n\n"
            "[查看全量转录](02-全量转录.md)\n\n## 明确决定\n\n"
            "- 先完成本机验证。（依据：S0001 · 00:00:00 · “我们决定先完成本机验证，其他安排待定。”）\n"
        )
        with self.wb.store.transaction() as db:
            m = self.wb._meeting(db, self.owner, self.mid, True)
            self.wb._archive_file(db, m, "summary", old_content, "03-会议纪要")
            self.wb._save(db, m)
        url = f"/live/v2/meetings/{self.mid}/files/summary"
        value = self.client.get(url, headers=self.owner_headers).get_json()
        self.assertIn("- 先完成本机验证。\n", value["content"])
        self.assertNotIn("我们决定先完成本机验证", value["content"])
        self.assertNotIn("依据：", value["content"])
        self.assertNotIn("查看全量转录", value["content"])
        path = Path(value["path"])
        self.assertEqual(path.read_text(encoding="utf-8"), old_content)
        edited = old_content + "\n参会者补录的决议。\n"
        path.write_text(edited, encoding="utf-8")
        self.assertEqual(self.client.get(url, headers=self.owner_headers).get_json()["content"], edited)

    def test_historical_local_draft_api_omits_raw_excerpt(self):
        self.wb.permissions(self.owner, self.mid, MeetingPermissions())
        self.wb.utterance(self.owner, self.mid, Utterance(text="仅本机讨论，先保留原话。"))
        self.wb.control(self.owner, self.mid, "end")
        old_content = ("# 三份基础产物验证 · 会议纪要\n\n- 转录片段：1\n\n"
                       "## 讨论摘录\n\n- 仅本机讨论，先保留原话。（原话：S0001）\n")
        with self.wb.store.transaction() as db:
            m = self.wb._meeting(db, self.owner, self.mid, True)
            self.wb._archive_file(db, m, "summary", old_content, "03-会议纪要-本机摘录")
            self.wb._save(db, m)
        value = self.wb.meeting_file(self.owner, self.mid, "summary")
        self.assertEqual(value["filename"], "03-会议纪要-状态.md")
        self.assertIn("本场未启用 AI 总结", value["content"])
        self.assertNotIn("仅本机讨论", value["content"])
        self.assertEqual(Path(value["path"]).read_text(encoding="utf-8"), old_content)

    def test_summary_overview_retry_keeps_saved_body_on_failure_or_restart(self):
        for index in range(3):
            self.wb.utterance(self.owner, self.mid, Utterance(text=f"第{index}段补充本机验证安排。" * 10))
        self.wb.control(self.owner, self.mid, "end")
        work = self.wb.summary_work(self.agent)
        result = self.result(work)
        result.pop("overview")
        self.wb.finish_summary(self.agent, work, result)
        draft = self.wb.meeting_file(self.owner, self.mid, "summary")
        self.assertIn("概述待完善", draft["content"])
        self.assertIn("先完成本机验证。", draft["content"])
        self.assertNotIn("定位原文", draft["content"])

        self.wb.retry_summary(self.owner, self.mid)
        retried = self.wb.summary_work(self.agent)
        self.assertEqual(retried["overview_draft"]["decisions"], result["decisions"])
        self.wb.finish_summary(self.agent, retried, error="model_contract_invalid")
        self.assertEqual(self.wb.meeting_file(self.owner, self.mid, "summary"), draft)

        self.wb.retry_summary(self.owner, self.mid)
        self.wb.summary_work(self.agent)
        self.wb.recover()
        self.assertIsNone(self.wb.summary_work(self.agent))
        self.assertEqual(self.wb.meeting_file(self.owner, self.mid, "summary"), draft)

        self.wb.retry_summary(self.owner, self.mid)
        retried = self.wb.summary_work(self.agent)
        overview = ("本次会议围绕新系统的试运行与验收展开，旨在明确首批上线的业务和参与人员。参会人员逐一核对了数据迁移、权限配置与异常回退的安排，"
                    "比较了先试点和全量切换两种做法。会议同意先在一个车间完成试点，验收通过后再推广。下一步由实施组在周五前提交回退清单，"
                    "由业务组复核测试记录并反馈差异，双方在下次例会核对验收条件。接口稳定性与第二批上线日期仍待确认，供应商反馈后再安排复核。")
        with patch.object(TextModel, "call", return_value={"overview": overview}) as call:
            updated = TextModel(None).summarize(retried)
        self.assertEqual(call.call_count, 1)
        self.assertNotIn("segments", call.call_args.args[1])
        self.wb.finish_summary(self.agent, retried, updated)
        saved = self.wb.meeting_file(self.owner, self.mid, "summary")
        self.assertIn(overview, saved["content"])
        self.assertNotIn("概述待完善", saved["content"])
        self.assertIn("先完成本机验证。", saved["content"])

    def test_user_edited_markdown_is_preserved(self):
        self.wb.utterance(self.owner, self.mid, Utterance(text="保留用户编辑。"))
        m = self.wb.control(self.owner, self.mid, "end")
        path = self.wb.writer.path(m["base_files"]["summary"]["path"]); path.write_text("用户自己的纪要内容", encoding="utf-8")
        work = self.wb.summary_work(self.agent); self.wb.finish_summary(self.agent, work, self.result(work))
        self.assertEqual(path.read_text(), "用户自己的纪要内容")
        self.assertNotEqual(self.wb.snapshot(self.owner, self.mid)["meeting"]["base_files"]["summary"]["path"], m["base_files"]["summary"]["path"])

    def learning_sources(self):
        with self.wb.store.transaction() as db:
            meeting = self.wb.store._get(db, "wb_meeting", self.mid)
            return self.wb.memory_learning_sources(db, meeting)

    def test_only_current_structured_minutes_are_learning_hints(self):
        self.wb.utterance(self.owner, self.mid, Utterance(text="先完成本机验证。"))
        self.wb.control(self.owner, self.mid, "end")
        self.assertEqual(self.learning_sources()["summary_hints"], [])
        work = self.wb.summary_work(self.agent)
        result = self.result(work)
        self.wb.finish_summary(self.agent, work, result=result)
        current = self.learning_sources()
        self.assertEqual([hint["text"] for hint in current["summary_hints"]], ["先完成本机验证。"] * 2)
        path = self.wb.meeting_file(self.owner, self.mid, "summary")["path"]
        Path(path).write_text("私下改过的磁盘纪要。", encoding="utf-8")
        self.assertEqual(self.learning_sources(), current)
        self.assertEqual(self.wb.meeting_file(self.owner, self.mid, "summary")["content"], "私下改过的磁盘纪要。")

        self.wb.retry_summary(self.owner, self.mid, regenerate=True)
        work = self.wb.summary_work(self.agent)
        self.wb.finish_summary(self.agent, work, result={**result, "overview": "只重写了会议概述。"})
        self.assertEqual(self.learning_sources(), current)

    def test_owner_minutes_revision_is_exact_private_and_separate_from_regeneration(self):
        self.wb.utterance(self.owner, self.mid, Utterance(text="先完成本机验证。"))
        self.wb.control(self.owner, self.mid, "end")
        work = self.wb.summary_work(self.agent)
        result = self.result(work)
        self.wb.finish_summary(self.agent, work, result=result)
        listing = f"/live/v2/meetings/{self.mid}/summary-revisions"
        data = self.client.get(listing, headers=self.owner_headers).json
        point = next(point for point in data["points"] if point["section"] == "decisions")
        url = listing + "/" + point["anchor"]
        correction = {"expected_revision": 0, "summary_version": data["summary_version"],
                      "text": "本机验证只适用于内网环境。"}
        member = {"Authorization": "Bearer fixture-member-1"}
        self.assertEqual(self.client.get(listing, headers=member).status_code, 403)
        self.assertEqual(self.client.put(url, headers=member, json=correction).status_code, 403)
        self.assertEqual(self.client.put(url, headers=self.owner_headers, json={
            **correction, "text": point["text"]}).status_code, 400)
        self.assertEqual(self.client.put(url, headers=self.owner_headers, json={
            **correction, "summary_version": "0" * 64}).status_code, 409)
        saved = self.client.put(url, headers=self.owner_headers, json=correction)
        self.assertEqual(saved.status_code, 200)
        self.assertEqual(saved.json["revision"], 1)
        self.assertEqual(self.client.put(url, headers=self.owner_headers, json=correction).status_code, 409)
        self.assertNotIn(correction["text"], str(self.wb.snapshot(self.member, self.mid)))
        self.assertNotIn(correction["text"], str(self.wb.home(self.member)))
        self.assertEqual(self.client.get(url + "?revision=1", headers=member).status_code, 403)
        sources = self.learning_sources()
        self.assertEqual(len(sources["manual_revisions"]), 1)
        self.assertEqual(sources["manual_revisions"][0]["text"], correction["text"])
        self.assertEqual(sources["manual_revisions"][0]["author_id"], self.owner["id"])
        self.assertEqual([hint["section"] for hint in sources["summary_hints"]], ["topics"])

        self.wb.retry_summary(self.owner, self.mid, regenerate=True)
        self.wb.finish_summary(self.agent, self.wb.summary_work(self.agent),
                               result={**result, "overview": "另一次整理。"})
        self.assertEqual(self.learning_sources(), sources)
        self.assertEqual(self.client.get(url + "?revision=1", headers=self.owner_headers).json["text"], correction["text"])
        self.assertEqual(self.client.delete(url, headers=self.owner_headers,
                                           json={"expected_revision": 1}).json["revision"], 2)
        self.assertEqual(self.client.get(url + "?revision=1", headers=self.owner_headers).status_code, 409)
        self.assertEqual(self.learning_sources()["manual_revisions"], [])
        reopened = self.client.get(listing, headers=self.owner_headers).json
        point = next(point for point in reopened["points"] if point["anchor"] == saved.json["anchor"])
        self.assertEqual(point["revision"], 2)
        self.wb.delete_meeting(self.owner, self.mid, self.mid)
        with self.wb.store.transaction() as db:
            self.assertFalse(self.wb.store._all(db, SUMMARY_REVISION_RECORD))

    def test_verification_can_only_nominate_current_verbatim_method_evidence(self):
        self.wb.utterance(self.owner, self.mid, Utterance(text="核验归档版本时，逐条核对交接清单。一般进度正常。"))
        self.wb.control(self.owner, self.mid, "end")
        work = self.wb.summary_work(self.agent)
        self.wb.finish_summary(self.agent, work, result=self.result(work))
        segment = work["segments"][0]
        quote = "核验归档版本时，逐条核对交接清单。"
        original = {"segment_id": segment["id"], "revision": segment["revision"], "quote": quote}
        with self.wb.store.transaction() as db:
            for index, (ref, flags) in enumerate([
                (original, {}),
                (original, {"basis_stale": True}),
                (original, {"memory_used": {"entries": [{"id": "learned"}]}}),
                ({**original, "quote": "核验前先删除文档。"}, {}),
                ({**original, "revision": segment["revision"] + 1}, {}),
                ({**original, "quote": "一般进度正常。"}, {}),
            ]):
                qid = f"verification-{index}"
                self.wb.store._put(db, "wb_question", qid, {
                    "id": qid, "meeting_id": self.mid, "state": "completed", "version": 1,
                    "result": {"answer": "这段模型答案不可作为方法证据。", "meeting_evidence": [ref]},
                    **flags})
        self.assertEqual(self.learning_sources()["verification_hints"], [
            {"text": quote, "source_refs": [original], "question_id": "verification-0", "question_version": 1}
        ])

    def test_editing_associated_transcript_makes_only_its_minutes_revision_unavailable(self):
        self.wb.utterance(self.owner, self.mid, Utterance(text="先完成本机验证。"))
        self.wb.utterance(self.owner, self.mid, Utterance(text="归档按月保留。"))
        self.wb.control(self.owner, self.mid, "end")
        work = self.wb.summary_work(self.agent)
        first, second = work["segments"]
        points = [
            {"text": segment["text"], "source_refs": [{"segment_id": segment["id"], "revision": segment["revision"]}]}
            for segment in work["segments"]
        ]
        self.wb.finish_summary(self.agent, work, result={"topics": points})
        listing = f"/live/v2/meetings/{self.mid}/summary-revisions"
        data = self.client.get(listing, headers=self.owner_headers).json
        for point, revision in zip(data["points"], ("先在隔离的本机环境完成验证。", "归档按自然月保留。")):
            self.assertEqual(self.client.put(listing + "/" + point["anchor"], headers=self.owner_headers, json={
                "expected_revision": 0, "summary_version": data["summary_version"], "text": revision
            }).status_code, 200)
        self.wb.correct_transcript(self.owner, self.mid, first["id"], TranscriptCorrection(
            expected_revision=first["revision"], text="先完成远端环境验证。"))
        changed = self.learning_sources()
        self.assertEqual(changed["summary_hints"], [])
        self.assertEqual([row["text"] for row in changed["manual_revisions"]], ["归档按自然月保留。"])
        statuses = self.client.get(listing, headers=self.owner_headers).json["revisions"]
        self.assertEqual({row["source_refs"][0]["segment_id"]: row["current_basis"] for row in statuses},
                         {first["id"]: False, second["id"]: True})

    def test_regenerate_reviews_all_content_and_preserves_existing_archive_on_failure(self):
        self.wb.utterance(self.owner, self.mid, Utterance(text="先打开文档。实施组周五核对清单。"))
        self.wb.control(self.owner, self.mid, "end")
        work = self.wb.summary_work(self.agent)
        previous = self.result(work)
        previous.pop("overview")
        self.wb.finish_summary(self.agent, work, result=previous)
        saved = self.wb.meeting_file(self.owner, self.mid, "summary")

        response = self.client.post(f"/live/v2/meetings/{self.mid}/summary", json={"regenerate": True},
                                    headers=self.owner_headers)
        self.assertEqual(response.status_code, 200)
        work = self.wb.summary_work(self.agent)
        self.assertNotIn("overview_draft", work)
        self.wb.finish_summary(self.agent, work, error="model_contract_invalid")
        self.assertEqual(self.wb.meeting_file(self.owner, self.mid, "summary"), saved)

        self.wb.retry_summary(self.owner, self.mid, regenerate=True)
        work = self.wb.summary_work(self.agent)
        segment = work["segments"][0]
        point = {"text": "实施组周五核对清单", "source_refs": [
            {"segment_id": segment["id"], "revision": segment["revision"], "quote": "实施组周五核对清单。"}]}
        invalid = {"text": point["text"], "source_refs": [{**point["source_refs"][0], "quote": "周一提交"}]}
        with self.assertRaises(LiveError):
            self.wb.finish_summary(self.agent, work, result={"topics": [point], "actions": [invalid]})
        self.wb.finish_summary(self.agent, work, result={"topics": [point], "actions": [point]})
        content = self.wb.meeting_file(self.owner, self.mid, "summary")["content"]
        self.assertIn("- 实施组周五核对清单\n", content)
        self.assertNotIn("“实施组周五核对清单。”", content)
        saved_result = self.wb.snapshot(self.owner, self.mid)["meeting"]["summary"]["result"]
        self.assertEqual(saved_result["actions"], [point])
        self.assertNotIn("先打开文档", content)

    def test_audio_and_markdown_are_retained_without_expiry(self):
        audio = self.record()
        self.wb.audio(self.agent, self.mid, self.event("audio.recording", state="saved"))
        self.wb.utterance(self.owner, self.mid, Utterance(text="七天保留验证。"))
        m = self.wb.control(self.owner, self.mid, "end")
        foreign = audio.parent / "用户文件.txt"; foreign.write_text("保留")
        purge(self.wb, now=m["created_at"] + 8 * 86400, apply=True)
        self.assertTrue(audio.exists()); self.assertTrue(foreign.exists())
        for relative in m["base_file_paths"]: self.assertTrue(self.wb.writer.path(relative).exists())

    def test_recording_stop_preserves_zero_frames_for_missing_source_diagnostics(self):
        self.wb.start_recording(self.agent, self.mid, RecordingStart(recording_id="e1", sources=["microphone"]))
        self.wb.audio(self.agent, self.mid, self.event("audio.recording", state="missing", frames_received=0))
        recording = self.wb.snapshot(self.owner, self.mid)["meeting"]["recordings"][0]
        self.assertEqual(recording["state"], "missing")
        self.assertEqual(recording["frames_received"], 0)

    def test_model_gets_all_long_meeting_segments_in_bounded_map_reduce(self):
        segments = [{"id": f"s{i}", "revision": 1, "text": f"第{i}段" + "讨论内容" * 1000} for i in range(15)]
        seen = []
        def response(system, content):
            if "segments" in content:
                batch = content["segments"]
                if content["batch_index"] == 2 and "validation_feedback" not in content:
                    # The first batch's ID exists in the meeting but is out of scope here.
                    return {"overview": "合成概述", "topics": [{"text": "跨批次引用", "evidence_ids": [1]}]}
                seen.extend(batch)
                point = {"text": "合成讨论要点。", "evidence_ids": [batch[0]["evidence_id"]]}
                return {"overview": ("本次会议围绕新系统的试运行与验收展开，旨在明确首批上线的业务和参与人员。参会人员逐一核对了数据迁移、权限配置与异常回退的安排，"
                    "比较了先试点和全量切换两种做法。会议同意先在一个车间完成试点，验收通过后再推广。下一步由实施组在周五前提交回退清单，"
                    "由业务组复核测试记录并反馈差异，双方在下次例会核对验收条件。接口稳定性与第二批上线日期仍待确认，供应商反馈后再安排复核。"),
                    "topics": [point], "decisions": [], "actions": [], "open_questions": []}
            first = content["chunk_notes"][0]
            if "validation_feedback" not in content:
                self.assertEqual(content["source_quotes"][0]["evidence_id"], 1)
                self.assertEqual(content["source_quotes"][1]["evidence_id"], 2)
                # ID 3 exists in the transcript, but is outside the review window.
                return {**first, "topics": [{"text": "未进入复核范围的引文", "evidence_ids": [3]}]}
            return {**first, "topics": [note["topics"][0] for note in content["chunk_notes"]]}
        with patch.object(TextModel, "call", side_effect=response) as call:
            result = TextModel(None).summarize({"meeting": {"title": "长会议"}, "segments": segments})
        self.assertEqual(call.call_count, 7)
        ordered_seen = sorted(seen, key=lambda row: row["evidence_id"])
        self.assertEqual([row["evidence_id"] for row in ordered_seen], list(range(1, len(ordered_seen) + 1)))
        self.assertEqual("".join(row["text"] for row in ordered_seen), "".join(s["text"] for s in segments))
        self.assertEqual([item["source_refs"] for item in result["topics"]],
                         [[{"segment_id": f"s{index}", "revision": 1, "quote": segments[index]["text"][:160]}]
                          for index in (0, 4, 8, 12)])

    def test_save_failure_keeps_database_export_and_can_recover(self):
        self.wb.utterance(self.owner, self.mid, Utterance(text="磁盘失败也能导出正文。"))
        with patch.object(self.wb.writer, "write", side_effect=OSError("disk full")):
            m = self.wb.control(self.owner, self.mid, "end")
        self.assertEqual(m["base_files"]["transcript"]["state"], "save_failed")
        self.assertIn("磁盘失败", self.wb.transcript(self.owner, self.mid)["content"])
        self.wb.archive_meeting(self.mid)
        self.assertIn("磁盘失败", self.wb.meeting_file(self.owner, self.mid, "transcript")["content"])

    def test_summary_revisions_render_into_summary_file_and_restore_on_withdraw(self):
        self.wb.utterance(self.owner, self.mid, Utterance(text="周宁负责安排首批内网试点，周五前发确认邮件。"))
        self.wb.control(self.owner, self.mid, "end")
        work = self.wb.summary_work(self.agent)
        result = self.result(work)
        self.wb.finish_summary(self.agent, work, result=result)

        initial_file = self.wb.meeting_file(self.owner, self.mid, "summary")
        initial_path = Path(initial_file["path"])
        listing = f"/live/v2/meetings/{self.mid}/summary-revisions"
        data = self.client.get(listing, headers=self.owner_headers).json
        point = next(p for p in data["points"] if p["section"] == "decisions")
        original_text = point["text"]
        revised_text = "周宁确认首批内网试点方案，周五前发邮件。"

        # Saving a revision updates meeting_file("summary") and publishes a no-clobber version on disk
        saved = self.client.put(
            f"{listing}/{point['anchor']}",
            headers=self.owner_headers,
            json={"expected_revision": 0, "summary_version": data["summary_version"], "text": revised_text},
        )
        self.assertEqual(saved.status_code, 200)
        updated_file = self.wb.meeting_file(self.owner, self.mid, "summary")
        self.assertIn("## 明确决定\n\n- " + revised_text, updated_file["content"])
        self.assertIn("## 讨论要点\n\n- " + original_text, updated_file["content"])
        self.assertIn("## 明确决定\n\n- " + revised_text, Path(updated_file["path"]).read_text(encoding="utf-8"))

        # Legacy/un-synced summary file on disk still renders saved revisions on read for owner
        from live.meeting_archive import digest as content_digest
        with self.wb.store.transaction() as db:
            m = self.wb.store._get(db, "wb_meeting", self.mid)
            m["base_files"]["summary"]["path"] = str(initial_path.relative_to(self.wb.writer.root))
            m["base_files"]["summary"]["hash"] = content_digest(initial_file["content"])
            self.wb._save(db, m)
        read_overlay = self.wb.meeting_file(self.owner, self.mid, "summary")
        self.assertIn("## 明确决定\n\n- " + revised_text, read_overlay["content"])
        self.assertNotIn("## 明确决定\n\n- " + original_text, read_overlay["content"])

        # Withdrawing restores original AI text and reuses the unrevised summary file cleanly
        withdrawn = self.client.delete(
            f"{listing}/{point['anchor']}",
            headers=self.owner_headers,
            json={"expected_revision": 1},
        )
        self.assertEqual(withdrawn.status_code, 200)
        restored_file = self.wb.meeting_file(self.owner, self.mid, "summary")
        self.assertEqual(Path(restored_file["path"]), initial_path)
        self.assertIn("## 明确决定\n\n- " + original_text, restored_file["content"])
        self.assertNotIn(revised_text, restored_file["content"])

    def test_current_legacy_correction_cannot_be_shadowed_by_document_generation(self):
        self.saved_revision()
        self.wb.capabilities["minutes_v2"] = True
        for draft_only in (True, False):
            with self.assertRaises(LiveError):
                self.wb.retry_summary(self.owner, self.mid, regenerate=True, v2=True, draft_only=draft_only)
        self.assertIsNone(self.wb.summary_work(self.agent))
        saved = self.wb.meeting_file(self.owner, self.mid, "summary")
        self.assertIn("人工核订的范围", saved["content"])
        record, = self.wb.summary_revisions(self.owner, self.mid)["revisions"]
        url = f"/live/v2/meetings/{self.mid}/summary-revisions/{record['anchor']}"
        withdrawn = self.client.delete(url, headers=self.owner_headers, json={"expected_revision": 1})
        self.assertEqual(200, withdrawn.status_code)
        self.assertFalse(self.wb.summary_revisions(self.owner, self.mid)["revisions"])

    def reopen_with_documents(self):
        self.wb.store.close()
        self.app = create_app(self.root / "state.sqlite3", {
            "TESTING": True, "WORKBENCH_ROOT": self.root / "meetings",
            "WORKBENCH_CAPABILITIES": {
                "audio_enabled": True, "model_enabled": True, "search_enabled": True, "minutes_v2": True,
            },
        })
        self.wb = self.app.extensions["workbench"]
        self.addCleanup(self.wb.store.close)
        self.client = self.app.test_client()

    def test_mixed_history_allows_withdrawal_but_has_only_one_editable_document(self):
        _, url, edit = self.saved_revision()
        self.reopen_with_documents()
        from live.minutes_service import transcript_digest
        with self.wb.store.transaction() as db:
            meeting = self.wb._meeting(db, self.owner, self.mid, True)
            db.execute(
                "INSERT INTO wb_minutes_draft(project,mid,owner,rev,input,body,manual) VALUES(?,?,?,1,?,?,1)",
                (meeting["project_id"], self.mid, self.owner["id"],
                 transcript_digest(self.wb, db, meeting), "当前正文仍为人工稿。"),
            )
            meeting["summary"].update(minutes_v2_requested=True, document_revision=1)
            self.wb._save(db, meeting)
        summary = self.wb.snapshot(self.owner, self.mid)["meeting"]["summary"]
        self.assertTrue(summary["legacy_revisions"])
        self.assertNotIn("legacy_revisions", self.wb.snapshot(self.member, self.mid)["meeting"]["summary"])
        history = self.wb.summary_revisions(self.owner, self.mid)
        self.assertTrue(history["history_only"])
        self.assertFalse(history["points"])
        self.assertEqual(1, len(history["revisions"]))
        self.assertEqual(409, self.client.put(url, headers=self.owner_headers,
                                              json={**edit, "expected_revision": 1}).status_code)
        self.assertEqual(200, self.client.delete(url, headers=self.owner_headers,
                                                 json={"expected_revision": 1}).status_code)
        self.assertNotIn("legacy_revisions", self.wb.snapshot(self.owner, self.mid)["meeting"]["summary"])
        self.assertIn("当前正文仍为人工稿", self.wb.meeting_file(self.owner, self.mid, "summary")["content"])

    def test_queued_old_upgrade_cannot_hide_an_active_legacy_edit(self):
        self.saved_revision()
        self.reopen_with_documents()
        with self.wb.store.transaction() as db:
            meeting = self.wb._meeting(db, self.owner, self.mid, True)
            summary = meeting["summary"]
            summary.update(minutes_v2_requested=True, minutes_mode="draft", regenerate=True)
            self.wb._queue_summary(db, meeting, summary["fingerprint"], self.owner["id"])
            self.wb._save(db, meeting)
        self.assertIsNone(self.wb.summary_work(self.agent))
        status = self.wb.snapshot(self.owner, self.mid)["meeting"]["summary"]
        self.assertFalse(status.get("minutes_v2_requested"))
        self.assertIn("人工核订的范围", self.wb.meeting_file(self.owner, self.mid, "summary")["content"])

    def test_legacy_manual_edit_during_first_generation_wins_before_publication(self):
        _, url, edit = self.saved_revision()
        self.assertEqual(200, self.client.delete(url, headers=self.owner_headers,
                                                json={"expected_revision": 1}).status_code)
        self.reopen_with_documents()
        self.wb.retry_summary(self.owner, self.mid, regenerate=True, v2=True, draft_only=True)
        work = self.wb.summary_work(self.agent)
        self.assertTrue(work["draft_only"])
        response = self.client.put(url, headers=self.owner_headers, json={**edit, "expected_revision": 2})
        self.assertEqual(200, response.status_code, response.json)
        with self.assertRaises(LiveError):
            self.wb.finish_summary(self.agent, work, {"draft": "不应写出"})
        status = self.wb.snapshot(self.owner, self.mid)["meeting"]["summary"]
        self.assertFalse(status.get("minutes_v2_requested"))
        self.assertNotIn("document_revision", status)
        saved = self.wb.meeting_file(self.owner, self.mid, "summary")
        self.assertIn("人工核订的范围", saved["content"])
        self.assertNotIn("不应写出", saved["content"])

    def saved_revision(self):
        self.wb.audio(self.agent, self.mid, self.event())
        self.wb.control(self.owner, self.mid, "end")
        work = self.wb.summary_work(self.agent)
        self.wb.finish_summary(self.agent, work, self.result(work))
        listing = self.wb.summary_revisions(self.owner, self.mid)
        point = listing["points"][0]
        url = f"/live/v2/meetings/{self.mid}/summary-revisions/{point['anchor']}"
        edit = {"expected_revision": 0, "summary_version": listing["summary_version"], "text": "人工核订的范围。"}
        self.assertEqual(self.client.put(url, headers=self.owner_headers, json=edit).status_code, 200)
        saved = self.wb.meeting_file(self.owner, self.mid, "summary")
        self.assertIn(edit["text"], saved["content"])
        return saved, url, edit

    def summary_snapshot(self):
        return self.wb.snapshot(self.owner, self.mid)["meeting"]["summary"]

    def test_corrections_never_replay_or_reactivate_an_old_source(self):
        saved, url, edit = self.saved_revision()
        files = set(Path(saved["path"]).parent.glob("03-*.md"))
        old_fingerprint = self.summary_snapshot()["fingerprint"]
        ref = self.summary_snapshot()["result"]["topics"][0]["source_refs"][0]
        self.wb.correct_transcript(self.owner, self.mid, ref["segment_id"], TranscriptCorrection(
            expected_revision=ref["revision"], text="材料已修订。"))
        self.wb.archive_meeting(self.mid)
        self.wb.recover()
        self.assertIsNone(self.wb.summary_work(self.agent))
        self.assertEqual(set(Path(saved["path"]).parent.glob("03-*.md")), files)
        self.assertEqual(self.wb.meeting_file(self.owner, self.mid, "summary"), saved)
        self.assertNotIn(edit["text"], str(self.wb.meeting_file(self.member, self.mid, "summary")))
        self.assertNotIn(edit["text"], str(self.learning_sources()))
        self.assertEqual(self.learning_sources()["summary_hints"], [])
        summary = self.summary_snapshot()
        self.assertTrue(summary["basis_stale"])
        self.assertEqual(summary["fingerprint"], old_fingerprint)
        self.assertNotEqual(summary["latest_fingerprint"], old_fingerprint)
        self.assertEqual(self.client.put(url, headers=self.owner_headers, json={
            **edit, "text": "旧窗口的修改。", "expected_revision": 1}).status_code, 409)
        with self.assertRaises(LiveError):
            self.wb.retry_summary(self.owner, self.mid)
        with self.assertRaises(LiveError):
            self.wb.retry_summary(self.member, self.mid, regenerate=True)
        self.wb.retry_summary(self.owner, self.mid, regenerate=True)
        work = self.wb.summary_work(self.agent)
        self.assertEqual(self.wb.meeting_file(self.owner, self.mid, "summary"), saved)
        self.wb.finish_summary(self.agent, work, result={**self.result(work), "overview": "新范围。"})
        current = self.wb.meeting_file(self.owner, self.mid, "summary")
        self.assertNotEqual(current["path"], saved["path"])
        self.assertEqual(Path(saved["path"]).read_text(), saved["content"])
        self.assertEqual(Path(current["path"]).read_text(), current["content"])
        self.assertNotIn(edit["text"], current["content"])
        self.assertFalse(self.summary_snapshot()["basis_stale"])
        self.assertIsNone(self.wb.summary_work(self.agent))

    def test_late_audio_and_superseded_lease_cannot_replace_visible_correction(self):
        saved, _, _ = self.saved_revision()
        self.wb.retry_summary(self.owner, self.mid, regenerate=True)
        old = self.wb.summary_work(self.agent)
        self.wb.audio(self.agent, self.mid, self.event(seq=2, revision=2, text="更正：本场尚未确认结论。"))
        self.assertIsNone(self.wb.summary_work(self.agent))
        self.wb.retry_summary(self.owner, self.mid, regenerate=True)
        new = self.wb.summary_work(self.agent)
        with self.assertRaises(LiveError):
            self.wb.finish_summary(self.agent, old, self.result(old))
        self.wb.finish_summary(self.agent, new, error="outcome_unknown")
        self.assertEqual(self.summary_snapshot()["state"], "outcome_unknown")
        self.assertFalse(self.summary_snapshot()["attempt"]["accepted"])
        self.assertEqual(self.wb.meeting_file(self.owner, self.mid, "summary"), saved)

    def test_failure_to_verify_file_and_interrupted_registration_keep_both_versions(self):
        saved, _, edit = self.saved_revision()
        path = Path(saved["path"])
        path.write_text("磁盘上的外部改稿。")
        self.wb.archive_meeting(self.mid)
        visible = self.wb.meeting_file(self.owner, self.mid, "summary")
        self.assertEqual(visible["state"], "external_edit")
        self.assertIn(edit["text"], visible["saved_content"])
        self.assertNotIn("磁盘上的外部改稿", str(self.learning_sources()))
        self.wb.retry_summary(self.owner, self.mid, regenerate=True)
        first = self.wb.summary_work(self.agent)
        with patch.object(self.wb.writer, "write", return_value="not-saved"):
            self.wb.finish_summary(self.agent, first, self.result(first))
        self.assertEqual(self.summary_snapshot()["state"], "failed")
        self.assertEqual(self.summary_snapshot()["attempt"]["file_state"], "save_failed")
        self.assertEqual(self.wb.meeting_file(self.owner, self.mid, "summary"), visible)
        self.wb.retry_summary(self.owner, self.mid, regenerate=True)
        second = self.wb.summary_work(self.agent)
        files = set(path.parent.glob("03-*.md"))
        self.wb.check_summary_work(self.agent, second, dispatch="unknown")
        with patch.object(self.wb, "_save", side_effect=RuntimeError("interrupted")), self.assertRaises(RuntimeError):
            self.wb.finish_summary(self.agent, second, self.result(second))
        self.assertEqual(len(set(path.parent.glob("03-*.md")) - files), 1)
        self.wb.recover()
        self.assertEqual(self.summary_snapshot()["attempt"]["dispatch"], "unknown")
        self.assertEqual(self.summary_snapshot()["attempt"]["file_state"], "unknown")
        self.assertEqual(self.summary_snapshot()["state"], "outcome_unknown")
        self.assertEqual(self.wb.meeting_file(self.owner, self.mid, "summary"), visible)
        self.assertEqual(path.read_text(), "磁盘上的外部改稿。")
        self.assertIsNone(self.wb.summary_work(self.agent))

    def test_owner_role_change_rejects_queued_or_inflight_regeneration(self):
        saved, _, _ = self.saved_revision()
        self.wb.retry_summary(self.owner, self.mid, regenerate=True)
        work = self.wb.summary_work(self.agent)
        with self.wb.store.transaction() as db:
            owner = self.wb.store._get(db, "member", self.owner["id"])
            self.wb.store._put(db, "member", owner["id"], {**owner, "role": "member"})
        with self.assertRaises(LiveError):
            self.wb.check_summary_work(self.agent, work)
        self.wb.finish_summary(self.agent, work, self.result(work))
        self.assertEqual(self.summary_snapshot()["state"], "permission_revoked")
        self.assertEqual(self.summary_snapshot()["attempt"]["dispatch"], "not_dispatched")
        self.assertEqual(Path(saved["path"]).read_text(), saved["content"])
        self.assertNotIn("人工核订", str(self.wb.meeting_file(self.owner, self.mid, "summary")))

    def test_output_directory_drift_never_commits_and_rollback_keeps_delivered_minutes(self):
        import os
        saved, _, _ = self.saved_revision()
        with patch.dict(os.environ, {"VERA_DISABLE_SUMMARY_REGENERATION": "1"}):
            with self.assertRaisesRegex(LiveError, "已暂停"):
                self.wb.retry_summary(self.owner, self.mid, regenerate=True)
            self.assertIsNone(self.wb.summary_work(self.agent))
        with patch.dict(os.environ, {"VERA_DISABLE_SUMMARY_DIAGNOSTICS": "1"}):
            before = self.wb.snapshot(self.owner, self.mid)["activity"]
            self.wb.retry_summary(self.owner, self.mid, regenerate=True)
            work = self.wb.summary_work(self.agent)
            with self.wb.store.transaction() as db:
                meeting = self.wb._meeting(db, self.owner, self.mid)
                meeting["directory"] += "-relocated"
                self.wb._save(db, meeting)
            with self.assertRaises(LiveError):
                self.wb.check_summary_work(self.agent, work)
            self.wb.finish_summary(self.agent, work, self.result(work))
            after = self.wb.snapshot(self.owner, self.mid)["activity"]
            self.assertFalse(any(ev["type"] == "summary.attempt" for ev in after if ev not in before))
            self.assertEqual(self.summary_snapshot()["state"], "permission_revoked")
            self.assertEqual(Path(saved["path"]).read_text(), saved["content"])

    def test_incomplete_summary_is_not_replaced_by_model_or_automatic_replay(self):
        saved, _, _ = self.saved_revision()
        with self.wb.store.transaction() as db:
            db.execute("DELETE FROM records WHERE kind='wb_meeting_summary' AND id=?", (self.mid,))
        self.wb.archive_meeting(self.mid)
        self.assertTrue(self.summary_snapshot()["incomplete"])
        with self.assertRaisesRegex(LiveError, "无法确认完整"):
            self.wb.meeting_file(self.owner, self.mid, "summary")
        with self.assertRaises(LiveError):
            self.wb.retry_summary(self.owner, self.mid, regenerate=True)
        self.assertIsNone(self.wb.summary_work(self.agent))
        self.assertEqual(Path(saved["path"]).read_text(), saved["content"])

    def test_minutes_link_only_single_distinct_term_edits(self):
        self.assertEqual(_term_change("对接“星云舱”。", "对接“星云仓”。"), ("星云舱", "星云仓"))
        for old, new in [("交付三台", "交付四台"), ("周三", "周四"), ("A12", "A13"), ("否决", "赞同"),
                         ("“拿到三台”", "“拿到四台”"), ("LumiraX 跟 LumiraX", "LuminaX 跟 LumiraX"),
                         ("禁用 LumiraX", "启用 LuminaX")]:
            self.assertIsNone(_term_change(old, new))

    def related_minutes(self, mid):
        self.wb.utterance(self.owner, mid, Utterance(segment_id="source-a", text="讨论 LumiraX 的适配方案。"))
        self.wb.utterance(self.owner, mid, Utterance(segment_id="source-b", text="另一家供应商也叫 LumiraX。"))
        self.wb.control(self.owner, mid, "end")
        work = self.wb.summary_work(self.agent)

        def point(text, index=0):
            return {"text": text, "source_refs": [{"segment_id": work["segments"][index]["id"], "revision": 1}]}

        self.wb.finish_summary(self.agent, work, result={
            "topics": [point("讨论 LumiraX 适配方案。")],
            "decisions": [point("采用 LumiraX。")],
            "actions": [point("跟踪 LumiraX 适配。"), point("联系 LumiraX。", 1),
                        point("比较 LumiraX 和 LumiraX。"), point("联系 LumiraX2。")],
        })
        listing = f"/live/v2/meetings/{mid}/summary-revisions"
        data = self.client.get(listing, headers=self.owner_headers).json
        url = listing + "/" + data["points"][0]["anchor"]
        change = {"expected_revision": 0, "summary_version": data["summary_version"], "text": "讨论 LuminaX 适配方案。"}
        return url, change

    def preview_minutes(self, url, change):
        preview = self.client.put(url, headers=self.owner_headers, json={**change, "preview_if_related": True})
        self.assertEqual(preview.status_code, 200, preview.json)
        self.assertEqual([item["after"] for item in preview.json["preview"]], ["采用 LuminaX。", "跟踪 LuminaX 适配。"])
        return [{k: item[k] for k in ("anchor", "expected_revision", "preview_id")} for item in preview.json["preview"]]

    def test_minutes_related_preview_and_confirm_only_selected_preserve_transcript(self):
        url, change = self.related_minutes(self.mid)
        transcript = self.wb.meeting_file(self.owner, self.mid, "transcript")
        with patch.object(self.wb, "publish_index", wraps=self.wb.publish_index) as index, \
             patch.object(self.wb.business_memory, "refresh_learning_sources",
                          wraps=self.wb.business_memory.refresh_learning_sources) as learn, \
             patch.object(rev_export, "publish_revision", wraps=rev_export.publish_revision) as publish:
            decision, action = self.preview_minutes(url, change)
            self.assertFalse(index.called or learn.called or publish.called)
            self.assertEqual(self.learning_sources()["manual_revisions"], [])
            confirmed = {**change, "related": [action]}
            saved = self.client.put(url, headers=self.owner_headers, json=confirmed)
            self.assertEqual(saved.status_code, 200, saved.json)
            self.assertNotIn("archive_pending", saved.json)
            self.assertEqual((publish.call_count, learn.call_count, index.call_count), (1, 1, 1))
            self.assertEqual(self.client.put(url, headers=self.owner_headers, json=confirmed).status_code, 409)
        self.assertEqual(self.wb.meeting_file(self.owner, self.mid, "transcript"), transcript)
        file = self.wb.meeting_file(self.owner, self.mid, "summary")
        self.assertEqual(Path(file["path"]).read_text(encoding="utf-8"), file["content"])
        self.assertIn("讨论 LuminaX 适配方案。", file["content"])
        self.assertIn("跟踪 LuminaX 适配。", file["content"])
        self.assertIn("采用 LumiraX。", file["content"])
        self.assertIn("联系 LumiraX。", file["content"])
        self.assertEqual(len(self.learning_sources()["manual_revisions"]), 2)
        self.assertEqual(self.client.delete(url.rsplit("/", 1)[0] + "/" + action["anchor"], headers=self.owner_headers,
                                            json={"expected_revision": 1}).status_code, 200)
        undone = self.wb.meeting_file(self.owner, self.mid, "summary")["content"]
        self.assertIn("跟踪 LumiraX 适配。", undone)
        self.assertIn("讨论 LuminaX 适配方案。", undone)

    def test_minutes_preview_bound_to_meeting_version_draft_and_every_anchor(self):
        url, change = self.related_minutes(self.mid)
        decision, action = self.preview_minutes(url, change)
        confirmed = {**change, "related": [decision, action]}
        member = {"Authorization": "Bearer fixture-member-1"}
        self.assertEqual(self.client.put(url, headers=member, json=confirmed).status_code, 403)
        self.assertEqual(self.client.put(url, headers=member, json={**change, "preview_if_related": True}).status_code, 403)
        other = self.wb.create(self.owner, NewMeeting(title="另一场同文同锚会议"))["id"]
        other_url, other_change = self.related_minutes(other)
        self.assertEqual(other_change, change)
        self.assertEqual(self.client.put(other_url, headers=self.owner_headers, json=confirmed).status_code, 409)
        self.assertEqual(self.wb.summary_revisions(self.owner, other)["revisions"], [])
        for override in ({"summary_version": "0" * 64}, {"text": "讨论 LumiroX 适配方案。"},
                         {"text": "否决 LuminaX 适配方案。"}, {"related": [decision, {**action, "expected_revision": 2}]}):
            self.assertEqual(self.client.put(url, headers=self.owner_headers, json={**confirmed, **override}).status_code, 409)
        self.assertEqual(self.learning_sources()["manual_revisions"], [])
        # A manual edit between preview and commit must veto the whole batch, including its first valid target.
        action_url = url.rsplit("/", 1)[0] + "/" + action["anchor"]
        manual = {**change, "text": "只在本栏沿用 LumiraX。"}
        self.assertEqual(self.client.put(action_url, headers=self.owner_headers, json=manual).status_code, 200)
        self.assertEqual(self.client.put(url, headers=self.owner_headers, json=confirmed).status_code, 409)
        fresh = self.client.put(url, headers=self.owner_headers, json={**change, "preview_if_related": True}).json
        self.assertEqual([item["anchor"] for item in fresh["preview"]], [decision["anchor"]])
        self.assertEqual([r["text"] for r in self.learning_sources()["manual_revisions"]], [manual["text"]])
        sid = self.learning_sources()["manual_revisions"][0]["source_refs"][0]["segment_id"]
        self.wb.correct_transcript(self.owner, self.mid, sid, TranscriptCorrection(
            expected_revision=1, text="这里其实是另一件事。"))
        self.assertEqual(self.client.put(url, headers=self.owner_headers, json={**change, "related": [decision]}).status_code, 409)

    def test_minutes_rejection_and_sentence_edits_remain_single(self):
        url, change = self.related_minutes(self.mid)
        self.preview_minutes(url, change)
        self.assertEqual(self.client.put(url, headers=self.owner_headers, json=change).status_code, 200)
        self.assertEqual(len(self.learning_sources()["manual_revisions"]), 1)
        other = self.wb.create(self.owner, NewMeeting(title="语义变化"))["id"]
        other_url, other_change = self.related_minutes(other)
        reply = self.client.put(other_url, headers=self.owner_headers, json={
            **other_change, "text": "否决 LuminaX 适配方案。", "preview_if_related": True})
        self.assertEqual(reply.json["revision"], 1)
        self.assertEqual(len(self.wb.summary_revisions(self.owner, other)["revisions"]), 1)

    def pending_local_revision(self):
        url, change = self.related_minutes(self.mid)
        original = self.wb.meeting_file(self.owner, self.mid, "summary")
        decisions = self.preview_minutes(url, change)
        with patch.object(self.wb, "_complete_revision_export", return_value=False):
            reply = self.client.put(url, headers=self.owner_headers, json={**change, "related": decisions})
        self.assertTrue(reply.json["archive_pending"])
        with self.wb.store.read_transaction() as db:
            receipt = rev_export.read_receipt(db, self.mid)
            meeting = self.wb.store._get(db, "wb_meeting", self.mid)
        self.assertNotIn("LuminaX", Path(original["path"]).read_text())
        return original, receipt, meeting

    def test_registered_local_revision_recovery_preserves_files_and_requires_no_model(self):
        original, receipt, m = self.pending_local_revision()
        writer = self.wb.writer_for(m)
        stage = writer.path(receipt["stage"])
        self.assertTrue(stage.name.startswith("."))
        self.assertEqual(stage.suffix, ".tmp")
        committed = self.wb.meeting_file(self.owner, self.mid, "summary")
        self.assertEqual(committed["state"], "unavailable")
        self.assertEqual(committed["saved_content"], stage.read_text())
        # A human-owned version, even with identical bytes, is not the registered inode.
        user_version = Path(original["path"]).with_name("03-会议纪要-v2.md")
        user_version.write_text(committed["saved_content"])
        self.assertFalse(user_version.samefile(stage))
        with patch.object(self.wb, "archive_meeting", side_effect=AssertionError("local retry only")), \
             patch.object(self.wb, "_notify_work", side_effect=AssertionError("no new model job")):
            self.wb.retry_archive(self.owner, self.mid)
        saved = self.wb.meeting_file(self.owner, self.mid, "summary")
        self.assertEqual(saved["state"], "saved")
        self.assertNotEqual(saved["path"], str(user_version))
        self.assertTrue(user_version.is_file())
        self.assertEqual(Path(saved["path"]).read_text(), committed["saved_content"])
        self.assertEqual(Path(original["path"]).read_text(), original["content"])
        self.assertFalse(stage.exists())
        self.assertIsNone(self.wb.summary_work(self.agent))

    def test_general_archive_retry_completes_all_pending_local_artifacts_without_generation(self):
        _, receipt, m = self.pending_local_revision()
        writer = self.wb.writer_for(m)
        writer.clean_temporaries(m["directory"], only=receipt["stage"])
        self.assertFalse(writer.path(receipt["stage"]).exists())
        with self.wb.store.transaction() as db:
            m = self.wb.store._get(db, "wb_meeting", self.mid)
            m["recordings"] = [{"id": "track-test", "source": "mic", "path": m["directory"] + "/track.caf",
                                "state": "saved", "archive_state": "failed"}]
            m["merged_audio"] = {"state": "failed"}
            m["transcript_archive_pending"] = True
            self.wb._save(db, m)
        with patch.object(self.wb, "_queue_summary", side_effect=AssertionError("no model generation")), \
             patch.object(self.wb.business_memory, "schedule", side_effect=AssertionError("no learning")), \
             patch.object(self.wb, "_notify_work") as notify:
            result = self.wb.retry_archive(self.owner, self.mid)
        notify.assert_called_once()
        self.assertEqual(result["recordings"][0]["archive_state"], "pending")
        self.assertEqual(result["merged_audio"]["state"], "pending")
        self.assertEqual(result["base_files"]["transcript"]["state"], "saved")
        self.assertFalse(result.get("transcript_archive_pending"))
        self.assertEqual(result["index_state"], "saved")
        self.assertIn("LuminaX", self.wb.meeting_file(self.owner, self.mid, "summary")["content"])
        with self.wb.store.read_transaction() as db:
            self.assertIsNone(rev_export.read_receipt(db, self.mid))

    def test_older_summary_without_base_file_record_preserves_original_during_revision(self):
        url, change = self.related_minutes(self.mid)
        original = self.wb.meeting_file(self.owner, self.mid, "summary")
        decisions = self.preview_minutes(url, change)
        with self.wb.store.transaction() as db:
            m = self.wb.store._get(db, "wb_meeting", self.mid)
            m.pop("base_files")
            self.wb._save(db, m)
        revised = self.client.put(url, headers=self.owner_headers, json={**change, "related": decisions})
        self.assertEqual(revised.status_code, 200, revised.json)
        saved = self.wb.meeting_file(self.owner, self.mid, "summary")
        self.assertNotEqual(saved["path"], original["path"])
        self.assertEqual(Path(original["path"]).read_text(), original["content"])
        self.assertIn("LuminaX", saved["content"])

    def test_registered_link_recover_is_idempotent_and_local(self):
        _, receipt, m = self.pending_local_revision()
        writer = self.wb.writer_for(m)
        published = rev_export.publish_revision(writer, m, receipt)
        self.assertTrue(writer.path(published).samefile(writer.path(receipt["stage"])))
        self.wb.recover()
        self.wb.recover()
        final = self.wb.meeting_file(self.owner, self.mid, "summary")
        self.assertEqual(Path(final["path"]), writer.path(published))
        self.assertFalse(writer.path(receipt["stage"]).exists())
        self.assertIsNone(self.wb.summary_work(self.agent))

    def test_unregistered_hidden_draft_is_never_published_and_managed_temp_is_reclaimed(self):
        url, change = self.related_minutes(self.mid)
        related = self.preview_minutes(url, change)
        original = self.wb.meeting_file(self.owner, self.mid, "summary")
        folder = Path(original["path"]).parent
        public_files = set(folder.glob("03-*.md"))
        # Ordinary local rejection of the changeset after staging: the SQLite
        # transaction never approved the revision or its publish receipt.
        with patch.object(self.wb.business_memory, "refresh_learning_sources", side_effect=LiveError("本地更改未批准", 409)):
            denied = self.client.put(url, headers=self.owner_headers, json={**change, "related": related})
        self.assertEqual(denied.status_code, 409)
        self.assertEqual(set(folder.glob("03-*.md")), public_files)
        self.assertEqual(self.learning_sources()["manual_revisions"], [])
        self.wb.recover()
        self.assertEqual(set(folder.glob("03-*.md")), public_files)
        self.assertFalse(list(folder.glob(rev_export.PREFIX + "*.tmp")))
        self.assertEqual(self.wb.meeting_file(self.owner, self.mid, "summary"), original)

    def test_related_minutes_surface_write_failure_and_recover(self):
        url, change = self.related_minutes(self.mid)
        related = self.preview_minutes(url, change)
        original = self.wb.meeting_file(self.owner, self.mid, "summary")
        write = self.wb.writer.write

        with patch.object(rev_export, "stage_revision", side_effect=OSError("disk full")):
            rejected = self.client.put(url, headers=self.owner_headers, json={**change, "related": related})
        self.assertEqual(rejected.status_code, 409, rejected.json)
        self.assertEqual(self.learning_sources()["manual_revisions"], [])
        self.assertEqual(self.wb.meeting_file(self.owner, self.mid, "summary"), original)

        def fail_index(path, content):
            if "/index-" in path:
                raise OSError("disk full")
            return write(path, content)

        with patch.object(self.wb.writer, "write", side_effect=fail_index):
            response = self.client.put(url, headers=self.owner_headers, json={**change, "related": related})
        self.assertEqual(response.status_code, 200, response.json)
        self.assertTrue(response.json["archive_pending"])
        self.assertEqual(len(self.learning_sources()["manual_revisions"]), 3)
        self.assertEqual(self.wb.snapshot(self.owner, self.mid)["meeting"]["index_state"], "save_failed")
        self.wb.retry_archive(self.owner, self.mid)
        saved = self.wb.meeting_file(self.owner, self.mid, "summary")
        self.assertEqual(Path(saved["path"]).read_text(encoding="utf-8").count("LuminaX"), 3)
        meeting = self.wb.snapshot(self.owner, self.mid)["meeting"]
        self.assertEqual(meeting["index_state"], "saved")
        index = self.wb.writer.path(meeting["index_path"]).read_text(encoding="utf-8")
        self.assertIn(quote(Path(saved["path"]).name), index)
        self.assertNotIn("save_failed", index)
