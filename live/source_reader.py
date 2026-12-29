"""Use the selected provider's search and returned originals, not a crawler.

Only returned originals or explicitly identified source extracts are evidence.
Result URLs are data and are never fetched by this process.
"""

import hashlib
import math
import re
import threading
import unicodedata
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from urllib.parse import parse_qsl, urlencode, urlsplit

from live.meeting_references import has_local_material
from live.output_validation import OutputValidationError
from live.failure_diagnostics import RequestOutcomeUnknown
# These public imports preserve existing callers of live.source_reader.
from live.search_providers import (
    SEARCH_CLIENT_CLASSES, DeepSeekSearch, ExaSearch, FirecrawlSearch, JinaSearch, KeenableSearch,
    PerplexitySearch, SearchHTTP, SearchOutcomeUnknown, TavilySearch, build_search_client,
    clean_source_text, source_url,
)
from live.original_evidence import infer_candidate_standard, official_source, related_standard_sources, target_for
from live.workbench_contracts import ResearchAnswer


class PublicQueryRequired(ValueError):
    """Raised when a safe public query cannot be produced automatically."""


PERPLEXITY_EXTRACT = "perplexity_search_returned_extract"
VALID_READ_METHODS = frozenset({
    "deepseek_search_returned_content", "tavily_search_returned_raw_content",
    "keenable_search_fetched_content", "exa_search_returned_text",
    "firecrawl_search_returned_markdown", "jina_search_returned_markdown",
    PERPLEXITY_EXTRACT, "synthetic_fixture",
})


# A provider may put unrelated extracts next to each other or wrap a list.
# Preserve separators in the bounded source copy and hash, but treat them as
# hard boundaries for quotations. Never infer that neighboring lines join.
_EXTRACT_GAP = re.compile(r"\[\s*(?:\.{3,}|…+)\s*\]|\.{3,}|…+|[\r\n\v\f\x1c-\x1e\x85\u2028\u2029]+")


def _extract_spans(text):
    return (span.strip() for span in _EXTRACT_GAP.split(text) if len(span.strip()) >= 8)


def source_contains_quote(source, quote):
    text = source.get("text") or ""
    if not quote or quote not in text:
        return False
    if source.get("read_method") != PERPLEXITY_EXTRACT:
        return True
    return any(quote in span for span in _extract_spans(text))


def read_sources(results, *, include_metadata=False):
    sources, index_by_url, hashes = [], {}, {}
    for item in results:
        if not isinstance(item, dict) or not isinstance(item.get("url"), str):
            continue
        url = item["url"].split("#")[0]
        try:
            source_url(url)
        except (ValueError, TypeError):
            continue
        # Only omission means a legacy DeepSeek-shaped record. A malformed or
        # explicitly unknown source can never be promoted to an original.
        method = item.get("read_method", "deepseek_search_returned_content")
        if not isinstance(method, str) or method not in VALID_READ_METHODS:
            continue
        body = item.get("content")
        text = ""
        if isinstance(body, str):
            if method == PERPLEXITY_EXTRACT:
                text = body.strip()[:14000]
                # A list can be useful without any one line being 80 chars.
                # Count only independently quotable spans, not gap markers.
                if sum(len(span) for span in _extract_spans(text)) < 80:
                    text = ""
            else:
                body = clean_source_text(body[:96000]).strip()
                if len(body) >= 80:
                    text = body[:14000]
        has_body = bool(text)
        if not (has_body or include_metadata):
            continue
        if url in index_by_url:
            existing = sources[index_by_url[url]]
            if existing.get("read_status") == "metadata_only" and has_body:
                content_hash = hashlib.sha256(text.encode()).hexdigest()
                existing["text"] = text
                existing["content_hash"] = content_hash
                existing["read_status"] = "read"
                existing["read_method"] = method
                existing["retrieved_at"] = datetime.now(timezone.utc).isoformat()
                if item.get("title"):
                    existing["title"] = str(item["title"])[:300]
                if not existing.get("published_at") and item.get("date"):
                    existing["published_at"] = str(item["date"])[:100]
                if content_hash in hashes:
                    existing["same_content_as"] = hashes[content_hash]
                else:
                    existing.pop("same_content_as", None)
                hashes[content_hash] = existing["id"]
            continue
        index_by_url[url] = len(sources)
        content_hash = hashlib.sha256(text.encode()).hexdigest() if has_body else None
        source = {"id": "source-" + str(len(sources) + 1), "title": str(item.get("title") or urlsplit(url).hostname)[:300],
                  "url": url, "text": text, "content_hash": content_hash,
                  "published_at": str(item.get("date"))[:100] if item.get("date") else None,
                  "retrieved_at": datetime.now(timezone.utc).isoformat(), "read_status": "read" if has_body else "metadata_only",
                  "read_method": method,
                  "date_origin": "provider_reported"}
        if content_hash:
            if content_hash in hashes:
                source["same_content_as"] = hashes[content_hash]
            hashes[content_hash] = source["id"]
        sources.append(source)
    return sources


def quote_catalog(sources):
    """Number bounded, continuous original spans; never reconstruct a quote."""
    options = []
    for source in sources:
        number = 0
        is_extract = source.get("read_method") == PERPLEXITY_EXTRACT
        spans = _extract_spans(source["text"]) if is_extract else (source["text"],)
        for text in spans:
            start = 0
            while start < len(text):
                end = min(start + 400, len(text))
                if end < len(text):
                    boundary = max(text.rfind(separator, start + 100, end) for separator in "\n。！？.!?；;")
                    if boundary >= start + 100:
                        end = boundary + 1
                    if is_extract and 0 < len(text) - end < 8:
                        # Leave a quotable tail without exceeding the 400-char ceiling.
                        end = len(text) - 8
                quote = text[start:end].strip()
                if len(quote) >= 8:
                    number += 1
                    options.append({"id": f"{source['id']}-quote-{number}", "source_id": source["id"], "quote": quote})
                start = end
    return options


def select_relevant_quotes(question, options, *, max_quotes=18, max_chars=6500):
    """Select high-signal, source-diverse quote spans using pure-Python BM25 + numeric/entity signals."""
    if len(options) <= max_quotes and sum(len(o["quote"]) for o in options) <= max_chars:
        return options
    query_text = " ".join(filter(None, [
        question.get("title", ""),
        question.get("public_query", ""),
        question.get("external_fact", ""),
        question.get("grounding_quote", ""),
    ]))
    q_terms = relevance_terms(query_text)
    if not q_terms:
        return options[:max_quotes]
    docs_terms = [relevance_terms(o["quote"]) for o in options]
    n_docs = len(options)
    avgdl = sum(len(dt) for dt in docs_terms) / max(n_docs, 1)
    df = {}
    for dt in docs_terms:
        for t in dt & q_terms:
            df[t] = df.get(t, 0) + 1
    num_tokens = set(re.findall(r"\d+(?:\.\d+)?|[A-Za-z][A-Za-z0-9._-]{1,20}", query_text.lower()))

    scored = []
    for idx, (opt, dt) in enumerate(zip(options, docs_terms)):
        overlap = dt & q_terms
        score = 0.0
        dl = max(len(dt), 1)
        for t in overlap:
            idf = math.log((n_docs - df.get(t, 0) + 0.5) / (df.get(t, 0) + 0.5) + 1.0)
            score += idf * (2.2 / (1.0 + 1.2 * (0.25 + 0.75 * dl / max(avgdl, 1))))
        q_low = opt["quote"].lower()
        for nt in num_tokens:
            if nt in q_low:
                score += 1.5
        if re.search(r"\d+(?:\.\d+)?[%$￥¥万亿]?|第\s*[一二三四五六七八九十\d]+\s*条", opt["quote"]):
            score += 0.3
        scored.append((score, -idx, opt))

    # Reserve at least top 2 positive-relevance spans per source first so no relevant source is starved,
    # while skipping zero-relevance pollution spans from guaranteed slots.
    chosen, seen_ids, total_chars = [], set(), 0
    by_source = {}
    for score, neg_idx, opt in sorted(scored, reverse=True):
        by_source.setdefault(opt["source_id"], []).append((score, neg_idx, opt))
    for sid in dict.fromkeys(o["source_id"] for o in options):
        for score, _, opt in by_source.get(sid, [])[:2]:
            if score <= 0:
                continue
            if len(chosen) >= max_quotes or total_chars + len(opt["quote"]) > max_chars:
                break
            chosen.append(opt)
            seen_ids.add(opt["id"])
            total_chars += len(opt["quote"])
    for _, _, opt in sorted(scored, reverse=True):
        if opt["id"] in seen_ids:
            continue
        if len(chosen) >= max_quotes or total_chars + len(opt["quote"]) > max_chars:
            continue
        chosen.append(opt)
        seen_ids.add(opt["id"])
        total_chars += len(opt["quote"])
    order = {o["id"]: idx for idx, o in enumerate(options)}
    chosen.sort(key=lambda o: order[o["id"]])
    return chosen


