"""Local workbench HTTP boundary; the retired replay/RTC routes are archived."""

import copy
import os
from pathlib import Path
import threading

from flask import Flask, g, jsonify, render_template, request
from pydantic import ValidationError
from werkzeug.exceptions import HTTPException
from werkzeug.routing import Map

from live.store import LiveError, LiveStore, require


_URL_MAP_CACHE: dict[tuple, Map] = {}
_URL_MAP_CACHE_LOCK = threading.Lock()


def _freeze_route_option(value):
    if isinstance(value, dict):
        return ("dict", tuple(sorted((k, _freeze_route_option(v)) for k, v in value.items())))
    if isinstance(value, (list, tuple)):
        return ("seq", tuple(_freeze_route_option(v) for v in value))
    if isinstance(value, (set, frozenset)):
        return ("set", tuple(sorted(_freeze_route_option(v) for v in value)))
    return value


class _COWMap(Map):
    """Werkzeug Map that shares a precompiled rule table until mutated."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._shared = False

    def add(self, rulefactory):
        if getattr(self, "_shared", False):
            fresh = Map(
                default_subdomain=self.default_subdomain,
                strict_slashes=self.strict_slashes,
                merge_slashes=self.merge_slashes,
                redirect_defaults=self.redirect_defaults,
                converters=self.converters,
                sort_parameters=self.sort_parameters,
                sort_key=self.sort_key,
                host_matching=self.host_matching,
            )
            for existing_rule in self._rules:
                fresh.add(existing_rule.empty())
            self.__dict__.update(fresh.__dict__)
            self._shared = False
        return super().add(rulefactory)


class _CachingFlask(Flask):
    """Defer rule compilation during create_app() and reuse compiled url_maps by exact route signature."""

    url_map_class = _COWMap

    def __init__(self, *args, **kwargs):
        self._deferring_rules = False
        self._deferred_rule_specs = []
        super().__init__(*args, **kwargs)

    def _begin_deferred_rules(self):
        self._deferring_rules = True

    def add_url_rule(self, rule, endpoint=None, view_func=None, provide_automatic_options=None, **options):
        if self._deferring_rules:
            if endpoint is None:
                assert view_func is not None, "expected view func if endpoint is not provided."
                endpoint = view_func.__name__
            methods = options.get("methods")
            methods_key = tuple(sorted(m.upper() for m in methods)) if methods is not None else None
            try:
                spec_opts = tuple(
                    sorted((k, _freeze_route_option(v)) for k, v in options.items() if k != "methods")
                )
                key_item = (rule, endpoint, provide_automatic_options, methods_key, spec_opts)
                hash(key_item)
            except TypeError:
                self._flush_deferred_rules()
                return super().add_url_rule(rule, endpoint, view_func, provide_automatic_options, **options)
            if view_func is not None:
                old_func = self.view_functions.get(endpoint)
                if old_func is not None and old_func != view_func:
                    raise AssertionError(
                        f"View function mapping is overwriting an existing endpoint function: {endpoint}"
                    )
                self.view_functions[endpoint] = view_func
            self._deferred_rule_specs.append((key_item, rule, endpoint, provide_automatic_options, options))
            return None
        return super().add_url_rule(rule, endpoint, view_func, provide_automatic_options, **options)

    def _flush_deferred_rules(self):
        if not self._deferring_rules:
            return
        self._deferring_rules = False
        specs = self._deferred_rule_specs
        self._deferred_rule_specs = []
        for _key_item, rule, endpoint, provide_automatic_options, options in specs:
            super().add_url_rule(rule, endpoint, None, provide_automatic_options, **options)

    def _finalize_deferred_rules(self):
        if not self._deferring_rules:
            return
        self._deferring_rules = False
        specs = self._deferred_rule_specs
        self._deferred_rule_specs = []
        signature = (
            self.url_map.host_matching,
            self.url_map.strict_slashes,
            tuple(item[0] for item in specs),
        )
        with _URL_MAP_CACHE_LOCK:
            cached = _URL_MAP_CACHE.get(signature)
        if cached is not None:
            shared = copy.copy(cached)
            shared._shared = True
            self.url_map = shared
            return
        for _key_item, rule, endpoint, provide_automatic_options, options in specs:
            super().add_url_rule(rule, endpoint, None, provide_automatic_options, **options)
        self.url_map.update()
        with _URL_MAP_CACHE_LOCK:
            cached = _URL_MAP_CACHE.setdefault(signature, self.url_map)
        shared = copy.copy(cached)
        shared._shared = True
        self.url_map = shared


def create_app(database=None, config=None):
    app = _CachingFlask(__name__)
    app._begin_deferred_rules()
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
    app._finalize_deferred_rules()
    return app


if __name__ == "__main__":
    from dotenv import load_dotenv
    load_dotenv(Path(__file__).parent / ".env.live", override=False)
    create_app().run(host=os.getenv("ZSJH_LIVE_HOST", "127.0.0.1"), port=int(os.getenv("ZSJH_LIVE_PORT", "8766")), threaded=True)
