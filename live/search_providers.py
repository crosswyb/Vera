"""Bounded, credential-bound search transport and provider response adapters.

Result URLs are data. Only Keenable's configured fetch API receives selected
URLs; this process never opens a result page or follows a redirect.
"""

import ipaddress
import json
import re
import socket
import threading
import time
from collections import OrderedDict
from urllib.parse import urlsplit

import requests
from requests.adapters import HTTPAdapter
from urllib3.connection import HTTPConnection as _Urllib3HTTPConnection

from live.failure_diagnostics import RequestOutcomeUnknown, describe_failure, request_details, transport_details
from live.model_transport import ModelSessions, ModelRequestError, model_http_error
from live.provider_settings import loopback_url, search_fetch_endpoint, search_request_endpoint


def _build_keepalive_socket_options():
    opts = list(getattr(_Urllib3HTTPConnection, "default_socket_options", ()))
    opts.append((socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1))
    if hasattr(socket, "TCP_KEEPALIVE"):
        opts.append((socket.IPPROTO_TCP, socket.TCP_KEEPALIVE, 15))
    elif hasattr(socket, "TCP_KEEPIDLE"):
        opts.append((socket.IPPROTO_TCP, socket.TCP_KEEPIDLE, 15))
    if hasattr(socket, "TCP_KEEPINTVL"):
        opts.append((socket.IPPROTO_TCP, socket.TCP_KEEPINTVL, 5))
    if hasattr(socket, "TCP_KEEPCNT"):
        opts.append((socket.IPPROTO_TCP, socket.TCP_KEEPCNT, 3))
    return opts


_KEEPALIVE_SOCKET_OPTIONS = tuple(_build_keepalive_socket_options())


class KeepAliveHTTPAdapter(HTTPAdapter):
    """Pooled HTTP adapter with TCP keepalive for fast mid-flight disconnect detection."""

    def __init__(self, *args, **kwargs):
        self._socket_options = list(_KEEPALIVE_SOCKET_OPTIONS)
        super().__init__(*args, **kwargs)

    def init_poolmanager(self, connections, maxsize, block=False, **pool_kwargs):
        pool_kwargs.setdefault("socket_options", self._socket_options)
        return super().init_poolmanager(connections, maxsize, block=block, **pool_kwargs)

    def proxy_manager_for(self, proxy, **proxy_kwargs):
        proxy_kwargs.setdefault("socket_options", self._socket_options)
        return super().proxy_manager_for(proxy, **proxy_kwargs)


def install_keepalive_adapter(session):
    if getattr(session, "_vera_keepalive_mounted", False):
        return session
    adapter = KeepAliveHTTPAdapter(pool_connections=8, pool_maxsize=16)
    session.mount("https://", adapter)
    session.mount("http://", adapter)
    session._vera_keepalive_mounted = True
    return session


def set_response_socket_timeout(response, timeout_seconds):
    if not timeout_seconds or timeout_seconds <= 0:
        return
    raw = getattr(response, "raw", None)
    if raw is None:
        return
    fp = getattr(raw, "_fp", None)
    sock = getattr(getattr(getattr(fp, "fp", None), "raw", None), "_sock", None)
    if sock is None:
        sock = getattr(getattr(raw, "_connection", None), "sock", None)
    if sock is not None and hasattr(sock, "settimeout"):
        try:
            sock.settimeout(timeout_seconds)
        except OSError:
            pass


_IPV6_LOCAL_NAT64 = ipaddress.ip_network("64:ff9b:1::/48")
_IPV6_WELL_KNOWN_NAT64 = ipaddress.ip_network("64:ff9b::/96")
_IPV6_SIIT_TRANSLATED = ipaddress.ip_network("::ffff:0:0:0/96")


def _embedded_ipv4_addresses(address):
    if not isinstance(address, ipaddress.IPv6Address):
        return ()
    extracted = []
    if address.ipv4_mapped is not None:
        extracted.append(address.ipv4_mapped)
    if address.sixtofour is not None:
        extracted.append(address.sixtofour)
    if address.teredo is not None:
        extracted.extend(address.teredo)
    if address in _IPV6_WELL_KNOWN_NAT64 or address in _IPV6_SIIT_TRANSLATED:
        extracted.append(ipaddress.IPv4Address(int(address) & 0xFFFFFFFF))
    return tuple(extracted)


