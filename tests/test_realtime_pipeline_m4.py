"""Tests for M4 answer quality: multi-query search, authority ranking, 2nd-hop recovery, and follow_up_questions."""

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from pydantic import ValidationError

from live.model_budget import ModelBudget
from live.provider_settings import ModelService
from live.source_reader import DeepSeekSearch, Researcher, authority_score, build_search_queries, read_sources
from live.workbench_contracts import ResearchDraft
from live.workbench_runtime import TextModel
from tests.test_realtime_pipeline_m1 import _JSONResponse


class M4AnswerQualityTest(unittest.TestCase):
    def test_legacy_brief_without_followups_and_remote_draft_privacy(self):
        legacy = {
            "answer": "合成说明。",
            "evidence_status": "model_explanation",
            "brief": {
                "short_answer": "旧版短答。",
                "key_points": [{"text": "合成要点。", "kind": "explanation"}],
                "caveat": "仅作说明。",
            },
        }
        draft = ResearchDraft.model_validate(legacy)
        self.assertIsNone(draft.brief.follow_up_questions)
        self.assertNotIn("follow_up_questions", draft.model_dump(exclude_none=True)["brief"])
        for field, value in (
            ("meeting_evidence", []), ("meeting_resolution", "missing"), ("evidence_status", "meeting_context"),
        ):
            with self.subTest(field=field):
                with self.assertRaises(ValidationError) as error:
                    ResearchDraft.model_validate({**legacy, field: value})
                self.assertEqual(error.exception.errors()[0]["loc"], (field,))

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

    def test_empty_search_needs_a_second_approved_query_before_recovery(self):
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
                engine = Researcher(search, model)
                meeting = {"id": "m1", "data_scope": "real", "state": "active"}
                question = {"title": "冷门长尾词 A B C D", "public_query": "冷门长尾词 A B C D",
                            "public_query_origin": "owner", "evidence_need": "public"}
                first = engine.run(meeting, question, Mock())
                self.assertEqual(first["evidence_status"], "insufficient")
                self.assertEqual(calls, ["冷门长尾词 A B C D"])
                result = engine.run(meeting, {**question, "public_query": "Fun-ASR vocabulary_id"}, Mock())
            self.assertEqual(result["evidence_status"], "supported")
            self.assertEqual(calls, ["冷门长尾词 A B C D", "Fun-ASR vocabulary_id"])
            self.assertEqual(result["brief"]["follow_up_questions"], ["目前线上是否已创建定制热词表？"])


if __name__ == "__main__":
    unittest.main()
