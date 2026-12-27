"""Local workbench HTTP boundary; the retired replay/RTC routes are archived."""

import copy
import gzip
import hashlib
import mimetypes
import os
import re
import stat
from collections import OrderedDict
from pathlib import Path
import threading

from flask import Flask, Response, abort, g, jsonify, render_template, request, send_file
from pydantic import ValidationError
from werkzeug.exceptions import HTTPException
from werkzeug.http import http_date, parse_date
from werkzeug.routing import Map
from werkzeug.security import safe_join

from live.store import LiveError, LiveStore, match_if_none_match, require


_COMPRESSIBLE_MIMETYPES = frozenset({
    "application/json",
    "text/html",
    "text/plain",
    "text/css",
    "application/javascript",
    "text/javascript",
})
_GZIP_MIN_BYTES = 4096

_STATIC_GZIP_MIN_BYTES = 1024
_STATIC_CACHE_MAX_ENTRIES = 64
_STATIC_CACHE_MAX_BYTES = 16 * 1024 * 1024
_STATIC_GZIP_MAX_RAW_BYTES = 64 * 1024 * 1024
_GZIP_RESP_CACHE_MAX_ENTRIES = 32
_GZIP_RESP_CACHE_MAX_BYTES = 16 * 1024 * 1024

_STATIC_COMPRESSIBLE_MIMETYPES = frozenset({
    "application/javascript",
    "text/javascript",
    "text/css",
    "image/svg+xml",
    "application/json",
    "text/html",
    "text/plain",
    "application/wasm",
    "application/xml",
    "text/xml",
})
_STATIC_EXT_MIMETYPES = {
    ".js": "text/javascript",
    ".mjs": "text/javascript",
    ".css": "text/css",
    ".svg": "image/svg+xml",
    ".json": "application/json",
    ".html": "text/html",
    ".txt": "text/plain",
    ".wasm": "application/wasm",
    ".xml": "application/xml",
}
_STATIC_SKIP_COMPRESS_EXTS = frozenset({
    ".woff2", ".woff", ".png", ".webp", ".jpg", ".jpeg", ".gif", ".avif",
    ".ico", ".gz", ".br", ".zst", ".zip", ".mp4", ".mp3", ".m4a", ".webm",
    ".ogg", ".pdf",
})
_HASHED_STATIC_ASSET_RE = re.compile(
    r"^app/(?:chunks|assets)/(?:.+/)?[^/]+-[A-Za-z0-9_-]{8,}\.[A-Za-z0-9]+$"
)
_STATIC_IMMUTABLE_CC = "public, max-age=31536000, immutable"
_STATIC_REVALIDATE_CC = "public, max-age=0, must-revalidate"


_QVALUE_RE = re.compile(r"q\s*=\s*([0-9.]+)")
_QPARAM_PREFIX_RE = re.compile(r"q\s*=")


def _accepts_gzip(header_value):
    if not header_value or "gzip" not in header_value.lower():
        return False
    for part in header_value.lower().split(","):
        tokens = [t.strip() for t in part.split(";")]
        if tokens and tokens[0] == "gzip":
            for param in tokens[1:]:
                match = _QVALUE_RE.fullmatch(param)
                if match:
                    try:
                        if float(match.group(1)) <= 0.0:
                            return False
                    except ValueError:
                        return False
                elif _QPARAM_PREFIX_RE.match(param):
                    return False
            return True
    return False


_URL_MAP_CACHE: dict[tuple, Map] = {}
_URL_MAP_CACHE_LOCK = threading.Lock()