def source_url(url):
    if not isinstance(url, str) or len(url) > 3000 or "\\" in url or any(ch.isspace() or ord(ch) < 32 for ch in url):
        raise ValueError("invalid public source URL")
    parsed = urlsplit(url)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname or parsed.username or parsed.password:
        raise ValueError("public HTTP(S) source required")
    host = parsed.hostname.lower().rstrip(".")
    if host in {"localhost", "metadata.google.internal"} or host.endswith((".local", ".localhost", ".internal")):
        raise ValueError("private source URL rejected")
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        # Do not resolve result URLs. Reject ambiguous legacy numeric forms
        # rather than let the downstream HTTP parser interpret them differently.
        try:
            socket.inet_aton(host)
        except OSError:
            if "." not in host or not re.fullmatch(r"[\w.\-]+", host):
                raise ValueError("unsupported source host") from None
        else:
            raise ValueError("ambiguous source host")
        address = None
    if address is not None:
        if getattr(address, "scope_id", None) or not address.is_global:
            raise ValueError("private source URL rejected")
        if isinstance(address, ipaddress.IPv6Address) and address in _IPV6_LOCAL_NAT64:
            raise ValueError("private source URL rejected")
        if any(not v4.is_global for v4 in _embedded_ipv4_addresses(address)):
            raise ValueError("private source URL rejected")
    if parsed.port not in {None, 80, 443}:
        raise ValueError("unsupported source URL")
    return url


class SearchOutcomeUnknown(RequestOutcomeUnknown):
    pass


_BOILERPLATE_LINE = re.compile(
    r"^(?:首页|导航|登录|注册|隐私政策|版权所有|联系我们|关于我们|网站地图|ICP备|公安网备|"
    r"Skip to content|Sign in|Log in|Cookie|Privacy Policy|Terms of Service|All rights reserved|"
    r"Copyright\s*©).*$", re.I
)


def clean_source_text(text):
    """Strip obvious boilerplate nav/footer lines while preserving exact verbatim spans."""
    if not isinstance(text, str) or len(text) < 200:
        return text or ""
    lines = text.splitlines()
    kept = []
    for line in lines:
        stripped = line.strip()
        if not stripped:
            continue
        if len(stripped) <= 45 and _BOILERPLATE_LINE.match(stripped):
            continue
        kept.append(line)
    cleaned = "\n".join(kept).strip()
    return cleaned if len(cleaned) >= 80 else text.strip()


