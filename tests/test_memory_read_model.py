import unittest
from live.memory_read_model import build_memory_overview


class TopicReadModelTest(unittest.TestCase):
    def test_same_key_scopes_and_pending_row(self):
        common = {
            "kind": "fact", "subject": "交付", "key": "日期",
            "scope": "A", "meeting_id": None, "text": "交付日期为周五",
            "status": "ready", "qualified": True, "origin": "manual",
            "sources": [], "updated_at": 1767225600,
        }
        rows = [
            {**common, "id": "e1"},
            {**common, "id": "e2", "scope": "B"},
            {**common, "id": "e3", "status": "pending"},
        ]

        result = build_memory_overview(rows, [])

        self.assertEqual([topic["id"] for topic in result["topics"]], ["e1", "e2"])
        self.assertEqual([topic["title"] for topic in result["topics"]], ["交付 · 日期", "交付 · 日期"])
        self.assertEqual([topic["kind"] for topic in result["topics"]], ["fact", "fact"])
        self.assertFalse(any(topic["title"].endswith(("怎么做？", "怎么核实？", "指什么？", "？"))
                             for topic in result["topics"]))
        self.assertEqual([topic["claims"][0]["entry_id"] for topic in result["topics"]], ["e1", "e2"])
        actual_claim = {key: value for key, value in result["topics"][0]["claims"][0].items()
                        if key not in {"entry_id", "version"}}
        self.assertEqual(actual_claim, result["paragraphs"][0])


if __name__ == "__main__":
    unittest.main()
