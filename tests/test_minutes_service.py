import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from live.minutes_pipeline import generate, ScanPage
from live.minutes_service import page_callbacks
from live.minutes_pipeline import IncompleteSlice
from live.output_validation import OutputValidationError
from live.provider_settings import ModelService
from live.workbench_runtime import TextModel, WorkbenchRuntime
from live.store import LiveError
from live.workbench_contracts import NewMeeting, Utterance
from tests.workbench_search_fixture import create_app


class MinutesServiceTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.app = create_app(
            self.root / "state.sqlite3",
            {
                "TESTING": True,
                "WORKBENCH_ROOT": self.root / "meetings",
                "WORKBENCH_CAPABILITIES": {
                    "model_enabled": True,
                    "search_enabled": False,
                    "minutes_v2": True,
                },
            },
        )
        self.wb = self.app.extensions["workbench"]
        self.addCleanup(self.wb.store.close)
        seed = self.wb.store.seed(fixture=True)
        self.owner, self.member, _, self.agent = [
            self.wb.store.authenticate(m["token"]) for m in seed["members"]
        ]
        self.mid = self.wb.create(
            self.owner, NewMeeting(title="合成", data_scope="synthetic")
        )["id"]
        self.wb.utterance(
            self.owner,
            self.mid,
            Utterance(text="你牵头，下周交方案。", segment_id="s1"),
        )
        self.wb.control(self.owner, self.mid, "end")
        self.client = self.app.test_client()
        self.base = "/live/v2/meetings/" + self.mid
        self.h = {"Authorization": "Bearer fixture-owner-0"}
        self.mh = {"Authorization": "Bearer fixture-member-1"}

    def build(self):
        work = self.wb.summary_work(self.agent)
        self.assertIsNotNone(work)
        self.assertTrue(work.get("minutes_v2_requested"))

        def model(system, data, contract, validate, **kw):
            src = {"span": 1, "quote": "你牵头，下周交方案。"}
            if contract is ScanPage:
                return validate(
                    contract.model_validate(
                        {
                            "coverage": [1],
                            "claims": [
                                {
                                    "kind": "action",
                                    "text": "下周交方案",
                                    "state": "assigned",
                                    "topic": "方案",
                                    "refs": [src],
                                    "fields": [
                                        {
                                            "field": "deliverable",
                                            "value": "交方案",
                                            "refs": [src],
                                        },
                                        {
                                            "field": "due",
                                            "value": "下周",
                                            "refs": [src],
                                        },
                                    ],
                                }
                            ],
                        }
                    )
                )
            return validate(
                contract.model_validate(
                    {
                        "verdicts": [
                            {
                                "candidate": 1,
                                "disposition": "retain",
                                "supported_text": "交方案",
                                "supported_fields": ["deliverable", "due"],
                                "verified_state": "assigned",
                                "evidence": [src],
                                "emphasis": True,
                            }
                        ]
                    }
                )
            )

        result = generate(model, work)
        self.wb.finish_summary(self.agent, work, result)
        return work

    def get(self, path):
        resp = self.client.get(self.base + path, headers=self.h)
        self.assertEqual(resp.status_code, 200, resp.data)
        return resp.json

    def test_first_reading_survives_verification_failure_and_concurrent_manual_edit(self):
        work = self.wb.summary_work(self.agent)
        model = TextModel(None, ModelService())
        runtime = WorkbenchRuntime(self.wb, model=model)
        self.addCleanup(runtime.close)
        body = "## 会议结论\n- 下周提交方案。"
        with patch.object(model, "call", return_value={"markdown": body}) as send:
            runtime._summarize(self.agent, work)
        self.assertEqual(1, send.call_count)
        page = self.get("/minutes")
        self.assertEqual(body, page["draft"]["markdown"])
        self.assertFalse(page["complete"])
        self.assertNotIn("draft", self.client.get(self.base+"/minutes", headers=self.mh).json)
        self.assertIn("下周提交方案", self.wb.meeting_file(self.owner, self.mid, "summary")["content"])
        self.wb.retry_summary(self.owner, self.mid, regenerate=True, v2=True)
        verify = self.wb.summary_work(self.agent)
        self.assertFalse(verify["draft_only"])
        edit = {"revision": page["draft"]["revision"], "markdown": "人工修订，时间待定。"}
        url = self.base + "/minutes/draft"
        self.assertEqual(200, self.client.put(url, headers=self.h, json=edit).status_code)
        self.assertEqual(409, self.client.put(url, headers=self.h, json=edit).status_code)
        with patch.object(model, "summarize", side_effect=IncompleteSlice("extract", [1])):
            runtime._summarize(self.agent, verify)
        failed = self.get("/minutes")
        self.assertEqual(edit["markdown"], failed["draft"]["markdown"])
        self.assertEqual("minutes_incomplete_slice", failed["generation_issue"]["code"])
        self.assertEqual(202, self.client.post(self.base+"/minutes/runs", headers=self.h,
                                             json={"mode": "draft"}).status_code)
        with patch.object(model, "call", return_value={"markdown": "新生成的合成建议。"}):
            runtime._summarize(self.agent, self.wb.summary_work(self.agent))
        after = self.get("/minutes")["draft"]
        self.assertEqual(edit["markdown"], after["markdown"])
        self.assertEqual("新生成的合成建议。", after["suggestion"])
        self.wb.delete_meeting(self.owner, self.mid, self.mid)
        with self.wb.store.read_transaction(fenced=True) as db:
            self.assertFalse(db.execute("SELECT 1 FROM wb_minutes_draft").fetchone())

    def test_stale_manual_version_can_adopt_an_edited_current_suggestion_only(self):
        work = self.wb.summary_work(self.agent)
        self.wb.finish_summary(self.agent, work, {"draft": "上一稿"})
        url = self.base + "/minutes/draft"
        def save(revision, markdown="人工改写", **kw):
            return self.client.put(url, headers=self.h, json={"revision": revision, "markdown": markdown, **kw})
        self.assertEqual(200, save(1).status_code)
        with self.wb.store.transaction() as db:
            db.execute(
                "UPDATE wb_minutes_draft SET input='older', suggestion='陈旧建议', suggestion_input='older' WHERE mid=?",
                (self.mid,),
            )
        # Claiming from_suggestion when no current suggestion exists still fails closed (409),
        # while direct manual editing of a stale draft succeeds, archives cleanly, and purges the obsolete suggestion.
        self.assertEqual(409, save(2, from_suggestion=True).status_code)
        stale_saved = save(2, markdown="转写更新后继续人工改写", archive=True)
        self.assertEqual(200, stale_saved.status_code, stale_saved.json)
        self.assertEqual("saved", stale_saved.json["file_state"])
        self.assertIn("转写更新后继续人工改写", self.get("/files/summary")["content"])
        with self.wb.store.read_transaction(fenced=True) as db:
            sug_row = db.execute("SELECT suggestion, suggestion_input FROM wb_minutes_draft WHERE mid=?", (self.mid,)).fetchone()
            self.assertEqual((None, None), tuple(sug_row))
        self.wb.retry_summary(self.owner, self.mid, regenerate=True, v2=True, draft_only=True)
        job = self.wb.summary_work(self.agent)
        self.wb.finish_summary(self.agent, job, {"draft": "按新转写整理"})
        self.assertEqual(409, save(3, from_suggestion=True).status_code)
        # Editing own manual draft without adopting suggestion preserves the current suggestion.
        self.assertEqual(200, save(4, markdown="保留新稿同时微调本人正文").status_code)
        kept = self.get("/minutes")
        self.assertTrue(kept["editable"])
        self.assertEqual("按新转写整理", kept["draft"]["suggestion"])
        self.assertEqual(200, save(5, markdown="采纳并微调新稿", from_suggestion=True).status_code)
        latest = self.get("/minutes")["draft"]
        self.assertFalse(latest["stale"])
        self.assertIsNone(latest["suggestion"])

    def test_review_does_not_replace_an_older_document_or_remove_its_warning(self):
        self.wb.finish_summary(self.agent, self.wb.summary_work(self.agent), {"draft": "过时正文"})
        self.wb.retry_summary(self.owner, self.mid, regenerate=True, v2=True)
        self.build()
        for manual in (0, 1):
            with self.wb.store.transaction() as db:
                db.execute("UPDATE wb_minutes_draft SET input='older', manual=? WHERE mid=?", (manual, self.mid))
            local = self.wb.meeting_file(self.owner, self.mid, "summary")
            remote = self.get("/files/summary")
            self.assertEqual(local["content"], remote["content"])
            self.assertIn("过时正文", local["content"])
            self.assertTrue(local["basis_stale"])
            self.assertIn("转写已更新", local["content"])
            self.assertTrue(self.get("/minutes")["draft"]["stale"])

    def test_one_document_in_files_and_local_archive_review_cannot_publish_a_second(self):
        work = self.wb.summary_work(self.agent)
        self.wb.finish_summary(self.agent, work, {"draft": "## 后续工作\n- 周五交方案。"})
        first = self.get("/files/summary")
        self.assertEqual("saved", first["state"])
        path = Path(first["path"])
        self.assertEqual(first["content"], path.read_text())
        self.assertIn("周五交方案", first["content"])
        path.write_text("用户独立维护的原件")
        changed = self.get("/files/summary")
        self.assertEqual("external_edit", changed["state"])
        self.assertIn("周五交方案", changed["content"])
        self.assertNotIn("用户独立维护", changed["content"])
        edited = {"revision": 1, "markdown": "## 后续工作\n- 改到下周一交方案。", "archive": True}
        response = self.client.put(self.base + "/minutes/draft", headers=self.h, json=edited)
        self.assertEqual(200, response.status_code, response.json)
        self.assertEqual("saved", response.json["file_state"])
        self.wb.retry_summary(self.owner, self.mid, regenerate=True, v2=True)
        self.build()
        page = self.get("/minutes")
        self.assertTrue(page["complete"])
        self.assertEqual(edited["markdown"], page["draft"]["markdown"])
        second = self.get("/files/summary")
        self.assertNotEqual(first["path"], second["path"])
        self.assertEqual(second["content"], Path(second["path"]).read_text())
        self.assertIn("下周一交方案", second["content"])
        self.assertNotIn("周五交方案", second["content"])
        self.assertEqual("用户独立维护的原件", path.read_text())
        self.assertFalse(list(path.parent.glob("03-会议纪要-阅读版*.md")))
        with self.wb.store.read_transaction() as db:
            m = self.wb._meeting(db, self.owner, self.mid)
        from urllib.parse import unquote
        index = self.wb.writer_for(m).path(m["index_path"]).read_text()
        self.assertIn(Path(second["path"]).name, unquote(index))
        self.assertNotIn("03-会议纪要-状态", unquote(index))
        member_file = self.client.get(self.base + "/files/summary", headers=self.mh)
        self.assertNotIn("下周一", member_file.get_data(as_text=True))
        self.assertNotIn("下周一", str(member_file.json))
        self.assertNotIn("draft", self.client.get(self.base + "/minutes", headers=self.mh).json)

    def test_draft_only_disabled_keeps_owner_read_only_and_rejects_legacy_dispatch(self):
        self.wb.finish_summary(self.agent, self.wb.summary_work(self.agent), {"draft": "手改前"})
        self.wb.capabilities["minutes_v2"] = False
        page = self.get("/minutes")
        self.assertTrue(page["read_only"])
        self.assertEqual("手改前", page["draft"]["markdown"])
        self.assertNotIn("draft", self.client.get(self.base+"/minutes", headers=self.mh).json)
        self.assertEqual(404, self.client.put(self.base+"/minutes/draft", headers=self.h,
                                             json={"revision": 1, "markdown": "越权"}).status_code)
        with self.assertRaises(LiveError):
            self.wb.retry_summary(self.owner, self.mid, regenerate=True)

    def test_document_commit_precedes_public_file_and_takes_over_without_reading_html(self):
        work = self.wb.summary_work(self.agent)
        with self.wb.store.transaction() as db:
            m = self.wb._meeting(db, self.owner, self.mid)
            m.pop("transcript_reading", None)
            self.wb._save(db, m)
        self.wb.finish_summary(self.agent, work, {"draft": "第一版已定稿"})
        with patch.object(self.wb, "_save", side_effect=OSError("synthetic write failure")):
            failed = self.client.put(self.base + "/minutes/draft", headers=self.h,
                                     json={"revision": 1, "markdown": "不应发布这版", "archive": True})
            self.assertGreaterEqual(failed.status_code, 400)
        local = self.get("/files/summary")
        self.assertEqual("saved", local["state"])
        path = Path(local["path"])
        self.assertEqual([path], list(path.parent.glob("03-会议纪要-正文*.md")))
        self.assertNotIn("不应发布", local["content"])
        with self.wb.store.read_transaction() as db:
            m = self.wb._meeting(db, self.owner, self.mid)
        from urllib.parse import unquote
        self.assertIn(path.name, unquote(self.wb.writer_for(m).path(m["index_path"]).read_text()))
        response = self.client.get(self.base + "/files/summary", headers=self.h,
                                   environ_overrides={"REMOTE_ADDR": "192.0.2.2"})
        self.assertEqual(403, response.status_code)
        self.assertNotIn("第一版", str(response.json))

    def test_local_document_retry_keeps_current_text_and_never_dispatches_a_generation(self):
        work = self.wb.summary_work(self.agent)
        with patch("live.minutes_document._publish_no_clobber", side_effect=OSError("synthetic offline")):
            self.wb.finish_summary(self.agent, work, {"draft": "本机保存成功的正文"})
            self.assertEqual("save_failed", self.get("/files/summary")["state"])
            response = self.client.post(self.base + "/files/retry", json={}, headers=self.h)
            self.assertEqual(409, response.status_code, response.json)
            self.assertIn("本机保存成功", self.get("/files/summary")["content"])
        response = self.client.post(self.base + "/files/retry", json={}, headers=self.h)
        self.assertEqual(200, response.status_code, response.json)
        saved = self.get("/files/summary")
        self.assertEqual("saved", saved["state"])
        self.assertEqual(saved["content"], Path(saved["path"]).read_text())
        self.assertIsNone(self.wb.summary_work(self.agent))
        self.assertEqual(1, self.get("/minutes")["draft"]["revision"])

    def test_passive_archive_on_a_legacy_draft_never_requeues_a_paid_request(self):
        self.wb.finish_summary(self.agent, self.wb.summary_work(self.agent), {"draft": "只有这一版"})
        # Older installs did not copy the owner draft revision into the summary slot.
        with self.wb.store.transaction() as db:
            meeting = self.wb._meeting(db, self.owner, self.mid, True)
            meeting["summary"] = {"state": "local_only"}
            self.wb._save(db, meeting)
        self.wb.archive_meeting(self.mid)
        self.assertIsNone(self.wb.summary_work(self.agent))
        visible = self.wb.snapshot(self.owner, self.mid)["meeting"]["summary"]
        self.assertEqual(1, visible["document_revision"])
        self.assertNotIn("document_revision", self.wb.snapshot(self.member, self.mid)["meeting"]["summary"])
        self.assertEqual("只有这一版", self.get("/minutes")["draft"]["markdown"])

    def test_summary_feedback_needs_a_real_owner_document_and_never_collects_text(self):
        feedback = {"surface": "summary", "key": "detail", "value": "concise"}
        url = self.base + "/memory-feedback"
        self.assertEqual(409, self.client.post(url, headers=self.h, json=feedback).status_code)
        self.wb.finish_summary(self.agent, self.wb.summary_work(self.agent), {"draft": "本机才有的正文"})
        response = self.client.post(url, headers=self.h, json=feedback)
        self.assertEqual(200, response.status_code, response.json)
        self.assertNotIn("本机才有的正文", str(response.json))
        self.assertEqual(403, self.client.post(url, headers=self.mh, json=feedback).status_code)
        with self.wb.store.read_transaction() as db:
            preferences = self.wb.memory_preferences._read(db, self.owner["project_id"])
        self.assertNotIn("本机才有的正文", str(preferences))

    def test_local_only_legacy_edit_and_suggestion_do_not_publish_private_text(self):
        work = self.wb.summary_work(self.agent)
        self.wb.finish_summary(self.agent, work, {"draft": "本场安排"})
        url = self.base + "/minutes/draft"
        edit = {"revision": 1, "markdown": "仅本人可见的手改"}
        self.assertEqual(200, self.client.put(url, headers=self.h, json=edit).status_code)
        self.wb.retry_summary(self.owner, self.mid, regenerate=True, v2=True, draft_only=True)
        self.assertIsNone(self.wb.finish_summary(self.agent, self.wb.summary_work(self.agent), {"draft": "新建议"}))
        self.assertEqual("仅本人可见的手改", self.get("/minutes")["draft"]["markdown"])
        for path in (self.root / "meetings").rglob("*.md"):
            self.assertNotIn("仅本人可见的手改", path.read_text())
            self.assertNotIn("新建议", path.read_text())
        self.assertEqual(409, self.client.put(url, headers=self.h,
                                             json={"revision": 2, "dismiss_suggestion": True}).status_code)
        self.assertEqual(200, self.client.put(url, headers=self.h,
                                             json={"revision": 3, "dismiss_suggestion": True}).status_code)
        self.assertIsNone(self.get("/minutes")["draft"]["suggestion"])
        self.assertIn("仅本人可见的手改", self.get("/files/summary")["content"])

    def test_stop_leaves_non_utf8_status_file_intact(self):
        work = self.wb.summary_work(self.agent)
        meeting = work["meeting"]
        original = self.wb.writer_for(meeting).path(meeting["base_files"]["summary"]["path"])
        original.write_bytes(b"\xff\xfe")
        response = self.client.post(self.base + "/minutes/runs/cancel", headers=self.h,
                                    json={"generation": meeting["summary"]["generation"]})
        self.assertEqual({"state": "cancelled"}, response.json)
        self.assertEqual(b"\xff\xfe", original.read_bytes())
        with self.assertRaises(LiveError):
            self.wb.check_summary_work(self.agent, work, dispatch="unknown")

    def test_stop_only_own_current_minutes_run_and_keep_previous_edition(self):
        self.build()
        previous = self.get("/minutes?section=actions")
        path = self.base + "/minutes/runs"
        self.assertEqual(202, self.client.post(path, headers=self.h, json={}).status_code)
        generation = self.get("/minutes")["progress"]["generation"]
        work = self.wb.summary_work(self.agent)
        self.wb.check_summary_work(self.agent, work, dispatch="unknown", request_phase="audit")
        live = self.get("/minutes")["progress"]
        self.assertEqual((generation, "audit", 1), (live["generation"], live["phase"], live["requests"]))
        self.assertNotIn("progress", self.client.get(self.base + "/minutes", headers=self.mh).json)
        stop = path + "/cancel"
        body = {"generation": generation}
        self.assertEqual(403, self.client.post(stop, headers=self.mh, json=body).status_code)
        self.assertEqual(400, self.client.post(stop, headers=self.h, json={"generation": True}).status_code)
        self.assertEqual(200, self.client.post(stop, headers=self.h, json=body).status_code)
        after = self.get("/minutes?section=actions")
        self.assertNotIn("progress", after)
        self.assertEqual(after["state"], "outcome_unknown")
        self.assertEqual(previous["items"], after["items"])
        with self.assertRaises(LiveError):
            self.wb.check_summary_work(self.agent, work, dispatch="unknown")
        with self.assertRaises(LiveError):
            self.wb.finish_summary(self.agent, work, {"minutes_v2": True, "facts": []})
        self.assertEqual(409, self.client.post(path, headers=self.h, json={}).status_code)
        self.assertEqual(202, self.client.post(path, headers=self.h, json={"confirm_resend": True}).status_code)
        self.assertEqual(409, self.client.post(stop, headers=self.h, json=body).status_code)
        body["generation"] = self.get("/minutes")["progress"]["generation"]
        self.assertEqual(200, self.client.post(stop, headers=self.h, json=body).status_code)
        self.assertEqual("cancelled", self.get("/minutes")["state"])
        self.assertIsNone(self.wb.summary_work(self.agent))

    def test_incomplete_group_preserves_last_draft_and_publishes_only_bounded_diagnostics(self):
        self.build()
        old = self.get("/minutes?section=actions")
        self.wb.retry_summary(self.owner, self.mid, regenerate=True, v2=True)
        work = self.wb.summary_work(self.agent)
        model = TextModel(None, ModelService())
        runtime = WorkbenchRuntime(self.wb, model=model)
        self.addCleanup(runtime.close)
        cause = OutputValidationError([{"field": "private-model-field", "code": "quote_mismatch"}],
                                      corrections=1, response={"raw": "private-model-response"})
        error = IncompleteSlice("extract", [1], group_ix=2, cause=cause)
        error.args = ("private-model-response",)
        with patch.object(model, "summarize", side_effect=error):
            runtime._summarize(self.agent, work)
        after = self.get("/minutes?section=actions")
        self.assertEqual(old["items"], after["items"])
        self.assertEqual(old["revision"], after["revision"])
        issue = after["generation_issue"]
        self.assertEqual(issue["code"], "minutes_incomplete_slice")
        self.assertEqual((issue["phase"], issue["first_span"], issue["last_span"]), ("extract", 1, 1))
        self.assertEqual((issue["group_ix"], issue["error_code"], issue["correction_attempts"]),
                         (2, "quote_mismatch", 1))
        self.assertIn("人员", issue["message"])
        self.assertIn("引文", issue["message"])
        self.assertNotIn("private-model", str(issue))
        with self.wb.store.read_transaction() as db:
            summary = self.wb.store._get(db, "wb_meeting", self.mid)["summary"]
        self.assertNotIn("private-model", str(summary["error_details"]))

    def test_slice_correction_excludes_prior_response_and_preflight_does_not_split(self):
        work = self.wb.summary_work(self.agent)
        work["draft_only"] = False
        model = TextModel(None, ModelService())
        self.addCleanup(model.close)
        prompts = []
        def reply(_system, payload, **kwargs):
            prompts.append(payload)
            return ({"unexpected": "private-model-response"} if len(prompts) == 1
                    else {"coverage": [1], "claims": []})
        with patch.object(model, "call", side_effect=reply):
            model.summarize(work)
        self.assertEqual(len(prompts), 3)
        self.assertIn("validation_feedback", prompts[1])
        self.assertIn("correction_instruction", prompts[1])
        self.assertNotIn("private-model-response", str(prompts[1]))
        with patch.object(model, "call", side_effect=ValueError("private-local-preflight")) as send:
            with self.assertRaises(LiveError):
                model.summarize(work)
        self.assertEqual(send.call_count, 1)

    def test_automatic_completion_readers_private_notes_and_revision(self):
        self.build()
        obj = self.get("/minutes?section=actions")
        self.assertTrue(obj["complete"])
        self.assertEqual(1, obj["total"])
        self.assertEqual(obj["items"][0]["text"], "交方案")
        fid = obj["items"][0]["id"]
        result = self.client.put(
            self.base + "/personal-notes/n1",
            headers=self.h,
            json={"text": "仅本人手记", "expected_revision": 0},
        )
        self.assertEqual(result.status_code, 200, result.data)
        self.assertEqual(
            self.client.put(
                self.base + "/personal-notes/n1",
                headers=self.h,
                json={"text": "覆盖", "expected_revision": 0},
            ).status_code,
            409,
        )
        self.assertEqual(self.get("/personal-notes")["notes"][0]["text"], "仅本人手记")
        self.assertEqual(
            self.client.get(self.base + "/personal-notes", headers=self.mh).status_code,
            403,
        )
        self.assertEqual(
            self.client.get(self.base + "/personal-brief", headers=self.mh).status_code,
            403,
        )
        edit = {
            "action": "confirm",
            "key": "one",
            "expected_revision": obj["revision"],
            "fact_id": fid,
            "field": "lead",
            "value": "本人",
        }
        for _ in range(2):
            r = self.client.post(
                self.base + "/minutes/events", json=edit, headers=self.h
            )
            self.assertEqual(r.status_code, 200, r.data)
        self.assertEqual(self.get("/minutes?section=actions&filter=mine")["total"], 1)
        brief = self.get("/personal-brief")
        self.assertTrue(brief["sections"]["actions"])
        self.assertNotIn("仅本人手记", str(brief))
        self.assertEqual(
            self.client.post(
                self.base + "/minutes/events",
                json={**edit, "key": "two"},
                headers=self.h,
            ).status_code,
            409,
        )
        self.assertEqual(
            self.client.post(
                self.base + "/minutes/events",
                headers=self.h,
                json={
                    "action": "undo",
                    "key": "undo",
                    "expected_revision": brief["revision"],
                    "target_event": "one",
                },
            ).status_code,
            200,
        )
        self.assertEqual(self.get("/minutes?section=actions&filter=mine")["total"], 0)
        doc = self.wb.meeting_file(self.owner, self.mid, "summary")
        self.assertIn("全部工作", doc["content"])
        self.assertIn("负责人待确认", doc["content"])
        self.assertNotIn("仅本人手记", doc["content"])
        self.assertTrue(self.get("/personal-notes")["notes"][0]["text"])

    def test_restart_and_deletion_leave_no_materials(self):
        self.build()
        path = self.root / "state.sqlite3"
        app = create_app(
            path,
            {
                "TESTING": True,
                "WORKBENCH_ROOT": self.root / "meetings",
                "WORKBENCH_CAPABILITIES": {"minutes_v2": True},
            },
        )
        result = app.test_client().get(
            self.base + "/minutes?section=actions", headers=self.h
        )
        self.assertTrue(result.json["complete"])
        self.client.put(
            self.base + "/personal-notes/n",
            headers=self.h,
            json={"text": "私记", "expected_revision": 0},
        )
        self.wb.delete_meeting(self.owner, self.mid, self.mid)
        self.assertNotEqual(
            200, self.client.get(self.base + "/minutes", headers=self.h).status_code
        )
        with self.wb.store.read_transaction(fenced=True) as db:
            for table in ("fact", "edit", "head", "note", "run", "page"):
                self.assertEqual(
                    0,
                    db.execute(
                        "SELECT count(*) FROM wb_minutes_" + table + " WHERE mid=?",
                        (self.mid,),
                    ).fetchone()[0],
                )

    def _set_public_result(self, *, stale=False, qid="public", generation=1):
        with self.wb.store.transaction() as db:
            segment = self.wb._items(db, "wb_segment", self.mid)[0]
            q = dict(
                id=qid, project_id=self.owner["project_id"], meeting_id=self.mid,
                state="completed", version=1, generation=generation, basis_stale=stale,
                title="合成工作流的公开依据", evidence_need="public",
                detection_context="meeting", answer_context="no_memory",
                source_refs=[{"segment_id": segment["id"], "revision": 1}],
                result={"evidence_status": "supported",
                        "brief": {"short_answer": "仅在本地拼入的查证结果"},
                        "sources": [{"url": "https://example.org/workflow", "title": "依据",
                                     "read_status": "read", "content_hash": "b" * 64,
                                     "retrieved_at": "2026-12-25T12:10:00Z"}]},
            )
            self.wb.store._put(db, "wb_question", q["id"], q)

    @staticmethod
    def _scan_result():
        return {"minutes_v2": True, "facts": [],
                "coverage": {"expected": 1, "review": 1, "extract": 1}}

    def test_public_answer_between_minutes_pages_joins_once_at_commit(self):
        work = self.wb.summary_work(self.agent)
        pages = page_callbacks(self.wb, self.agent, work)
        pages["save_page"]("extract", 0, [{"span": 1}])
        self._set_public_result()
        self.wb.check_summary_work(self.agent, work)
        self.assertEqual(pages["load_page"]("extract", 0), [{"span": 1}])
        pages["save_page"]("review", 0, [])
        self.wb.finish_summary(self.agent, work, self._scan_result())
        obj = self.get("/minutes?section=verification")
        self.assertTrue(obj["complete"])
        self.assertFalse(obj["basis_stale"])
        self.assertEqual([f["text"] for f in obj["items"]], ["仅在本地拼入的查证结果"])
        self._set_public_result(stale=True)
        self.assertTrue(self.get("/minutes?section=verification")["basis_stale"])

    def test_invalidated_card_is_not_republished_from_the_claim_snapshot(self):
        self._set_public_result()
        work = self.wb.summary_work(self.agent)
        self._set_public_result(stale=True)
        self.wb.finish_summary(self.agent, work, self._scan_result())
        obj = self.get("/minutes?section=verification")
        self.assertTrue(obj["complete"])
        self.assertFalse(obj["basis_stale"])
        self.assertEqual(obj["items"], [])

    def _correct_card_and_regenerate(self, *, same=True, generation=1):
        self._set_public_result()
        self.build()
        view = self.get("/minutes?section=verification")
        fid = view["items"][0]["id"]
        res = self.client.post(
            self.base + "/minutes/events", headers=self.h,
            json=dict(action="confirm", key="correct-evidence", fact_id=fid,
                      expected_revision=view["revision"], field="text", value="仅针对第一张卡的修订"),
        )
        self.assertEqual(res.status_code, 200, res.data)
        if not same:
            self._set_public_result(stale=True)
        self._set_public_result(qid="public" if same else "other", generation=generation)
        self.wb.retry_summary(self.owner, self.mid, regenerate=True, v2=True)
        self.build()
        view = self.get("/minutes?section=verification")
        self.assertFalse(view["basis_stale"])
        self.assertEqual(len(view["items"]), 1)
        card = view["items"][0]
        self.assertFalse(card["basis_stale"])
        self.assertNotIn("possible_ancestors", card)
        self.assertEqual(card["id"] == fid, same)
        return card["text"]

    def test_same_card_keeps_owner_correction(self):
        self.assertEqual(self._correct_card_and_regenerate(), "仅针对第一张卡的修订")

    def test_new_card_on_same_segment_does_not_inherit_a_withdrawn_correction(self):
        self.assertEqual(self._correct_card_and_regenerate(same=False), "仅在本地拼入的查证结果")

    def test_new_generation_of_same_card_needs_its_own_correction(self):
        self.assertEqual(self._correct_card_and_regenerate(generation=2), "仅在本地拼入的查证结果")

    def test_changed_original_timing_still_blocks_dispatch_pages_and_publication(self):
        work = self.wb.summary_work(self.agent)
        pages = page_callbacks(self.wb, self.agent, work)
        pages["save_page"]("extract", 0, [])
        with self.wb.store.transaction() as db:
            key = f"{self.mid}:manual:{self.owner['id']}:s1"
            s = self.wb.store._get(db, "wb_segment", key)
            s["audio_start_ms"] = 1234
            self.wb.store._put(db, "wb_segment", key, s)
        with self.assertRaises(LiveError):
            self.wb.check_summary_work(self.agent, work)
        with self.assertRaises(LiveError):
            pages["load_page"]("extract", 0)
        with self.assertRaises(LiveError):
            pages["save_page"]("review", 0, [])
        with self.assertRaises(LiveError):
            self.wb.finish_summary(self.agent, work, self._scan_result())
        self.assertFalse(self.get("/minutes")["complete"])

    def test_revoke_before_commit_does_not_publish(self):
        w = self.wb.summary_work(self.agent)
        pages = page_callbacks(self.wb, self.agent, w)
        pages["save_page"]("reading-v1", 1, {"markdown": "已完成的第一段"})
        self.assertTrue(self.get("/minutes")["draft_parts"])
        self.assertTrue(w)
        self.wb.permissions(
            self.owner,
            self.mid,
            __import__(
                "live.workbench_contracts", fromlist=["MeetingPermissions"]
            ).MeetingPermissions(),
        )
        with self.assertRaises(LiveError):
            pages["save_page"]("reading-v1", 2, {"markdown": "迟到的第二段"})
        with self.assertRaises(LiveError):
            self.wb.finish_summary(self.agent, w, {"draft": "迟到的正文"})
        self.assertNotIn("draft", self.get("/minutes"))
        with self.assertRaises(LiveError):
            self.wb.finish_summary(
                self.agent,
                w,
                {
                    "minutes_v2": True,
                    "facts": [],
                    "coverage": {"expected": 1, "review": 1, "extract": 1},
                },
            )
        self.assertFalse(self.get("/minutes")["complete"])

    def test_personal_note_tombstone_private_and_unsent(self):
        path = self.base + "/personal-notes/temporary"
        self.assertEqual(
            200,
            self.client.put(
                path,
                headers=self.h,
                json={"text": "稍后删除的合成手记", "expected_revision": 0},
            ).status_code,
        )
        self.assertEqual(
            403,
            self.client.delete(
                path, headers=self.mh, json={"expected_revision": 1}
            ).status_code,
        )
        self.assertEqual(
            409,
            self.client.delete(
                path, headers=self.h, json={"expected_revision": 0}
            ).status_code,
        )
        self.assertEqual(
            200,
            self.client.delete(
                path, headers=self.h, json={"expected_revision": 1}
            ).status_code,
        )
        self.assertFalse(self.get("/personal-notes")["notes"])
        for rev in (0, 1, 2):
            self.assertEqual(
                409,
                self.client.put(
                    path,
                    headers=self.h,
                    json={"text": "过期草稿", "expected_revision": rev},
                ).status_code,
            )

    def test_sqlite_backup_replaced_after_note_deletion_is_quarantined(self):
        import sqlite3

        self.build()
        path = self.base + "/personal-notes/temporary"
        self.client.put(
            path,
            headers=self.h,
            json={"text": "已撤回的合成手记", "expected_revision": 0},
        )
        stable = self.root / "state.sqlite3"
        historical = self.root / "saved.sqlite3"
        with sqlite3.connect(stable) as cur, sqlite3.connect(historical) as dst:
            cur.backup(dst)
        self.assertEqual(
            200,
            self.client.delete(
                path, headers=self.h, json={"expected_revision": 1}
            ).status_code,
        )
        self.wb.store.close()
        with sqlite3.connect(historical) as old, sqlite3.connect(stable) as current:
            old.backup(current)
        app = create_app(
            stable,
            {
                "TESTING": True,
                "WORKBENCH_ROOT": self.root / "meetings",
                "WORKBENCH_CAPABILITIES": {"minutes_v2": True},
            },
        )
        response = app.test_client().get(self.base + "/personal-notes", headers=self.h)
        self.assertEqual(409, response.status_code, response.data)
        self.assertNotIn("已撤回的合成手记", str(response.json))

    def test_source_edit_must_name_exact_source_index(self):
        self.build()
        obj = self.get("/minutes?section=actions")
        fid = obj["items"][0]["id"]
        ev = {
            "key": "a1",
            "action": "confirm",
            "expected_revision": obj["revision"],
            "fact_id": fid,
            "field": "speaker",
            "value": "本人",
        }
        self.assertEqual(
            400,
            self.client.post(
                self.base + "/minutes/events", headers=self.h, json=ev
            ).status_code,
        )
        self.assertEqual(
            400,
            self.client.post(
                self.base + "/minutes/events",
                headers=self.h,
                json={**ev, "source_index": 2},
            ).status_code,
        )
        self.assertEqual(
            200,
            self.client.post(
                self.base + "/minutes/events",
                headers=self.h,
                json={**ev, "source_index": 0},
            ).status_code,
        )
        self.assertEqual(0, self.get("/minutes?section=actions&filter=mine")["total"])
        self.assertEqual(
            "本人",
            self.get("/minutes?section=actions")["items"][0]["source_refs"][0][
                "confirmed_speaker"
            ],
        )

    def test_cross_section_local_search_deduplicated_and_no_private_note(self):
        self.build()
        self.client.put(
            self.base + "/personal-notes/n",
            headers=self.h,
            json={"text": "独一私记", "expected_revision": 0},
        )
        matched = self.client.get(
            self.base + "/minutes/search", headers=self.h, query_string={"q": "下周"}
        )
        self.assertEqual(200, matched.status_code, matched.data)
        self.assertEqual(1, matched.json["total"])
        self.assertTrue(matched.json["items"][0]["display_text"])
        self.assertEqual(
            0,
            self.client.get(
                self.base + "/minutes/search",
                headers=self.h,
                query_string={"q": "独一私记"},
            ).json["total"],
        )

    def test_generation_rollback_keeps_current_revision_read_only(self):
        self.build()
        other = create_app(
            self.root / "state.sqlite3",
            {
                "TESTING": True,
                "WORKBENCH_ROOT": self.root / "meetings",
                "WORKBENCH_CAPABILITIES": {"minutes_v2": False},
            },
        )
        response = other.test_client().get(
            self.base + "/minutes?section=actions", headers=self.h
        )
        self.assertEqual(200, response.status_code, response.data)
        self.assertTrue(response.json["read_only"])
        self.assertEqual(1, response.json["total"])
        self.assertEqual(
            404,
            other.test_client()
            .post(self.base + "/minutes/runs", headers=self.h, json={})
            .status_code,
        )
        with self.assertRaises(LiveError):
            other.extensions["workbench"].retry_summary(
                self.owner, self.mid, regenerate=True
            )

    def test_regeneration_carries_then_undoes_owner_confirmation(self):
        self.build()
        first = self.get("/minutes?section=actions")
        fid = first["items"][0]["id"]
        edit = {
            "key": "assign",
            "action": "confirm",
            "expected_revision": first["revision"],
            "fact_id": fid,
            "field": "lead",
            "value": "本人",
        }
        self.assertEqual(
            200,
            self.client.post(
                self.base + "/minutes/events", json=edit, headers=self.h
            ).status_code,
        )
        self.wb.retry_summary(self.owner, self.mid, regenerate=True, v2=True)
        self.build()
        second = self.get("/minutes?section=actions&filter=mine")
        self.assertEqual(1, second["total"])
        same = second["items"][0]
        self.assertEqual(fid, same["id"])
        target = same["revisions"][-1]["id"]
        self.assertNotEqual("assign", target)
        res = self.client.post(
            self.base + "/minutes/events",
            headers=self.h,
            json={
                "action": "undo",
                "key": "undo-second",
                "expected_revision": second["revision"],
                "target_event": target,
            },
        )
        self.assertEqual(200, res.status_code, res.data)
        self.wb.retry_summary(self.owner, self.mid, regenerate=True, v2=True)
        self.build()
        self.assertEqual(0, self.get("/minutes?section=actions&filter=mine")["total"])

    def test_local_attachment_preview_is_separate_from_shareable_projection(self):
        from io import BytesIO

        self.build()
        sent = self.client.post(
            self.base + "/references",
            headers=self.h,
            data={"file": (BytesIO("合成片段只在阅读器显示".encode()), "本机纸条.txt")},
        )
        self.assertEqual(201, sent.status_code, sent.data)
        loc = self.get("/minutes?section=materials")["items"][-1]["document_locator"]
        path = "/references/" + loc["doc_id"] + "/chunks/" + loc["chunk_id"]
        self.assertIn("合成片段", str(self.get(path)))
        self.assertNotIn(
            "本机纸条",
            str(
                self.client.get(
                    self.base + "/minutes?section=materials", headers=self.mh
                ).json
            ),
        )
        self.assertNotEqual(
            200, self.client.get(self.base + path, headers=self.mh).status_code
        )
        self.assertEqual(0, self.get("/minutes/search?q=本机纸条")["total"])
        self.assertNotIn(
            "本机纸条", self.wb.meeting_file(self.owner, self.mid, "summary")["content"]
        )
        self.assertEqual(
            200,
            self.client.delete(
                self.base + "/references/" + loc["doc_id"], headers=self.h, json={}
            ).status_code,
        )
        self.assertNotEqual(
            200, self.client.get(self.base + path, headers=self.h).status_code
        )
        self.assertNotIn("本机纸条", str(self.get("/minutes?section=materials")))

    def test_stale_segment_speaker_confirmation_fails_closed_without_writing_noop_event(self):
        self.build()
        before = self.get("/minutes?section=actions")
        fid = before["items"][0]["id"]
        rev0 = before["revision"]
        self.wb.utterance(
            self.owner,
            self.mid,
            Utterance(text="你牵头，下周三交方案。", segment_id="s1", revision=2),
        )
        stale_spk = self.client.post(
            self.base + "/minutes/events",
            headers=self.h,
            json={
                "action": "confirm",
                "key": "stale-speaker-confirm",
                "expected_revision": rev0,
                "fact_id": fid,
                "field": "speaker",
                "source_index": 0,
                "value": "张工",
            },
        )
        self.assertEqual(409, stale_spk.status_code, stale_spk.json)
        self.assertIn("原话已更新", stale_spk.json["error"])
        with self.wb.store.read_transaction(fenced=True) as db:
            self.assertIsNone(
                db.execute(
                    "SELECT 1 FROM wb_minutes_edit WHERE mid=? AND id='stale-speaker-confirm'",
                    (self.mid,),
                ).fetchone()
            )
            head_rev = db.execute(
                "SELECT rev FROM wb_minutes_head WHERE mid=?", (self.mid,)
            ).fetchone()[0]
            self.assertEqual(rev0, head_rev)
        ok_text = self.client.post(
            self.base + "/minutes/events",
            headers=self.h,
            json={
                "action": "confirm",
                "key": "stale-text-confirm",
                "expected_revision": rev0,
                "fact_id": fid,
                "field": "text",
                "value": "下周三提交合成评审方案",
            },
        )
        self.assertEqual(200, ok_text.status_code, ok_text.json)
        self.assertEqual(rev0 + 1, ok_text.json["revision"])

    def test_document_rename_waits_for_explicit_retry_and_preserves_old_receipt_file(self):
        self.wb.finish_summary(self.agent, self.wb.summary_work(self.agent), {"draft": "周五提交合成方案。"})
        first = self.get("/files/summary")
        self.assertEqual("saved", first["state"])
        original = Path(first["path"])
        old_bytes = original.read_bytes()
        self.assertIn("# 合成 ·", first["content"])
        with patch.object(self.wb, "_queue_summary") as queue, patch.object(TextModel, "call") as send:
            renamed = self.client.patch(self.base, headers=self.h, json={"title": "合成评议会"})
            self.assertEqual(200, renamed.status_code, renamed.json)
            self.assertEqual("outdated", self.get("/minutes")["file_state"])
            pending = self.get("/files/summary")
            self.assertEqual("outdated", pending["state"])
            self.assertIn("# 合成评议会 ·", pending["content"])
            self.assertNotIn("path", pending)
            self.assertEqual([original], list(original.parent.glob("03-会议纪要-正文*.md")))
            self.assertEqual(old_bytes, original.read_bytes())
            retry = self.client.post(self.base + "/files/retry", json={}, headers=self.h)
            self.assertEqual(200, retry.status_code, retry.json)
            self.assertIsNone(self.wb.summary_work(self.agent))
            queue.assert_not_called()
            send.assert_not_called()
        current = self.get("/files/summary")
        updated = Path(current["path"])
        self.assertEqual("saved", current["state"])
        self.assertEqual(pending["content"], updated.read_text())
        self.assertIn("周五提交合成方案", updated.read_text())
        self.assertNotEqual(original, updated)
        self.assertEqual({original, updated}, set(original.parent.glob("03-会议纪要-正文*.md")))
        self.assertEqual(old_bytes, original.read_bytes())
        self.assertEqual(1, self.get("/minutes")["draft"]["revision"])

    def test_cached_document_detects_an_external_edit_without_adopting_or_overwriting_it(self):
        import os

        summary_url = self.base + "/files/summary"
        minutes_url = self.base + "/minutes"
        # Cache the legacy summary before the private document takes over.
        before = self.client.get(summary_url, headers=self.h)
        self.assertEqual(200, before.status_code, before.json)
        file_headers = {**self.h, "If-None-Match": before.headers["ETag"]}
        self.assertEqual(304, self.client.get(summary_url, headers=file_headers).status_code)
        self.wb.finish_summary(self.agent, self.wb.summary_work(self.agent), {"draft": "周五提交合成方案。"})
        saved = self.client.get(summary_url, headers=file_headers)
        self.assertEqual(200, saved.status_code, saved.json)
        self.assertEqual("saved", saved.json["state"])
        cached = self.client.get(minutes_url, headers=self.h)
        self.assertEqual("saved", cached.json["file_state"])
        headers = {**self.h, "If-None-Match": cached.headers["ETag"]}
        self.assertEqual(304, self.client.get(minutes_url, headers=headers).status_code)

        path = Path(saved.json["path"])
        stamp = path.stat()
        changed = path.read_text().replace("周五", "周一").encode()
        self.assertIn("周一".encode(), changed)
        self.assertEqual(stamp.st_size, len(changed))
        path.write_bytes(changed)
        os.utime(path, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
        updated = self.client.get(minutes_url, headers=headers)
        self.assertEqual(200, updated.status_code)
        self.assertNotEqual(cached.headers["ETag"], updated.headers["ETag"])
        self.assertEqual("external_edit", updated.json["file_state"])
        self.assertEqual("周五提交合成方案。", updated.json["draft"]["markdown"])
        local = self.client.get(summary_url, headers=file_headers)
        self.assertEqual(200, local.status_code)
        self.assertEqual("external_edit", local.json["state"])
        self.assertEqual(saved.json["content"], local.json["content"])
        self.assertEqual(changed, path.read_bytes())
        self.assertEqual([path], list(path.parent.glob("03-会议纪要-正文*.md")))

    def test_written_document_survives_receipt_failure_and_retries_once_after_restart(self):
        import sqlite3

        self.wb.finish_summary(self.agent, self.wb.summary_work(self.agent), {"draft": "周五提交合成方案。"})
        original = Path(self.get("/files/summary")["path"])
        old_bytes = original.read_bytes()
        manual = "已改为周一提交合成方案。"
        saved_files = {}
        save = self.wb._save

        def fail_final_receipt(db, meeting, **kwargs):
            result = save(db, meeting, **kwargs)
            receipt = meeting.get("base_files", {}).get("minutes_document", {})
            if receipt.get("state") == "saved" and receipt.get("version") == 2:
                path = self.wb.writer_for(meeting).path(receipt["path"])
                saved_files[path] = path.read_bytes()
                raise sqlite3.OperationalError("synthetic receipt failure")
            return result

        with patch.object(self.wb, "_save", side_effect=fail_final_receipt):
            response = self.client.put(self.base + "/minutes/draft", headers=self.h,
                                       json={"revision": 1, "markdown": manual, "archive": True})
        self.assertEqual(200, response.status_code, response.json)
        self.assertEqual("save_failed", response.json["file_state"])
        self.assertEqual(1, len(saved_files))
        path, data = next(iter(saved_files.items()))
        self.assertIn(manual.encode(), data)
        self.assertNotEqual(original, path)
        with self.wb.store.read_transaction() as db:
            m = self.wb._meeting(db, self.owner, self.mid)
            self.assertEqual("pending", m["base_files"]["minutes_document"]["state"])

        self.wb.store.close()
        restarted = create_app(self.root / "state.sqlite3", {
            "TESTING": True, "WORKBENCH_ROOT": self.root / "meetings",
            "WORKBENCH_CAPABILITIES": {"minutes_v2": True, "model_enabled": True, "search_enabled": False},
        })
        wb = restarted.extensions["workbench"]
        self.addCleanup(wb.store.close)
        client = restarted.test_client()
        page = client.get(self.base + "/minutes", headers=self.h)
        self.assertEqual(200, page.status_code, page.json)
        self.assertTrue(page.json["draft"]["manual"])
        self.assertEqual(manual, page.json["draft"]["markdown"])
        self.assertEqual(2, page.json["draft"]["revision"])
        with patch("live.minutes_document._publish_no_clobber") as write, \
                patch.object(wb, "_queue_summary") as queue, patch.object(TextModel, "call") as send:
            for _ in range(2):
                retry = client.post(self.base + "/files/retry", headers=self.h, json={})
                self.assertEqual(200, retry.status_code, retry.json)
                current = client.get(self.base + "/files/summary", headers=self.h).json
                self.assertEqual("saved", current["state"])
                self.assertEqual(path, Path(current["path"]))
                self.assertEqual(data, current["content"].encode())
            write.assert_not_called()
            queue.assert_not_called()
            send.assert_not_called()
        self.assertIsNone(wb.summary_work(self.agent))
        self.assertEqual({original, path}, set(path.parent.glob("03-会议纪要-正文*.md")))
        self.assertEqual(old_bytes, original.read_bytes())
        self.assertEqual(data, path.read_bytes())

    def test_stale_document_does_not_block_transcript_and_recording_retries(self):
        with patch("live.minutes_document._publish_no_clobber", side_effect=OSError("synthetic offline")):
            self.wb.finish_summary(self.agent, self.wb.summary_work(self.agent), {"draft": "旧稿中的合成安排。"})
        self.assertEqual("save_failed", self.get("/files/summary")["state"])
        self.wb.utterance(self.owner, self.mid, Utterance(
            text="你牵头，周一交最新方案。", segment_id="s1", revision=2,
        ))
        self.assertTrue(self.get("/minutes")["draft"]["stale"])
        with self.wb.store.transaction() as db:
            m = self.wb._meeting(db, self.owner, self.mid, True)
            m["recordings"] = [{"id": "track-test", "source": "mic", "path": m["directory"] + "/track.caf",
                                "state": "saved", "archive_state": "failed"}]
            m["merged_audio"] = {"state": "failed"}
            m["transcript_archive_pending"] = True
            self.wb._save(db, m)
        with patch.object(self.wb, "_notify_work") as wake, patch.object(self.wb, "_queue_summary") as queue, \
                patch.object(self.wb, "_write_original_transcript", wraps=self.wb._write_original_transcript) as save:
            response = self.client.post(self.base + "/files/retry", json={}, headers=self.h)
            self.assertEqual(409, response.status_code, response.json)
            self.assertTrue(any("audio" in call.args for call in wake.call_args_list))
            save.assert_called_once()
            queue.assert_not_called()
        with self.wb.store.read_transaction() as db:
            m = self.wb._meeting(db, self.owner, self.mid)
        self.assertEqual("pending", m["recordings"][0]["archive_state"])
        self.assertEqual("pending", m["merged_audio"]["state"])
        self.assertFalse(m.get("transcript_archive_pending"))
        self.assertEqual("saved", m["base_files"]["transcript"]["state"])
        transcript = self.wb.writer_for(m).path(m["base_files"]["transcript"]["path"])
        self.assertIn("周一交最新方案", transcript.read_text())
        self.assertFalse(list(transcript.parent.glob("03-会议纪要-正文*.md")))
        self.assertIn("旧稿中的合成安排", self.get("/files/summary")["content"])
