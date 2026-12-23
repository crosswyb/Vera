"""Carbon B1: exact-position source attribution and target/service isolation."""
from unittest import TestCase
from unittest.mock import patch
from live.search_providers import KeenableSearch, SearchOutcomeUnknown
from live.model_transport import ModelRequestError

BODY = "Confirmed synthetic page text; the fixture is never sent externally. " * 3
CANDIDATES = [{"url": f"https://fixture.invalid/page-{i}", "title": f"Title {i}"} for i in range(6)]


def good(i, url=None):
    return {"status": "ok", "url": url or CANDIDATES[i]["url"], "content": BODY + str(i)}


def failed(i, status, code, kind="target_error"):
    return {"status": "failed" if status in {429, 502, 504} else "no_content", "url": CANDIDATES[i]["url"],
            "error": {"status": status, "type": kind, "code": code}}


class KeenablePartialTests(TestCase):
    def setUp(self):
        self.search = KeenableSearch("fixture-key", None)
        self.addCleanup(self.search.close)

    def fetch(self, pages, status="partial", count=3):
        with patch.object(self.search, "_post_json", return_value={"status": status, "results": pages}) as post:
            result = self.search.fetch_pages(CANDIDATES[:count])
        self.assertEqual(post.call_count, 1)
        return result

    def test_exact_target_codes_isolate_page_only(self):
        for status, code in [(502, "target_unreachable"), (504, "target_timeout"), (429, "target_rate_limited")]:
            with self.subTest(status=status):
                result = self.fetch([good(0), failed(1, status, code), good(2)])
                self.assertEqual([r["url"] for r in result], [CANDIDATES[0]["url"], CANDIDATES[2]["url"]])
                self.assertEqual([r["title"] for r in result], ["Title 0", "Title 2"])

    def test_redirect_or_fragment_mismatch_isolated_not_attributed(self):
        for wrong in ("https://unrequested.invalid/other", CANDIDATES[1]["url"]+"#changed", CANDIDATES[1]["url"]+"/"):
            with self.subTest(wrong=wrong):
                result = self.fetch([good(0), good(1, wrong), good(2)], status="ok")
                self.assertEqual([r["url"] for r in result], [CANDIDATES[0]["url"], CANDIDATES[2]["url"]])
                self.assertEqual([r["title"] for r in result], ["Title 0", "Title 2"])

    def test_wrong_position_not_repaired_by_searching_urls(self):
        result = self.fetch([good(2), good(1), good(0)], status="ok")
        self.assertEqual([r["url"] for r in result], [CANDIDATES[1]["url"]])

    def test_missing_or_outer_status_mismatch_rejects_whole_batch(self):
        with self.assertRaisesRegex(RuntimeError, "contract rejected"):
            self.fetch([good(0), good(1)], status="ok")
        with self.assertRaisesRegex(RuntimeError, "contract rejected"):
            self.fetch([good(0), good(1), good(2)], status="partial")
        # Only a recognized target HTTP error from the transport can downgrade
        # a whole batch. A similarly named gateway field provides no authority.
        with patch.object(self.search, "_post_json", return_value={
                "target_unavailable": True, "error": {"status": 402, "code": "insufficient_credits"}}):
            with self.assertRaises(ModelRequestError):
                self.search.fetch_pages(CANDIDATES[:1])

    def test_service_error_with_matching_target_code_not_downgraded(self):
        for status, code, kind in [(401,"invalid_api_key","authentication_error"),
                                   (402,"insufficient_credits","billing_error"),
                                   (429,"rate_limit_exceeded","target_error"),
                                   (504,"target_timeout","provider_error"),
                                   (503,"target_unreachable","target_error"),
                                   (502,"target_timeout","target_error")]:
            with self.subTest(status=status,code=code,kind=kind):
                with self.assertRaises(ModelRequestError):
                    self.fetch([good(0),failed(1,status,code,kind),good(2)])
        with self.assertRaises(SearchOutcomeUnknown):
            self.fetch([good(0),failed(1,400,"outcome_unknown","provider_error"),good(2)])

    def test_explicit_index_misses_only_fallback_no_more_than_four(self):
        initial=[failed(i,404,"not_stored","invalid_request_error") for i in range(6)]
        initial[0]=failed(0,504,"target_timeout")
        initial[1]=failed(1,403,"target_blocked")
        with patch.object(self.search,"_post_json",side_effect=[
            {"status":"failed","results":initial},
            {"status":"ok","results":[good(i) for i in range(2,6)]},
        ]) as post:
            results=self.search.fetch_pages(CANDIDATES)
        self.assertEqual(len(results),4)
        self.assertEqual(post.call_count,2)
        self.assertEqual(post.call_args_list[1].args[1]["urls"],[x["url"] for x in CANDIDATES[2:]])
        self.assertEqual(post.call_args_list[1].args[1]["retrieval"]["max_age_hours"],168)