class SearchHTTP:
    _CACHE_TTL_SECONDS = 600
    _CACHE_MAX_ENTRIES = 128
    _CONNECT_TIMEOUT_SECONDS = 5.0
    _READ_IDLE_TIMEOUT_SECONDS = 15.0
    _TOTAL_TIMEOUT_SECONDS = 25.0
    supports_fast_mode = False
    supports_deferred_fetch = False
    _api_key_header = "Authorization"
    _extra_headers = {}

    def _bind(self, provider, key, budget, endpoint):
        self.endpoint = search_request_endpoint(provider, endpoint)
        self._credential = (self.endpoint, key)
        fetch_endpoint = search_fetch_endpoint(provider, endpoint)
        self._allowed_endpoints = frozenset((self.endpoint, fetch_endpoint)) if fetch_endpoint else frozenset((self.endpoint,))
        self.budget = budget
        self._init_transport()

    def _cacheable(self, data, payload):
        # Only a structurally successful response may be reused.
        if not _successful_response(data) or data.get("status") == "partial" or data.get("code", 0) != 0:
            return False
        results = data.get("results")
        if not isinstance(results, list) and isinstance(data.get("data"), dict):
            results = data["data"].get("results")
        return isinstance(results, list) and all(_successful_response(item) for item in results)

    def _http_error(self, response, endpoint):
        return model_http_error(response)

    def _init_transport(self):
        if not hasattr(self, "sessions"):
            self.sessions = ModelSessions()
        if not hasattr(self, "_cache"):
            self._cache = OrderedDict()
            self._cache_lock = threading.Lock()

    def close(self):
        if hasattr(self, "sessions"):
            self.sessions.close()

    def matches_credential(self, endpoint, key):
        return bool(key) and self.endpoint == endpoint and self._credential == (endpoint, key)

    def request(self, query, payload, *, before_dispatch=None):
        if not isinstance(query, str) or not query.strip() or len(query) > 128:
            raise ValueError("search query requires 1 to 128 Unicode characters")
        return self._post_json(self.endpoint, payload, before_dispatch=before_dispatch)

    def _post_json(self, target_endpoint, payload, *, before_dispatch=None):
        self._init_transport()
        # Use the immutable credential binding, not a destination changed independently
        # of the client. Redirects are disabled on both send paths below.
        endpoint, key = self._credential
        if not key or endpoint != self.endpoint or target_endpoint not in self._allowed_endpoints:
            raise ValueError("搜索凭据与当前接收方不匹配，请重新确认设置")
        endpoint = target_endpoint
        cache_key = (endpoint, json.dumps(payload, sort_keys=True, ensure_ascii=False))
        use_cache = not loopback_url(endpoint)
        now = time.monotonic()
        if use_cache:
            cached_raw = None
            with self._cache_lock:
                cached = self._cache.get(cache_key)
                if cached is not None:
                    expires_at, data = cached
                    if expires_at > now:
                        self._cache.move_to_end(cache_key)
                        cached_raw = data
                    else:
                        self._cache.pop(cache_key, None)
            if cached_raw is not None:
                if before_dispatch:
                    before_dispatch()
                return json.loads(cached_raw)
        reservation = self.budget.reserve()
        started = time.monotonic()
        total_timeout = float(self._TOTAL_TIMEOUT_SECONDS)
        idle_timeout = min(float(self._READ_IDLE_TIMEOUT_SECONDS), total_timeout)
        deadline = started + total_timeout
        with self.sessions.acquire() as session:
            install_keepalive_adapter(session)
            try:
                key_value = "Bearer " + key if self._api_key_header == "Authorization" else key
                headers = {self._api_key_header: key_value, **self._extra_headers}
                options = {"timeout": (float(self._CONNECT_TIMEOUT_SECONDS), idle_timeout), "stream": True, "allow_redirects": False}
                if before_dispatch:
                    try:
                        request = session.prepare_request(requests.Request("POST", endpoint, headers=headers, json=payload))
                        if request.url != endpoint:
                            raise ValueError("接口地址会被 HTTP 客户端改写，请核对完整地址")
                        before_dispatch()
                    except Exception:
                        self.budget.release_unused(reservation)
                        raise
                    response = session.send(request, **options)
                else:
                    response = session.post(endpoint, headers=headers, json=payload, **options)
                with response:
                    if response.status_code != 200:
                        error = self._http_error(response, endpoint)
                        if isinstance(error, _TargetPageUnavailable):
                            self.budget.record(reservation, {"http_status": response.status_code, "state": "target_unavailable"})
                            return _TARGET_UNAVAILABLE
                        error.diagnostic = {**describe_failure(error, "searching", "search"), "request_id": reservation,
                                            "elapsed_ms": round((time.monotonic() - started) * 1000)}
                        self.budget.record(reservation, {"http_status": response.status_code, "diagnostic": error.diagnostic})
                        raise error
                    chunks, size = [], 0
                    for chunk in response.iter_content(32768):
                        size += len(chunk)
                        remaining = deadline - time.monotonic()
                        if size > 1_000_000 or remaining <= 0:
                            diagnostic = request_details("response_too_large" if size > 1_000_000 else "response_deadline", "search",
                                timeout=int(round(total_timeout)), elapsed_ms=round((time.monotonic() - started) * 1000), request_id=reservation)
                            self.budget.record(reservation, {"state": "outcome_unknown", "error_kind": "response_limit", "diagnostic": diagnostic})
                            raise SearchOutcomeUnknown(diagnostic=diagnostic)
                        chunks.append(chunk)
                        set_response_socket_timeout(response, max(0.05, min(idle_timeout, remaining)))
            except requests.RequestException as exc:
                diagnostic = transport_details(exc, "search", timeout=int(round(total_timeout)),
                    elapsed_ms=round((time.monotonic() - started) * 1000), request_id=reservation)
                self.budget.record(reservation, {"state": "outcome_unknown", "error_kind": type(exc).__name__, "diagnostic": diagnostic})
                raise SearchOutcomeUnknown(diagnostic=diagnostic) from None
        raw_bytes = b"".join(chunks)
        self.budget.record(reservation, {"state": "received"})
        try:
            parsed = json.loads(raw_bytes)
        except (ValueError, UnicodeError):
            raise RuntimeError("search response contract rejected") from None
        if use_cache and self._cacheable(parsed, payload):
            with self._cache_lock:
                self._cache[cache_key] = (time.monotonic() + self._CACHE_TTL_SECONDS, raw_bytes.decode("utf-8"))
                self._cache.move_to_end(cache_key)
                while len(self._cache) > self._CACHE_MAX_ENTRIES:
                    self._cache.popitem(last=False)
        return parsed