_HIGH_AUTHORITY_DOMAINS = (
    ".gov.cn", ".gov", ".edu.cn", ".edu", "samr.gov.cn", "iso.org", "rfc-editor.org",
    "w3.org", "ietf.org", "python.org", "github.com", "help.aliyun.com", "api-docs.deepseek.com",
    "platform.openai.com", "developer.apple.com", "docs.", "api-docs.",
    "huggingface.co", "arxiv.org", "vllm.ai", "open.bigmodel.cn", "bigmodel.cn",
    "qwenlm.github.io", "qwen.ai", "anthropic.com", "openai.com", "deepmind.google",
    "ai.google.dev", "deepseek.com", "modelscope.cn", "openreview.net", "pytorch.org",
)
_LOW_AUTHORITY_DOMAINS = (
    "wenku.", "seo-blog.", "content-farm", "baike.", "sohu.com", "baijiahao.", "360doc.",
    "csdn.net", "zhihu.com", "jianshu.com", "cnblogs.com", "jb51.net", "oschina.net",
    "51cto.com", "iteye.com", "segmentfault.com", "chinadongda.com", "investor.",
)

_ARXIV_ID_RE = re.compile(
    r"(?:arxiv\.org/(?:abs|pdf|html)/|ar5iv\.labs\.arxiv\.org/(?:abs|html)/|"
    r"bytez\.com/docs/arxiv/|huggingface\.co/papers/)(\d{4}\.\d{4,5})(?:v\d+)?",
    re.I,
)


def _is_low_authority_url(url):
    host = urlsplit((url or "").lower()).hostname or ""
    return any(token in host for token in _LOW_AUTHORITY_DOMAINS)


def _canonical_paper_key(source):
    url = (source.get("url") or "").strip()
    match = _ARXIV_ID_RE.search(url)
    if match:
        return "arxiv:" + match.group(1)
    return ""


_MULTILANG_PATH_RE = re.compile(r"^/(?:(?:zh|en|ja|ko|de|fr|es|pt|ru|it)(?:[-_][a-z]{2,4})?)(?=/|$)")
_DOC_SUFFIX_RE = re.compile(r"(?:/index\.html?|\.(?:md|html?))/?$")
_CHANNEL_SUBDOMAINS = frozenset({"server", "news", "tech", "cloud", "ai", "article", "blog", "wap", "3g"})
_HYPHEN_DIGIT_SLUG_RE = re.compile(r"([a-z])-(\d)")


def _strip_locale_segments(path):
    while True:
        updated = _MULTILANG_PATH_RE.sub("", path)
        if updated == path:
            return path
        path = updated


_TRACKING_QUERY_PREFIXES = ("utm_", "mtm_", "pk_", "hsa_")
_TRACKING_QUERY_KEYS = frozenset({
    "fbclid", "gclid", "dclid", "msclkid", "twclid", "igshid",
    "mc_cid", "mc_eid", "ref_src", "ref_url", "spm", "scm",
    "vd_source", "mkt_tok", "_hsenc", "_hsmi", "oly_anon_id", "oly_enc_id",
    "vero_id", "wickedid", "yclid", "srsltid",
})
_DISPLAY_LOCALE_QUERY_KEYS = frozenset({"hl", "lang", "locale"})


def _canonical_query_suffix(query: str, *, strip_locale: bool = False) -> str:
    if not query:
        return ""
    by_key: dict[str, list[str]] = {}
    for key, value in parse_qsl(query, keep_blank_values=False):
        lower = key.lower()
        if lower in _TRACKING_QUERY_KEYS or lower.startswith(_TRACKING_QUERY_PREFIXES):
            continue
        if strip_locale and lower in _DISPLAY_LOCALE_QUERY_KEYS:
            continue
        by_key.setdefault(key, []).append(value)
    if not by_key:
        return ""
    ordered = [(k, v) for k in sorted(by_key.keys()) for v in by_key[k]]
    return "?" + urlencode(ordered, doseq=True)


def _prefetch_candidate_key(source):
    """Exact pre-fetch URL deduplication key: strips fragments and strict ad-tracking params only."""
    url = (source.get("url") or "").strip()
    parsed = urlsplit(url)
    host = (parsed.hostname or "").lower()
    if not host:
        return ""
    port = f":{parsed.port}" if parsed.port else ""
    path = re.sub(r"/+", "/", parsed.path or "/").rstrip("/") or "/"
    return f"{(parsed.scheme or 'https').lower()}://{host}{port}{path}{_canonical_query_suffix(parsed.query, strip_locale=False)}"


def _canonical_source_key(source):
    """Build a canonical deduplication key across paper mirrors, locales, mobile/channel prefixes, and doc suffixes."""
    paper_key = _canonical_paper_key(source)
    if paper_key:
        return paper_key
    url = (source.get("url") or "").strip()
    parsed = urlsplit(url)
    host = (parsed.hostname or "").lower()
    if not host:
        return ""
    if host == "docs.aws.eu":
        host = "docs.aws.amazon.com"
    for prefix in ("www.", "m.", "mobile."):
        if host.startswith(prefix) and "." in host[len(prefix):]:
            host = host[len(prefix):]
            break
    path = re.sub(r"/+", "/", (parsed.path or "").lower())
    if host in {"help.aliyun.com", "alibabacloud.com"} and (
        host == "help.aliyun.com" or path == "/help" or path.startswith("/help/")
    ):
        host = "help.aliyun.com"
        if path == "/help" or path.startswith("/help/"):
            path = path[5:] or "/"
        path = _strip_locale_segments(path)
    else:
        path = _strip_locale_segments(path)
        parts = host.split(".")
        if len(parts) >= 3 and parts[0] in _CHANNEL_SUBDOMAINS and re.search(r"/\d{4,}", path):
            host = ".".join(parts[1:])
    path = _DOC_SUFFIX_RE.sub("", path).rstrip("/")
    path = _HYPHEN_DIGIT_SLUG_RE.sub(r"\1\2", path)
    return f"url:{host}{path}{_canonical_query_suffix(parsed.query, strip_locale=True)}"


