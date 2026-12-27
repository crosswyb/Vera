"""Tests for scope editing, inline public_query updates, and auto-query recovery."""

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from live.model_budget import ModelBudget
from live.provider_settings import ModelService
from live.source_reader import Researcher
from live.store import LiveError
from live.workbench_contracts import (
    Decisions,
    EditQuestion,
    MeetingPermissions,
    NewMeeting,
    NewQuestion,
    PublicQueryDraft,
    QuestionAction,
    SearchDecision,
    Utterance,
)
from live.workbench_runtime import TextModel, WorkbenchRuntime
from tests.workbench_search_fixture import create_app


class _HttpResponse:
    status_code = 200
    headers = {}

    def __init__(self, content):
        self.content = content

    def __enter__(self):
        return self

    def __exit__(self, *_):
        pass

    def iter_content(self, _size):
        yield json.dumps({"choices": [{"message": {"content": self.content}, "finish_reason": "stop"}]}).encode()


class EditScopeTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        app = create_app(
            self.root / "state.sqlite3",
            {
                "TESTING": True,
                "WORKBENCH_ROOT": self.root / "meetings",
                "WORKBENCH_CAPABILITIES": {"model_enabled": True, "search_enabled": True, "debounce_seconds": 0},
            },
        )
        self.app = app
        self.client = app.test_client()
        self.wb = app.extensions["workbench"]
        seed = self.wb.store.seed(fixture=True)
        owner_row, _, _, agent_row = seed["members"]
        self.owner_headers = {"Authorization": f"Bearer {owner_row['token']}"}
        self.owner = self.wb.store.authenticate(owner_row["token"])
        self.agent = self.wb.store.authenticate(agent_row["token"])
        self.mid = self.wb.create(self.owner, NewMeeting(title="真实范围修改测试"))["id"]

    def _create_coordinator_question(self, title="静默海南知识库需求改动", public_query="静默 海南 知识库", utterance="请查证静默海南知识库需求改动"):
        self.wb.utterance(self.owner, self.mid, Utterance(text=utterance))
        work = self.wb.coordinator_work(self.agent)
        seg = work["segments"][-1]
        self.wb.commit_decisions(
            self.agent,
            work,
            Decisions.model_validate(
                {
                    "actions": [
                        {
                            "kind": "create_question",
                            "title": title,
                            "public_query": public_query,
                            "evidence_need": "public",
                            "source_refs": [{"segment_id": seg["id"], "revision": seg["revision"]}],
                        }
                    ]
                }
            ),
        )
        return self.wb.snapshot(self.owner, self.mid)["questions"][0]

    def test_patch_endpoint_accepts_inline_public_query_and_web_search_requested(self):
        q = self._create_coordinator_question()
        resp = self.client.patch(
            f"/live/v2/questions/{q['id']}",
            json={
                "expected_version": q["version"],
                "title": "京博海南知识库需求改动",
                "public_query": "京博 海南 知识库",
                "web_search_requested": True,
            },
            headers=self.owner_headers,
        )
        self.assertEqual(resp.status_code, 200)
        edited = resp.get_json()
        self.assertEqual(edited["state"], "queued")
        self.assertEqual(edited["public_query"], "京博 海南 知识库")
        self.assertEqual(edited["public_query_origin"], "owner")
        self.assertTrue(edited["web_search_requested"])
        claimed = self.wb.claim(self.agent)
        self.assertIsNotNone(claimed)
        self.assertEqual(claimed["question"]["id"], q["id"])
        self.assertEqual(claimed["question"]["public_query"], "京博 海南 知识库")

    def test_edit_with_web_search_requested_requires_non_empty_public_query(self):
        q = self._create_coordinator_question()
        with self.assertRaises(LiveError) as ctx:
            self.wb.edit(
                self.owner,
                q["id"],
                EditQuestion(
                    expected_version=q["version"],
                    title="京博海南知识库需求改动",
                    public_query="   ",
                    web_search_requested=True,
                ),
            )
        self.assertEqual(ctx.exception.status, 400)

    def test_edit_without_auto_search_and_empty_query_transitions_immediately_to_needs_query(self):
        self.wb.permissions(self.owner, self.mid, MeetingPermissions(model=True, search=True, auto_search=False))
        q = self.wb.question(
            self.owner,
            self.mid,
            NewQuestion(title="静默海南知识库需求改动", public_query="静默 海南 知识库"),
        )
        edited = self.wb.edit(
            self.owner,
            q["id"],
            EditQuestion(expected_version=q["version"], title="京博海南知识库需求改动"),
        )
        self.assertEqual(edited["state"], "needs_query")
        self.assertEqual(edited["public_query"], "")
        self.assertFalse(edited.get("auto_query_pending"))
        self.assertIsNone(self.wb.claim(self.agent))

    def test_auto_generated_query_waits_for_approval_and_sends_only_edited_text(self):
        q = self._create_coordinator_question()
        edited = self.wb.edit(
            self.owner,
            q["id"],
            EditQuestion(expected_version=q["version"], title="京博海南知识库需求改动内容及可行性评估"),
        )
        self.assertEqual(edited["state"], "queued")
        self.assertTrue(edited.get("auto_query_pending"))
        self.assertEqual(edited["public_query"], "")

        work = self.wb.claim(self.agent)
        self.assertIsNotNone(work)
        self.assertEqual(work["question"]["id"], q["id"])

        quote = "这是用于离线单测的公开参考正文，说明知识库需求可行性评估方法。"
        queries = []

        class Search:
            def search(_, query):
                queries.append(query)
                return [{"url": "https://fixture.invalid/kb", "content": quote * 6}]

        class Model:
            def generate_public_query(_, meeting, question, progress=None):
                return PublicQueryDraft(public_query="海南 知识库 可行性评估")

            def answer(_, meeting, question, sources):
                return {
                    "answer": "已完成可行性评估参考回答。",
                    "claims": [{"text": "参考方法说明。", "source_id": sources[0]["id"], "quote": quote}],
                    "uncertainty": ["离线测试数据"],
                    "evidence_status": "supported",
                }

        runtime = WorkbenchRuntime(self.wb, model=Model(), researcher=Researcher(Search(), Model()))
        self.addCleanup(runtime.close)
        runtime._research(self.agent, work, runtime.researcher)

        updated = self.wb.snapshot(self.owner, self.mid)["questions"][0]
        self.assertEqual(queries, [])
        self.assertEqual(updated["state"], "needs_query")
        self.assertEqual(updated["public_query"], "海南 知识库 可行性评估")
        self.assertEqual(updated["public_query_origin"], "model")
        self.assertNotIn("auto_query_pending", updated)
        self.assertIsNone(self.wb.claim(self.agent))
        self.wb.action(self.owner, updated["id"], QuestionAction(
            expected_version=updated["version"], action="approve", web_search_requested=True,
            public_query="知识库评估方法"))
        runtime._research(self.agent, self.wb.claim(self.agent), runtime.researcher)
        self.assertEqual(queries, ["知识库评估方法"])
        self.assertEqual(self.wb.snapshot(self.owner, self.mid)["questions"][0]["state"], "completed")

    def test_edit_with_auto_search_falls_back_to_needs_query_when_generated_query_empty_or_private(self):
        for candidate in ("", "公司内部预算 200万元 京博项目"):
            with self.subTest(candidate=candidate):
                mid = self.wb.create(self.owner, NewMeeting(title="回退测试"))["id"]
                q = self.wb.question(
                    self.owner,
                    mid,
                    NewQuestion(title="旧问题范围", public_query="旧公开词"),
                )
                self.wb.edit(
                    self.owner,
                    q["id"],
                    EditQuestion(expected_version=q["version"], title="请查证京博最新公开情况"),
                )
                work = self.wb.claim(self.agent)
                self.assertIsNotNone(work)

                class Search:
                    def search(_, query):
                        raise AssertionError(f"search should not be called for {query!r}")

                class Model:
                    def generate_public_query(_, meeting, question, progress=None):
                        return PublicQueryDraft(public_query=candidate)

                runtime = WorkbenchRuntime(self.wb, model=Model(), researcher=Researcher(Search(), Model()))
                self.addCleanup(runtime.close)
                runtime._research(self.agent, work, runtime.researcher)

                updated = self.wb.snapshot(self.owner, mid)["questions"][0]
                self.assertEqual(updated["state"], "needs_query")
                self.assertEqual(updated["public_query"], "")
                self.assertNotIn("auto_query_pending", updated)

    def test_edit_with_auto_search_and_restricted_context_moves_to_needs_query_on_claim(self):
        q = self._create_coordinator_question(utterance="这段内部内容不要外传，帮我查静默海南知识库")
        self.wb.edit(
            self.owner,
            q["id"],
            EditQuestion(expected_version=q["version"], title="帮我查京博海南知识库"),
        )
        self.assertIsNone(self.wb.claim(self.agent))
        updated = self.wb.snapshot(self.owner, self.mid)["questions"][0]
        self.assertEqual(updated["state"], "needs_query")
        self.assertNotIn("auto_query_pending", updated)

    def test_preexisting_stuck_queued_question_without_public_query_is_rescued_to_needs_query(self):
        q = self._create_coordinator_question()
        with self.wb.store.transaction() as db:
            saved = self.wb.store._get(db, "wb_question", q["id"])
            saved.update(state="queued", stage="范围已更新，等待研究", public_query="", public_query_origin="")
            saved.pop("evidence_need", None)
            saved.pop("auto_query_pending", None)
            self.wb.store._put(db, "wb_question", q["id"], saved)

        self.assertIsNone(self.wb.claim(self.agent))
        updated = self.wb.snapshot(self.owner, self.mid)["questions"][0]
        self.assertEqual(updated["state"], "needs_query")

    def test_edit_pure_explanation_question_can_answer_directly_without_needs_query(self):
        q = self._create_coordinator_question()
        self.wb.edit(
            self.owner,
            q["id"],
            EditQuestion(expected_version=q["version"], title="请用给定条件解释这个公式的含义"),
        )
        work = self.wb.claim(self.agent)
        self.assertIsNotNone(work)

        class Search:
            def search(_, query):
                raise AssertionError("direct explanation should not invoke web search")

        class Model:
            def generate_public_query(_, meeting, question, progress=None):
                raise AssertionError("direct explanation should not generate public query")

        def choose_search(meeting, question, progress=None):
            return SearchDecision(route="direct", short_answer="直接解释结论", answer="按给定条件直接说明含义。")

        runtime = WorkbenchRuntime(
            self.wb,
            model=Model(),
            researcher=Researcher(Search(), Model(), choose_search=choose_search),
        )
        self.addCleanup(runtime.close)
        runtime._research(self.agent, work, runtime.researcher)

        updated = self.wb.snapshot(self.owner, self.mid)["questions"][0]
        self.assertEqual(updated["state"], "completed")
        self.assertEqual(updated["result"]["evidence_status"], "model_explanation")

    def test_text_model_generate_public_query_uses_structured_contract(self):
        config = ModelService(
            provider="openai_compatible",
            base_url="https://fixture.invalid/v1",
            name="synthetic",
            api_key="fixture-secret",
            reasoning_effort="max",
            max_tokens=4096,
            token_parameter="max_completion_tokens",
        )
        model = TextModel(ModelBudget(self.root / "usage.sqlite3", limit="unlimited"), config)
        self.addCleanup(model.close)
        with patch("requests.Session.post", return_value=_HttpResponse('{"public_query":"海南 知识库 可行性"}')):
            draft = model.generate_public_query(
                {"id": self.mid},
                {"title": "京博海南知识库需求改动内容及可行性评估", "discussion_context": []},
            )
        self.assertEqual(draft.public_query, "海南 知识库 可行性")


if __name__ == "__main__":
    unittest.main()