class DeepSeekSearch(SearchHTTP):
    def __init__(self, key, budget, endpoint="https://api.deepseek.com"):
        self._bind("deepseek", key, budget, endpoint)

    def search(self, query, *, before_dispatch=None):
        result = self.request(query, {"query": query, "need_content": True, "count": 6},
                              before_dispatch=before_dispatch)
        _require_success(result)
        # Actual API: {results}; published example: {code:0,data:{results}}.
        data = result if isinstance(result.get("results"), list) else result.get("data")
        if result.get("code", 0) != 0 or not isinstance(data, dict) or not isinstance(data.get("results"), list):
            raise RuntimeError("search response contract rejected")
        return [_source_record(item, "deepseek_search_returned_content", content=item.get("content"),
                    date=item.get("date")) for item in _result_list(data)[:6] if _usable_item(item)]


class TavilySearch(SearchHTTP):
    supports_fast_mode = True

    def __init__(self, key, budget, endpoint="https://api.tavily.com"):
        self._bind("tavily", key, budget, endpoint)

    def search(self, query, *, fast=False, before_dispatch=None):
        depth = "basic" if fast else "advanced"
        result = self.request(query, {"query": query, "search_depth": depth, "max_results": 4,
            "include_answer": False, "include_raw_content": "text", "auto_parameters": False}, before_dispatch=before_dispatch)
        # Tavily's content is a relevance snippet. Only raw_content can serve as
        # a returned original; never silently promote a snippet to evidence.
        return [{"url": item.get("url"), "title": item.get("title"), "date": item.get("published_date"),
                 "content": item.get("raw_content"), "read_method": "tavily_search_returned_raw_content"}
                for item in _result_list(result)[:4] if _usable_item(item)]


_TARGET_UNAVAILABLE = object()


class _TargetPageUnavailable(ModelRequestError):
    """A known upstream page restriction, not a service credential failure."""


def _successful_response(data):
    if not isinstance(data, dict) or data.get("error") or data.get("success") is False:
        return False
    status = data.get("status")
    if isinstance(status, int):
        return 200 <= status < 300
    return status is None or status in ("ok", "success", "completed", "partial")


def _check_provider_error(data):
    # HTTP 200 is not proof of success. Some gateways return an embedded
    # service failure. Use numeric status and known codes only, not messages.
    if not isinstance(data, dict):
        return
    detail = data["error"] if isinstance(data.get("error"), dict) else data
    code = detail.get("code")
    status = detail.get("status") or detail.get("statusCode") or detail.get("http_status")
    if type(status) is int and (status in (401, 402, 403, 429) or 500 <= status <= 599):
        raise ModelRequestError(status, code)
    if isinstance(code, str):
        if code in {"outcome_unknown", "request_timeout", "read_timeout", "response_deadline"}:
            raise SearchOutcomeUnknown(diagnostic=request_details("unknown_outcome", "search"))
        status = {"invalid_api_key": 401, "authentication_error": 401, "api_key_expired": 401,
                  "insufficient_credits": 402, "insufficient_quota": 402,
                  "permission_denied": 403, "rate_limit_exceeded": 429}.get(code)
        if status:
            raise ModelRequestError(status, code)


def _require_success(response):
    _check_provider_error(response)
    if not _successful_response(response):
        raise RuntimeError("search response contract rejected")


def _usable_item(item):
    _check_provider_error(item)
    return _successful_response(item)


def _result_list(response, field="results"):
    _require_success(response)
    if not isinstance(response.get(field), list):
        raise RuntimeError("search response contract rejected")
    return response[field]


def _plain_text(value, max_chars):
    return value[:max_chars] if isinstance(value, str) else None


def _source_record(item, method, *, content, date=None, title=None, url=None):
    return {"url": url or item.get("url"),
            "title": _plain_text(title or item.get("title"), 300),
            "date": _plain_text(date, 100), "content": content, "read_method": method}