class _COWMap(Map):
    """Compile Flask's resolved rules once per topology, detach before adding a route."""

    def __init__(self, *args, **kwargs):
        self._deferred = []
        self._shared = False
        super().__init__(*args, **kwargs)

    def add(self, rulefactory):
        # Let Flask resolve the endpoint, view methods and automatic OPTIONS
        # before we cache anything. Only defer Werkzeug's expensive binding.
        if self._deferred is not None:
            self._deferred.extend(rulefactory.get_rules(self))
            return
        if self._shared:
            rules = list(self.iter_rules())
            super().__init__(
                default_subdomain=self.default_subdomain,
                strict_slashes=self.strict_slashes,
                merge_slashes=self.merge_slashes,
                redirect_defaults=self.redirect_defaults,
                converters=self.converters,
                sort_parameters=self.sort_parameters,
                sort_key=self.sort_key,
                host_matching=self.host_matching,
            )
            for rule in rules:
                # Rule.empty() omits Flask's automatic OPTIONS marker as well
                # as Werkzeug merge_slashes and websocket in some versions.
                clone = rule.empty()
                clone.merge_slashes = rule.merge_slashes
                clone.websocket = rule.websocket
                clone.provide_automatic_options = rule.provide_automatic_options
                super().add(clone)
            self._shared = False
        super().add(rulefactory)

    def compiled(self):
        rules, self._deferred = self._deferred, None
        signature = (
            self.host_matching, self.strict_slashes, self.merge_slashes,
            tuple((
                rule.rule, rule.endpoint, frozenset(rule.methods or ()),
                rule.provide_automatic_options, rule.strict_slashes, rule.merge_slashes,
                rule.subdomain, rule.host, rule.websocket, rule.build_only,
                rule.redirect_to, rule.alias, tuple(sorted((rule.defaults or {}).items())),
            ) for rule in rules),
        )
        try:
            with _URL_MAP_CACHE_LOCK:
                cached = _URL_MAP_CACHE.get(signature)
        except TypeError:
            # Unhashable defaults must retain their per-app semantics.
            for rule in rules:
                super().add(rule)
            return self
        if cached is None:
            for rule in rules:
                super().add(rule)
            self.update()
            with _URL_MAP_CACHE_LOCK:
                cached = _URL_MAP_CACHE.setdefault(signature, self)
        shared = copy.copy(cached)
        shared.converters = cached.converters.copy()
        shared._shared = True
        return shared


def _is_hashed_static_filename(filename: str) -> bool:
    if not filename or "\\" in filename:
        return False
    norm = filename.lstrip("/")
    if ".." in norm.split("/"):
        return False
    return _HASHED_STATIC_ASSET_RE.fullmatch(norm) is not None


def _static_cache_control(filename: str) -> str:
    return _STATIC_IMMUTABLE_CC if _is_hashed_static_filename(filename) else _STATIC_REVALIDATE_CC


def _guess_static_mimetype(resolved: Path) -> tuple[str, str | None]:
    mimetype, encoding = mimetypes.guess_type(str(resolved))
    if not mimetype:
        mimetype = _STATIC_EXT_MIMETYPES.get(resolved.suffix.lower(), "application/octet-stream")
    return mimetype, encoding


def _is_static_compressible(resolved: Path, mimetype: str | None, encoding: str | None) -> bool:
    if encoding is not None:
        return False
    if resolved.suffix.lower() in _STATIC_SKIP_COMPRESS_EXTS:
        return False
    return bool(
        mimetype in _STATIC_COMPRESSIBLE_MIMETYPES
        or (mimetype and mimetype.endswith(("+json", "+xml")))
    )


class _StaticGzipCache:
    """Thread-safe bounded LRU pre-gzip cache for packaged /static/* assets."""

    def __init__(self, maxsize=_STATIC_CACHE_MAX_ENTRIES, max_bytes=_STATIC_CACHE_MAX_BYTES):
        self._maxsize = maxsize
        self._max_bytes = max_bytes
        self._lock = threading.Lock()
        self._entries: OrderedDict[tuple, bytes | None] = OrderedDict()
        self._total_bytes = 0

    def get(self, key: tuple) -> tuple[bool, bytes | None]:
        with self._lock:
            if key not in self._entries:
                return False, None
            self._entries.move_to_end(key)
            return True, self._entries[key]

    def put(self, key: tuple, gz_bytes: bytes | None) -> None:
        size = len(gz_bytes) if gz_bytes is not None else 0
        if size > self._max_bytes:
            return
        with self._lock:
            old = self._entries.pop(key, None)
            if old is not None:
                self._total_bytes -= len(old)
            self._entries[key] = gz_bytes
            self._total_bytes += size
            while len(self._entries) > self._maxsize or self._total_bytes > self._max_bytes:
                _, evicted = self._entries.popitem(last=False)
                if evicted is not None:
                    self._total_bytes -= len(evicted)

    @property
    def entry_count(self) -> int:
        with self._lock:
            return len(self._entries)

    @property
    def total_bytes(self) -> int:
        with self._lock:
            return self._total_bytes


