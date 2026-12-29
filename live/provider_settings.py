"""Private provider configuration, separate from meeting content and permissions.

The environment is a one-time migration source. Saved settings are immutable
snapshots: one paid task keeps one snapshot even when settings change mid-call.
"""

import ipaddress
import json
import os
import re
import secrets
import stat
import tempfile
import threading
from pathlib import Path
from typing import Literal
from urllib.parse import quote, urlsplit, urlunsplit

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator

from live.speech_settings import LOCAL_SPEECH_PROVIDERS, PROVIDER_KINDS, SpeechSettings
from live.store import LiveError, require


def loopback_url(value):
    host = urlsplit(value).hostname or ""
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return host.lower() == "localhost"


_URL_UNRESERVED = frozenset("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-._~")
_UPPER_HEX = frozenset("0123456789ABCDEF")


def _http_client_url_is_stable(parsed, path):
    host = (parsed.hostname or "").lower()
    if not host or host.startswith(("*", ".")):
        return False
    expected_netloc = f"[{host}]" if ":" in host else host
    if parsed.port is not None:
        expected_netloc += f":{parsed.port}"
    if parsed.netloc.lower() != expected_netloc:
        return False
    if path:
        if any(segment in {".", ".."} for segment in path.split("/")):
            return False
        if quote(path, safe="!#$%&'()*+,/:;=?@~") != path:
            return False
        parts = path.split("%")
        for part in parts[1:]:
            if len(part) < 2 or part[0] not in _UPPER_HEX or part[1] not in _UPPER_HEX:
                return False
            if chr(int(part[:2], 16)) in _URL_UNRESERVED:
                return False
    return True


def normalize_base_url(value, *, strip_completion=True, preserve_path=False):
    value = value.strip()
    try:
        parsed = urlsplit(value)
        port = parsed.port
    except ValueError:
        raise ValueError("服务地址无效") from None
    if (len(value) > 1000 or not parsed.hostname or parsed.username or parsed.password
            or parsed.query or parsed.fragment or any(c.isspace() or ord(c) < 32 or ord(c) == 127 for c in value)
            or parsed.scheme not in {"https", "http"} or port == 0
            or (parsed.scheme == "http" and not loopback_url(value))):
        raise ValueError("请使用 HTTPS BaseURL；本机服务可使用 http://localhost")
    if any(ord(c) >= 127 for c in value):
        raise ValueError("接口地址不能直接包含中文或非 ASCII 字符，请使用标准域名或百分号编码路径")
    path = parsed.path if preserve_path and parsed.path != "/" else parsed.path.rstrip("/")
    # Accept copied completion URLs for model and legacy search settings only.
    if strip_completion and path.endswith("/chat/completions"):
        path = path[:-len("/chat/completions")]
    normalized = urlunsplit((parsed.scheme, parsed.netloc.lower(), path, "", ""))
    if not _http_client_url_is_stable(parsed, path):
        raise ValueError("接口地址会被 HTTP 客户端改写，请使用百分号编码后的标准地址")
    return normalized


def origin(value):
    parsed = urlsplit(value)
    return parsed.scheme, parsed.hostname, parsed.port or (443 if parsed.scheme == "https" else 80)


SEARCH_PROVIDER_LABELS = {
    "deepseek": "DeepSeek Search",
    "tavily": "Tavily",
    "keenable": "Keenable",
    "exa": "Exa",
    "firecrawl": "Firecrawl",
    "jina": "Jina Search",
    "perplexity": "Perplexity Search",
}

SEARCH_PROVIDER_DEFAULTS = {
    "deepseek": "https://api.deepseek.com",
    "tavily": "https://api.tavily.com",
    "keenable": "https://api.keenable.ai",
    "exa": "https://api.exa.ai",
    "firecrawl": "https://api.firecrawl.dev",
    "jina": "https://s.jina.ai",
    "perplexity": "https://api.perplexity.ai",
}


def normalize_search_base_url(provider, base_url):
    return normalize_base_url(base_url, strip_completion=provider in {"deepseek", "tavily"},
                              preserve_path=provider == "jina")


