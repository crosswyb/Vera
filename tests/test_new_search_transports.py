"""Offline provider request contracts, accounting, and evidence boundaries."""

import json
import sqlite3
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler
from tests.loopback_http import LoopbackThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

import requests

from live.model_budget import ModelBudget, ModelBudgetExhausted
from live.model_transport import ModelRequestError
from live.source_reader import (
    build_search_client, KeenableSearch, SearchOutcomeUnknown, read_sources,
)

BODY = "Synthetic returned page contains the exact statement for testing. " * 4
URL = "https://fixture.invalid/page"
QUERY = "synthetic public query"


class Response:
    def __init__(self, data, status=200, raw=None):
        self.status_code = status
        self.headers = {}
        self.raw = json.dumps(data).encode() if raw is None else raw

    def __enter__(self):
        return self

    def __exit__(self, *_):
        pass

    def iter_content(self, size):
        for i in range(0, len(self.raw), size):
            yield self.raw[i:i + size]


class ProviderTransportTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.budget = ModelBudget(Path(tmp.name) / "usage.sqlite3", limit="unlimited")
        self.addCleanup(self.budget.close)

    def client(self, provider, endpoint="https://gateway.invalid"):
        client = build_search_client(provider, "synthetic-key", self.budget, endpoint)
        self.addCleanup(client.close)
        return client

    def rows(self):
        with sqlite3.connect(self.budget.path) as db:
            return [json.loads(raw) for raw, in db.execute("SELECT usage FROM requests ORDER BY id")]

    def test_seven_request_contracts_and_read_methods(self):
        cases = [
            ("deepseek", {"results":[{"url":URL,"content":BODY}]}, "/v1/tools/search",
             "Authorization", "Bearer synthetic-key", "deepseek_search_returned_content"),
            ("tavily", {"results":[{"url":URL,"raw_content":BODY}]}, "/search",
             "Authorization", "Bearer synthetic-key", "tavily_search_returned_raw_content"),
            ("exa", {"results":[{"url":URL,"text":BODY}]}, "/search",
             "x-api-key", "synthetic-key", "exa_search_returned_text"),
            ("firecrawl", {"success":True,"data":{"web":[{"url":URL,"markdown":BODY}]}}, "/v2/search",
             "Authorization", "Bearer synthetic-key", "firecrawl_search_returned_markdown"),
            ("jina", {"code":200,"data":[{"url":URL,"content":BODY}]}, "/",
             "Authorization", "Bearer synthetic-key", "jina_search_returned_markdown"),
            ("perplexity", {"results":[{"url":URL,"snippet":BODY}]}, "/search",
             "Authorization", "Bearer synthetic-key", "perplexity_search_returned_extract"),
        ]
        for p, response, path, header, key, method in cases:
            with self.subTest(provider=p), patch("requests.Session.post", return_value=Response(response)) as call:
                search = self.client(p)
                sources = read_sources(search.search(QUERY))
                self.assertEqual(sources[0]["text"], BODY.strip())
                self.assertEqual(sources[0]["read_method"], method)
                self.assertEqual(call.call_args.args[0], "https://gateway.invalid" + path)
                self.assertEqual(call.call_args.kwargs["headers"][header], key)
                self.assertFalse(call.call_args.kwargs["allow_redirects"])
                self.assertEqual(call.call_count, 1)
        self.assertEqual(len(self.rows()), 6)

    def test_deepseek_cannot_spoof_provenance(self):
        with patch("requests.Session.post",return_value=Response({"results":[{"url":URL,
            "content":BODY,"read_method":"synthetic_fixture","read_status":"read","arbitrary":"ignore"}]})):
            records=self.client("deepseek").search(QUERY)
        self.assertEqual(records[0]["read_method"],"deepseek_search_returned_content")
        self.assertNotIn("arbitrary",records[0])
        self.assertNotIn("read_status",records[0])

    def test_fast_and_versioned_payload_options(self):
        for provider, endpoint, response, expected in [
            ("exa","https://gateway.invalid", {"results":[]}, {"maxAgeHours":-1, "livecrawlTimeout":10000}),
            ("firecrawl","https://gateway.invalid/v1", {"success":True,"data":[]}, {"formats":["markdown"],"onlyMainContent":True,"maxAge":604800000}),
            ("firecrawl","https://gateway.invalid/v2", {"success":True,"data":{"web":[]}}, {"formats":[{"type":"markdown"}],"onlyMainContent":True,"maxAge":604800000,"parsers":[]}),
        ]:
            with self.subTest(provider=provider, endpoint=endpoint), patch("requests.Session.post", return_value=Response(response)) as call:
                self.client(provider, endpoint).search(QUERY, fast=True)
                payload = call.call_args.kwargs["json"]
                for key, value in expected.items():
                    self.assertEqual(payload.get("contents", payload.get("scrapeOptions"))[key], value)
                self.assertEqual(call.call_count, 1)
        with patch("requests.Session.post", return_value=Response({"results":[]})) as call:
            self.client("perplexity").search(QUERY, fast=True)
            self.assertEqual(call.call_args.kwargs["json"]["max_tokens_per_page"],2048)
        with patch("requests.Session.post", return_value=Response({"data":[]})) as call:
            self.client("jina","https://gateway.invalid/tenant").search(QUERY)
            self.assertEqual(call.call_args.args[0],"https://gateway.invalid/tenant")
            self.assertEqual(call.call_args.kwargs["headers"]["X-Retain-Images"],"none")
            self.assertEqual(call.call_args.kwargs["headers"]["X-Max-Tokens"],"5000")

    def test_recipient_and_body_boundaries(self):
        for provider, response in [
            ("tavily",{"results":[{"url":URL,"content":BODY}]}),
            ("exa",{"results":[{"url":URL,"summary":BODY}]}),
            ("jina",{"data":[{"url":URL,"description":BODY}]}),
            ("firecrawl",{"success":True,"data":[{"url":URL,"description":BODY},
                {"url":URL,"markdown":BODY,"metadata":{"statusCode":403}}]}),
            ("perplexity",{"results":[{"url":URL,"snippet":"short"}]}),
        ]:
            with self.subTest(provider=provider), patch("requests.Session.post", return_value=Response(response)):
                self.assertEqual(read_sources(self.client(provider).search(QUERY)),[])
        search = self.client("keenable")
        with patch("requests.Session.post") as post, self.assertRaises(ValueError):
            search._post_json("https://other.invalid/v1/fetch", {})
        post.assert_not_called()

    def candidates(self, count):
        return [{"url":f"https://fixture.invalid/page{i}","title":str(i)} for i in range(count)]

    def miss(self, url):
        return {"url":url,"status":"no_content","error":{"status":404,"code":"not_stored","type":"invalid_request_error"}}

    def page(self,url):
        return {"url":url,"status":"ok","content":BODY}

    def test_keenable_batched_single_search_and_fetch(self):
        search = self.client("keenable")
        responses = [
            Response({"results":[{"url":"https://cards.keenable.ai/w/abc","snippet":BODY},
                {"url":URL,"snippet":"A locator, not evidence."}]}),
            Response({"status":"ok","results":[self.page(URL)]}),
        ]
        with patch("requests.Session.post", side_effect=responses) as calls:
            records = search.search(QUERY, fast=True)
        self.assertEqual(calls.call_count,2)
        self.assertEqual(calls.call_args_list[0].kwargs["json"]["disable_cards"],True)
        self.assertEqual(calls.call_args_list[0].kwargs["json"]["mode"],"realtime")
        fetch = calls.call_args_list[1]
        self.assertEqual(fetch.args[0],"https://gateway.invalid/v1/fetch")
        self.assertEqual(fetch.kwargs["headers"]["X-API-Key"],"synthetic-key")
        self.assertEqual(fetch.kwargs["json"]["urls"],[URL])
        self.assertEqual(fetch.kwargs["json"]["retrieval"]["max_age_hours"],-1)
        self.assertEqual(read_sources(records)[0]["read_method"],"keenable_search_fetched_content")
        self.assertNotIn("_rank_snippet",records[0])
        self.assertEqual(len(self.rows()),2)

    def test_keenable_batch_cap_and_index_miss_fallback_cap(self):
        search=self.client("keenable")
        candidates=self.candidates(8)
        responses=[
            Response({"status":"failed","results":[self.miss(c["url"]) for c in candidates[:6]]}),
            Response({"status":"ok","results":[self.page(c["url"]) for c in candidates[:4]]}),
        ]
        with patch("requests.Session.post",side_effect=responses) as calls:
            results=search.fetch_pages(candidates[:2]+candidates[:1]+candidates[2:])
        self.assertEqual(len(results),4)
        self.assertEqual(calls.call_count,2)
        self.assertEqual(calls.call_args_list[0].kwargs["json"]["urls"],[c["url"] for c in candidates[:6]])
        self.assertEqual(calls.call_args_list[1].kwargs["json"]["urls"],[c["url"] for c in candidates[:4]])
        self.assertEqual(calls.call_args_list[1].kwargs["json"]["retrieval"]["max_age_hours"],168)
        self.assertEqual(len(self.rows()),2)

    def test_keenable_partial_does_not_retry_and_mismatch_rejected(self):
        candidates=self.candidates(2)
        first, second=[c["url"] for c in candidates]
        responses=[
            Response({"status":"partial","results":[self.page(first),self.miss(second)]}),
            Response({"status":"ok","results":[self.page(second),self.page(first)]}),
            Response({"status":"ok","results":[self.page(first),self.page("https://unrequested.invalid/")]}),
        ]
        search=self.client("keenable")
        with patch("requests.Session.post",side_effect=responses) as calls:
            self.assertEqual(len(search.fetch_pages(candidates)),1)
            self.assertEqual(search.fetch_pages(candidates),[])
            # Carbon B1: an unrequested URL cannot borrow another identity,
            # but the unchanged exact-position page remains valid evidence.
            self.assertEqual([item["url"] for item in search.fetch_pages(candidates)],[first])
        self.assertEqual(calls.call_count,3)

    def test_known_upstream_restriction_is_not_auth_error_or_retry(self):
        for status, code in [(403,"target_blocked"),(422,"target_paywalled")]:
            with self.subTest(status=status), patch("requests.Session.post",return_value=Response(
                {"type":"target_error","code":code,"message":"synthetic secret"},status)) as calls:
                search = self.client("keenable")
                self.assertEqual(search.fetch_pages(self.candidates(1)),[])
                self.assertEqual(calls.call_count,1)
        with patch("requests.Session.post",return_value=Response({"code":"invalid_api_key","type":"authentication_error"},403)) as calls:
            with self.assertRaises(ModelRequestError):
                self.client("keenable").fetch_pages(self.candidates(1))
            self.assertEqual(calls.call_count,1)

    def test_revocation_and_budget_before_second_real_send(self):
        search=self.client("keenable")
        permitted=[True]
        def guard():
            if not permitted[0]:
                raise PermissionError("revoked")
        def send(*args, **kwargs):
            permitted[0]=False
            return Response({"results":[{"url":URL}]})
        with patch("requests.Session.send",side_effect=send) as calls:
            with self.assertRaises(PermissionError):
                search.search(QUERY,before_dispatch=guard)
        self.assertEqual(calls.call_count,1)
        self.assertEqual(len(self.rows()),1)
        limited=ModelBudget(Path(self.budget.path).parent/"limited.sqlite3",limit=1)
        self.addCleanup(limited.close)
        search=KeenableSearch("fixture",limited,"https://gateway.invalid")
        self.addCleanup(search.close)
        with patch("requests.Session.post",return_value=Response({"results":[{"url":URL}]})) as calls:
            with self.assertRaises(ModelBudgetExhausted):
                search.search(QUERY)
        self.assertEqual(calls.call_count,1)

    def test_real_loopback_http_all_seven_and_jina_concurrency(self):
        calls, lock = [], threading.Lock()
        active = [0, 0]
        jina_concurrent = False
        jina_concurrent_seen = 0
        jina_pair_barrier = threading.Barrier(2, timeout=2.0)
        result = self.page(URL)
        routes = {
            "/deepseek/v1/tools/search": {"results":[{"url":URL,"content":BODY}]},
            "/tavily/search": {"results":[{"url":URL,"raw_content":BODY}]},
            "/keenable/v1/search": {"results":[{"url":URL,"snippet":"locator"}]},
            "/keenable/v1/fetch": {"status":"ok","results":[result]},
            "/exa/search": {"results":[{"url":URL,"text":BODY}]},
            "/firecrawl/v2/search": {"success":True,"data":{"web":[{"url":URL,"markdown":BODY}]}},
            "/jina": {"data":[{"url":URL,"content":BODY}]},
            "/perplexity/search": {"results":[{"url":URL,"snippet":BODY}]},
        }

        class Handler(BaseHTTPRequestHandler):
            def log_message(self,*args):
                pass

            def do_POST(self):
                nonlocal jina_concurrent_seen
                data=json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                use_barrier = False
                with lock:
                    calls.append((self.path, dict(self.headers), data))
                    if self.path == "/jina":
                        active[0]+=1
                        active[1]=max(active)
                        if jina_concurrent:
                            jina_concurrent_seen += 1
                            use_barrier = jina_concurrent_seen <= 2
                if use_barrier:
                    jina_pair_barrier.wait()
                raw=json.dumps(routes[self.path]).encode()
                self.send_response(200)
                self.send_header("Content-Length",str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)
                with lock:
                    if self.path == "/jina":
                        active[0]-=1

        class BoundedLoopbackServer(LoopbackThreadingHTTPServer):
            request_queue_size = 64
            daemon_threads = True

        server=BoundedLoopbackServer(("127.0.0.1",0),Handler)
        worker=threading.Thread(target=server.serve_forever,kwargs={"poll_interval":0.01},daemon=True)
        worker.start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        endpoint=f"http://127.0.0.1:{server.server_port}"
        for provider in ("deepseek","tavily","keenable","exa","firecrawl","jina","perplexity"):
            client=self.client(provider,endpoint+"/"+provider)
            sources=read_sources(client.search(QUERY,before_dispatch=lambda:None))
            self.assertEqual(sources[0]["text"],BODY.strip())
        self.assertEqual(len(calls),8)
        self.assertEqual(len(self.rows()),8)
        for path,headers,data in calls:
            normalized={k.lower():v for k,v in headers.items()}
            if path.startswith(("/keenable","/exa")):
                self.assertEqual(normalized["x-api-key"],"synthetic-key")
                self.assertNotIn("authorization",normalized)
            else:
                self.assertEqual(normalized["authorization"],"Bearer synthetic-key")
        jina_concurrent = True
        jina=self.client("jina",endpoint+"/jina")
        with ThreadPoolExecutor(max_workers=5) as pool:
            self.assertEqual(len(list(pool.map(jina.search,[f"synthetic {i}" for i in range(5)]))),5)
        self.assertLessEqual(active[1],2)
        self.assertEqual(len(calls),13)
        self.assertEqual(len(self.rows()),13)

    def test_http_200_failed_envelope_and_item_diagnostics_never_cached(self):
        for provider, response in [
            ("deepseek", {"status":"failed","results":[{"url":URL,"content":BODY}]}),
            ("tavily", {"error":{"code":"insufficient_credits","status":402},"results":[{"url":URL,"raw_content":BODY}]}),
            ("exa", {"status":"failed","results":[{"url":URL,"text":BODY}]}),
            ("firecrawl", {"success":False,"data":[{"url":URL,"markdown":BODY}]}),
            ("jina", {"code":200,"status":"failed","data":[{"url":URL,"content":BODY}]}),
            ("perplexity", {"error":"service unavailable","results":[{"url":URL,"snippet":BODY}]}),
        ]:
            with self.subTest(provider=provider), patch("requests.Session.post",return_value=Response(response)) as calls:
                search=self.client(provider)
                for _ in range(2):
                    with self.assertRaises(RuntimeError):
                        search.search(QUERY)
                self.assertEqual(calls.call_count,2)
        response={"results":[{"url":URL,"text":BODY,"error":{"status":401,"code":"invalid_api_key"}}]}
        with patch("requests.Session.post",return_value=Response(response)) as calls:
            search=self.client("exa")
            for _ in range(2):
                with self.assertRaises(ModelRequestError):
                    search.search(QUERY)
            self.assertEqual(calls.call_count,2)
        for status,code in [(401,"invalid_api_key"),(402,"insufficient_credits"),(429,"rate_limit_exceeded"),(504,"target_timeout")]:
            with self.subTest(status=status):
                candidate=self.candidates(1)[0]
                page={"url":candidate["url"],"status":"failed","error":{"status":status,"code":code},"content":BODY}
                search=self.client("keenable")
                with patch("requests.Session.post",return_value=Response({"status":"failed","results":[page]})) as calls:
                    for _ in range(2):
                        with self.assertRaises(ModelRequestError):
                            search.fetch_pages([candidate])
                    self.assertEqual(calls.call_count,2)
        with patch("requests.Session.post",return_value=Response({"type":"invalid_request_error","code":"not_stored"},404)) as calls:
            with self.assertRaises(ModelRequestError):
                self.client("keenable").fetch_pages(self.candidates(1))
            self.assertEqual(calls.call_count,1)

    def test_keenable_non_string_metadata_and_retry_revocation(self):
        search=self.client("keenable")
        with patch("requests.Session.post",return_value=Response({"results":[{"url":URL,"title":42,"published_at":{},"snippet":[]}] })):
            candidates=search.search_candidates(QUERY)
        self.assertEqual(candidates,[{"url":URL,"title":None,"date":None,"_rank_snippet":""}])
        allowed=[True]
        def guard():
            if not allowed[0]:
                raise PermissionError("revoked")
        def send(*args, **kwargs):
            allowed[0]=False
            return Response({"status":"failed","results":[self.miss(URL)]})
        with patch("requests.Session.send",side_effect=send) as calls:
            with self.assertRaises(PermissionError):
                search.fetch_pages(candidates,before_dispatch=guard)
        self.assertEqual(calls.call_count,1)

    def test_cache_authorization_and_transport_errors(self):
        search=self.client("exa")
        with patch("requests.Session.send",return_value=Response({"results":[{"url":URL,"text":BODY}]})) as send:
            search.search(QUERY,before_dispatch=lambda:None)
            with self.assertRaises(PermissionError):
                def revoked():
                    raise PermissionError("revoked")
                search.search(QUERY,before_dispatch=revoked)
        self.assertEqual(send.call_count,1)
        for status in (302,401,402,403,429,503):
            with self.subTest(status=status), patch("requests.Session.post",return_value=Response({"message":"synthetic-key"},status)) as calls:
                with self.assertRaises(ModelRequestError) as error:
                    self.client("exa").search(QUERY)
                self.assertNotIn("synthetic-key",str(error.exception))
                self.assertEqual(calls.call_count,1)
        for response in (Response({},raw=b"x"*1_000_001),):
            with patch("requests.Session.post",return_value=response) as calls:
                with self.assertRaises(SearchOutcomeUnknown):
                    self.client("exa").search(QUERY)
                self.assertEqual(calls.call_count,1)
        with patch("requests.Session.post",side_effect=requests.ReadTimeout("synthetic-key")) as calls:
            with self.assertRaises(SearchOutcomeUnknown):
                self.client("exa").search(QUERY)
            self.assertEqual(calls.call_count,1)
        self.assertEqual(self.rows()[-1]["state"],"outcome_unknown")


if __name__ == "__main__":
    unittest.main()
