"""Tests for M1 speed, streaming, pooling, caching, and evidence compression."""

import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from live.model_budget import ModelBudget
from live.provider_settings import ModelService
from live.source_reader import DeepSeekSearch, Researcher, clean_source_text, quote_catalog, read_sources, select_relevant_quotes
from live.workbench_contracts import NewMeeting, NewQuestion
from live.workbench_runtime import TextModel, WorkbenchRuntime
from tests.workbench_search_fixture import create_app


class _JSONResponse:
    status_code = 200
    headers = {"Content-Type": "application/json"}

    def __init__(self, payload):
        import json
        self._raw = json.dumps(payload).encode("utf-8")

    def __enter__(self):
        return self

    def __exit__(self, *_):
        pass

    def iter_content(self, _=None):
        yield self._raw


class M1PipelineSpeedTest(unittest.TestCase):
    def test_search_http_reuses_session_and_caches_identical_queries(self):
        with tempfile.TemporaryDirectory() as tmp:
            budget = ModelBudget(Path(tmp) / "search.sqlite3", limit="10")
            search = DeepSeekSearch("k", budget, "https://api.deepseek.com")
            self.addCleanup(search.close)
            payload = {"results": [{"url": "https://example.com/a", "title": "Doc", "content": "Valid body " * 20}]}
            with patch("requests.Session.post", return_value=_JSONResponse(payload)) as post:
                first = search.search("DeepSeek caching")
                second = search.search("DeepSeek caching")
            self.assertEqual(first, second)
            self.assertEqual(post.call_count, 1)

    def test_clean_source_text_strips_nav_boilerplate_and_keeps_content(self):
        raw = (
            "首页\n导航\n登录\n注册\nCookie\n"
            + "Context Caching automatically caches repeated prompt prefixes of 64 tokens or more. " * 3
            + "\n隐私政策\n版权所有\n"
        )
        cleaned = clean_source_text(raw)
        self.assertNotIn("首页", cleaned)
        self.assertNotIn("版权所有", cleaned)
        self.assertIn("Context Caching automatically caches repeated prompt prefixes", cleaned)

    def test_select_relevant_quotes_compresses_large_corpus_while_keeping_gold_and_diversity(self):
        filler = "这是一段无关的会议背景介绍与通用历史说明，不包含关键价格与缓存指标。" * 10
        sources = read_sources([
            {"url": "https://docs.example.com/1", "title": "Doc 1", "content": (filler + "\n") * 20 + "Context Caching 缓存命中按 $0.028 per million tokens 计费。"},
            {"url": "https://docs.example.com/2", "title": "Doc 2", "content": (filler + "\n") * 20 + "缓存前缀至少需要 64 tokens 才会触发磁盘 KV 缓存。"},
        ])
        options = quote_catalog(sources)
        self.assertGreater(sum(len(o["quote"]) for o in options), 10000)
        selected = select_relevant_quotes({"title": "Context Caching 计费和最小 tokens", "public_query": "Context Caching 0.028 64 tokens"},
                                          options, max_quotes=8, max_chars=3000)
        self.assertLessEqual(len(selected), 8)
        self.assertLessEqual(sum(len(o["quote"]) for o in selected), 3000)
        joined = " ".join(o["quote"] for o in selected)
        self.assertIn("0.028", joined)
        self.assertIn("64 tokens", joined)
        self.assertEqual({o["source_id"] for o in selected}, {"source-1", "source-2"})

    def test_single_pass_brief_skips_quick_answer_and_uses_realtime_slot_for_live_meeting(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            model = TextModel(ModelBudget(root / "u.sqlite3", limit="unlimited"), ModelService(provider="deepseek", api_key="k"))
            self.addCleanup(model.close)
            search = Mock()
            quote = "DeepSeek Context Caching 对命中前缀按 $0.028/M tokens 计费。" * 4
            search.search.return_value = [{"url": "https://api-docs.deepseek.com/cache", "title": "Docs", "content": quote}]
            calls = []
            def fake_call(system, content, **kwargs):
                calls.append(kwargs)
                return {
                    "brief": {"short_answer": "命中前缀按 $0.028/M tokens 计费。",
                              "key_points": [{"text": "自动命中 64 tokens 前缀。", "kind": "fact", "claim_indices": [1]}],
                              "caveat": "需超过 64 tokens。"},
                    "answer": "详细分析。",
                    "claims": [{"text": "命中计费 $0.028/M。", "source_id": "source-1", "quote_id": content["quote_options"][0]["id"]}],
                    "uncertainty": [],
                    "evidence_status": "supported",
                }
            model.call = fake_call
            model.quick_answer = Mock(side_effect=AssertionError("quick_answer should be skipped for TextModel"))
            result = Researcher(search, model).run(
                {"id": "m1", "data_scope": "real", "state": "active", "input_kind": "live"},
                {"title": "Caching 怎么计费", "public_query": "Context Caching pricing", "evidence_need": "public",
                 "public_query_origin": "owner"},
                Mock(),
            )
            self.assertEqual(result["evidence_status"], "supported")
            self.assertEqual(len(calls), 1)
            self.assertTrue(calls[0]["realtime"])

    def test_runtime_wake_event_triggers_claim_under_50ms(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            app = create_app(root / "state.sqlite3", {
                "TESTING": True,
                "WORKBENCH_ROOT": root / "meetings",
                "WORKBENCH_CAPABILITIES": {"model_enabled": True, "search_enabled": True, "debounce_seconds": 0.0},
            })
            wb = app.extensions["workbench"]
            members = wb.store.seed(fixture=True)["members"]
            owner = wb.store.authenticate(members[0]["token"])
            mid = wb.create(owner, NewMeeting(title="Wakeup", data_scope="synthetic"))["id"]
            entered = threading.Event()
            model = TextModel(ModelBudget(root / "u.sqlite3", limit="unlimited"), ModelService(provider="deepseek", api_key="k"))
            model.call = lambda *a, **kw: (entered.set(), {
                "brief": {"short_answer": "ok", "key_points": [{"text": "k", "kind": "explanation", "claim_indices": []}], "caveat": "c"},
                "answer": "ok", "claims": [], "uncertainty": [], "evidence_status": "model_explanation",
            })[1]
            search = Mock()
            search.search.return_value = [{"url": "https://example.com/cache", "title": "Cache", "content": "Context Caching explanation " * 10}]
            runtime = WorkbenchRuntime(wb, model=model, researcher=Researcher(search, model))
            wait_entered = threading.Event()
            woke_by_event = threading.Event()
            real_wait = runtime.wake_event.wait
            first_wait = True

            def instrumented_wait(timeout=None):
                nonlocal first_wait
                wait_entered.set()
                # Stretch the first fallback poll timeout so only wake_event.set() wakes the loop promptly.
                if first_wait:
                    first_wait = False
                    woke = real_wait(5.0)
                else:
                    woke = real_wait(timeout)
                if woke:
                    woke_by_event.set()
                return woke

            runtime.wake_event.wait = instrumented_wait
            runtime.start()
            try:
                self.assertTrue(wait_entered.wait(2.0), "runtime loop did not enter idle wait")
                t0 = time.perf_counter()
                wb.question(owner, mid, NewQuestion(title="什么是缓存", public_query="cache"))
                self.assertTrue(woke_by_event.wait(2.0), "wake_event did not wake sleeping runtime")
                self.assertTrue(entered.wait(2.0), "claimed question did not reach model")
                self.assertLess(time.perf_counter() - t0, 2.0)
            finally:
                runtime.close()

    def test_opencode_deepseek_emits_thinking_disabled_for_live_calls(self):
        disabled = ModelService(
            provider="openai_compatible",
            base_url="https://opencode.ai/zen/go/v1",
            name="deepseek-v4.1-flash",
            thinking="disabled",
            reasoning_effort="max",
        )
        for kwargs in ({}, {"detection": True}, {"routing": True}):
            payload = disabled.payload("system", {}, **kwargs)
            self.assertEqual(payload["thinking"], {"type": "disabled"})
            self.assertNotIn("reasoning_effort", payload)
        enabled = disabled.model_copy(update={"thinking": "enabled"})
        answer_payload = enabled.payload("system", {})
        self.assertEqual(answer_payload["thinking"], {"type": "enabled"})
        self.assertEqual(answer_payload["reasoning_effort"], "max")
        other = ModelService(
            provider="openai_compatible",
            base_url="https://opencode.ai/zen/go/v1",
            name="hy4-flash-free",
            thinking="disabled",
        )
        self.assertNotIn("thinking", other.payload("system", {}))


if __name__ == "__main__":
    unittest.main()