def authority_score(source, question=None, target=None):
    """Score source authority x query relevance so official docs outrank SEO/aggregators and off-topic hits."""
    url = (source.get("url") or "").lower()
    host = urlsplit(url).hostname or ""
    score = 1.0
    if any(token in host for token in _HIGH_AUTHORITY_DOMAINS):
        score += 3.0
    if any(token in host for token in _LOW_AUTHORITY_DOMAINS):
        score -= 2.5
    if source.get("read_status") == "read":
        score += 1.0
    text = (source.get("text") or "") + " " + (source.get("title") or "")
    target_hit = bool(target and target.get("identifier") and target["identifier"].lower() in text.lower())
    if target_hit:
        score += 3.5
    if question:
        q_text = (question.get("title") or "") + " " + (question.get("public_query") or "")
        q_terms = relevance_terms(q_text)
        s_terms = relevance_terms(text[:3000])
        if q_terms:
            overlap_ratio = len(q_terms & s_terms) / len(q_terms)
            score += 2.5 * overlap_ratio
            if overlap_ratio == 0 and not target_hit:
                score -= 4.0
            if "investor." in host and not re.search(r"财报|营收|股|利润|财务|financial|sec|earnings", q_text, re.I):
                score -= 3.0
    return score


def build_search_queries(question, target, primary_query):
    """Build up to 3 complementary, privacy-screened search queries for better recall."""
    queries = []

    def add(candidate):
        q = " ".join((candidate or "").split()).strip()
        if 1 <= len(q) <= 128 and q not in queries and not restrict_public_query(q):
            queries.append(q)

    add(primary_query)
    if target and target.get("identifier"):
        ident = target["identifier"]
        issuer = target.get("issuer", "")
        add(f"{ident} {issuer} 原文".strip())
    elif target and target.get("kind") == "standard" and not target.get("section"):
        if not re.search(r"\bgb(?:/t)?\b", primary_query, re.I):
            suffix = "GB/T" if ("国家标准" in primary_query or "国标" in primary_query) else "GB/T 国家标准"
            add(f"{primary_query} {suffix}")
    title = (question.get("title") or "").strip()
    safe_title = "" if restrict_public_query(title) else title
    combined = f"{primary_query} {safe_title}".strip()
    ascii_terms = re.findall(r"[A-Za-z][A-Za-z0-9._-]{1,24}", combined)
    if ascii_terms and any("\u4e00" <= ch <= "\u9fff" for ch in primary_query):
        uniq = list(dict.fromkeys(ascii_terms))[:5]
        # Guard against bare short acronyms (e.g., "GM official docs" pulling General Motors SEC filings).
        has_specific_entity = any(len(re.sub(r"[^A-Za-z]", "", t)) >= 4 for t in uniq)
        if has_specific_entity:
            add(" ".join(uniq) + " official docs")
        elif re.search(r"大模型|模型|AI|LLM|开源|参数|推理|权重|基准|微调|agent", combined, re.I):
            add(" ".join(uniq) + " LLM 大模型")
    return queries[:3]


def _broadened_fallback_query(primary_query):
    tokens = re.findall(r"[A-Za-z0-9._-]+|[\u4e00-\u9fff]{2,}", primary_query or "")
    if len(tokens) <= 2:
        return ""
    candidate = " ".join(tokens[:3])
    if candidate != primary_query and not restrict_public_query(candidate):
        return candidate
    return ""


def relevance_terms(text):
    words = re.findall(r"[a-zA-Z0-9][a-zA-Z0-9_.-]+|[\u4e00-\u9fff]+", text.lower())
    return {term for word in words for term in (
        [word[i:i + 2] for i in range(len(word) - 1)] if '\u4e00' <= word[0] <= '\u9fff' else [word])}


_RESTRICTED_SPEECH = re.compile(r'(?:不要|别|不能|禁止|不宜|不得).{0,10}(?:外传|外发|对外|往外说|发群|发到群|公开)')
_PRIVATE_CORE_RE = re.compile(
    r'(?:内部|保密|未公开|密钥|令牌)|'
    r'\bapi_key\b|'
    r'(?:api[_ -]?key|password|passwd|secret|access[_ -]?token)\s*+[:=]\s*+\S|'
    r'(?<![A-Za-z0-9])(?:bearer\s++[A-Za-z0-9._-]{8}|(?:sk|pk|rk|xox[baprs])[-_][A-Za-z0-9_-]{8})|'
    r'(?:人民币|[￥¥$])\s*+\d|'
    r'(?<!\d)1[3-9]\d{9}(?!\d)',
    re.I,
)
_PRIVATE_VENDOR_TOKEN_RE = re.compile(
    r'(?<![A-Za-z0-9])(?:'
    r'gh[posru]_[A-Za-z0-9]{16}'
    r'|github_pat_[A-Za-z0-9_]{16}'
    r'|glpat-[A-Za-z0-9_-]{12}'
    r'|hf_[A-Za-z0-9]{16}'
    r'|xapp-\d-[A-Za-z0-9_-]{10}'
    r'|(?:AKIA|ASIA)[0-9A-Z]{16}(?![A-Za-z0-9])'
    r'|LTAI[A-Za-z0-9]{12}'
    r'|eyJ[A-Za-z0-9_-]{10}'
    r'|AIza[A-Za-z0-9_-]{16}'
    r'|sk-[A-Za-z0-9_-]{16}'
    r'|SG\.[A-Za-z0-9_-]{12,}\.[A-Za-z0-9_-]{12,}'
    r'|(?:sk|pk|rk)_(?:live|test)_[A-Za-z0-9]{16,}'
    r'|(?:tvly-(?:dev-|prod-)?|pplx-|fc-|jina_)(?=[A-Za-z0-9]*(?:\d|[a-z][A-Z]|[A-Z][a-z]))[A-Za-z0-9]{16,}'
    r')'
)
_PRIVATE_EMAIL_RE = re.compile(r'(?<![\w.+-])[\w.+-]++@[\w.-]+\.[a-z]{2}', re.I)
_PRIVATE_AMOUNT_RE = re.compile(
    r'(?<![\d,.])[,.]*+\d[\d,.]*+\s*+'
    r'(?:(?:元|美元)|[万亿](?:\s*+(?:元|美元)|(?=\s|$|中标|预算|项目|合同)))'
)


def restrict_public_query(query, *, _compact=False):
    if _PRIVATE_CORE_RE.search(query):
        return True
    if not _compact and _PRIVATE_VENDOR_TOKEN_RE.search(query):
        return True
    if "@" in query and _PRIVATE_EMAIL_RE.search(query):
        return True
    if ("元" in query or "万" in query or "亿" in query) and _PRIVATE_AMOUNT_RE.search(query):
        return True
    return False


def restricted_speech(text):
    return bool(_RESTRICTED_SPEECH.search(text))


_PRIVATE_NAME = re.compile(
    r'(?:项目代号|代号|项目名称|客户名称|客户名|客户是|客户为|项目叫|项目名|code\s*name|client name)'
    r'[\s:：是为叫“「"]*([\w.-]{2,40})', re.I)