class KeenableSearch(SearchHTTP):
    supports_fast_mode = True
    supports_deferred_fetch = True
    _api_key_header = "X-API-Key"

    # Only explicit index absence permits a live read. Do not retry target
    # restrictions, paywalls, unknown failures, or timeouts.
    # Exact documented (HTTP status, code) pairs. A page's failure is
    # different from a failed provider request; never infer this from a
    # free-form message or just a matching code.
    _target_errors = frozenset({
        (403, "target_blocked"), (404, "page_not_found"), (422, "target_blocked"),
        (422, "target_paywalled"), (422, "content_not_extracted"),
        (422, "target_wrong_page"), (422, "target_http_error"),
        (429, "target_rate_limited"), (502, "target_unreachable"), (504, "target_timeout"),
    })

    @classmethod
    def _known_target_error(cls, error, status):
        return (error.get("type") == "target_error" and type(status) is int
                and isinstance(error.get("code"), str)
                and (status, error["code"]) in cls._target_errors)

    def __init__(self, key, budget, endpoint="https://api.keenable.ai"):
        self._bind("keenable", key, budget, endpoint)
        self.fetch_endpoint = search_fetch_endpoint("keenable", endpoint)

    def _http_error(self, response, endpoint):
        if endpoint != self.fetch_endpoint or response.status_code not in {403, 422}:
            return super()._http_error(response, endpoint)
        # Inspect bounded structured fields only, never the human message.
        chunks, size, start = [], 0, time.monotonic()
        try:
            for chunk in response.iter_content(2048):
                size += len(chunk)
                if size > 8192 or time.monotonic() - start > 5:
                    return ModelRequestError(response.status_code)
                chunks.append(chunk)
            body = json.loads(b"".join(chunks))
        except (ValueError, requests.RequestException):
            return ModelRequestError(response.status_code)
        if not isinstance(body, dict):
            return ModelRequestError(response.status_code)
        detail = body["error"] if isinstance(body.get("error"), dict) else body
        code = detail.get("code")
        embedded_status = detail.get("status", response.status_code)
        if embedded_status == response.status_code and self._known_target_error(detail, response.status_code):
            return _TargetPageUnavailable(response.status_code)
        return ModelRequestError(response.status_code, code)

    def _cacheable(self, data, payload):
        if "urls" not in payload:
            return super()._cacheable(data, payload)
        # Do not cache malformed, partial, failed or unusable pages.
        pages = self._validated_pages(data, payload["urls"])
        return (isinstance(data, dict) and data.get("status") == "ok" and
                len(pages) == len(payload["urls"]) and
                all(matched and self._readable(item) for item, matched in pages))

    @staticmethod
    def _readable(item):
        content = item.get("content")
        return isinstance(content, str) and len(clean_source_text(content[:96000]).strip()) >= 80

    def search_candidates(self, query, *, fast=False, before_dispatch=None):
        data = self.request(query, {"query": query, "mode": "realtime" if fast else "pro",
            "max_results": 4, "snippet_max_length": 400, "disable_cards": True}, before_dispatch=before_dispatch)
        candidates = []
        for item in _result_list(data)[:4]:
            if not _usable_item(item) or item.get("type") in ("card", "answer_card") or item.get("card"):
                continue
            url = item.get("url")
            if not isinstance(url, str):
                continue
            try:
                url = source_url(url.split("#")[0])
                if urlsplit(url).hostname.rstrip(".").lower() == "cards.keenable.ai":
                    continue
            except (ValueError, TypeError):
                continue
            candidates.append({"url": url, "title": _plain_text(item.get("title"), 300),
                "date": _plain_text(item.get("published_at"), 100),
                "_rank_snippet": item["snippet"][:400] if isinstance(item.get("snippet"), str) else ""})
        return candidates

    @staticmethod
    def _validated_pages(data, urls):
        if not isinstance(data, dict) or data.get("status") not in ("ok", "partial", "failed"):
            return []
        pages = data.get("results")
        if not isinstance(pages, list) or len(pages) != len(urls):
            return []
        # The response envelope must account for every requested URL in order.
        # A single changed or reordered URL must not ruin other, independently
        # verified positions. Never repair ordering by looking for another URL.
        slots = []
        for url, page in zip(urls, pages):
            if not isinstance(page, dict) or page.get("status") not in ("ok", "invalid_url", "no_content", "failed"):
                return []
            try:
                matched = source_url(page.get("url")) == url
            except (ValueError, TypeError):
                matched = False
            slots.append((page, matched))
        success_count = sum(page["status"] == "ok" and not page.get("error") for page in pages)
        status = "failed" if success_count == 0 else "ok" if success_count == len(pages) else "partial"
        return slots if data["status"] == status and not data.get("error") else []

    def _fetch(self, candidates, max_age_hours, before_dispatch):
        urls = [item["url"] for item in candidates]
        data = self._post_json(self.fetch_endpoint, {"urls": urls,
            "content": {"max_chars": 20000}, "retrieval": {"max_age_hours": max_age_hours}},
            before_dispatch=before_dispatch)
        if data is _TARGET_UNAVAILABLE:
            return [], []
        _check_provider_error(data)
        pages = self._validated_pages(data, urls)
        if not pages:
            # No trustworthy per-URL accounting. This is a response contract
            # failure, not a successful lookup with zero originals.
            raise RuntimeError("search response contract rejected")
        results, retry_candidates = [], []
        for index, ((page, matched), candidate) in enumerate(zip(pages, candidates)):
            error = page.get("error")
            if page.get("status") != "ok" or error:
                if not isinstance(error, dict):
                    raise RuntimeError("search response contract rejected")
                status, code = error.get("status"), error.get("code")
                if type(status) is not int or not isinstance(code, str):
                    raise RuntimeError("search response contract rejected")
                # The Keenable error directory distinguishes these request
                # validation failures from target_error. An invalid_url item
                # must identify its exact URL slot; a whole-call HTTP error
                # never reaches these per-item exceptions.
                error_kind = error.get("type")
                if (page["status"] == "no_content" and status == 404
                        and code == "not_stored" and error_kind == "invalid_request_error"):
                    if matched and max_age_hours == -1:
                        retry_candidates.append(candidate)
                    continue
                if (matched and page["status"] == "invalid_url"
                        and error.get("param") == f"urls[{index}]"
                        and (status, code, error_kind) in (
                            (400, "invalid_parameter", "invalid_request_error"),
                            (403, "private_url_not_allowed", "permission_error"))):
                    continue
                # Fetch distinguishes an unreachable/slow/rate-limited target
                # (failed) from a reached page without readable content.
                if self._known_target_error(error, status):
                    expected = "failed" if status in {429, 502, 504} else "no_content"
                    if page["status"] == expected:
                        continue
                # Provider-level failures are terminal even if their item URL
                # is mismatched. Do not hide lost/unknown request outcomes.
                _check_provider_error(page)
                raise ModelRequestError(status, code)
            if matched and self._readable(page):
                results.append(_source_record(page, "keenable_search_fetched_content",
                    content=page["content"][:20000], date=page.get("published_at") or candidate.get("date"),
                    title=page.get("title") or candidate.get("title"), url=candidate["url"]))
        return results, retry_candidates

    def fetch_pages(self, candidates, *, before_dispatch=None):
        valid, seen = [], set()
        for item in candidates:
            if not isinstance(item, dict) or not isinstance(item.get("url"), str):
                continue
            try:
                url = source_url(item["url"].split("#")[0])
                if urlsplit(url).hostname.rstrip(".").lower() == "cards.keenable.ai":
                    continue
            except (ValueError, TypeError):
                continue
            if url in seen:
                continue
            seen.add(url)
            valid.append({**item, "url": url})
            if len(valid) == 6:
                break
        if not valid:
            return []
        results, retry = self._fetch(valid, -1, before_dispatch)
        if not results and retry:
            results, _ = self._fetch(retry[:4], 168, before_dispatch)
        return results

    def search(self, query, *, fast=False, before_dispatch=None):
        candidates = self.search_candidates(query, fast=fast, before_dispatch=before_dispatch)
        return self.fetch_pages(candidates, before_dispatch=before_dispatch)


