"""Guards the coordinator's detection breadth.

On 2026-11-18 a rule saying internal-context questions "只能由现场人员确认，不创建公开查证题"
made the model return empty actions for nearly every batch of a real meeting
(1119: 3 actions in 1176 batches, versus 80/435 and 109/333 in earlier meetings).
"""

import unittest

from live.detection import quote_options
from live.workbench_runtime import COORDINATOR_SYSTEM, TextModel


class CoordinatorPromptTest(unittest.TestCase):
    def test_only_facts_held_by_attendees_are_excluded(self):
        captured = {}
        model = TextModel.__new__(TextModel)

        work = {
            "meeting": {"id": "m-coord-breadth", "coordinator_cursor": 0},
            "cursor": 2,
            "questions": [],
            "segments": [
                {
                    "id": "s1",
                    "revision": 1,
                    "event_seq": 1,
                    "is_new": True,
                    "text": "我们内部项目准备上 Redis Cluster，它单分片默认支持多少个哈希槽？",
                },
                {
                    "id": "s2",
                    "revision": 1,
                    "event_seq": 2,
                    "is_new": True,
                    "text": "另外明天下午两点谁来主持内部周会？",
                },
            ],
        }
        opts = quote_options(work["segments"], work["meeting"]["coordinator_cursor"])
        public_quote_id = next(o["id"] for o in opts if "Redis Cluster" in o["quote"])
        internal_quote_id = next(o["id"] for o in opts if "内部周会" in o["quote"])

        def fake_call(system, content, **kwargs):
            captured["system"] = system
            captured["content"] = content
            captured["kwargs"] = kwargs
            return {
                "actions": [
                    {
                        "kind": "create_question",
                        "title": "Redis Cluster 默认支持多少个哈希槽",
                        "evidence_need": "public",
                        "external_fact": "Redis Cluster 哈希槽总数规格",
                        "public_query": "Redis Cluster hash slots count official docs",
                        "grounding_quote_id": public_quote_id,
                        "source_refs": [{"segment_id": "s1", "revision": 1}],
                    },
                    {
                        "kind": "create_question",
                        "title": "明天下午内部周会由谁主持",
                        "evidence_need": "internal",
                        "external_fact": "",
                        "public_query": "should be cleared for internal",
                        "grounding_quote_id": internal_quote_id,
                        "source_refs": [{"segment_id": "s2", "revision": 1}],
                    },
                ]
            }

        model.call = fake_call
        batch = model.decisions(work)

        self.assertTrue(captured["system"].startswith(COORDINATOR_SYSTEM))
        self.assertEqual(len(captured["content"]["recent_segments"]), 2)
        self.assertTrue(captured["kwargs"]["detection"])
        self.assertEqual(batch.failures, [])
        self.assertEqual(len(batch.actions), 2)

        public_action = next(a for a in batch.actions if a.evidence_need == "public")
        internal_action = next(a for a in batch.actions if a.evidence_need == "internal")
        self.assertEqual(public_action.public_query, "Redis Cluster hash slots count official docs")
        self.assertEqual(public_action.source_refs[0].segment_id, "s1")
        self.assertEqual(internal_action.public_query, "")
        self.assertEqual(internal_action.source_refs[0].segment_id, "s2")


if __name__ == "__main__":
    unittest.main()
