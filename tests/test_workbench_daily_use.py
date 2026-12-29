"""Regressions from the November 16 meeting; all content stays offline."""

import contextlib
import sqlite3
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

from live.model_budget import ModelBudget
from live.source_reader import Researcher
from live.store import LiveError
from live.workbench_contracts import (
    AudioEvent, Decisions, EditQuestion, MeetingPermissions, NewMeeting, NewQuestion,
    QuestionAction, TranscriptCorrection, Utterance,
)
from live.workbench_runtime import WorkbenchRuntime
from tests.workbench_search_fixture import create_app


class DailyUseTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        app = create_app(self.root / "state.sqlite3", {"TESTING": True,
            "WORKBENCH_ROOT": self.root / "meetings", "WORKBENCH_CAPABILITIES": {
                "model_enabled": True, "search_enabled": True, "debounce_seconds": 0}})
        self.wb = app.extensions["workbench"]
        seed = self.wb.store.seed(fixture=True)
        self.owner, self.member, _, self.agent = [self.wb.store.authenticate(m["token"]) for m in seed["members"]]
        self.mid = self.wb.create(self.owner, NewMeeting(title="日常使用离线验证"))["id"]

    def test_new_meeting_defaults_to_automatic_research_but_opt_out_is_atomic(self):
        meeting = self.wb.snapshot(self.owner, self.mid)["meeting"]
        self.assertEqual({k: meeting.get("permissions", {}).get(k) for k in ("model", "search", "auto_search")},
                         {"model": True, "search": True, "auto_search": True})
        local = self.wb.create(self.owner, NewMeeting(title="仅本机", permissions=MeetingPermissions()))
        self.assertFalse(local["permissions"]["model"])
        self.assertTrue(self.wb.blocked_reason(local))
        self.wb.capabilities.update(model_enabled=False, search_enabled=False)
        offline = self.wb.create(self.owner, NewMeeting(title="无服务"))
        self.assertFalse(offline["permissions"]["model"])
        with self.assertRaises(LiveError):
            self.wb.create(self.owner, NewMeeting(title="不能伪装已启用", permissions=MeetingPermissions(model=True)))

    def test_member_cannot_grant_external_processing_by_creating_a_meeting(self):
        meeting = self.wb.create(self.member, NewMeeting(title="成员新会议"))
        self.assertFalse(meeting["permissions"]["model"])
        with self.assertRaises(LiveError):
            self.wb.create(self.member, NewMeeting(title="成员授权", permissions=MeetingPermissions(model=True)))

    def test_explicit_web_request_requires_query_and_meeting_permission(self):
        q = self.wb.question(self.owner, self.mid, NewQuestion(title='解释采购成本', public_query='采购成本'))
        self.assertFalse(q.get('web_search_requested'))
        with self.assertRaises(LiveError):
            self.wb.question(self.owner, self.mid, NewQuestion(title=q['title'], web_search_requested=True))
        with self.assertRaises(LiveError):
            self.wb.action(self.owner, q['id'], QuestionAction(action='approve', expected_version=1,
                           public_query=' ', web_search_requested=True))
        approved = self.wb.action(self.owner, q['id'], QuestionAction(action='approve', expected_version=1,
                                  public_query='公开行业资料', web_search_requested=True))
        self.assertTrue(approved['web_search_requested'])
        self.wb.permissions(self.owner, self.mid, MeetingPermissions(model=True))
        m = self.wb.snapshot(self.owner, self.mid)['meeting']
        self.assertIn('尚未批准外部搜索', self.wb.blocked_reason(m, {**approved, 'evidence_need':'internal'}))
        self.assertIsNone(self.wb.claim(self.agent))
        self.wb.permissions(self.owner, self.mid, MeetingPermissions(model=True, search=True))
        self.assertTrue(self.wb.claim(self.agent)['question']['web_search_requested'])
        revised = self.wb.edit(self.owner, q['id'], EditQuestion(expected_version=1, title='给定条件计算'))
        self.assertFalse(revised.get('web_search_requested'))

    def test_existing_automatic_answer_cannot_satisfy_a_new_request_for_sources(self):
        title = '解释采购成本'
        old = self.wb.question(self.owner, self.mid, NewQuestion(title=title, public_query='公开资料'))
        request = NewQuestion(title=title, public_query='公开资料', web_search_requested=True)
        new = self.wb.question(self.owner, self.mid, request)
        self.assertNotEqual(old['id'], new['id'])
        self.assertTrue(new['web_search_requested'])
        self.assertEqual(self.wb.question(self.owner, self.mid, request)['id'], new['id'])

    def test_identified_candidate_starts_research_without_question_approval(self):
        self.wb.utterance(self.owner, self.mid, Utterance(text="上下文压缩以后为什么会忘记已有约束？"))
        work = self.wb.coordinator_work(self.agent)
        self.wb.commit_decisions(self.agent, work, Decisions.model_validate({"actions": [{
            "kind": "candidate", "title": "上下文压缩后约束遗忘的原因", "public_query": "context compaction instruction retention",
            "source_refs": [{"segment_id": work["segments"][-1]["id"], "revision": 1}]}]}))
        question = self.wb.snapshot(self.owner, self.mid)["questions"][0]
        self.assertEqual(question["state"], "queued")
        self.assertEqual(self.wb.claim(self.agent)["question"]["id"], question["id"])

    def test_existing_candidates_join_queue_when_meeting_allows_automatic_search(self):
        self.wb.permissions(self.owner, self.mid, MeetingPermissions(model=True, search=True))
        self.wb.utterance(self.owner, self.mid, Utterance(text="这个概念还需要了解。"))
        work = self.wb.coordinator_work(self.agent)
        self.wb.commit_decisions(self.agent, work, Decisions.model_validate({"actions": [{
            "kind": "candidate", "title": "已有候选", "source_refs": [
                {"segment_id": work["segments"][-1]["id"], "revision": 1}]}]}))
        question = self.wb.snapshot(self.owner, self.mid)["questions"][0]
        with self.wb.store.transaction() as db:
            question.update(public_query="agent context compaction", public_query_origin="model")
            self.wb.store._put(db, "wb_question", question["id"], question)
        self.wb.permissions(self.owner, self.mid, MeetingPermissions(model=True, search=True, auto_search=True))
        claimed = self.wb.claim(self.agent)
        self.assertIsNotNone(claimed)
        self.assertEqual(claimed["question"]["id"], question["id"])
        self.assertIsNone(self.wb.claim(self.agent))

    def test_retractions_do_not_occupy_reading_window_or_destroy_audit(self):
        for n in range(125):
            self.wb.utterance(self.owner, self.mid, Utterance(text=f"有效讨论 {n}", segment_id=f"kept-{n}"))
        for n in range(125):
            event = AudioEvent(meeting_id=self.mid, capture_epoch="e", stream_id="mic", seq=n + 1,
                type="transcript.retracted", source="microphone", occurred_at="2026-11-16T02:00:00Z",
                segment_id=f"withdrawn-{n}", revision=1, audio_start_ms=0, audio_end_ms=1000, text="")
            self.wb.audio(self.agent, self.mid, event)
        snapshot = self.wb.snapshot(self.owner, self.mid)
        self.assertEqual(len(snapshot["segments"]), 120)
        self.assertTrue(all(s["type"] == "transcript.final" for s in snapshot["segments"]))
        self.assertEqual(snapshot["segments"][0]["text"], "有效讨论 5")
        self.assertEqual(snapshot["segment_count"], 125)
        with self.wb.store.transaction() as db:
            self.assertEqual(len(self.wb._items(db, "wb_segment", self.mid)), 250)

    def test_more_audio_does_not_retry_a_failed_paid_operation(self):
        self.wb.permissions(self.owner, self.mid, MeetingPermissions(model=True, search=True))
        self.wb.utterance(self.owner, self.mid, Utterance(text="请调研当前工作流的定义"))
        work = self.wb.coordinator_work(self.agent)
        self.wb.coordinator_failed(self.agent, work, code="budget_exhausted")
        self.wb.utterance(self.owner, self.mid, Utterance(text="再看一下有哪些主流方案"))
        meeting = self.wb.snapshot(self.owner, self.mid)["meeting"]
        self.assertEqual(meeting["coordinator_state"], "failed")
        self.assertEqual(meeting["coordinator_error"], "budget_exhausted")
        self.assertEqual(meeting["coordinator_cursor"], 0)
        self.assertIsNone(self.wb.coordinator_work(self.agent))
        self.wb.control(self.owner, self.mid, "retry_coordinator")
        self.assertEqual(len(self.wb.coordinator_work(self.agent)["segments"]), 2)

    def test_typed_discussion_is_manual_in_live_history_search_and_source(self):
        cursor = self.wb.snapshot_delta(self.owner, self.mid)["delta_cursor"]
        note = Utterance(segment_id="typed", event_id="typed-add", text="补充清单 A-2")
        ack = self.wb.utterance(self.owner, self.mid, note)
        retry = self.wb.utterance(self.owner, self.mid, note)
        self.assertEqual(retry["id"], ack["id"])
        with self.assertRaisesRegex(LiveError, "相同事件 ID"):
            self.wb.utterance(self.owner, self.mid, note.model_copy(update={"text": "更改内容"}))

        delta = self.wb.snapshot_delta(self.owner, self.mid, cursor=cursor)
        self.assertTrue(delta["delta"])
        saved, = self.wb.snapshot(self.owner, self.mid)["segments"]
        sid = saved["segment_id"]
        history, = self.wb.earlier_segments(self.owner, self.mid, saved["event_seq"] + 1)["segments"]
        result, = self.wb.search_meeting(self.owner, self.mid, "补充清单")["segments"]
        detail = self.wb.transcript_source(self.owner, self.mid, sid)
        for channel, row in (("ack", ack["payload"]), ("retry", retry["payload"]),
                             ("delta", delta["segments_append"][0]), ("snapshot", saved),
                             ("history", history), ("search", result), ("source", detail)):
            with self.subTest(channel=channel):
                self.assertEqual(row.get("source"), "manual")
                self.assertEqual(row.get("text"), note.text)
        self.assertEqual(detail.get("received_at"), saved["received_at"])
        self.assertIsNone(detail["recording_id"])
        self.assertIn("手动补充", detail["audio_unavailable_reason"])

        self.wb.control(self.owner, self.mid, "end")
        corrected = self.wb.correct_transcript(
            self.owner, self.mid, sid, TranscriptCorrection(expected_revision=1, text="补充清单 B-3"))
        self.assertEqual(corrected["source"], "manual")
        self.assertEqual(corrected["revision"], 2)
        self.assertEqual(self.wb.search_meeting(self.owner, self.mid, "A-2")["segments"], [])
        hit, = self.wb.search_meeting(self.owner, self.mid, "B-3")["segments"]
        self.assertEqual(hit["source"], "manual")
        # Historical evidence and idempotency checks use the original audio envelope.
        with self.wb.store.read_transaction() as db:
            stored = self.wb.store._get(db, "wb_segment", self.mid + ":" + sid)
            sources = db.execute(
                "SELECT json_extract(data, '$.payload.source') FROM events "
                "WHERE meeting=? AND json_extract(data, '$.type')='transcript.final' ORDER BY seq",
                (self.mid,)).fetchall()
        self.assertEqual(stored["source"], "microphone")
        self.assertEqual([row[0] for row in sources], ["microphone", "microphone"])

    def test_audio_with_zero_duration_or_manual_epoch_keeps_its_source(self):
        for index, (epoch, source, end) in enumerate((
            ("live", "system", 0), ("manual", "microphone", 1500), ("manual", "microphone", 0),
        ), 1):
            self.wb.audio(self.agent, self.mid, AudioEvent(
                meeting_id=self.mid, capture_epoch=epoch, stream_id="voice", seq=index,
                type="transcript.final", source=source, occurred_at="2026-12-01T12:00:00Z",
                audio_start_ms=0, audio_end_ms=end, segment_id=str(index), revision=1,
                text=f"合成音频发言 {index}"))
        for page in (self.wb.snapshot(self.owner, self.mid),
                     self.wb.search_meeting(self.owner, self.mid, "合成音频")):
            self.assertCountEqual([s["source"] for s in page["segments"]],
                                  ["system", "microphone", "microphone"])

    def test_retraction_only_update_advances_without_a_model_call(self):
        self.wb.utterance(self.owner, self.mid, Utterance(text="普通讨论", segment_id="s"))
        initial = self.wb.coordinator_work(self.agent)
        self.wb.commit_decisions(self.agent, initial, Decisions(actions=[]))
        self.wb.audio(self.agent, self.mid, AudioEvent(meeting_id=self.mid, capture_epoch="manual",
            stream_id=self.owner["id"], seq=2, type="transcript.retracted", source="microphone",
            occurred_at="2026-11-16T02:00:00Z", segment_id="s", revision=2,
            audio_start_ms=0, audio_end_ms=0, text=""))
        work = self.wb.coordinator_work(self.agent)
        class NoPaidModel:
            def decisions(_, work):
                raise AssertionError("retractions must not cause paid semantic calls")
        runtime = WorkbenchRuntime(self.wb, NoPaidModel())
        self.addCleanup(runtime.close)
        runtime._coordinate(self.agent, work)
        meeting = self.wb.snapshot(self.owner, self.mid)["meeting"]
        self.assertEqual(meeting["coordinator_cursor"], meeting["semantic_seq"])
        self.assertIsNone(meeting.get("coordinator_error"))

    def test_corrected_evidence_reschedules_new_input_instead_of_replaying_stale_work(self):
        self.wb.utterance(self.owner, self.mid, Utterance(text="请调研工作流", segment_id="s"))
        work = self.wb.coordinator_work(self.agent)
        self.wb.utterance(self.owner, self.mid, Utterance(text="请调研工作流与智能体的区别", segment_id="s", revision=2))
        with self.assertRaises(LiveError):
            self.wb.commit_decisions(self.agent, work, Decisions.model_validate({"actions":[{"kind":"create_question",
                "title":"工作流定义", "source_refs":[{"segment_id":work["segments"][0]["id"],"revision":1}]}]}))
        self.wb.coordinator_failed(self.agent, work, code="context_invalid")
        revised = self.wb.coordinator_work(self.agent)
        self.assertIsNotNone(revised)
        self.assertEqual(revised["segments"][0]["revision"], 2)
        self.assertEqual(self.wb.snapshot(self.owner, self.mid)["questions"], [])

    def test_disabling_auto_search_fences_inflight_generated_queries(self):
        self.wb.utterance(self.owner, self.mid, Utterance(text="请调研工作流定义"))
        work = self.wb.coordinator_work(self.agent)
        self.wb.commit_decisions(self.agent, work, Decisions.model_validate({"actions": [{"kind": "create_question",
            "title": "工作流定义", "public_query": "工作流 定义", "source_refs": [
                {"segment_id": work["segments"][-1]["id"], "revision": 1}]}]}))
        old_work = self.wb.claim(self.agent)
        self.wb.permissions(self.owner, self.mid, MeetingPermissions(model=True, search=True, auto_search=False))
        snapshot = self.wb.snapshot(self.owner, self.mid)
        self.assertEqual(snapshot["questions"][0]["public_query"], "")
        self.assertEqual(snapshot["questions"][0]["state"], "paused")
        with self.assertRaises(LiveError):
            self.wb.stage(self.agent, old_work, "synthesizing")

    def test_automatic_public_query_reaches_markdown_without_per_question_approval(self):
        self.wb.utterance(self.owner, self.mid, Utterance(text="请调研一下现在主流的智能体框架，给出来源。"))
        work = self.wb.coordinator_work(self.agent)
        segment = work["segments"][-1]
        decisions = Decisions.model_validate({"actions": [{"kind": "create_question", "title": "主流智能体框架的参考资料",
            "public_query": "开源 智能体 框架 官方文档", "source_refs": [{"segment_id": segment["id"], "revision": 1}]}]})
        self.wb.commit_decisions(self.agent, work, decisions)
        claimed = self.wb.claim(self.agent)
        self.assertIsNotNone(claimed)
        queries = []
        quote = "这是合成的官方文档正文，仅用于验证资料查证与文件保存。"
        class Search:
            def search(_, query):
                queries.append(query)
                return [{"url": "https://fixture.invalid/frameworks", "content": quote * 8}]
        class Model:
            def answer(_, meeting, question, sources):
                return {"answer": "合成参考资料，等待参会者判断。", "claims": [{"text": "合成验证。",
                    "source_id": sources[0]["id"], "quote": quote}], "uncertainty": ["这是离线测试。"], "evidence_status": "supported"}
        result = Researcher(Search(), Model()).run(claimed["meeting"], claimed["question"], lambda value: None)
        self.wb.finish(self.agent, claimed, result)
        snapshot = self.wb.snapshot(self.owner, self.mid)
        self.assertEqual(queries, ["开源 智能体 框架 官方文档"])
        self.assertEqual(snapshot["questions"][0]["state"], "completed")
        document = snapshot["documents"][0]
        self.assertEqual(document["state"], "saved")
        self.assertIn("合成参考资料", self.wb.writer.path(document["path"]).read_text())

    def test_existing_manual_query_permission_is_not_silently_expanded(self):
        self.wb.permissions(self.owner, self.mid, MeetingPermissions(model=True, search=True))
        self.wb.utterance(self.owner, self.mid, Utterance(text="请调研工作流的定义"))
        work = self.wb.coordinator_work(self.agent)
        self.wb.commit_decisions(self.agent, work, Decisions.model_validate({"actions": [{"kind": "create_question",
            "title": "工作流的定义", "public_query": "工作流 定义", "source_refs": [
                {"segment_id": work["segments"][-1]["id"], "revision": 1}]}]}))
        self.assertIsNone(self.wb.claim(self.agent))
        question = self.wb.snapshot(self.owner, self.mid)["questions"][0]
        self.assertEqual(question["public_query"], "")
        self.assertIn("检索词", question["stage"])

    def test_unlimited_budget_preserves_old_usage_and_tracks_new_requests(self):
        path = self.root / "usage.sqlite3"
        limited = ModelBudget(path, limit=2)
        limited.reserve()
        limited.reserve()
        with self.assertRaises(RuntimeError):
            limited.reserve()
        daily = ModelBudget(path, limit="unlimited")
        with ThreadPoolExecutor(max_workers=6) as pool:
            ids = list(pool.map(lambda _: daily.reserve(), range(30)))
        self.assertEqual(len(set(ids)), 30)
        daily.record(ids[-1], {"total_tokens": 123})
        reopened = ModelBudget(path, limit="unlimited")
        self.assertEqual(reopened.reserve(), 33)
        with sqlite3.connect(path) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM requests").fetchone()[0], 33)
        with self.assertRaises(RuntimeError):
            ModelBudget(self.root / "zero.sqlite3", limit=0).reserve()

    def test_runtime_accepts_unlimited_workbench_limits_without_expanding_other_services(self):
        config = {"ZSJH_LIVE_MODEL_REQUEST_LIMIT": "6", "ZSJH_WB_MODEL_REQUEST_LIMIT": "unlimited",
            "ZSJH_WB_SEARCH_REQUEST_LIMIT": "unlimited", "ZSJH_LIVE_MODEL_API_KEY": "fixture-key",
            "ZSJH_LIVE_MODEL_USAGE_DB": str(self.root / "model.sqlite3"),
            "ZSJH_WB_SEARCH_USAGE_DB": str(self.root / "search.sqlite3")}
        with patch.dict("os.environ", config):
            runtime = WorkbenchRuntime.configured(self.wb)
            self.addCleanup(runtime.close)
            self.assertIsNone(runtime.model.budget.limit)
            self.assertIsNone(runtime.researcher.search.budget.limit)
            self.assertEqual(ModelBudget(self.root / "other-service.sqlite3").limit, 6)

    def test_meeting_defaults_persist_isolate_projects_handle_recipient_changes_and_gate_auto_summary(self):
        from live_api import create_app as create_live_app

        settings_path = self.root / "mode-providers.json"
        with patch.dict("os.environ", {
            "ZSJH_LIVE_MODEL_PROVIDER": "deepseek",
            "ZSJH_LIVE_MODEL_ENDPOINT": "https://api.deepseek.com",
            "ZSJH_LIVE_MODEL_NAME": "deepseek-flash",
            "ZSJH_LIVE_MODEL_API_KEY": "synthetic-mode-key-1",
            "ZSJH_WB_MODEL_APPROVED": "true",
            "ZSJH_WB_SEARCH_APPROVED": "true",
        }, clear=True):
            app = create_live_app(self.root / "mode-state.sqlite3", {
                "TESTING": True,
                "WORKBENCH_SETTINGS_PATH": settings_path,
                "WORKBENCH_ROOT": self.root / "mode-meetings",
            })
        store = app.extensions["live_store"]
        wb = app.extensions["workbench"]
        client = app.test_client()
        real_members = store.seed(fixture=True)["members"]
        owner_hdr = {"Authorization": "Bearer " + real_members[0]["token"]}
        member_hdr = {"Authorization": "Bearer " + real_members[1]["token"]}

        # Initial unconfigured state: never silently enables external sending; hidden from non-owners.
        home0 = client.get("/live/v2/home", headers=owner_hdr)
        self.assertEqual(home0.status_code, 200)
        etag0 = home0.headers.get("ETag")
        d0 = home0.get_json()["capabilities"]["meeting_defaults"]
        self.assertFalse(d0["configured"])
        self.assertFalse(d0["model"])
        self.assertNotIn("fingerprint", str(d0))
        member_home = client.get("/live/v2/home", headers=member_hdr).get_json()
        self.assertNotIn("meeting_defaults", member_home["capabilities"])
        self.assertEqual(client.put("/live/v2/settings/meeting-defaults", headers=member_hdr, json={}).status_code, 403)

        model_rid = home0.get_json()["capabilities"]["model_consent"]["recipient_id"]
        search_rid = home0.get_json()["capabilities"]["search_consent"]["recipient_id"]

        # Save meeting defaults (with auto_summary=False); ETag must advance (no 304 stale cache).
        saved = client.put("/live/v2/settings/meeting-defaults", headers=owner_hdr, json={
            "audio_source": "microphone",
            "model": True,
            "model_recipient": model_rid,
            "search": True,
            "search_recipient": search_rid,
            "auto_search": True,
            "auto_summary": False,
        })
        self.assertEqual(saved.status_code, 200, saved.get_json())
        self.assertTrue(saved.get_json()["meeting_defaults"]["configured"])
        self.assertFalse(saved.get_json()["meeting_defaults"]["auto_summary"])
        home1 = client.get("/live/v2/home", headers={**owner_hdr, "If-None-Match": etag0})
        self.assertEqual(home1.status_code, 200)
        self.assertTrue(home1.get_json()["capabilities"]["meeting_defaults"]["model"])

        # Multi-project isolation: synthetic project must not see real project's meeting_defaults.
        syn_members = store.seed(synthetic=True)["members"]
        syn_hdr = {"Authorization": "Bearer " + syn_members[0]["token"]}
        syn_home = client.get("/live/v2/home", headers=syn_hdr).get_json()
        self.assertFalse(syn_home["capabilities"]["meeting_defaults"]["configured"])
        self.assertEqual(client.post("/live/v2/meetings", headers=syn_hdr, json={
            "title": "合成会", "data_scope": "synthetic", "save_as_default": True,
        }).status_code, 400)

        # Renaming model on the same DeepSeek account keeps meeting_defaults active without nagging.
        settings_json = client.get("/live/v2/settings", headers=owner_hdr).get_json()
        draft = {
            "revision": settings_json["revision"],
            "keep_original_caf": False,
            "model": {**{k: v for k, v in settings_json["model"].items() if k != "api_key_configured"},
                      "name": "deepseek-chat", "api_key": None},
            "search": {k: v for k, v in settings_json["search"].items()
                       if k not in {"api_key_configured", "effective_key_configured"}},
        }
        draft["search"]["api_key"] = None
        upd = client.put("/live/v2/settings", headers=owner_hdr, json=draft)
        self.assertEqual(upd.status_code, 200, upd.get_json())
        d_renamed = upd.get_json()["meeting_defaults"]
        self.assertTrue(d_renamed["model"])
        self.assertFalse(d_renamed["model_recipient_changed"])
        new_model_rid = upd.get_json()["capabilities"]["model_consent"]["recipient_id"]
        self.assertNotEqual(new_model_rid, model_rid)
        self.assertEqual(d_renamed["model_recipient"], new_model_rid)

        # Create meeting with auto_summary=False: ending does not auto-queue summary, manual retry works.
        created = client.post("/live/v2/meetings", headers=owner_hdr, json={
            "title": "无自动纪要合成测试",
            "permissions": {
                "model": True,
                "model_recipient": new_model_rid,
                "search": False,
                "auto_search": False,
                "auto_summary": False,
            },
        })
        self.assertEqual(created.status_code, 201, created.get_json())
        mid = created.get_json()["id"]
        owner_principal = store.authenticate(real_members[0]["token"])
        wb.utterance(owner_principal, mid, Utterance(text="合成讨论不自动触发纪要。"))
        ended = wb.control(owner_principal, mid, "end")
        self.assertEqual(ended["summary"]["state"], "local_only")
        retried = wb.retry_summary(owner_principal, mid)
        self.assertEqual(retried["summary"]["state"], "pending")

        # One-click local-only meeting (save_as_default=False) does not overwrite saved meeting_defaults.
        local_m = client.post("/live/v2/meetings", headers=owner_hdr, json={
            "title": "单场仅本机",
            "save_as_default": False,
            "permissions": {"model": False, "search": False, "auto_search": False, "auto_summary": False},
        })
        self.assertEqual(local_m.status_code, 201)
        self.assertFalse(local_m.get_json()["permissions"]["model"])
        self.assertTrue(client.get("/live/v2/home", headers=owner_hdr).get_json()["capabilities"]["meeting_defaults"]["model"])

        # Switching model destination to a new gateway flags model_recipient_changed=True and degrades model=False.
        etag_before_switch = client.get("/live/v2/home", headers=owner_hdr).headers.get("ETag")
        s2 = client.get("/live/v2/settings", headers=owner_hdr).get_json()
        draft2 = {
            "revision": s2["revision"],
            "keep_original_caf": False,
            "model": {**{k: v for k, v in s2["model"].items() if k != "api_key_configured"},
                      "provider": "openai_compatible", "base_url": "https://gateway.example/v1",
                      "api_key": "other-gateway-synthetic-key"},
            "search": {**{k: v for k, v in s2["search"].items()
                          if k not in {"api_key_configured", "effective_key_configured"}},
                       "use_model_key": False, "api_key": None},
        }
        self.assertEqual(client.put("/live/v2/settings", headers=owner_hdr, json=draft2).status_code, 200)
        home_switched = client.get("/live/v2/home", headers={**owner_hdr, "If-None-Match": etag_before_switch})
        self.assertEqual(home_switched.status_code, 200)
        d_switched = home_switched.get_json()["capabilities"]["meeting_defaults"]
        self.assertFalse(d_switched["model"])
        self.assertTrue(d_switched["model_recipient_changed"])

        # Concurrent invalidation during _load_saved_meeting_mode must not repopulate _meeting_mode_cache with stale data.
        wb.meeting_ask.invalidate_meeting_mode_cache()
        orig_read_tx = store.read_transaction

        @contextlib.contextmanager
        def _invalidating_read_tx():
            with orig_read_tx() as db:
                yield db
            wb.meeting_ask.invalidate_meeting_mode_cache()

        with patch.object(store, "read_transaction", side_effect=_invalidating_read_tx):
            wb.meeting_ask._load_saved_meeting_mode(owner_principal["project_id"])
        self.assertNotIn(owner_principal["project_id"], wb.meeting_ask._meeting_mode_cache)


if __name__ == "__main__":
    unittest.main()