def credential_endpoint(provider, base_url):
    """Keep path-routed accounts distinct; canonicalize documented public aliases only."""
    scheme, host, port = origin(base_url)
    path = urlsplit(base_url).path
    if provider != "jina" or path == "/":
        path = path.rstrip("/")
    if (scheme, host, port) == origin(SEARCH_PROVIDER_DEFAULTS.get(provider, "https://invalid.invalid")):
        aliases = {
            "deepseek": {"/v1"},
            "keenable": {"/v1", "/v1/search"},
            "exa": {"/search"},
            "perplexity": {"/search"},
            "firecrawl": {"/v2", "/v2/search"},
        }
        if path in aliases.get(provider, set()):
            path = ""
        elif provider == "firecrawl" and path == "/v1/search":
            path = "/v1"
    return [provider, scheme, host, str(port), path]


def search_request_endpoint(provider, base_url):
    """The exact normalized POST target of the production search client."""
    if provider not in SEARCH_PROVIDER_DEFAULTS:
        raise ValueError("未知搜索服务商")
    base_url = normalize_search_base_url(provider, base_url)
    path = urlsplit(base_url).path
    if provider == "jina":
        return base_url if path else base_url + "/"
    if provider in {"tavily", "exa", "perplexity"}:
        return base_url if path.endswith("/search") else base_url + "/search"
    if provider == "keenable":
        if path.endswith("/search"):
            return base_url
        return base_url + ("/search" if path.endswith("/v1") else "/v1/search")
    if provider == "firecrawl":
        if path.endswith(("/v1/search", "/v2/search")):
            return base_url
        return base_url + ("/search" if path.endswith(("/v1", "/v2")) else "/v2/search")
    if path.endswith("/v1/tools/search"):
        return base_url
    return base_url + ("/tools/search" if path.endswith("/v1") else "/v1/tools/search")


def search_fetch_endpoint(provider, base_url):
    if provider != "keenable":
        return None
    return search_request_endpoint(provider, base_url)[:-len("/search")] + "/fetch"


def search_account_identity(config):
    search = config.search
    endpoint = search_request_endpoint(search.provider, search.base_url)
    key = search.key(config.model)
    identity = [credential_endpoint(search.provider, endpoint), key, bool(search.enabled and key)]
    fetch = search_fetch_endpoint(search.provider, search.base_url)
    if fetch:
        identity.append(fetch)
    return identity