class ExaSearch(SearchHTTP):
    supports_fast_mode = True
    _api_key_header = "x-api-key"

    def __init__(self, key, budget, endpoint="https://api.exa.ai"):
        self._bind("exa", key, budget, endpoint)

    def search(self, query, *, fast=False, before_dispatch=None):
        data = self.request(query, {"query": query, "type": "auto", "numResults": 4, "contents": {
            "text": {"maxCharacters": 20000}, "maxAgeHours": -1 if fast else 168,
            "livecrawlTimeout": 10000}}, before_dispatch=before_dispatch)
        return [_source_record(item, "exa_search_returned_text", content=item.get("text"),
                    date=item.get("publishedDate")) for item in _result_list(data)[:4] if _usable_item(item)]


class FirecrawlSearch(SearchHTTP):
    supports_fast_mode = True

    def __init__(self, key, budget, endpoint="https://api.firecrawl.dev"):
        self._bind("firecrawl", key, budget, endpoint)

    def _cacheable(self, data, payload):
        if not _successful_response(data) or data.get("status") == "partial" or data.get("success") is not True:
            return False
        items = data.get("data")
        if isinstance(items, dict):
            items = items.get("web")
        return isinstance(items, list) and all(self._valid_page(item) for item in items)

    @staticmethod
    def _valid_page(item):
        if not _successful_response(item):
            return False
        meta = item.get("metadata") or {}
        if not isinstance(meta, dict) or meta.get("error"):
            return False
        status = meta.get("statusCode")
        if item.get("url") and meta.get("sourceURL") and item["url"] != meta["sourceURL"]:
            return False
        return status is None or (isinstance(status, int) and 200 <= status < 300)

    def search(self, query, *, fast=False, before_dispatch=None):
        v1 = self.endpoint.endswith("/v1/search")
        options = {"formats": ["markdown"] if v1 else [{"type": "markdown"}],
                   "onlyMainContent": True, "maxAge": 604800000 if fast else 172800000}
        if not v1:
            options["parsers"] = []
        data = self.request(query, {"query": query, "limit": 4, "scrapeOptions": options}, before_dispatch=before_dispatch)
        _require_success(data)
        if data.get("success") is not True:
            raise RuntimeError("search response contract rejected")
        items = data.get("data")
        if isinstance(items, dict):
            items = items.get("web")
        if not isinstance(items, list):
            raise RuntimeError("search response contract rejected")
        sources = []
        for item in items[:4]:
            _check_provider_error(item)
            if not self._valid_page(item):
                continue
            meta = item.get("metadata") or {}
            sources.append(_source_record(item, "firecrawl_search_returned_markdown",
                url=meta.get("sourceURL") or item.get("url"), title=meta.get("title") or item.get("title"),
                date=meta.get("publishedTime") or item.get("publishedDate"), content=item.get("markdown")))
        return sources


