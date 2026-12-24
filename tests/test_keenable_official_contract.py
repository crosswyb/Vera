"""Synthetic responses using the documented Keenable error code/type/status matrix.

Contract references: https://docs.keenable.ai/errors and
https://docs.keenable.ai/api-reference/fetch-post. No provider call is made.
"""
from unittest import TestCase
from unittest.mock import patch
from live.search_providers import KeenableSearch, SearchOutcomeUnknown
from live.model_transport import ModelRequestError
from tests.test_new_search_transports import Response

URLS = [f"https://fixture.invalid/example-{i}" for i in range(6)]
CANDIDATES = [{"url": url, "title": str(i)} for i, url in enumerate(URLS)]
BODY = "Synthetic original statement for demonstrating provider response attribution. " * 3


def good(i):
    return {"url": URLS[i], "status": "ok", "content": BODY + str(i)}


def error(i, status, code, kind, item_status="no_content", param=None):
    detail = {"status": status, "code": code, "type": kind, "retryable": False}
    if param is not None:
        detail["param"] = param
    return {"url": URLS[i], "status": item_status, "error": detail}


def missed(i):
    return error(i, 404, "not_stored", "invalid_request_error")


class KeenableOfficialContractTests(TestCase):
    def setUp(self):
        self.search = KeenableSearch("fixture-key", None)
        self.addCleanup(self.search.close)

    def batch(self, pages, status="partial"):
        return {"status": status, "results": pages}

    def test_one_miss_keeps_other_two_without_retry(self):
        with patch.object(self.search, "_post_json", return_value=self.batch([good(0), missed(1), good(2)])) as post:
            result = self.search.fetch_pages(CANDIDATES[:3])
        self.assertEqual([r["url"] for r in result], [URLS[0], URLS[2]])
        self.assertEqual(post.call_count, 1)

    def test_all_index_misses_retry_four_once(self):
        with patch.object(self.search, "_post_json", side_effect=[
            self.batch([missed(i) for i in range(6)], "failed"),
            self.batch([good(i) for i in range(4)], "ok"),
        ]) as post:
            result = self.search.fetch_pages(CANDIDATES)
        self.assertEqual([r["url"] for r in result], URLS[:4])
        self.assertEqual(post.call_count, 2)
        self.assertEqual(post.call_args_list[1].args[1]["retrieval"], {"max_age_hours": 168})

    def test_invalid_batch_url_isolated(self):
        for status, code, kind in [(400, "invalid_parameter", "invalid_request_error"),
                                   (403, "private_url_not_allowed", "permission_error")]:
            with self.subTest(code=code):
                invalid = error(1, status, code, kind, "invalid_url", "urls[1]")
                with patch.object(self.search, "_post_json", return_value=self.batch([good(0), invalid, good(2)])) as post:
                    result = self.search.fetch_pages(CANDIDATES[:3])
                self.assertEqual([r["url"] for r in result], [URLS[0], URLS[2]])
                self.assertEqual(post.call_count, 1)

    def test_invalid_url_not_in_correct_position_or_ambiguous_type_fails(self):
        for invalid in [
            error(1,400,"invalid_parameter","invalid_request_error","invalid_url","urls[0]"),
            error(1,400,"invalid_parameter","invalid_request_error","invalid_url"),
            error(1,403,"private_url_not_allowed","invalid_request_error","invalid_url","urls[1]"),
            error(1,400,"invalid_parameter","invalid_request_error","failed","urls[1]"),
            error(1,404,"not_stored","target_error"),
            error(1,404,"not_stored","invalid_request_error","failed"),
        ]:
            with self.subTest(invalid=invalid), patch.object(self.search,"_post_json",return_value=self.batch([good(0),invalid,good(2)])) as post:
                with self.assertRaises(ModelRequestError):
                    self.search.fetch_pages(CANDIDATES[:3])
                self.assertEqual(post.call_count,1)

    def test_target_rate_limited_is_not_a_service_limit_or_an_index_miss(self):
        cases = [
            ("failed", "target_rate_limited", "target_error", True),
            ("failed", "fetch_rate_limited", "rate_limit_error", False),
            ("failed", "rate_limit_exceeded", "rate_limit_error", False),
            ("no_content", "target_rate_limited", "target_error", False),
            ("failed", "target_rate_limited", None, False),
        ]
        for item, code, kind, keep_others in cases:
            with self.subTest(item=item, code=code, kind=kind):
                record = error(1, 429, code, kind, item)
                with patch.object(self.search, "_post_json", return_value=self.batch([good(0), record, good(2)])) as post:
                    if keep_others:
                        result = self.search.fetch_pages(CANDIDATES[:3])
                        self.assertEqual([r["url"] for r in result], [URLS[0], URLS[2]])
                    else:
                        with self.assertRaises(ModelRequestError):
                            self.search.fetch_pages(CANDIDATES[:3])
                    self.assertEqual(post.call_count, 1)

    def test_whole_http_invalid_url_not_downgraded(self):
        for status, code, kind in [(400,"invalid_parameter","invalid_request_error"),
                                   (403,"private_url_not_allowed","permission_error"),
                                   (404,"not_stored","invalid_request_error")]:
            with self.subTest(status=status):
                exc=self.search._http_error(Response({"type":kind,"code":code,"param":"urls[0]"},status), self.search.fetch_endpoint)
                self.assertEqual(type(exc),ModelRequestError)
                self.assertEqual(exc.status,status)

    def test_keenable_prefetch_dedup_preserves_document_query_ids_and_strips_tracking(self):
        from live.source_reader import Researcher, _canonical_source_key

        url1 = "https://fixture.invalid/document?id=1"
        url2 = "https://fixture.invalid/document?id=2"
        url1_tracked = "https://fixture.invalid/document?id=1&utm_source=digest&fbclid=abc123"
        self.assertNotEqual(_canonical_source_key({"url": url1}), _canonical_source_key({"url": url2}))
        self.assertEqual(_canonical_source_key({"url": url1}), _canonical_source_key({"url": url1_tracked}))

        fetched = []

        def fake_fetch_pages(candidates, **options):
            fetched.extend(c["url"] for c in candidates)
            return []

        engine = Researcher(self.search, object())
        self.addCleanup(engine.close)
        with patch.object(
            self.search,
            "search_candidates",
            return_value=[
                {"url": url1, "title": "Doc 1", "_rank_snippet": "doc 1"},
                {"url": url1_tracked, "title": "Doc 1 tracked", "_rank_snippet": "doc 1 tracked"},
                {"url": url2, "title": "Doc 2", "_rank_snippet": "doc 2"},
            ],
        ), patch.object(self.search, "fetch_pages", side_effect=fake_fetch_pages):
            engine.run(
                {"data_scope": "real", "state": "active"},
                {"title": "Compare doc 1 and doc 2", "public_query": "doc 1 doc 2"},
                lambda _stage: None,
                search_dispatch=lambda: None,
            )
        self.assertEqual(fetched, [url1, url2])