class ModelService(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)
    provider: Literal["deepseek", "openai_compatible"] = "deepseek"
    base_url: str = "https://api.deepseek.com"
    name: str = Field(default="deepseek-flash", max_length=160)
    api_key: str = Field(default="", max_length=4096, repr=False)
    enabled: bool = True
    json_mode: bool = True
    reasoning_effort: Literal["default", "none", "minimal", "low", "medium", "high", "xhigh", "max"] = "default"
    thinking: Literal["disabled", "enabled"] = "disabled"
    # Null selects an application budget; saved numeric overrides stay explicit.
    max_tokens: int | None = Field(default=None, ge=256, le=65536)
    timeout_seconds: int = Field(default=180, ge=15, le=600)
    token_parameter: Literal["auto", "max_tokens", "max_completion_tokens"] = "auto"
    detection_mode: Literal["fast", "inherit"] = "fast"

    _base_url = field_validator("base_url")(normalize_base_url)

    @field_validator("name", "api_key")
    @classmethod
    def plain_field(cls, value):
        if any(ord(c) < 32 or ord(c) == 127 for c in value):
            raise ValueError("字段不能包含控制字符")
        return value.strip()

    @property
    def configured(self):
        return bool(self.name and (self.api_key or loopback_url(self.base_url)))

    def public(self):
        return {**self.model_dump(exclude={"api_key"}), "api_key_configured": bool(self.api_key)}

    def official_deepseek(self):
        return (self.provider == "deepseek" and origin(self.base_url) == ("https", "api.deepseek.com", 443)
                and urlsplit(self.base_url).path in {"", "/v1"})

    def profile_key(self):
        url = "https://api.deepseek.com" if self.official_deepseek() else self.base_url
        return self.provider, url, self.name

    @property
    def reasoning_model(self):
        # Gateways may prefix the upstream model with a provider name.
        name = self.name.rsplit("/", 1)[-1].lower()
        return bool(re.match(r"(?:o[134](?:-|$)|gpt-[56](?:[.-]|$))", name))

    @property
    def output_token_parameter(self):
        if self.token_parameter != "auto":
            return self.token_parameter
        if self.provider == "deepseek":
            return "max_tokens"
        if self.reasoning_model or origin(self.base_url) == ("https", "api.openai.com", 443):
            return "max_completion_tokens"
        return "max_tokens"

    def payload(self, system, content, *, summary=False, detection=False, routing=False, memory_phase=None, audit=False):
        fast = audit or memory_phase == "collect" or (detection or routing) and self.detection_mode == "fast"
        thinking = "disabled" if fast else self.thinking
        effort = self.reasoning_effort
        model_name = self.name.rsplit("/", 1)[-1].lower()
        deepseek_protocol = self.provider == "deepseek" or (
            model_name.startswith("deepseek-") and origin(self.base_url) == ("https", "opencode.ai", 443)
            and urlsplit(self.base_url).path in {"/zen/go/v1", "/inference/go/openai/v1"})
        if audit or memory_phase == "collect":
            effort = "none" if self.reasoning_model else "default"
        elif memory_phase == "review" and (deepseek_protocol or self.reasoning_model):
            thinking = "enabled"
            effort = "high"
        if fast and not audit and detection and effort in {"high", "xhigh", "max"}:
            effort = "medium"
        elif fast and not audit and routing and effort in {"medium", "high", "xhigh", "max"}:
            effort = "low"
        tokens = self.max_tokens
        if audit:
            tokens = min(tokens or 8192, 8192)
        elif tokens is None:
            tokens = 8192
            if not fast:
                if deepseek_protocol and thinking == "enabled":
                    tokens = 65536 if self.official_deepseek() else 32768
                elif self.provider != "deepseek" and effort != "none":
                    name = self.name.rsplit("/", 1)[-1].lower()
                    legacy_openai = name.startswith(("gpt-4", "gpt-3.5"))
                    if (self.reasoning_model or effort != "default"
                            or (self.output_token_parameter == "max_completion_tokens" and not legacy_openai)):
                        tokens = 32768
        elif fast:
            tokens = min(max(tokens, 8192), 16384)
        elif summary:
            tokens = max(tokens, 8192)
        payload = {"model": self.name, "messages": [{"role": "system", "content": system},
                   {"role": "user", "content": json.dumps(content, ensure_ascii=False)}],
                   self.output_token_parameter: tokens}
        if self.json_mode:
            payload["response_format"] = {"type": "json_object"}
        if deepseek_protocol:
            payload["thinking"] = {"type": thinking}
        if effort != "default" and (not deepseek_protocol or thinking == "enabled"):
            payload["reasoning_effort"] = effort
        return payload


class SearchService(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)
    provider: Literal["deepseek", "tavily", "keenable", "exa", "firecrawl", "jina", "perplexity"] = "deepseek"
    base_url: str = "https://api.deepseek.com"
    api_key: str = Field(default="", max_length=4096, repr=False)
    enabled: bool = True
    use_model_key: bool = True

    @model_validator(mode="before")
    @classmethod
    def default_endpoint(cls, fields):
        if isinstance(fields, dict):
            provider = fields.get("provider", "deepseek")
            if isinstance(provider, str) and provider in SEARCH_PROVIDER_DEFAULTS:
                fields = dict(fields)
                fields.setdefault("base_url", SEARCH_PROVIDER_DEFAULTS[provider])
                fields.setdefault("use_model_key", provider == "deepseek")
        return fields

    @field_validator("base_url")
    @classmethod
    def normalized_endpoint(cls, value, info):
        return normalize_search_base_url(info.data.get("provider", "deepseek"), value)

    _plain_key = field_validator("api_key")(ModelService.plain_field.__func__)

    def key(self, model):
        if self.use_model_key:
            if not self.can_share_key(model):
                return ""
            return model.api_key
        return self.api_key


    def can_share_key(self, model):
        return (self.provider == model.provider == "deepseek"
                and credential_endpoint(self.provider, self.base_url) == credential_endpoint(model.provider, model.base_url))