_ENCODED_QUERY = re.compile(r'\\|%[0-9a-fA-F]{2}|&#|[A-Za-z0-9+/_-]{6,}={1,2}')
_VOWELS = frozenset("aeiouyAEIOUY")
_CAMEL_SUBWORDS_RE = re.compile(r'[A-Z]+(?=[a-z]\d|[A-Z][a-z]|\d|$)|[A-Z]?[a-z]+|\d+')
_SUBWORD_CONSONANT_5_RE = re.compile(r'[bcdfghjklmnpqrstvwxz]{5,}', re.I)
_ENGLISH_5CONSONANT_STEMS = (
    "https", "http", "stdc", "xml", "sql", "html", "grpc", "pkcs", "pdf",
    "postgre", "transform", "background", "stream",
    "compress", "encrypt", "decrypt", "lightn", "ghts", "bitstream", "script",
    "struct", "strict", "prompt", "length", "strength", "switch", "dispatch",
    "match", "watch", "patch", "batch", "catch", "fetch", "latch", "scratch",
    "stretch", "system", "crystal", "crypto", "glyph", "rhythm", "synth",
)
_VOWELLESS_TECH_SUBWORDS = frozenset({
    "http", "https", "grpc", "impl", "sync", "ctrl", "str", "ptr", "ctx", "cfg",
    "vllm", "nvme", "pkcs", "zstd", "zlib", "src", "dst", "msg", "pkg", "cmd",
    "btn", "img", "lbl", "txt", "num", "cnt", "len", "idx", "fmt", "err", "req",
    "resp", "conn", "srv", "clt", "mgr", "hdl", "cb", "fn", "pv", "tv", "cv",
    "gl", "vk", "mt", "av", "ns", "wk", "cg", "cf", "cm", "ct", "tcp", "udp",
    "ssl", "tls", "ssh", "dns", "jwt", "xml", "html", "css", "sql", "rpc",
    "sdk", "cli", "cpu", "gpu", "npu", "ssd", "crc", "sha", "rsa", "gcm",
    "rtc", "rt", "ql", "db", "fs", "vm", "gc", "jit", "llm", "nlp", "asr",
    "tts", "ocr", "vlm", "cnn", "rnn", "mlp", "svm", "fft", "rms", "wer",
    "cer", "fp", "bf", "rgb", "bgr", "hsv", "hsl", "pdf", "png", "jpg",
    "svg", "vp", "pcm", "csv", "tsv", "stdc",
})
_ENGLISH_4CONSONANT_RE = re.compile(
    r'(?:stgr|stdc|ghtn|ghts|tstr|ngth|atch|itch|etch|utch|nstr|nscr|bscr|xpr|'
    r'bstr|dstr|pstr|cstr|lstr|mstr|rstr|sstr|kstr|fstr|gstr|hstr|wstr|'
    r'mpil|mpr|mpl|ndsh|ndpo|ckgr|cksp|cktr|xtbr)'
)
_RARE_END_BIGRAM_RE = re.compile(
    r'(?:vb|vj|vk|vm|vp|vq|vt|vw|vx|vz|gj|gk|gp|gq|gv|gw|gx|gz|'
    r'bk|bp|bq|bv|bw|bx|bz|dk|dp|dq|dv|dx|dz|fk|fp|fq|fv|fw|fx|fz|'
    r'hk|hp|hq|hv|hw|hx|hz|jk|jp|jq|jv|jw|jx|jz|kq|kv|kx|kz|'
    r'mk|mq|mv|mw|mx|mz|pk|pq|pv|pw|px|pz|qk|qp|qv|qw|qx|qz|'
    r'tk|tp|tq|tv|tx|tz|wk|wp|wq|wv|wx|wz|xk|xp|xq|xv|xw|xz|'
    r'zk|zp|zq|zv|zw|zx|cg|cj|cp|cq|cv|cw|cx|cz|fg|fj|fm|fn|'
    r'hg|hj|hm|hn|jg|jh|jl|jm|jn|jr|lg|lj|lq|lr|mg|mj|mr|'
    r'pg|pj|pm|pn|qg|qj|qm|qn|qr|tg|tj|tm|tn|'
    r'vg|vh|vl|vn|wg|wj|wm|wn|xg|xj|xm|xn|zg|zj|zm|zn)$',
    re.I,
)
_NON_QU_TECH = frozenset({
    "qwen", "pyqt", "qt", "qkv", "graphql", "mysql", "nosql",
    "sqlite", "seq", "req", "irq", "faq", "iq", "eq", "aq", "hq",
})


def _is_opaque_secret_token(token):
    """Distinguish random credentials / unpadded Base64 from CamelCase or snake_case technical terms."""
    if '+' in token:
        return True
    if '/' in token:
        slash_parts = [sp for sp in token.split('/') if sp]
        if len(slash_parts) >= 3:
            return True
        return any(_is_opaque_secret_token(sp) for sp in slash_parts)

    parts = [p for p in re.split(r'[_.-]+', token) if p]
    for p in parts:
        digit_runs = re.findall(r'\d+', p)
        if len(digit_runs) >= 3:
            return True
        if len(digit_runs) == 2 and not re.search(r'[A-Za-z]{4,}', p):
            if not re.fullmatch(r'(?:IPv[46]|UTF\d+|H26[45]|AV1|VP[89]|FP\d+|INT\d+|To)+', p):
                return True
        if (p.islower() or p.isupper()) and not p.isdigit():
            if _SUBWORD_CONSONANT_5_RE.search(p) and not any(w in p.lower() for w in _ENGLISH_5CONSONANT_STEMS):
                return True
            if digit_runs and len(p) >= 12 and re.search(r'\d[a-z]{2,}\d|\d[A-Z]{2,}\d', p):
                return True

    if token.islower() or token.isupper() or token.isdigit():
        return False

    bad_subwords = 0
    isolated_single = 0
    digit_letter_jumps = 0
    mid_acronyms = 0
    clean_words = 0

    for p in parts:
        if p.isdigit():
            continue
        if not p.islower() and not p.isupper():
            for m in re.finditer(r'(\d+)([a-z]+)([A-Z]|$)', p):
                prefix, low_after, up_after = p[:m.start()], m.group(2), m.group(3)
                if prefix in {"i", "l", "k", "a"} and low_after in {"n", "s", "y"}:
                    continue
                if low_after in {"e", "d", "f", "b", "bit", "bits"} and (not up_after or up_after.isupper()):
                    if len(low_after) == 1 and not prefix:
                        bad_subwords += 2
                    continue
                bad_subwords += 2

        if p.islower() or p.isupper():
            low_p = re.sub(r'\d+', '', p.lower())
            if len(low_p) >= 4 and any(ch in _VOWELS for ch in low_p):
                clean_words += 1
            elif len(low_p) >= 2 and p.islower() and not any(ch in _VOWELS for ch in low_p) and low_p not in _VOWELLESS_TECH_SUBWORDS:
                bad_subwords += 1
            elif len(low_p) == 1 and p.islower() and len(parts) >= 3:
                isolated_single += 1
            continue

        subs = _CAMEL_SUBWORDS_RE.findall(p)
        digit_letter_jumps += len(re.findall(r'[A-Za-z]\d|\d[A-Za-z]', p))
        for idx, s in enumerate(subs):
            if s.isdigit():
                continue
            low = s.lower()
            if (
                low not in _VOWELLESS_TECH_SUBWORDS
                and _SUBWORD_CONSONANT_5_RE.search(s)
                and not any(w in low for w in _ENGLISH_5CONSONANT_STEMS)
            ):
                bad_subwords += 2
                continue
            if len(s) == 1:
                prv = subs[idx - 1] if idx > 0 else ""
                nxt = subs[idx + 1] if idx + 1 < len(subs) else ""
                if s.islower():
                    if idx == 0 or nxt.isdigit() or (prv.isdigit() and (not nxt or nxt[0].isupper())):
                        continue
                    isolated_single += 1
                    bad_subwords += 1
                else:
                    if nxt.isdigit() or (len(prv) == 2 and prv[0].isupper() and prv[1].islower()):
                        continue
                    isolated_single += 1
            elif s.isupper():
                acro = (
                    s[:-1].lower()
                    if (idx + 1 < len(subs) and subs[idx + 1].islower() and len(s) >= 3 and s[-2] == s[-1])
                    else low
                )
                if idx > 0:
                    mid_acronyms += 1
                if (
                    len(acro) >= 4
                    and not any(ch in _VOWELS for ch in acro)
                    and acro not in _VOWELLESS_TECH_SUBWORDS
                    and not any(
                        stem in acro
                        for stem in ("xml", "sql", "http", "html", "grpc", "pkcs", "pdf", "ssl", "tls", "tcp", "udp", "ssh", "dns", "jwt", "rpc", "llm")
                    )
                ):
                    bad_subwords += 1
            else:
                eff_low = (
                    subs[idx - 1][-1].lower() + low
                    if (idx > 0 and subs[idx - 1].isupper() and s.islower())
                    else low
                )
                nxt = subs[idx + 1] if idx + 1 < len(subs) else ""
                if not any(ch in _VOWELS for ch in eff_low):
                    if eff_low not in _VOWELLESS_TECH_SUBWORDS:
                        bad_subwords += 1
                elif re.search(r'^(?!(?:str|spr|scr|spl|shr|thr|chr|phr|sch|thw|skw))[bcdfghjklmnpqrstvwxz]{3}', eff_low):
                    bad_subwords += 1
                elif re.search(r'[bcdfghjklmnpqrstvwxz]{4}', eff_low) and not _ENGLISH_4CONSONANT_RE.search(eff_low):
                    bad_subwords += 1
                elif re.search(r'q(?!u)', eff_low) and eff_low not in _NON_QU_TECH:
                    bad_subwords += 1
                elif (
                    _RARE_END_BIGRAM_RE.search(eff_low)
                    and eff_low not in _VOWELLESS_TECH_SUBWORDS
                    and eff_low not in {"llvm", "nvme", "webm", "wasm", "dkms", "dbms"}
                    and not (eff_low == "ipv" and nxt.isdigit())
                ):
                    bad_subwords += 1
                elif len(eff_low) >= 4:
                    clean_words += 1

    if bad_subwords >= 2:
        return True
    if bad_subwords == 1 and (isolated_single >= 1 or digit_letter_jumps >= 1 or mid_acronyms >= 1 or clean_words <= 1):
        return True
    if isolated_single >= 2:
        return True
    if isolated_single == 1 and (digit_letter_jumps >= 2 or mid_acronyms >= 1) and clean_words <= 1:
        return True
    if mid_acronyms >= 2 and clean_words == 0:
        return True
    if digit_letter_jumps >= 4 and clean_words == 0:
        return True
    return False