class _GzipResponseCache:
    """Thread-safe bounded LRU cache for after_request gzip bodies, keyed by (etag, level).

    NEVER trusts an ETag alone: hits require exact raw length match AND either
    O(1) bytes identity or exact blake2b-128 digest match.
    """

    def __init__(self, maxsize=_GZIP_RESP_CACHE_MAX_ENTRIES, max_bytes=_GZIP_RESP_CACHE_MAX_BYTES):
        self._maxsize = maxsize
        self._max_bytes = max_bytes
        self._lock = threading.Lock()
        # key -> (raw_ref_or_None, blake2b_digest, raw_len, gz_bytes, accounted_bytes)
        self._entries: OrderedDict[tuple, tuple[bytes | None, bytes, int, bytes, int]] = OrderedDict()
        self._total_bytes = 0
        self.hits = 0
        self.misses = 0

    def get_or_compress(self, etag: str, body: bytes, compresslevel: int = 1) -> bytes:
        key = (etag, compresslevel)
        raw_len = len(body)
        with self._lock:
            entry = self._entries.get(key)
            if entry is not None and entry[2] == raw_len:
                raw_ref = entry[0]
                if raw_ref is not None and body is raw_ref:
                    self._entries.move_to_end(key)
                    self.hits += 1
                    return entry[3]
                expected_digest = entry[1]
                cached_gz = entry[3]
            else:
                expected_digest = None
                cached_gz = None

        body_digest = hashlib.blake2b(body, digest_size=16).digest()
        if expected_digest is not None and body_digest == expected_digest:
            with self._lock:
                self.hits += 1
                cur = self._entries.get(key)
                if cur is not None and cur[1] == body_digest and cur[2] == raw_len:
                    self._entries.move_to_end(key)
                    return cur[3]
            return cached_gz

        gz_bytes = gzip.compress(body, compresslevel=compresslevel)
        with self._lock:
            self.misses += 1
            gz_len = len(gz_bytes)
            if gz_len < raw_len and gz_len <= self._max_bytes:
                raw_ref = body if (raw_len <= self._max_bytes // 4 and raw_len + gz_len <= self._max_bytes) else None
                accounted = (raw_len if raw_ref is not None else 0) + gz_len
                old = self._entries.pop(key, None)
                if old is not None:
                    self._total_bytes -= old[4]
                self._entries[key] = (raw_ref, body_digest, raw_len, gz_bytes, accounted)
                self._total_bytes += accounted
                while len(self._entries) > self._maxsize or self._total_bytes > self._max_bytes:
                    _, evicted = self._entries.popitem(last=False)
                    self._total_bytes -= evicted[4]
        return gz_bytes

    @property
    def entry_count(self) -> int:
        with self._lock:
            return len(self._entries)

    @property
    def total_bytes(self) -> int:
        with self._lock:
            return self._total_bytes


class _CachingFlask(Flask):
    url_map_class = _COWMap

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._static_gzip_cache = _StaticGzipCache()

    def send_static_file(self, filename):
        static_folder = self.static_folder
        if not static_folder:
            abort(404)
        joined = safe_join(str(static_folder), filename)
        if joined is None:
            abort(404)
        static_root = Path(static_folder).resolve()
        try:
            resolved = Path(joined).resolve()
        except OSError:
            abort(404)
        if not resolved.is_relative_to(static_root):
            abort(404)
        try:
            st = resolved.stat()
        except OSError:
            abort(404)
        if not stat.S_ISREG(st.st_mode):
            abort(404)

        cache_control = _static_cache_control(filename)
        # An in-place package refresh may preserve mtime and file size.
        signature = (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns)
        strong_etag = '"st:' + ":".join(f"{part:x}" for part in signature) + '"'
        last_modified = http_date(st.st_mtime)
        mimetype, encoding = _guess_static_mimetype(resolved)
        compressible = (
            _is_static_compressible(resolved, mimetype, encoding)
            and st.st_size >= _STATIC_GZIP_MIN_BYTES
        )

        # Conditional 304 (skipped on Range requests so partial responses stay intact).
        if "Range" not in request.headers:
            inm = request.headers.get("If-None-Match")
            if inm:
                matched = match_if_none_match(inm, strong_etag)
                if matched:
                    resp = Response(b"", status=304)
                    resp.headers["ETag"] = matched
                    resp.headers["Last-Modified"] = last_modified
                    resp.headers["Cache-Control"] = cache_control
                    if compressible:
                        resp.vary.add("Accept-Encoding")
                    return resp
            elif ims := request.headers.get("If-Modified-Since"):
                ims_dt = parse_date(ims)
                if ims_dt is not None and int(st.st_mtime) <= int(ims_dt.timestamp()):
                    resp = Response(b"", status=304)
                    resp.headers["ETag"] = strong_etag
                    resp.headers["Last-Modified"] = last_modified
                    resp.headers["Cache-Control"] = cache_control
                    if compressible:
                        resp.vary.add("Accept-Encoding")
                    return resp

        if (
            request.method != "HEAD"
            and "Range" not in request.headers
            and compressible
            and st.st_size <= _STATIC_GZIP_MAX_RAW_BYTES
            and _accepts_gzip(request.headers.get("Accept-Encoding", ""))
        ):
            cache_key = (str(resolved), *signature)
            hit, gz_bytes = self._static_gzip_cache.get(cache_key)
            if not hit:
                try:
                    raw = resolved.read_bytes()
                except OSError:
                    abort(404)
                compressed = gzip.compress(raw, compresslevel=6)
                gz_bytes = compressed if len(compressed) < len(raw) else None
                self._static_gzip_cache.put(cache_key, gz_bytes)
            if gz_bytes is not None:
                resp = Response(gz_bytes, status=200, mimetype=mimetype)
                resp.headers["Content-Encoding"] = "gzip"
                resp.headers["Content-Length"] = str(len(gz_bytes))
                resp.headers["Cache-Control"] = cache_control
                resp.headers["ETag"] = "W/" + strong_etag
                resp.headers["Last-Modified"] = last_modified
                resp.vary.add("Accept-Encoding")
                return resp

        resp = send_file(
            resolved,
            mimetype=mimetype,
            conditional=False,
            etag=False,
            last_modified=st.st_mtime,
        )
        resp.set_etag(strong_etag.strip('"'))
        resp.headers["Cache-Control"] = cache_control
        resp.headers["Last-Modified"] = last_modified
        if compressible:
            resp.vary.add("Accept-Encoding")
        try:
            # Werkzeug strips W/ when parsing If-Range. A weak tag from the
            # gzip representation must never qualify for an identity slice.
            if_range = request.headers.get("If-Range")
            resp.make_conditional(
                request,
                accept_ranges=if_range is None or if_range.strip() in {strong_etag, last_modified},
                complete_length=st.st_size,
            )
        except Exception:
            resp.close()
            raise
        return resp


def create_app(database=None, config=None):
    app = _CachingFlask(__name__)
    app.json.ensure_ascii = False
    app.json.sort_keys = False
    app.config.update(MAX_CONTENT_LENGTH=64 * 1024,
                      TRUSTED_HOSTS=os.getenv("ZSJH_LIVE_TRUSTED_HOSTS", "localhost,127.0.0.1,[::1]").split(","),
                      LIVE_DB=database or os.getenv("ZSJH_LIVE_DB", ".zsjh/workbench-pilot/workbench.sqlite3"),
                      LIVE_ENABLED=True)
    if config:
        app.config.update(config)
    capabilities = dict(app.config.get("WORKBENCH_CAPABILITIES", {}))
    if "memory_learning_quality_trial" not in capabilities:
        capabilities["memory_learning_quality_trial"] = os.getenv("ZSJH_WB_MEMORY_QUALITY_TRIAL", "1") != "0"
    if "live_asr_refinement" not in capabilities:
        capabilities["live_asr_refinement"] = not app.config.get("TESTING", False)
    if "detection_triage" not in capabilities:
        capabilities["detection_triage"] = not app.config.get("TESTING", False)
    if "memory_live_enrichment" not in capabilities:
        capabilities["memory_live_enrichment"] = not app.config.get("TESTING", False)
    if "scene_gate_enabled" not in capabilities:
        raw_sg = os.getenv("VERA_WB_SCENE_GATE")
        capabilities["scene_gate_enabled"] = (
            raw_sg.lower() not in {"0", "false", "no"}
            if raw_sg is not None
            else not app.config.get("TESTING", False)
        )
    if "claim_audit_enabled" not in capabilities:
        raw_ca = os.getenv("VERA_WB_CLAIM_AUDIT")
        capabilities["claim_audit_enabled"] = (
            raw_ca.lower() not in {"0", "false", "no"}
            if raw_ca is not None
            else not app.config.get("TESTING", False)
        )
    if "minutes_v2" not in capabilities:
        from live.workbench_api import resolve_minutes_v2_enabled

        capabilities["minutes_v2"] = resolve_minutes_v2_enabled(
            testing=bool(app.config.get("TESTING", False))
        )
    app.config["WORKBENCH_CAPABILITIES"] = capabilities
    store = LiveStore(Path(app.config["LIVE_DB"]))
    app.extensions["live_store"] = store
    gzip_response_cache = _GzipResponseCache()
    app.extensions["gzip_response_cache"] = gzip_response_cache
    app.extensions["static_gzip_cache"] = app._static_gzip_cache

    @app.before_request
    def boundary():
        require(app.config["LIVE_ENABLED"], "实时试点已关闭", 503)
        if request.method in {"POST", "PUT", "DELETE", "PATCH"}:
            # Only the two question writes use this pre-dispatch confirmation.
            # Never infer an uncommitted write in the generic error handler.
            rejected = ({"write_status": "not_applied"}
                        if request.endpoint in {"workbench_edit", "workbench_action"} else {})
            require(request.headers.get("Sec-Fetch-Site") != "cross-site", "拒绝跨站修改", 403, **rejected)
            origin = request.headers.get("Origin")
            require(not origin or origin == request.host_url.rstrip("/"), "拒绝跨站修改", 403, **rejected)
            if request.endpoint == "workbench_attach_reference":
                from live.reference_parser import MAX_FILE_BYTES
                request.max_content_length = MAX_FILE_BYTES + 1024 * 1024
                require(request.mimetype == "multipart/form-data", "请使用文件表单添加资料", 415)
            else:
                if request.endpoint == "speaker_local_internal_analyze_complete":
                    request.max_content_length = 10 * 1024 * 1024
                elif request.endpoint == "personal_note_edit":
                    request.max_content_length = 1536 * 1024
                elif request.endpoint == "workbench_audio_batch":
                    request.max_content_length = 1024 * 1024
                require(request.is_json, "修改请求必须使用 JSON", 415, **rejected)
        if request.endpoint in {"workbench_attach_reference", "workbench_list_references",
                                "workbench_search_references", "workbench_locate_reference",
                                "workbench_delete_reference"}:
            require(request.remote_addr in {"127.0.0.1", "::1"}, "本机资料仅允许在本机访问", 403)
        if request.path.startswith(("/live/", "/internal/live/")):
            token = request.headers.get("Authorization", "")
            bearer = token[7:] if token.startswith("Bearer ") else ""
            desktop = app.extensions.get("desktop_credentials")
            if desktop is not None:
                # No fallback to a persistent bearer on a desktop listener.
                bearer = desktop.get(bearer, "")
            g.member = store.authenticate(bearer)
            if request.path.startswith("/internal/"):
                require(g.member["role"] == "agent", "只允许内部 worker")

    @app.after_request
    def headers(response):
        is_packaged_static = (
            request.endpoint == "static"
            and request.path.startswith("/static/")
            and response.status_code in {200, 206, 304}
            and "Cache-Control" in response.headers
        )
        security_headers = {
            "X-Content-Type-Options": "nosniff",
            "Referrer-Policy": "no-referrer",
            "Content-Security-Policy": "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; connect-src 'self'; media-src 'self' blob:; img-src 'self' data:; frame-ancestors 'none'; base-uri 'none'; form-action 'self'",
        }
        if not is_packaged_static:
            security_headers["Cache-Control"] = "no-store"
        response.headers.update(security_headers)
        if (
            request.method != "HEAD"
            and response.status_code == 200
            and not response.direct_passthrough
            and not response.is_streamed
            and "Content-Encoding" not in response.headers
            and (
                response.mimetype in _COMPRESSIBLE_MIMETYPES
                or (response.mimetype and response.mimetype.endswith(("+json", "+xml")))
            )
            and _accepts_gzip(request.headers.get("Accept-Encoding", ""))
        ):
            body = response.get_data()
            if len(body) >= _GZIP_MIN_BYTES:
                etag = response.headers.get("ETag")
                if etag:
                    compressed = gzip_response_cache.get_or_compress(etag, body, compresslevel=1)
                else:
                    compressed = gzip.compress(body, compresslevel=1)
                if len(compressed) < len(body):
                    response.set_data(compressed)
                    response.headers["Content-Encoding"] = "gzip"
                    response.vary.add("Accept-Encoding")
                    if etag and etag.startswith('"'):
                        # RFC 9110 §8.8.3.3: content-coded transform weakens strong ETag.
                        response.headers["ETag"] = "W/" + etag
        return response

    @app.errorhandler(Exception)
    def error(exc):
        if isinstance(exc, LiveError):
            return jsonify(error=str(exc), **exc.details), exc.status
        if isinstance(exc, ValidationError):
            return jsonify(error="字段或动作不符合实时契约"), 400
        if isinstance(exc, HTTPException):
            if exc.code == 413:
                return jsonify(error="请求内容超过本机允许上限，请精简后重试。"), 413
            return jsonify(error=exc.description), exc.code
        if isinstance(exc, (ValueError, TypeError)):
            return jsonify(error="请求格式无效"), 400
        app.logger.error("live request failed: %s", type(exc).__name__)
        return jsonify(error="处理失败，已提交的工作仍在；请重试"), 500

    @app.get("/")
    def page():
        return render_template("workbench.html")

    @app.get("/health")
    def health():
        runtime = getattr(app.extensions.get("workbench"), "runtime", None)
        if runtime is None:
            return jsonify(status="ok", mode="workbench", scheduler={"status": "not_started"}, schema_version=1)
        scheduler = runtime.health()
        return jsonify(status=scheduler["status"], mode="workbench", scheduler=scheduler, schema_version=1), 200 if scheduler["status"] == "ok" else 503

    from live.workbench_api import register_workbench
    register_workbench(app, store)
    app.url_map = app.url_map.compiled()
    return app


if __name__ == "__main__":
    from dotenv import load_dotenv
    load_dotenv(Path(__file__).parent / ".env.live", override=False)
    create_app().run(host=os.getenv("ZSJH_LIVE_HOST", "127.0.0.1"), port=int(os.getenv("ZSJH_LIVE_PORT", "8766")), threaded=True)
