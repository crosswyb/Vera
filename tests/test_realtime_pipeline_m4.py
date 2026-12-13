"""Tests for M4 answer quality: multi-query search, authority ranking, 2nd-hop recovery, and follow_up_questions."""

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from live.model_budget import ModelBudget
from live.provider_settings import ModelService
from live.source_reader import DeepSeekSearch, Researcher, authority_score, build_search_queries, read_sources
from live.workbench_contracts import AnswerBrief, ResearchDraft
from live.workbench_runtime import TextModel
from tests.test_realtime_pipeline_m1 import _JSONResponse


class M4AnswerQualityTest(unittest.TestCase):
    def test_build_search_queries_adds_complementary_official_and_english_queries_safely(self):
        queries = build_search_queries(
            {"title": "DashScope Fun-ASR 实时语音识别热词参数"},
            None,
            "DashScope fun-asr-realtime 热词 参数",
        )
        self.assertGreaterEqual(len(queries), 2)
        self.assertEqual(queries[0], "DashScope fun-asr-realtime 热词 参数")
        self.assertTrue(any("official docs" in q for q in queries))

        # Private terms must never leak into complementary queries
        private_queries = build_search_queries(
            {"title": "项目预算 1200万元 API_KEY secret"},
            None,
            "公开行业参数",
        )
        self.assertEqual(private_queries, ["公开行业参数"])

    def test_authority_score_ranks_official_docs_above_low_signal_blogs(self):
        sources = read_sources([
            {"url": "https://seo-blog.example.com/ai", "title": "AI汇总", "content": "听说大模型缓存很便宜，具体不详，欢迎关注公众号。" * 3},
            {"url": "https://api-docs.deepseek.com/guides/kv_cache", "title": "Context Caching | DeepSeek API Docs",
             "content": "Context Caching on Disk automatically caches repeated prompt prefixes of 64 tokens or more at $0.028/M tokens."},
        ])
        q = {"title": "DeepSeek Context Caching 计费", "public_query": "DeepSeek Context Caching"}
        ranked = sorted(sources, key=lambda s: authority_score(s, q), reverse=True)
        self.assertEqual(ranked[0]["url"], "https://api-docs.deepseek.com/guides/kv_cache")

    def test_multi_query_and_second_hop_recovery_rescue_empty_first_hop(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            budget = ModelBudget(root / "search.sqlite3", limit="10")
            search = DeepSeekSearch("k", budget, "https://api.deepseek.com")
            self.addCleanup(search.close)
            model = TextModel(ModelBudget(root / "model.sqlite3", limit="unlimited"), ModelService(provider="deepseek", api_key="k"))
            self.addCleanup(model.close)

            calls = []
            def fake_send(prepared, **kwargs):
                q = json.loads(prepared.body)["query"]
                calls.append(q)
                if q == "冷门长尾词 A B C D":
                    return _JSONResponse({"results": []})
                return _JSONResponse({"results": [{
                    "url": "https://help.aliyun.com/zh/model-studio/fun-asr",
                    "title": "百炼官方说明",
                    "content": "Fun-ASR 支持 vocabulary_id 热词表参数，采样率 16000Hz，用于提升专有名词识别率。" * 2,
                }]})

            model.call = lambda _sys, content, **_kw: {
                "brief": {
                    "short_answer": "Fun-ASR 支持通过 vocabulary_id 传入热词表。",
                    "key_points": [{"text": "官方参数支持 16000Hz 与 vocabulary_id。", "kind": "fact", "claim_indices": [1]}],
                    "caveat": "需在 run-task 参数中传递。",
                    "follow_up_questions": ["目前线上是否已创建定制热词表？"],
                },
                "answer": "完整说明。",
                "claims": [{"text": "支持 vocabulary_id。", "source_id": "source-1", "quote_id": content["quote_options"][0]["id"]}],
                "uncertainty": [],
                "evidence_status": "supported",
            }
            with patch("requests.Session.send", side_effect=fake_send):
                result = Researcher(search, model).run(
                    {"id": "m1", "data_scope": "real", "state": "active"},
                    {"title": "冷门长尾词 A B C D", "public_query": "冷门长尾词 A B C D", "evidence_need": "public"},
                    Mock(),
                )
            self.assertEqual(result["evidence_status"], "supported")
            self.assertGreaterEqual(len(calls), 2)
            self.assertEqual(result["brief"]["follow_up_questions"], ["目前线上是否已创建定制热词表？"])

    def test_answer_brief_preserves_backward_compatibility_without_followups(self):
        legacy = AnswerBrief.model_validate({
            "short_answer": "旧格式短答。",
            "key_points": [{"text": "说明。", "kind": "explanation", "claim_indices": []}],
            "caveat": "仅作参考。",
        })
        self.assertIsNone(legacy.follow_up_questions)

    def test_research_draft_schema_excludes_meeting_context_fields(self):
        schema = ResearchDraft.model_json_schema()
        props = schema["properties"]
        self.assertNotIn("meeting_evidence", props)
        self.assertNotIn("meeting_resolution", props)
        self.assertNotIn("meeting_context", props["evidence_status"]["enum"])


if __name__ == "__main__":
    unittest.main()
