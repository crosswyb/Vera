"""Local workbench HTTP boundary; the retired replay/RTC routes are archived."""

import copy
import gzip
import os
import re
from pathlib import Path
import threading

from flask import Flask, g, jsonify, render_template, request
from pydantic import ValidationError
from werkzeug.exceptions import HTTPException
from werkzeug.routing import Map

from live.store import LiveError, LiveStore, require


_COMPRESSIBLE_MIMETYPES = frozenset({
    "application/json",
    "text/html",
    "text/plain",
    "text/css",
    "application/javascript",
    "text/javascript",
})
_GZIP_MIN_BYTES = 4096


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


class _CachingFlask(Flask):
    url_map_class = _COWMap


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
            g.member = store.authenticate(token[7:] if token.startswith("Bearer ") else "")
            if request.path.startswith("/internal/"):
                require(g.member["role"] == "agent", "只允许内部 worker")

    @app.after_request
    def headers(response):
        response.headers.update({"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff", "Referrer-Policy": "no-referrer",
                                 "Content-Security-Policy": "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; connect-src 'self'; media-src 'self' blob:; img-src 'self' data:; frame-ancestors 'none'; base-uri 'none'; form-action 'self'"})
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
                compressed = gzip.compress(body, compresslevel=1)
                if len(compressed) < len(body):
                    response.set_data(compressed)
                    response.headers["Content-Encoding"] = "gzip"
                    response.vary.add("Accept-Encoding")
                    etag = response.headers.get("ETag")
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