class Services(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)
    revision: int = Field(default=0, ge=0)
    model: ModelService
    search: SearchService
    keep_original_caf: bool = False
    speech: SpeechSettings = Field(default_factory=SpeechSettings)

    def public(self):
        return {"revision": self.revision, "keep_original_caf": self.keep_original_caf,
                "model": self.model.public(), "speech": self.speech.public(),
                "search": {**self.search.model_dump(exclude={"api_key"}), "api_key_configured": bool(self.search.api_key),
                           "effective_key_configured": bool(self.search.key(self.model))}}

    def capabilities(self):
        return {"model_configured": self.model.configured,
                "model_enabled": self.model.enabled and self.model.configured,
                "search_configured": bool(self.search.key(self.model)),
                "search_enabled": self.search.enabled and bool(self.search.key(self.model)),
                "model_provider": self.model.provider, "model_name": self.model.name,
                "model_destination": self.model.base_url, "search_provider": self.search.provider,
                "search_destination": self.search.base_url, "speech_provider": self.speech.live_provider,
                "speech_file_provider": self.speech.file_provider,
                "settings_revision": self.revision}


class SavedServices(Services):
    # Older files contain only the active model. Keep inactive credentials out
    # of the runtime configuration and expose only masked metadata to the UI.
    model_profiles: list[ModelService] = Field(default_factory=list)
    search_key_scope: list[str] | None = None


class ModelUpdate(ModelService):
    api_key: str | None = Field(default=None, max_length=4096, repr=False)
    clear_api_key: bool = False

    @field_validator("api_key", mode="before")
    @classmethod
    def optional_key(cls, value):
        return "" if value is None else value


class SearchUpdate(SearchService):
    api_key: str | None = Field(default=None, max_length=4096, repr=False)
    clear_api_key: bool = False

    @field_validator("api_key", mode="before")
    @classmethod
    def optional_key(cls, value):
        return "" if value is None else value


class SettingsUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    revision: int = Field(ge=0)
    model: ModelUpdate
    search: SearchUpdate
    keep_original_caf: bool = False
    # Ignore echoed fields from clients using Services.model_dump(). ASR has its own write path.
    speech: dict | None = Field(default=None, exclude=True, repr=False)


def from_environment(env=None):
    env = dict(os.environ) if env is None else env
    yes = lambda key: env.get(key, "true").lower() in {"1", "true", "yes"}
    provider = "deepseek" if env.get("ZSJH_LIVE_MODEL_PROVIDER", "deepseek") == "deepseek" else "openai_compatible"
    token_setting = env.get("ZSJH_LIVE_MODEL_MAX_TOKENS", "auto").strip().lower()
    max_tokens = None if token_setting in {"", "auto"} else int(token_setting)
    token_parameter = "auto"
    if max_tokens is not None:
        token_parameter = "max_tokens" if provider == "deepseek" else "max_completion_tokens"
    model = ModelService(provider=provider, base_url=env.get("ZSJH_LIVE_MODEL_ENDPOINT") or "https://api.deepseek.com",
        name=env.get("ZSJH_LIVE_MODEL_NAME", "deepseek-flash"), api_key=env.get("ZSJH_LIVE_MODEL_API_KEY", ""),
        enabled=yes("ZSJH_WB_MODEL_APPROVED"), json_mode=provider == "deepseek",
        thinking=env.get("ZSJH_LIVE_MODEL_THINKING", "disabled"),
        reasoning_effort=env.get("ZSJH_LIVE_MODEL_REASONING_EFFORT", "default"),
        max_tokens=max_tokens,
        timeout_seconds=int(env.get("ZSJH_LIVE_MODEL_TIMEOUT_SECONDS", "180")),
        token_parameter=token_parameter)
    search_provider = env.get("ZSJH_WB_SEARCH_PROVIDER", "deepseek")
    search = SearchService(provider=search_provider,
        base_url=env.get("ZSJH_WB_SEARCH_ENDPOINT") or SEARCH_PROVIDER_DEFAULTS.get(search_provider, ""),
        api_key=env.get("ZSJH_WB_SEARCH_API_KEY", ""), enabled=yes("ZSJH_WB_SEARCH_APPROVED"),
        use_model_key=not bool(env.get("ZSJH_WB_SEARCH_API_KEY")) and env.get("ZSJH_WB_SEARCH_PROVIDER", "deepseek") == "deepseek")
    return Services(model=model, search=search)