def _compact_term(text):
    return re.sub(r'[\W_]+', '', unicodedata.normalize('NFKC', text).casefold())


def _check_automatic_query(query, meeting, question):
    """Screen automatic drafts locally. Heuristics cannot establish that every name is public."""
    normalized = unicodedata.normalize('NFKC', query)
    compact = _compact_term(normalized)
    opaque = re.findall(r'[A-Za-z0-9+/_-]{16,}', normalized)
    fragments = re.findall(r'(?:[A-Za-z0-9+/]{2,4} ){3,}[A-Za-z0-9+/]{2,4}(?:==?)?(?!\w)', normalized)
    if (not meeting.get('permissions', {}).get('auto_search') or question.get('restricted_context')
            or not compact or len(query) > 128 or any(unicodedata.category(c).startswith('C') for c in normalized)
            or restrict_public_query(normalized) or restrict_public_query(compact, _compact=True)
            or restricted_speech(compact) or _ENCODED_QUERY.search(normalized)
            or any(sum(ch.isdigit() for ch in hit) >= 2 for hit in re.findall(r'[0-9a-f]{12,}', compact))
            or any(_is_opaque_secret_token(token) for token in opaque)
            or any('=' in group or len(re.findall(r'[a-z][A-Z]|[a-zA-Z]\d', group)) >= 2
                   for group in fragments)):
        raise PublicQueryRequired('自动检索词未通过本机隐私检查，未发送到搜索服务')
    # Compare without separators so splitting words cannot hide a copied name or passage.
    context = [s['text'] for s in question.get('discussion_context', [])]
    for text in [meeting.get('title', ''), question.get('title', ''), *context]:
        if any(name in compact for raw in _PRIVATE_NAME.findall(text)
               if len(name := _compact_term(raw)) >= 2):
            raise PublicQueryRequired('自动检索词含客户或项目名称，未发送到搜索服务')
    # Count words, not bytes or Latin letters. A standard or a multiword product
    # name can easily exceed 16 characters on its own.
    words = re.findall(r'[a-z0-9]+|[\u4e00-\u9fff]', normalized.casefold())
    transcript = ''.join(map(_compact_term, context))
    if any(''.join(words[i:i + 16]) in transcript for i in range(len(words) - 15)):
        raise PublicQueryRequired('自动检索词含较长的会议原话，未发送到搜索服务')


def restricted_meeting_context(segments, refs):
    """Respect restrictions stated around the transcript basis, including a nearby lead-in."""
    ids = {ref['segment_id'] for ref in refs}
    return any(restricted_speech(segments[j]['text']) for i, s in enumerate(segments) if s['id'] in ids
               for j in range(max(0, i - 4), min(len(segments), i + 2)))


def validate_result(result):
    answer = ResearchAnswer.model_validate({k: v for k, v in result.items() if k != "sources"}).model_dump(exclude_none=True)
    sources = result.get("sources", [])
    if len(sources) > 6 or len({s["id"] for s in sources}) != len(sources):
        raise OutputValidationError([{"field": "sources", "code": "invalid_inventory"}])
    by_id = {s["id"]: s for s in sources}
    issues = []
    for index, claim in enumerate(answer["claims"]):
        source = by_id.get(claim["source_id"])
        code = "source_not_found" if not source else "source_not_read" if source.get("read_status") != "read" else "quote_not_in_source" if not source_contains_quote(source, claim["quote"]) else ""
        if code:
            issues.append({"field": f"claims.{index}.quote", "code": code})
    if issues:
        raise OutputValidationError(issues)
    for index, point in enumerate((answer.get("brief") or {}).get("key_points", [])):
        if any(ref > len(answer["claims"]) for ref in point["claim_indices"]):
            issues.append({"field": f"brief.key_points.{index}.claim_indices", "code": "claim_reference_not_found"})
    for section_index, section in enumerate(answer.get("analysis", [])):
        for item_index, item in enumerate(section['items']):
            if any(ref > len(answer['claims']) for ref in item['claim_indices']):
                issues.append({"field": f"analysis.{section_index}.items.{item_index}", "code": "claim_reference_not_found"})
    if issues:
        raise OutputValidationError(issues)
    if answer["evidence_status"] in {"supported", "mixed"} and not answer["claims"]:
        raise OutputValidationError([{"field": "claims", "code": "claims_required"}])
    if not sources and answer["evidence_status"] not in {"insufficient", "model_explanation"}:
        if answer["evidence_status"] != "meeting_context" or not answer.get("meeting_evidence"):
            raise OutputValidationError([{"field": "sources", "code": "sources_required"}])
    if answer["evidence_status"] == "meeting_context" and (sources or not answer.get("meeting_evidence")):
        raise OutputValidationError([{"field": "meeting_evidence", "code": "invalid_inventory"}])
    for s in answer.get("brief") and [answer["brief"]] or []:
        if s.get("follow_up_questions") == []:
            s.pop("follow_up_questions", None)
    return {**answer, "sources": sources}


# Titles may paraphrase the request. Inspect the cited utterance as well, but
# never send that utterance (or text from neighbouring turns) to web search.
_SOURCE_REQUEST = re.compile(
    r"出处|官方(?:文档|原文|来源|依据|规定|数据|公告)|(?:给出|提供|附上|注明|核实|核对|引用|查找|查一下).{0,10}(?:来源|原文|链接|依据)|"
    r"(?:哪[条个份]|哪一[条份]).{0,10}(?:规定|政策|标准|文件)|\bofficial (?:docs?|documentation|source|guidance)\b|\bcite (?:a |the |your )?sources?\b", re.I)
_CURRENT_STATUS = re.compile(
    r"(?:最新|现行)(?:的)?(?:版本|政策|条款|法规|规定|标准|公告|价格|汇率|报价|油价|行情|市场数据)|实时(?:价格|汇率|报价)|(?:还|仍)(?:然)?(?:在.{0,10}(?:维护|支持)|受.{0,6}支持|有效|适用|能不能用|支持|维护)|"
    r"(?:现在|目前|当前|今天|今日|截至).{0,28}(?:版本|维护|支持|价格|收费|政策|有效|生效|状态|规定|汇率|市价|报价)|"
    r"(?:版本|价格|汇率|政策|标准).{0,15}(?:现在|目前|当前|今天|今日)|(?:规定|政策|标准|版本).{0,16}(?:是否|还|仍).{0,5}(?:有效|废止|生效|维护|支持)|是否(?:已废止|仍有效|已停更)|"
    r"\b(?:latest (?:version|release|price)|still (?:supported|maintained|in force)|current (?:price|version|status))\b", re.I)


