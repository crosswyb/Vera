"""Search-provider integration regressions using synthetic data and no external traffic."""

import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from live.feishu_sync import _result_signature
from live.model_budget import ModelBudget
from live.original_evidence import official_source, target_for
from live.source_reader import KeenableSearch, Researcher, read_sources
from tests.test_new_search_transports import BODY, Response
from tests import test_meeting_model_consent as consent
from tests import test_provider_settings as fixtures


class ProviderResearchTest(unittest.TestCase):
    def test_query_batch_fetch_ranking_and_absence_of_snippets(self):
        with tempfile.TemporaryDirectory() as tmp:
            budget = ModelBudget(Path(tmp) / "usage.sqlite3", limit=8)
            self.addCleanup(budget.close)
            search = KeenableSearch("synthetic-key", budget)
            self.addCleanup(search.close)
            engine = Researcher(search, object())
            self.addCleanup(engine.close)
            fetches, queries = [], []
            title = "查证 GB/T 12345-2000 标准中的 Example 规范"
            # This real-scope route uses only a synthetic public query (no real meeting).
            def send(prepared, **_options):
                payload = json.loads(prepared.body)
                if "urls" in payload:
                    fetches.append(payload)
                    return Response({"status": "ok", "results": [
                        {"url": url, "status": "ok", "content": BODY} for url in payload["urls"]]})
                query = payload["query"]
                queries.append(query)
                index = {"GB/T 12345-2000 Example 说明": 1, "gb/t12345-2000 原文": 2,
                         "GB 12345-2000 Example official docs": 3}.get(query, 3)
                return Response({"results": [
                    {"url": f"https://fixture.invalid/{index}/{index+n}", "title": title,
                     "snippet": "synthetic-metadata-only"} for n in range(4)]})
            with patch("requests.Session.send", side_effect=send):
                result = engine.run({"data_scope": "real", "state": "active"},
                    {"title": title, "public_query": "GB/T 12345-2000 Example 说明"},
                    lambda _stage: None, search_dispatch=lambda: None)
            self.assertEqual(len(queries), 3)
            self.assertEqual(len(set(queries)), 3)
            self.assertEqual(len(fetches), 1)
            urls = fetches[0]["urls"]
            self.assertEqual(len(set(urls)), 6)
            self.assertEqual(fetches[0]["retrieval"]["max_age_hours"], -1)
            self.assertEqual(len(result["sources"]), 6)
            self.assertNotIn("synthetic-metadata-only", json.dumps(result))
            self.assertTrue(all(s["read_method"] == "keenable_search_fetched_content" for s in result["sources"]))
            self.assertFalse(result["claims"])  # Not an original national standard.

    def test_unknown_read_methods_and_non_contiguous_extracts(self):
        base = {"url": "https://fixture.invalid/a", "content": BODY}
        self.assertEqual(read_sources([base])[0]["read_method"], "deepseek_search_returned_content")
        for method in (None, [], "future"):
            self.assertFalse(read_sources([{**base, "read_method": method}], include_metadata=True))
        method = "perplexity_search_returned_extract"
        for gap in (" ... ", "…", "\n"):
            self.assertFalse(read_sources([{**base, "read_method": method, "content": "a" * 35 + gap + "b" * 35}]))
            text = "a" * 90 + gap + "b" * 81
            src = read_sources([{**base, "read_method": method, "content": text}])[0]
            self.assertEqual(src["text"], text)
            target = target_for({"title": "请核实 GB/T 12345-2000 原文"})
            self.assertEqual(official_source(target, src)[1], "unverified")
        def signature(m):
            return _result_signature({"title": "Public fixture", "result": {"sources": [{**base, "read_method": m}]}})
        self.assertNotEqual(signature(method), signature("exa_search_returned_text"))
        self.assertEqual(signature(None), signature("deepseek_search_returned_content"))

    def test_metadata_only_source_upgrades_when_full_body_arrives_later(self):
        url = "https://fixture.invalid/standard-doc"
        sources = read_sources([
            {"url": url, "title": "Metadata Only", "content": "", "read_method": "deepseek_search_returned_content"},
            {"url": url, "title": "Full Body", "content": BODY, "read_method": "exa_search_returned_text"},
        ], include_metadata=True)
        self.assertEqual(len(sources), 1)
        self.assertEqual(sources[0]["read_status"], "read")
        self.assertEqual(sources[0]["read_method"], "exa_search_returned_text")
        self.assertTrue(sources[0]["content_hash"])
        self.assertIn(BODY[:40], sources[0]["text"])
        # Later metadata-only item must never downgrade an already-read source.
        again = read_sources([
            {"url": url, "title": "Full Body", "content": BODY, "read_method": "exa_search_returned_text"},
            {"url": url, "title": "Metadata Only", "content": "", "read_method": "deepseek_search_returned_content"},
        ], include_metadata=True)
        self.assertEqual(again[0]["read_status"], "read")
        self.assertEqual(again[0]["read_method"], "exa_search_returned_text")

    def test_only_owner_query_is_sent_without_private_title_or_fallback(self):
        class Search:
            supports_multi_query = True
            def __init__(self):
                self.queries = []
            def search(self, query):
                self.queries.append(query)
                return []
        search = Search()
        engine = Researcher(search, object())
        self.addCleanup(engine.close)
        engine.run({"data_scope": "real", "state": "active"}, {
            "title": "内部代号 SyntheticUnapproved 进度", "public_query_origin": "owner",
            "web_search_requested": True, "public_query": "approved 公开 query one two three"
        }, lambda _: None)
        self.assertEqual(search.queries, ["approved 公开 query one two three"])


class KeenableMeetingDispatchTest(unittest.TestCase):
    # Exercise the production Flask endpoint, real-scope permissions, pinned
    # runtime client and SQLite usage ledger; only transport is substituted.
    draft = fixtures.ProviderSettingsTest.draft
    save = fixtures.ProviderSettingsTest.save
    recipient = consent.MeetingModelConsent.recipient
    search_recipient = consent.MeetingModelConsent.search_recipient
    create = consent.MeetingModelConsent.create
    grant = consent.MeetingModelConsent.grant

    def setUp(self):
        consent.MeetingModelConsent.setUp(self)

    def test_revoke_after_candidate_search_stops_fetch_and_publication(self):
        from live.workbench_contracts import NewQuestion
        draft = self.draft()
        draft["search"].update(provider="keenable", base_url="https://gateway.invalid/team",
                              api_key="synthetic-keenable", use_model_key=False)
        self.assertEqual(self.save(draft).status_code, 200)
        self.assertEqual(self.grant(self.original).status_code, 200)
        self.wb.question(self.owner, self.mid, NewQuestion(title="合成查证",
                         public_query="public synthetic fixture", web_search_requested=True))
        work = self.wb.claim(self.agent)
        def revoke(prepared, **_options):
            self.assertTrue(prepared.url.endswith("/v1/search"))
            self.assertEqual(self.grant(self.original, search=False).status_code, 200)
            return Response({"results": [{"url": "https://fixture.invalid/public", "snippet": "locator"}]})
        self.send.side_effect = revoke
        self.runtime._research(self.agent, work)
        self.assertEqual(self.send.call_count, 1)
        snap = self.wb.snapshot(self.owner, self.mid)
        self.assertIsNone(snap["questions"][-1].get("result"))
        with sqlite3.connect(self.runtime.researcher.search.budget.path) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM requests").fetchone()[0], 1)
