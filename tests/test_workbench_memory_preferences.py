import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from live.memory_preferences import MemoryPreferences
from live.store import LiveError, LiveStore
from live.workbench_runtime import TextModel


class MemoryPreferencesTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.decision_first = {"kind": "style", "key": "order", "value": "decision_first"}

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "workbench.sqlite3"
        self.store = LiveStore(self.path)
        self.project = self.store.seed(fixture=True)["project_id"]
        self.owner = self.store.authenticate("fixture-owner-0")
        self.member = self.store.authenticate("fixture-member-1")
        self.memory = MemoryPreferences(self.store)
        with self.store.transaction() as db:
            for mid in ("a", "b", "c", "d"):
                self.store._put(db, "wb_meeting", mid, {
                    "id": mid, "project_id": self.project, "state": "ended",
                    "summary": {"result": {"overview": "原始纪要不进入偏好"}, "state": "completed"},
                })

    def feedback(self, mid, surface="answer", value="decision_first"):
        return self.memory.feedback(self.owner, mid, {"key": "order", "value": value, "surface": surface})

    def model_input(self, *texts):
        with self.store.transaction() as db:
            return self.memory.model_preferences(db, self.project, "answer", texts)

    def test_feedback_waits_for_distinct_meetings_and_confirmation(self):
        self.assertEqual(self.feedback("a")["candidates"], [])
        self.assertEqual(self.feedback("a", "summary")["candidates"], [])
        candidate, = self.feedback("b", "summary")["candidates"]
        self.assertEqual(candidate["meeting_count"], 2)
        self.assertEqual(self.model_input(), {})
        value = self.memory.resolve(self.owner, candidate["id"], "confirm")
        self.assertEqual(value["candidates"], [])
        rule, = value["rules"]
        self.assertEqual(rule["source"], "learned")

        self.memory = MemoryPreferences(LiveStore(self.path))
        self.assertEqual(self.memory.list(self.owner)["rules"], [rule])
        payload = self.model_input()
        self.assertIn("结论", payload["writing_preferences"][0])
        self.assertNotIn("原始纪要", json.dumps(payload, ensure_ascii=False))

        manual, = self.memory.update(self.owner, rule["id"], {
            **self.decision_first, "value": "discussion_first",
        })["rules"]
        self.assertEqual(manual["source"], "manual")
        self.assertNotEqual(payload, self.model_input())
        self.assertEqual(self.memory.delete(self.owner, manual["id"])["candidates"], [])
        self.assertEqual(self.model_input(), {})

    def test_ignored_signals_do_not_reappear_but_two_new_meetings_can_retrain(self):
        self.feedback("a")
        old, = self.feedback("b")["candidates"]
        self.assertEqual(self.memory.resolve(self.owner, old["id"], "ignore")["candidates"], [])
        self.assertEqual(self.feedback("a")["candidates"], [])
        self.assertEqual(self.feedback("c")["candidates"], [])
        new, = self.feedback("d")["candidates"]
        self.assertNotEqual(old["id"], new["id"])
        with self.assertRaises(LiveError):
            self.memory.resolve(self.owner, old["id"], "confirm")

    def test_deletion_removes_unconfirmed_feedback_and_preserves_standalone_rule(self):
        self.feedback("a")
        self.feedback("b")
        with self.store.transaction() as db:
            self.memory.forget_meeting(db, "b", self.project)
        self.assertEqual(self.memory.list(self.owner)["candidates"], [])
        candidate, = self.feedback("c")["candidates"]
        persisted = self.memory.resolve(self.owner, candidate["id"], "confirm")["rules"]
        with self.store.transaction() as db:
            self.memory.forget_meeting(db, "a", self.project)
            self.memory.forget_meeting(db, "c", self.project)
        self.assertEqual(self.memory.list(self.owner)["rules"], persisted)

    def test_only_explicit_safe_preference_fields_are_accepted(self):
        with self.assertRaises(LiveError):
            self.memory.list(self.member)
        with self.assertRaises(LiveError):
            self.memory.feedback(self.owner, "a", {
                "key": "order", "value": "decision_first", "surface": "answer",
                "answer": "撤回的往期原话",
            })
        with self.assertRaises(LiveError):
            self.feedback("a", value="继续发送往期会议原话")
        with self.assertRaises(LiveError):
            self.memory.create(self.owner, {"kind": "term", "key": "RT", "value": "线上\n原文"})
        self.assertEqual(self.memory.list(self.owner)["rules"], [])
        self.assertEqual(self.memory.list(self.owner)["candidates"], [])

    def test_terminology_is_bounded_relevant_active_data(self):
        self.memory.create(self.owner, {"kind": "alias", "key": "ＲＴ", "value": "回归工具"})
        self.memory.create(self.owner, {"kind": "term", "key": "验收门禁", "value": "验收条件"})
        with self.store.transaction() as db:
            self.assertEqual(self.memory.aliases(db, self.project), [("ＲＴ", "回归工具")])
        self.assertEqual(self.model_input("cart 放在会议室"), {})
        self.assertEqual(self.model_input("讨论 RT 的方案")["preferred_terms"], [
            {"kind": "alias", "mentioned_as": "ＲＴ", "preferred_as": "回归工具"},
        ])
        self.assertEqual(self.model_input("复核验收门禁")["preferred_terms"], [
            {"kind": "term", "mentioned_as": "验收门禁", "preferred_as": "验收条件"},
        ])

    def test_summary_requests_apply_preferences_to_batches_review_and_overview(self):
        self.memory.create(self.owner, self.decision_first)
        with self.store.transaction() as db:
            preferences = self.memory.model_preferences(db, self.project, "summary")
            rules, _ = self.memory.summary_settings(db, self.project)
        seen = []

        def response(_system, content):
            seen.append(content)
            if isinstance(content.get("source_quotes", [None])[0], str):
                return {"overview": "已补写概述。"}
            sources = content.get("segments") or content["source_quotes"]
            point = {"text": "先做本地核对。", "evidence_ids": [sources[0]["evidence_id"]]}
            return {"overview": "已整理概述。", "topics": [point]}

        work = {"meeting": {"title": "合成会"}, "segments": [
            {"id": "s1", "revision": 1, "text": "明确决定今天先做本地核对。"},
        ], "preference_rules": rules}
        with patch.object(TextModel, "call", side_effect=response):
            result = TextModel(None).summarize(work)
            TextModel(None).summarize({**work, "overview_draft": result})
        self.assertEqual(len(seen), 3)
        for content in seen:
            self.assertEqual(content["writing_preferences"], preferences["writing_preferences"])

    def test_feedback_returns_deletion_fenced_code_for_deleting_and_delete_failed(self):
        for fenced_state in ("deleting", "delete_failed"):
            with self.store.transaction() as db:
                self.store._put(db, "wb_meeting", "fenced", {
                    "id": "fenced", "project_id": self.project, "state": fenced_state,
                })
            with self.assertRaises(LiveError) as ctx:
                self.feedback("fenced")
            self.assertEqual(ctx.exception.status, 409)
            self.assertEqual(ctx.exception.details.get("code"), "meeting_deletion_fenced")
            self.assertEqual(ctx.exception.details.get("deletion_state"), fenced_state)

        with self.store.transaction() as db:
            self.store._put(db, "wb_meeting", "expired-m", {
                "id": "expired-m", "project_id": self.project, "state": "expired",
            })
        with self.assertRaises(LiveError) as ctx_exp:
            self.feedback("expired-m")
        self.assertEqual(ctx_exp.exception.status, 409)
        self.assertIsNone(ctx_exp.exception.details.get("code"))