_INDUSTRY_EVIDENCE = re.compile(
    r'(?:行业|业界|业内|主流|常见|典型|实际|公开).{0,12}(?:做法|实践|案例|水平|基准|数据|应用效果)|'
    r'(?:行情|市场价差|价格走势|毛利率.{0,12}涨价|涨价.{0,12}毛利率)|'
    r'(?:目前|当前|今年|近期).{0,22}(?:加工利润|价差|供需)|'
    r'(?:模型|产品|方案|系统|信息化).{0,22}(?:能力比较|效果对比|能力对比|应用对比|信息化的?对比)')


_LOCAL_ASSET = (r'(?:内部(?:系统|项目|平台|流程|台账|预算|工单)|本公司|本企业|我司|我方|本项目|本部门|本厂|'
                r'我们(?:自己|公司)?的?(?:系统|项目|平台|审批|台账|预算|进度|工单))')
_LOCAL_STATUS = re.compile(_LOCAL_ASSET + r'的?(?:(?:最新|目前|当前|现在)的?)?(?:是否|已经|能否)?'
                           r'(?:支持|具备|进展|进度|状态|上线|部署|开通|完成|实际(?:成本|售价)|预算余额)')
_TECH_METHODOLOGY_COMPARE = re.compile(
    r'(?:(?:本体|知识?图谱|实体|PDF|RAG|微调|模型|算法|架构|解析|建库|抽取).{0,24}(?:区别|差异|对比|优缺点|怎么选|最佳实践|效果|自建|自动构建))'
    r'|(?:(?:自动构建|工具构建|自己建|自建|手工).{0,24}(?:本体|知识?图谱|图谱|区别|差异|对比|效果))'
)
_INTERNAL_EVAL_RE = re.compile(
    r'(?:除本团队外|本团队|我们团队|团队内部|内部(?:评测|测试集|题集|榜单|打分)|同事.{0,8}(?:测|评测|题集)).{0,24}(?:排名|第一|来源|结果|对比|得分|答案)'
    r'|(?:排名|评测来源|测试集|题集).{0,16}(?:本团队|我们团队|内部)'
)
_PUBLIC_BENCHMARK_RE = re.compile(
    r'\b(?:mmlu|gpqa|swe-?bench|livebench|arena|lmsys|chatbot\s*arena|humaneval|mbpp|gsm8k|ceval|cmmlu|superclue)\b'
    r'|公开榜单|权威榜单|国标|GB/T',
    re.I,
)
_QUERY_YEAR = re.compile(r'(?P<edition>[0-9][:：]\s*(?:19|20)\d{2}(?!\d))|'
                         r'(?<![A-Za-z0-9/:：.\-])(?:19|20)\d{2}(?![A-Za-z0-9/:：.\-])年?')


def is_open_methodology_comparison(question):
    """Identify semi-open technical/architecture comparison questions that still merit external methodology lookup."""
    scope = '\n'.join((question.get('title', ''), question.get('grounding_quote') or ''))
    return bool(_TECH_METHODOLOGY_COMPARE.search(scope) and not _LOCAL_STATUS.search(scope))


def is_internal_team_evaluation(question):
    """Detect team-local evaluation rankings or private test-set queries that lack public sources."""
    scope = '\n'.join((question.get('title', ''), question.get('grounding_quote') or ''))
    return bool(
        _INTERNAL_EVAL_RE.search(scope)
        and not _PUBLIC_BENCHMARK_RE.search(scope)
        and not is_open_methodology_comparison(question)
    )


def needs_internal_records(question):
    """Local operational status cannot be established by a public search."""
    intent = question.get('evidence_need')
    scope = '\n'.join((question.get('title', ''), question.get('grounding_quote') or ''))
    if intent == 'internal':
        if ((question.get('public_query') or question.get('auto_query_pending'))
                and is_open_methodology_comparison(question)):
            return False
        return True
    if intent in {'public', 'mixed'} or target_for(question):
        return False
    return bool(_LOCAL_STATUS.search(scope) and not (_SOURCE_REQUEST.search(scope) or _INDUSTRY_EVIDENCE.search(scope)))


def requires_web_evidence(question):
    if question.get('web_search_requested'):
        return True
    if needs_internal_records(question):
        return False
    if question.get('evidence_need') in {'public', 'mixed'} or target_for(question):
        return True
    inputs = [question['title'], question.get('public_query', '')]
    quote = (question.get('grounding_quote') or '').strip()
    if quote:
        inputs.append(quote)
    else:
        inputs.extend(s['text'] for s in question.get('discussion_context', []) if s.get('is_basis'))
    if any(_SOURCE_REQUEST.search(text) or _CURRENT_STATUS.search(text) for text in inputs):
        return True
    # Legacy cards predate coordinator intent. Match the requested scope, not
    # incidental industry vocabulary elsewhere in a cited conversational turn.
    return not question.get('evidence_need') and any(_INDUSTRY_EVIDENCE.search(text) for text in inputs[:2])


def is_grounded_explanation(question):
    """A checked explanation can execute with model permission alone."""
    return (question.get('evidence_need') == 'explanation'
            and bool((question.get('grounding_quote') or '').strip())
            and not requires_web_evidence(question))


def _explanation_result(answer):
    note = '模型直接回答，未经网页核验。'
    point = answer.short_answer if len(answer.short_answer) <= 140 else '具体理由见完整分析。'
    return validate_result({'answer': answer.answer, 'claims': [], 'sources': [],
        'brief': {'short_answer': answer.short_answer, 'key_points': [{'text': point,
            'kind': 'explanation', 'claim_indices': []}], 'caveat': note},
        'uncertainty': [note], 'evidence_status': 'model_explanation'})


def _public_search_query(meeting, question, target):
    query = question.get('public_query', '').strip()
    if question.get('web_search_requested') and question.get('public_query_origin') != 'model':
        return query  # Send only the text explicitly approved by the user.
    if meeting.get('data_scope') in {'real', 'synthetic'} and question.get('public_query_origin') == 'model':
        if (not meeting.get('permissions', {}).get('auto_search')
                or question.get('restricted_context') or restrict_public_query(query)):
            return ''
    if not query and meeting.get('data_scope') is None:
        return question['title']
    if target or question.get('public_query_origin') != 'model':
        return query
    basis = ' '.join(s['text'] for s in question.get('discussion_context', []) if s.get('is_basis'))
    # Imported audio may be older than the import date. Do not silently use a
    # guessed calendar year from the model's query as the reporting period.
    if re.search(r'今年|去年|本年度', basis) and not re.search(r'(?:19|20)\d{2}', basis):
        # Remove only standalone calendar years. A colon-delimited edition is
        # part of an identifier (ISO 9001:2015), even with a space after ':'.
        query = _QUERY_YEAR.sub(lambda match: match.group('edition') or ' ', query)
    return ' '.join(query.split())