class ProviderSettings:
    def __init__(self, path=None):
        self.path = Path(path) if path else None
        self.lock = threading.RLock()
        self.current = None
        self.model_profiles = []
        self.load_error = ""
        self.search_epoch = ""
        self.search_state_invalid = False
        self.search_addresses = {}
        self.search_state_path = self.path.with_name(self.path.name + ".search-state.json") if self.path else None
        self.speech_state_path = self.path.with_name(self.path.name + ".speech-state.json") if self.path else None
        self._reset_placeholder_model = None
        self._reset_model_warning = ""
        model_reset_on_load = False
        if self.path and (self.path.exists() or self.path.is_symlink()):
            try:
                self._check_file()
                require(self.path.stat().st_size <= 4 * 1024 * 1024, "设置文件过大", 409)
                raw = json.loads(self.path.read_text(encoding="utf-8"))
                if not isinstance(raw, dict):
                    raise ValueError("invalid settings root")
                raw_profiles = raw.get("model_profiles")
                core_raw = {k: v for k, v in raw.items() if k != "model_profiles"}
                if raw_profiles is None:
                    valid_profiles, dropped_profiles = [], False
                elif not isinstance(raw_profiles, list):
                    valid_profiles, dropped_profiles = [], True
                else:
                    valid_profiles, dropped_profiles = [], False
                    for entry in raw_profiles:
                        try:
                            valid_profiles.append(ModelService.model_validate(entry))
                        except ValidationError:
                            dropped_profiles = True
                warnings = []
                try:
                    saved = SavedServices.model_validate({**core_raw, "model_profiles": []})
                except ValidationError as exc:
                    # Isolate only model/search endpoint validation errors; fail closed
                    # on empty-loc root errors, unknown keys, or speech/revision corruption.
                    errors = exc.errors(include_input=False)
                    if not errors or any(
                        not error.get("loc") or error["loc"][0] not in {"model", "search", "search_key_scope"}
                        for error in errors
                    ):
                        raise
                    bad_roots = {error["loc"][0] for error in errors}
                    patched_core = {**core_raw, "model_profiles": []}
                    if "model" in bad_roots:
                        model_reset_on_load = True
                        patched_core["model"] = ModelService(enabled=False, api_key="").model_dump()
                        self._reset_model_warning = (
                            "已保存的当前模型接口地址不符合安全规范，模型联网已关闭；"
                            "原音保留与语音设置未受影响，请核对模型地址后重新填写密钥。"
                        )
                        warnings.append(self._reset_model_warning)
                    raw_search = core_raw.get("search")
                    if isinstance(raw_search, dict):
                        search_provider = str(raw_search.get("provider", "deepseek") or "deepseek").strip().lower()
                        shares_model_key = bool(raw_search.get("use_model_key", search_provider == "deepseek"))
                    else:
                        shares_model_key = False
                    if "search" in bad_roots or "search_key_scope" in bad_roots:
                        patched_core["search"] = SearchService(enabled=False, use_model_key=False).model_dump()
                        patched_core["search_key_scope"] = None
                        warnings.append("已保存的搜索格式不受支持，仅搜索已关闭；保存前请备份设置，并重新选择搜索服务。")
                    elif "model" in bad_roots and shares_model_key and isinstance(raw_search, dict):
                        patched_core["search"] = {**raw_search, "enabled": False}
                    saved = SavedServices.model_validate(patched_core)
                self.current = Services.model_validate(saved.model_dump(exclude={"model_profiles", "search_key_scope"}))
                if saved.search.api_key and saved.search_key_scope != credential_endpoint(saved.search.provider, saved.search.base_url):
                    # Legacy files do not say where a separately stored key was originally approved.
                    self.current = self.current.model_copy(update={
                        "search": saved.search.model_copy(update={"api_key": ""})})
                    warnings.append("旧搜索密钥的接收方未经确认，请为当前搜索接口重新填写独立密钥。")
                elif saved.search.use_model_key and not saved.search.can_share_key(saved.model):
                    warnings.append("搜索和模型的接收方不同，请为搜索接口配置独立密钥。")
                if dropped_profiles:
                    warnings.append("部分历史备用模型配置不符合当前接口规范，已自动忽略失效备用项。")
                self.load_error = " ".join(warnings)
                self.model_profiles = list(valid_profiles)
                self.path.chmod(0o600)
            except (OSError, ValueError, LiveError):
                model_reset_on_load = False
                self._reset_model_warning = ""
                self.current = None
                self.model_profiles = []
                self.load_error = "已保存的服务设置无法读取，联网能力已关闭；请检查后重新保存。"
        if self.current is None:
            try:
                self.current = from_environment()
            except ValueError:
                self.load_error = self.load_error or "旧服务配置格式无效，联网能力已关闭；请重新填写设置。"
                self.current = Services(model=ModelService(), search=SearchService())
            if self.load_error:
                self.current = self.current.model_copy(update={
                    "model": self.current.model.model_copy(update={"enabled": False}),
                    "search": self.current.search.model_copy(update={"enabled": False})})
        if model_reset_on_load:
            self._reset_placeholder_model = self.current.model
        else:
            # When an earlier non-model save persisted a disabled empty official
            # placeholder while official DeepSeek backups still hold real keys,
            # preserve those backup keys instead of broadcasting api_key="".
            active = self.current.model
            if (
                not active.enabled
                and not active.api_key
                and active.official_deepseek()
                and any(p.official_deepseek() and p.api_key for p in self.model_profiles)
            ):
                self._reset_placeholder_model = active
            else:
                self.model_profiles = self._profiles_for(active)
        if self.search_state_path and (self.search_state_path.exists() or self.search_state_path.is_symlink()):
            try:
                self._check_file(self.search_state_path)
                require(self.search_state_path.stat().st_size <= 32768, "搜索状态文件过大", 409)
                state = json.loads(self.search_state_path.read_text(encoding="utf-8"))
                if (not isinstance(state, dict) or not isinstance(state.get("epoch"), str)
                        or not re.fullmatch(r"[0-9a-f]{64}", state["epoch"])
                        or not isinstance(state.get("addresses"), dict)):
                    raise ValueError("invalid search state")
                self.search_epoch = state["epoch"]
                self.search_addresses = {
                    provider: normalize_search_base_url(provider, address) for provider, address in state["addresses"].items()
                    if provider in SEARCH_PROVIDER_DEFAULTS and isinstance(address, str)
                }
                self.search_state_path.chmod(0o600)
            except (OSError, ValueError, LiveError):
                self.search_state_invalid = True
                self.current = self.current.model_copy(update={
                    "search": self.current.search.model_copy(update={"enabled": False, "api_key": "", "use_model_key": False})})
                self.load_error = "已保存的搜索授权状态无法读取，搜索已关闭；请检查状态文件后重新确认设置。"
        self.search_addresses[self.current.search.provider] = self.current.search.base_url
        # Within one settings lineage, unrelated saves (CAF, model, search) need
        # not invalidate an existing speech grant or interrupt an active lease.
        self.speech_lease_revisions = {
            (provider, kind): self.current.revision
            for provider, kinds in PROVIDER_KINDS.items()
            for kind in kinds
        }
        if (
            self.speech_state_path
            and not self.load_error
            and self.current.revision > 0
            and (self.speech_state_path.exists() or self.speech_state_path.is_symlink())
        ):
            try:
                self._check_file(self.speech_state_path)
                require(self.speech_state_path.stat().st_size <= 32768, "语音状态文件过大", 409)
                raw_speech_state = json.loads(self.speech_state_path.read_text(encoding="utf-8"))
                if (
                    isinstance(raw_speech_state, dict)
                    and type(raw_speech_state.get("settings_revision")) is int
                    and raw_speech_state["settings_revision"] == self.current.revision
                    and isinstance(raw_speech_state.get("lease_revisions"), dict)
                ):
                    restored = {}
                    valid = True
                    for provider, kind in self.speech_lease_revisions:
                        prov_map = raw_speech_state["lease_revisions"].get(provider)
                        rev_val = prov_map.get(kind) if isinstance(prov_map, dict) else None
                        if type(rev_val) is int and 0 <= rev_val <= self.current.revision:
                            restored[(provider, kind)] = rev_val
                        else:
                            valid = False
                            break
                    if valid:
                        self.speech_lease_revisions = restored
                        self.speech_state_path.chmod(0o600)
            except (OSError, ValueError, LiveError):
                pass

    @staticmethod
    def _nested_speech_revisions(revisions):
        nested = {}
        for (provider, kind), rev in revisions.items():
            nested.setdefault(provider, {})[kind] = rev
        return nested

    def _profiles_for(self, active):
        profiles = [active] if active.name else []
        for profile in self.model_profiles:
            if profile.profile_key() == active.profile_key():
                continue
            # Rotating or clearing the official account key applies to Flash and Pro.
            if active.official_deepseek() and profile.official_deepseek():
                profile = profile.model_copy(update={"api_key": active.api_key})
            profiles.append(profile)
        return profiles

    def _check_file(self, path=None):
        info = (path or self.path).lstat()
        require(stat.S_ISREG(info.st_mode) and info.st_uid == os.getuid(), "设置文件必须是当前用户的普通文件", 409)

    def public(self):
        with self.lock:
            warning = self.load_error
            if self.current.search.provider not in {"deepseek", "tavily"}:
                rollback = "回退旧版前，请先切回 DeepSeek 或 Tavily 并保存，或恢复旧版可读的设置备份；直接用旧版保存当前配置可能丢失模型和语音设置。"
                warning = " ".join(filter(None, (warning, rollback)))
            base = self.current.public()
            lease_revisions = self._nested_speech_revisions(self.speech_lease_revisions)
            speech_rev = max(self.speech_lease_revisions.values(), default=self.current.revision)
            base["speech"] = {**base["speech"], "revision": speech_rev, "lease_revisions": lease_revisions}
            return {**base, "model_profiles": [p.public() for p in self.model_profiles],
                    "search_addresses": dict(self.search_addresses),
                    "editable": self.path is not None, "warning": warning}

    @staticmethod
    def _key(update, previous):
        require(not (update.clear_api_key and update.api_key), "清除与替换密钥不能同时进行", 400)
        if update.clear_api_key:
            return ""
        if update.api_key:
            require(all(32 < ord(c) < 127 for c in update.api_key), "APIKey 格式无效", 400)
            return update.api_key
        if previous and credential_endpoint(update.provider, update.base_url) == credential_endpoint(previous.provider, previous.base_url):
            return previous.api_key
        # Never forward an old credential to a newly selected destination.
        return ""

    def preview(self, update):
        with self.lock:
            require(update.revision == self.current.revision, "设置已在另一处更新，请重新载入后再保存。", 409)
            selected = next((p for p in self.model_profiles if p.profile_key() == update.model.profile_key()), None)
            if update.model.official_deepseek():
                # Official root and /v1 use the same credential across model names.
                selected = next((p for p in self.model_profiles if p.official_deepseek()), None)
            if (selected is None and update.model.provider == self.current.model.provider
                    and update.model.base_url == self.current.model.base_url):
                # A new model name at the same service can use the current account.
                # Keep complete paths distinct: gateways can route tenants by path.
                selected = self.current.model
            model = ModelService(**update.model.model_dump(exclude={"api_key", "clear_api_key"}),
                                 api_key=self._key(update.model, selected))
            search = SearchService(**update.search.model_dump(exclude={"api_key", "clear_api_key"}),
                                   api_key=self._key(update.search, self.current.search))
            if search.use_model_key:
                require(search.can_share_key(model),
                        "共用密钥仅适用于同一 DeepSeek 接口和租户路径。其他地址请填写独立搜索密钥。", 400)
            # Clients predating the archive preference save only model/search settings.
            keep_caf = update.keep_original_caf if "keep_original_caf" in update.model_fields_set else self.current.keep_original_caf
            return Services(revision=self.current.revision + 1, model=model, search=search,
                            keep_original_caf=keep_caf, speech=self.current.speech)

    def commit(self, candidate):
        with self.lock:
            require(self.path is not None, "当前服务未启用持久化设置", 409)
            require(candidate.revision == self.current.revision + 1, "设置版本已变更，请重新载入", 409)
            self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            if self.path.exists() or self.path.is_symlink():
                self._check_file()
            preserving_reset_placeholder = (
                self._reset_placeholder_model is not None
                and candidate.model is self._reset_placeholder_model
            )
            if preserving_reset_placeholder:
                profiles = list(self.model_profiles)
                inactive = [p.model_dump() for p in profiles]
            else:
                profiles = self._profiles_for(candidate.model)
                # The active model is already persisted by Services itself.
                inactive = [p.model_dump() for p in profiles if p.profile_key() != candidate.model.profile_key()]
            fields = candidate.model_dump()
            dashscope = fields["speech"]["providers"]["dashscope"]
            if not dashscope["vocabulary_binding"]:
                # Keep files without a bound static vocabulary readable by
                # older versions that reject extra fields.
                dashscope.pop("vocabulary_binding")
            encoded = json.dumps({**fields, "model_profiles": inactive,
                                  "search_key_scope": credential_endpoint(candidate.search.provider, candidate.search.base_url)
                                  if candidate.search.api_key else None}, ensure_ascii=False, indent=2) + "\n"
            require(len(encoded.encode("utf-8")) <= 4 * 1024 * 1024, "模型配置列表过大", 409)
            if self.search_state_invalid or search_account_identity(candidate) != search_account_identity(self.current):
                # Persist rotation BEFORE the new provider. A crash or failed
                # second write can invalidate an old approval but never revive it.
                epoch = secrets.token_hex(32)
                addresses = {**self.search_addresses, candidate.search.provider: candidate.search.base_url}
                if self.search_state_path.exists() or self.search_state_path.is_symlink():
                    self._check_file(self.search_state_path)
                self._atomic_write(self.search_state_path, json.dumps({"epoch": epoch, "addresses": addresses}))
                self.search_epoch = epoch
                self.search_state_invalid = False
                self.search_addresses = addresses
            # Keep only the last change revision, never a second copy of a key.
            # Switching back before the next renewal must not revive an old task.
            before, after = self.current.speech, candidate.speech
            changed_leases = []
            if before != after:
                for provider, kind in self.speech_lease_revisions:
                    selected = f"{kind}_provider"
                    local_extra_changed = (
                        provider == "qwen_local"
                        and (before.fallback_to_apple != after.fallback_to_apple
                             or before.custom_hotwords != after.custom_hotwords)
                    )
                    cloud_hotwords_changed = (
                        provider not in LOCAL_SPEECH_PROVIDERS
                        and before.cloud_hotwords_for_scope(provider, kind) != after.cloud_hotwords_for_scope(provider, kind)
                    )
                    if (getattr(before, selected) != getattr(after, selected)
                            or before.session(provider, kind) != after.session(provider, kind)
                            or before.available(provider, kind) != after.available(provider, kind)
                            or local_extra_changed
                            or cloud_hotwords_changed):
                        changed_leases.append((provider, kind))
            next_lease_revisions = dict(self.speech_lease_revisions)
            for binding in changed_leases:
                next_lease_revisions[binding] = candidate.revision
            self._atomic_write(self.path, encoded)
            self.speech_lease_revisions = next_lease_revisions
            self.current = candidate
            self.model_profiles = profiles
            self.search_addresses[candidate.search.provider] = candidate.search.base_url
            if self.speech_state_path is not None:
                try:
                    if self.speech_state_path.exists() or self.speech_state_path.is_symlink():
                        self._check_file(self.speech_state_path)
                    self._atomic_write(
                        self.speech_state_path,
                        json.dumps({
                            "settings_revision": candidate.revision,
                            "lease_revisions": self._nested_speech_revisions(next_lease_revisions),
                        }),
                    )
                    self.speech_state_path.chmod(0o600)
                except (OSError, LiveError):
                    pass
            if preserving_reset_placeholder:
                self.load_error = self._reset_model_warning or self.load_error
            else:
                self._reset_placeholder_model = None
                self._reset_model_warning = ""
                self.load_error = ""

    @staticmethod
    def _atomic_write(path, encoded):
        fd, temporary = tempfile.mkstemp(prefix=".providers-", dir=path.parent)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as output:
                output.write(encoded)
                output.flush()
                os.fsync(output.fileno())
            os.replace(temporary, path)
            # Persist directory entries, not only the contents, before
            # allowing a second state transition after a crash.
            directory = os.open(path.parent, os.O_DIRECTORY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
        finally:
            if os.path.exists(temporary):
                os.unlink(temporary)