class JinaSearch(SearchHTTP):
    _extra_headers = {"Accept": "application/json", "X-Retain-Images": "none", "X-Max-Tokens": "5000"}

    def __init__(self, key, budget, endpoint="https://s.jina.ai"):
        self._bind("jina", key, budget, endpoint)
        self._concurrency = threading.BoundedSemaphore(2)

    def _cacheable(self, data, payload):
        return (_successful_response(data) and data.get("status") != "partial" and data.get("code", 200) == 200
                and isinstance(data.get("data"), list)
                and all(_successful_response(item) for item in data["data"]))

    def search(self, query, *, before_dispatch=None):
        with self._concurrency:
            data = self.request(query, {"q": query, "num": 4}, before_dispatch=before_dispatch)
        if not isinstance(data, dict) or data.get("code", 200) != 200:
            raise RuntimeError("search response contract rejected")
        return [_source_record(item, "jina_search_returned_markdown", content=item.get("content"),
                    date=item.get("date") or item.get("publishedTime"))
                for item in _result_list(data, "data")[:4] if _usable_item(item)]


class PerplexitySearch(SearchHTTP):
    supports_fast_mode = True

    def __init__(self, key, budget, endpoint="https://api.perplexity.ai"):
        self._bind("perplexity", key, budget, endpoint)

    def search(self, query, *, fast=False, before_dispatch=None):
        data = self.request(query, {"query": query, "max_results": 4, "max_tokens_per_page": 2048 if fast else 4096},
            before_dispatch=before_dispatch)
        # A provider-reported extract, not a full-page original. In particular,
        # never splice snippets together.
        return [_source_record(item, "perplexity_search_returned_extract", content=item.get("snippet"),
                    date=item.get("date") or item.get("last_updated"))
                for item in _result_list(data)[:4] if _usable_item(item)]


SEARCH_CLIENT_CLASSES = {
    "deepseek": DeepSeekSearch, "tavily": TavilySearch, "keenable": KeenableSearch, "exa": ExaSearch,
    "firecrawl": FirecrawlSearch, "jina": JinaSearch, "perplexity": PerplexitySearch,
}


def build_search_client(provider, key, budget, endpoint):
    return SEARCH_CLIENT_CLASSES[provider](key, budget, endpoint)