class Researcher:
    def __init__(self, search, model, *, choose_search=None):
        self.search, self.model = search, model
        self.choose_search = choose_search
        self._pool_lock = threading.Lock()
        self._search_pool = None
        self._retired = False

    def _parallel_queries(self, call, queries):
        with self._pool_lock:
            # An already pinned task may finish after an unrelated settings
            # save. Do not create a new long-lived pool on a retired researcher.
            if self._retired:
                pending = None
            else:
                if self._search_pool is None:
                    self._search_pool = ThreadPoolExecutor(max_workers=3, thread_name_prefix="vera-search")
                pending = [self._search_pool.submit(call, query) for query in queries]
        if pending is None:
            return [call(query) for query in queries]
        try:
            return [f.result() for f in pending]
        finally:
            for future in pending:
                future.cancel()

    def close(self):
        with self._pool_lock:
            self._retired = True
            pool, self._search_pool = self._search_pool, None
        if pool is not None:
            pool.shutdown(wait=False)

    def __del__(self):
        try:
            self.close()
        except Exception:
            pass

    def run(self, meeting, question, stage, *, synthesis_memory=None, search_dispatch=None):
        if has_local_material(question):
            raise ValueError("本机资料不可用于联网查证")
        need = question.get('evidence_need')
        internal = needs_internal_records(question)
        progress = getattr(stage, "progress", None)
        guard = getattr(stage, "before_dispatch", None)
        dispatch = {"before_dispatch": guard} if guard else {}
        if internal and not question.get('web_search_requested'):
            if question.get('discussion_context') and callable(getattr(type(self.model), 'answer_from_meeting', None)):
                stage("synthesizing")
                return self.model.answer_from_meeting(meeting, question, progress=progress, **dispatch)
            note = '本场转写暂无可用于回答的上下文。请核对问题所指的内部记录。'
            return validate_result({'answer': note, 'claims': [], 'sources': [], 'uncertainty': [note],
                                    'evidence_status': 'insufficient', 'meeting_resolution': 'missing'})
        target = target_for(question)
        query = _public_search_query(meeting, question, target)
        # Each step may already have issued several chargeable requests.
        # Only the transport can prove that a particular one was never sent.
        model_progress = {'progress': progress} if progress and getattr(self.model, 'supports_research_progress', False) is True else {}
        model_progress.update(dispatch)
        if is_grounded_explanation(question):
            return _explanation_result(self.model.explain(meeting, question, **model_progress))
        must_search = requires_web_evidence(question) or (
            self.search is not None and question.get('public_query_origin') == 'owner'
            and bool((question.get('public_query') or '').strip()) and need != 'explanation'
        )
        if self.choose_search and not must_search:
            route_progress = model_progress if getattr(self.choose_search, '__self__', None) is self.model else {}
            decision = self.choose_search(meeting, question, **route_progress)
            if decision.route == "direct":
                return _explanation_result(decision)
        if self.choose_search:
            stage("searching")
        if self.search is None:
            raise ValueError('搜索服务尚未配置')
        if (not query.strip() and question.get("auto_query_pending")
                and meeting.get("mode") != "demo"
                and meeting.get("data_scope") in {"real", "synthetic"}
                and meeting.get("permissions", {}).get("auto_search")):
            if question.get("restricted_context"):
                raise PublicQueryRequired("请核对并填写允许公开发送的检索词")
            if callable(getattr(self.model, "generate_public_query", None)):
                draft = self.model.generate_public_query(meeting, question, **model_progress)
                candidate = (getattr(draft, "public_query", "") or "").strip()
                if candidate:
                    _check_automatic_query(candidate, meeting, question)
                    query = candidate
                    if progress:
                        progress("generated_public_query", {"query": query})
                else:
                    raise PublicQueryRequired("未能自动生成允许外发的公开检索词，请手动补充后查证")
            else:
                raise PublicQueryRequired("未生成公开检索词，请补充后查证")
        if not query.strip():
            raise ValueError('缺少获准外发的公开检索词')
        if question.get('public_query_origin') == 'model' and meeting.get('data_scope') in {'real', 'synthetic'}:
            _check_automatic_query(query, meeting, question)
        if progress:
            progress("search_query", {"query": query})
        fast_search = (meeting.get("state") == "active" and meeting.get("input_kind", "live") != "audio_file" and not target)
        multi_search = (meeting.get("data_scope") == "real"
                        and (isinstance(self.search, SearchHTTP) or getattr(self.search, "supports_multi_query", False) is True))

        deferred = getattr(self.search, "supports_deferred_fetch", False) is True
        search_guard = search_dispatch or guard
        options = {"before_dispatch": search_guard} if search_guard and isinstance(self.search, SearchHTTP) else {}

        def call_search(q_str, *, fast=fast_search):
            if search_guard:
                search_guard()
            kwargs = dict(options)
            if getattr(self.search, "supports_fast_mode", False) is True:
                kwargs["fast"] = fast
            lookup = self.search.search_candidates if deferred else self.search.search
            return lookup(q_str, **kwargs)

        # An explicitly approved owner query is not permission to send words
        # from a private title, nor to expand the query or incur another search.
        expand = multi_search and not (question.get("web_search_requested") or question.get("public_query_origin") == "owner")
        if expand:
            public_context = {"title": query, "public_query": query}
            queries = build_search_queries(public_context, target_for(public_context), query)
        else:
            queries = [query]
        if not queries:
            raise PublicQueryRequired("请核对并填写允许公开发送的检索词")
        if len(queries) > 1:
            batches = self._parallel_queries(call_search, queries)
            results = [item for batch in batches for item in (batch or [])]
        else:
            results = call_search(queries[0])
        if deferred:
            # Only a transient ranking copy sees the snippet. Drop it before
            # passing URL/title/date to the content request or to persistence.
            ranked = []
            for item in results:
                view = {**item, "text": item.get("_rank_snippet", "")}
                ranked.append((authority_score(view, question, target), item))
            ranked.sort(key=lambda pair: pair[0], reverse=True)
            candidates, seen = [], set()
            for _, item in ranked:
                key = _prefetch_candidate_key(item)
                if key and key not in seen:
                    seen.add(key)
                    candidates.append({field: item.get(field) for field in ("url", "title", "date")})
                if len(candidates) == 6:
                    break
            results = self.search.fetch_pages(candidates, **options)
        stage("reading")
        sources = read_sources(results, include_metadata=bool(target))
        if expand and not deferred and not any(s.get("read_status") == "read" for s in sources):
            fallback_q = _broadened_fallback_query(query)
            if fallback_q and fallback_q not in queries:
                # Only a *successful*, empty round can broaden the query.
                # Denied/unknown/over-budget is terminal, including on fallback.
                extra = call_search(fallback_q, fast=False)
                sources = read_sources([*results, *extra], include_metadata=bool(target))
        if len(sources) > 1:
            scored_sources = [(authority_score(s, question, target), idx, s) for idx, s in enumerate(sources)]
            scored_sources.sort(key=lambda item: (item[0], -item[1]), reverse=True)
            positive_count = sum(1 for sc, _, _ in scored_sources if sc >= 1.0)
            if positive_count >= 2:
                scored_sources = [item for item in scored_sources if item[0] >= 0]
            non_low_high = sum(
                1 for sc, _, s in scored_sources
                if sc >= 1.0 and not _is_low_authority_url(s.get("url"))
            )
            if non_low_high >= 3:
                scored_sources = [item for item in scored_sources if not _is_low_authority_url(item[2].get("url"))]
            winner_by_key = {}
            for sc, idx, s in scored_sources:
                dedup_key = _canonical_source_key(s)
                if not dedup_key:
                    continue
                priority = (s.get("read_status") == "read" and bool(s.get("text")), sc, -idx)
                prev = winner_by_key.get(dedup_key)
                if prev is None or priority > prev[0]:
                    winner_by_key[dedup_key] = (priority, s)
            deduped_sources, seen_keys = [], set()
            for _, _, s in scored_sources:
                dedup_key = _canonical_source_key(s)
                if dedup_key:
                    if dedup_key in seen_keys:
                        continue
                    seen_keys.add(dedup_key)
                    deduped_sources.append(winner_by_key[dedup_key][1])
                else:
                    deduped_sources.append(s)
            sources = deduped_sources
        sources = sources[:6]
        if progress:
            progress("sources_ready", {"result_count": len(results), "sources": sources})
        inferred_standard_id, candidate_standard_sources = infer_candidate_standard(target, sources)
        fallback_standard_sources = []
        if target and target["identifier"]:
            reading = [s for s in sources if official_source(target, s)[1] == "body"]
        elif target:
            reading = candidate_standard_sources
            if not reading:
                fallback_standard_sources = related_standard_sources(target, sources)
                reading = fallback_standard_sources
        else:
            reading = sources
        if not reading:
            return {"answer": "本次搜索未返回可核验的网页正文，暂不提供事实性回答。", "claims": [],
                    "brief": {"short_answer": "本次未获得可核验的网页正文，暂时无法回答这个问题。",
                              "key_points": [{"text": "需要补充包含相关内容的原始资料，或调整检索范围后再查。", "kind": "explanation", "claim_indices": []}],
                              "caveat": "搜索摘要没有作为原文证据使用。"},
                    "uncertainty": ["搜索结果摘要没有作为原文使用。", "未静默调用其他搜索或抓取服务。"],
                    "evidence_status": "insufficient", "sources": sources}
        stage("synthesizing")
        synthesis = {**question, 'public_query': query}
        # Search, query construction, routing and source reads never receive memory.
        if synthesis_memory is not None:
            model_progress['synthesis_memory'] = synthesis_memory
        if inferred_standard_id:
            synthesis["candidate_standard_hint"] = (
                f"会议未提及具体标准编号，本次检索命中候选国标 {inferred_standard_id}。"
                "请据此整理所问框架/方向要点，并在 caveat 与 uncertainty 注明需参会者确认是否指该编号。"
            )
        elif fallback_standard_sources:
            synthesis["candidate_standard_hint"] = (
                "会议未提及具体标准编号，本次检索也未锁定唯一 GB/T 编号，但已读取公开标准立项或行业标准化资料。"
                "请仅基于已读公开资料概括所问评测框架与核心方向，严禁臆造具体标准编号或条款号，"
                "并在 caveat 与 uncertainty 明确注明编号未确认、需核对群内原文件。"
            )
        if internal:
            synthesis['evidence_need'] = 'mixed'  # Web evidence concerns only the public part of the question.
        quick = None
        if (progress and not internal and meeting.get('data_scope') == 'real' and meeting.get('state') == 'active'
                and meeting.get('input_kind') != 'audio_file'
                and not target
                and not getattr(type(self.model), 'supports_single_pass_brief', False)
                and callable(getattr(type(self.model), 'quick_answer', None))):
            synthesis['hide_unverified_draft'] = True
            try:
                candidate = validate_result({**self.model.quick_answer(meeting, synthesis, reading, **model_progress),
                                             'sources': reading})
            except (ValueError, RequestOutcomeUnknown):
                candidate = None  # The full answer has access to all of the source passages.
            if candidate and candidate['evidence_status'] in {'supported', 'mixed'}:
                if need == 'mixed':
                    candidate['evidence_status'] = 'mixed'
                    boundary = '公开来源仅核验公开部分，企业实际情况仍需核对内部记录。'
                    candidate['brief']['caveat'] = boundary
                    candidate['uncertainty'] = [boundary]
                quick = candidate
            if quick:
                progress('verified_brief', quick)
                synthesis['verified_brief'] = quick['brief']['short_answer']
        try:
            answer = self.model.answer(meeting, synthesis, reading, **model_progress)
            checked = validate_result({**answer, "sources": sources})
        except (ValueError, RuntimeError):
            if not quick:
                raise
            note = '完整分析未能生成，已保留会中短答及其出处。'
            return {**quick, 'uncertainty': [*quick['uncertainty'][:11], note],
                    'brief': {**quick['brief'], 'caveat': ((quick['brief'].get('caveat') or '')[:140] + ' ' + note).strip()}}
        if inferred_standard_id and checked.get("claims"):
            notice = f"会议未提及标准编号，以下基于检索命中的唯一候选国标 {inferred_standard_id} 整理，请核对是否与群内所发文件一致。"
            if checked.get("evidence_status") == "supported":
                checked["evidence_status"] = "mixed"
            if checked.get("brief") and notice not in (checked["brief"].get("caveat") or ""):
                checked["brief"]["caveat"] = notice[:180]
            if notice not in checked.get("uncertainty", []):
                checked["uncertainty"] = [notice, *checked.get("uncertainty", [])[:11]]
        elif fallback_standard_sources and checked.get("claims"):
            notice = "会议未提及具体标准编号，本次检索未锁定唯一国标号，以下仅依据公开标准动态整理供参考，请核对原文件编号。"
            if checked.get("evidence_status") == "supported":
                checked["evidence_status"] = "mixed"
            if checked.get("brief") and notice not in (checked["brief"].get("caveat") or ""):
                checked["brief"]["caveat"] = notice[:180]
            if notice not in checked.get("uncertainty", []):
                checked["uncertainty"] = [notice, *checked.get("uncertainty", [])[:11]]
        if (must_search or self.choose_search) and checked['evidence_status'] not in {'supported', 'mixed'}:
            if target:
                return checked  # Formal originals get their separate lookup status at publication.
            if checked['evidence_status'] == 'insufficient':
                return checked
            note = '公开正文未能核实所问事实。请核对具体对象和原始出处。'
            return {**checked, 'answer': note, 'brief': None, 'claims': [], 'uncertainty': [note],
                    'evidence_status': 'insufficient', 'analysis': None}
        if internal:
            note = '公开来源仅核验行业部分，本企业情况需另核内部原始记录。'
            checked['evidence_status'] = 'insufficient'
            checked['uncertainty'] = [note, *checked['uncertainty'][:11]]
        elif need == 'mixed':
            note = '公开来源仅核验公开部分，内部情况需另核本场或企业原始记录。'
            checked['evidence_status'] = 'mixed'
            checked['uncertainty'] = [note, *checked['uncertainty'][:11]]
        return checked


class DemoResearcher:
    """A deliberately synthetic pipeline fixture, never a network fallback."""
    def run(self, meeting, question, stage):
        if meeting["data_scope"] != "synthetic" or meeting["mode"] != "demo":
            raise ValueError("demo researcher requires a synthetic demo meeting")
        stage("reading")
        body = "合成测试正文：工作流通过预先设定的步骤组织处理过程，智能体根据当前目标和反馈选择后续行动。两种方式可以组合使用。选择时需要考虑流程确定性、工具边界和人工判断。此段只用于验证引用和文档生成，不是外部查证。"
        source = read_sources([{"title": "合成资料：工作流与智能体", "url": "https://fixture.invalid/workflow", "content": body}])[0]
        source["read_method"] = "synthetic_fixture"
        stage("synthesizing")
        return {"answer": "这是一份合成参考回答，用于展示从问题到原文佐证再到 Markdown 的完整路径。真实会议中应读取实际来源后，结合讨论范围给出参考材料。",
                "brief": {"short_answer": "合成材料描述了预设步骤和按反馈行动两种方式，可以组合使用。",
                          "key_points": [{"text": "材料以预设步骤描述工作流，以根据目标和反馈选择行动描述智能体。", "kind": "source_claim", "claim_indices": [1]}],
                          "caveat": "这是合成演示，没有进行真实检索，不能作为业务依据。"},
                "claims": [{"text": "合成材料分别描述了预设步骤和按反馈选择行动两种处理方式。", "source_id": source["id"], "quote": "工作流通过预先设定的步骤组织处理过程，智能体根据当前目标和反馈选择后续行动。"}],
                "uncertainty": ["未进行真实网络搜索，也未调用模型。", "本材料不能用于会议业务判断。"],
                "evidence_status": "supported", "sources": [source]}
