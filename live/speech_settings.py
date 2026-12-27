"""Cloud speech settings and short test receipts, independent of model settings."""

import hashlib
import hmac
import json
import re
import secrets
import threading
import time
import unicodedata
from typing import Literal
from urllib.parse import urlsplit

from pydantic import ConfigDict, Field, field_validator

from live.store import require, uid
from live.workbench_contracts import Contract


LOCAL_SPEECH_PROVIDERS = frozenset({'apple_local', 'qwen_local'})
SpeechProvider = Literal['apple_local', 'qwen_local', 'dashscope', 'deepseek']
CloudProvider = Literal['dashscope', 'deepseek']
SpeechKind = Literal['live', 'file']
PROVIDER_KINDS = {'apple_local': ('live', 'file'), 'qwen_local': ('live', 'file'), 'dashscope': ('live', 'file'), 'deepseek': ('file',)}
DEEPSEEK_ENDPOINT = 'https://api.deepseek.com/v1/tools/asr'
DASHSCOPE_LIVE_PATH = '/api-ws/v1/inference'
DASHSCOPE_FILE_PATH = '/api/v1/services/aigc/multimodal-generation/generation'
DASHSCOPE_VOCABULARY_PATH = '/api/v1/services/audio/asr/customization'
# SHA-256 of the bundled synthetic Chinese probe WAV.
TEST_SAMPLE_VERSION = "381dcd158ed6f6e17effd0676cfc4664c9aabf4911da2597a46d71ce6bb3a2d4"
TEST_TIMEOUT_SECONDS = 30
TEST_RETENTION_SECONDS = 300
MAX_TESTS = 64
MAX_CUSTOM_HOTWORDS = 64
_CUSTOM_HOTWORD_ALLOWED_RE = re.compile(
    r'^[A-Za-z0-9\u4e00-\u9fff][A-Za-z0-9\u4e00-\u9fff._+\-/#&· ]{0,30}[A-Za-z0-9\u4e00-\u9fff+#]$'
)
_CUSTOM_HOTWORD_FORBIDDEN_CHARS = frozenset('\r\n\t，。、！？；：,.!?;:"\'“”‘’<>|[]{}()（）【】《》\\`')
_CUSTOM_HOTWORD_FORBIDDEN_SUBSTRINGS = ('<|', '|>', '<asr_text>', '</asr_text>', '```')


def normalize_custom_hotwords(values):
    if values is None:
        return ()
    if not isinstance(values, (list, tuple)):
        raise ValueError('常驻热词格式无效')
    out = []
    seen = set()
    for raw in values:
        if not isinstance(raw, str):
            raise ValueError('常驻热词必须是字符串')
        term = unicodedata.normalize('NFC', raw).strip()
        if not term:
            continue
        if not (2 <= len(term) <= 32):
            raise ValueError(f'热词「{term[:24]}」长度需在 2 到 32 字之间')
        if (any(unicodedata.category(ch)[0] == 'C' or unicodedata.category(ch) in {'Zl', 'Zp'} for ch in term)
                or any(ch in _CUSTOM_HOTWORD_FORBIDDEN_CHARS for ch in term)
                or any(sub in term for sub in _CUSTOM_HOTWORD_FORBIDDEN_SUBSTRINGS)
                or '  ' in term or term.count(' ') > 2
                or not _CUSTOM_HOTWORD_ALLOWED_RE.match(term)):
            raise ValueError(f'热词「{term[:24]}」包含不支持的标点或特殊符号')
        key = term.lower()
        if key in seen:
            continue
        seen.add(key)
        out.append(term)
        if len(out) > MAX_CUSTOM_HOTWORDS:
            raise ValueError(f'常驻热词最多可配置 {MAX_CUSTOM_HOTWORDS} 个')
    return tuple(out)


def dashscope_base_url(value):
    if not value.strip():
        return ''
    value = value.strip().rstrip('/')
    if any(c.isspace() or ord(c) < 32 for c in value):
        raise ValueError('请选择百炼官方服务地址')
    parts = urlsplit(value)
    host = parts.hostname or ''
    official = host in {'dashscope.aliyuncs.com', 'dashscope-intl.aliyuncs.com'} or re.fullmatch(
        r'[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.(?:cn-beijing|ap-southeast-1)\.maas\.aliyuncs\.com', host)
    if (not official or parts.username is not None or parts.password is not None or parts.port not in (None, 443)
            or parts.query or parts.fragment or (parts.scheme, parts.path) not in {
                ('https', ''), ('https', '/api/v1'), ('https', DASHSCOPE_FILE_PATH),
                # The Bailian console also shows the OpenAI-compatible base URL
                # for the same workspace. Fun-ASR uses its native endpoints,
                # so keep only the approved host and derive those endpoints
                # below instead of sending requests to the compatible-mode path.
                ('https', '/compatible-mode/v1'),
                ('wss', DASHSCOPE_LIVE_PATH),
            }):
        raise ValueError('请选择百炼官方服务地址')
    return 'https://' + host


class PrivateSpeechConfig(Contract):
    model_config = ConfigDict(frozen=True, hide_input_in_errors=True)
    api_key: str = Field(default='', max_length=4096, repr=False)

    @field_validator('api_key')
    @classmethod
    def api_key_text(cls, value):
        value = value.strip()
        if any(not 32 < ord(c) < 127 for c in value):
            raise ValueError('API Key 格式无效')
        return value


class DashScopeConfig(PrivateSpeechConfig):
    base_url: str = Field(default='', max_length=1000)
    live_model: str = Field(default='fun-asr-realtime', max_length=160)
    file_model: str = Field(default='qwen-audio-3.1-asr-flash', max_length=160)
    vocabulary_id: str = Field(default='', max_length=120)
    vocabulary_binding: str = Field(default='', pattern=r'^(?:[a-f0-9]{64})?$', repr=False)

    _normalize = field_validator('base_url')(dashscope_base_url)

    @field_validator('live_model', 'file_model')
    @classmethod
    def model_name(cls, value):
        value = value.strip()
        if value and not re.fullmatch(r'[a-zA-Z0-9._-]+', value):
            raise ValueError('语音模型名称无效')
        return value

    @field_validator('vocabulary_id')
    @classmethod
    def vocabulary_name(cls, value):
        value = value.strip()
        if value and not re.fullmatch(r'[a-zA-Z0-9._-]+', value):
            raise ValueError('热词表标识无效')
        return value

    def vocabulary_fingerprint(self):
        if not (self.base_url and self.api_key and self.vocabulary_id):
            return ''
        target = [self.base_url + DASHSCOPE_VOCABULARY_PATH, self.vocabulary_id]
        payload = ('dashscope-static-vocabulary-v1:' + json.dumps(target)).encode()
        # Only the bound configuration's private settings hold this proof.
        # No extra copy of the credential enters logs, responses or meeting data.
        return hmac.digest(self.api_key.encode(), payload, 'sha256').hex()

    @property
    def effective_vocabulary_id(self):
        return self.vocabulary_id if self.vocabulary_binding and hmac.compare_digest(
            self.vocabulary_binding, self.vocabulary_fingerprint()) else ''


class SpeechCloudConfig(PrivateSpeechConfig):
    """Draft patch. Provider-specific fields are validated after merging."""
    base_url: str | None = Field(default=None, max_length=1000)
    live_model: str | None = Field(default=None, max_length=160)
    file_model: str | None = Field(default=None, max_length=160)
    vocabulary_id: str | None = Field(default=None, max_length=120)
    clear_api_key: bool = False

    @field_validator('api_key', mode='before')
    @classmethod
    def omitted_key(cls, value):
        return '' if value is None else value


class SpeechProviders(Contract):
    model_config = ConfigDict(frozen=True)
    dashscope: DashScopeConfig = Field(default_factory=DashScopeConfig)
    deepseek: PrivateSpeechConfig = Field(default_factory=PrivateSpeechConfig)


class Verification(Contract):
    model_config = ConfigDict(frozen=True)
    status: Literal['passed'] = 'passed'
    text: str = Field(max_length=5000)
    duration_ms: int = Field(ge=0, le=600_000)
    tested_at: float
    sample_version: str = Field(default="", max_length=64)


class SpeechSettings(Contract):
    model_config = ConfigDict(frozen=True)
    live_provider: SpeechProvider = 'apple_local'
    file_provider: SpeechProvider = 'apple_local'
    fallback_to_apple: bool = True
    custom_hotwords: tuple[str, ...] = ()
    providers: SpeechProviders = Field(default_factory=SpeechProviders)
    verification: dict[CloudProvider, dict[SpeechKind, Verification]] = Field(default_factory=dict)

    _normalize_hotwords = field_validator('custom_hotwords', mode='before')(normalize_custom_hotwords)

    def cloud_hotwords_for_scope(self, provider, kind):
        if (provider == 'dashscope' and kind == 'live'
                and not self.providers.dashscope.effective_vocabulary_id):
            return list(self.custom_hotwords)
        return []

    def session(self, provider, kind):
        require(kind in PROVIDER_KINDS[provider], '这个服务不支持所选转写用途', 400)
        if provider in LOCAL_SPEECH_PROVIDERS:
            return {'provider': provider, 'endpoint': '', 'model': '', 'api_key': ''}
        config = getattr(self.providers, provider)
        if provider == 'deepseek':
            endpoint, model = DEEPSEEK_ENDPOINT, ''
        else:
            endpoint = ('wss://' + config.base_url.removeprefix('https://') + DASHSCOPE_LIVE_PATH
                        if kind == 'live' else config.base_url + DASHSCOPE_FILE_PATH) if config.base_url else ''
            model = config.live_model if kind == 'live' else config.file_model
        session = {'provider': provider, 'endpoint': endpoint, 'model': model, 'api_key': config.api_key}
        if provider == 'dashscope' and kind == 'live':
            if vocabulary_id := config.effective_vocabulary_id:
                session['vocabulary_id'] = vocabulary_id
        return session

    def available(self, provider, kind):
        if kind not in PROVIDER_KINDS[provider]:
            return False
        if provider in LOCAL_SPEECH_PROVIDERS:
            return True
        if provider == 'dashscope' and kind == 'live':
            config = self.providers.dashscope
            if config.vocabulary_id and not config.effective_vocabulary_id:
                # A legacy test may have included that unbound ID. Preserve
                # file transcription, but require a new live test for either choice.
                return False
        session = self.session(provider, kind)
        receipt = self.verification.get(provider, {}).get(kind)
        return self._configured(session) and receipt is not None and receipt.sample_version == TEST_SAMPLE_VERSION

    @staticmethod
    def _configured(session):
        return bool(session['api_key'] and session['endpoint'] and (session['provider'] != 'dashscope' or session['model']))

    def public(self):
        providers = {}
        verification = {}
        for provider in ('dashscope', 'deepseek'):
            config = getattr(self.providers, provider)
            destinations = {kind: self.session(provider, kind)['endpoint'] for kind in PROVIDER_KINDS[provider]}
            if provider == 'dashscope' and config.base_url:
                destinations['vocabulary'] = config.base_url.rstrip('/') + DASHSCOPE_VOCABULARY_PATH
            details = config.model_dump(exclude={'api_key', 'vocabulary_binding'})
            if provider == 'dashscope':
                details['vocabulary_id'] = config.effective_vocabulary_id
            providers[provider] = {**details, 'api_key_configured': bool(config.api_key), 'destinations': destinations}
            verification[provider] = {}
            for kind in PROVIDER_KINDS[provider]:
                receipt = self.verification.get(provider, {}).get(kind)
                verification[provider][kind] = receipt.model_dump() if self.available(provider, kind) else {'status': 'not_tested'}
        return {'live_provider': self.live_provider, 'file_provider': self.file_provider,
                'fallback_to_apple': self.fallback_to_apple, 'custom_hotwords': list(self.custom_hotwords),
                'providers': providers, 'verification': verification}

    def edited(self, provider, patch):
        previous = getattr(self.providers, provider)
        if patch is None:
            return self
        fields = patch.model_dump(exclude={'api_key', 'clear_api_key'}, exclude_none=True)
        require(not (provider == 'deepseek' and fields), 'DeepSeek 语音转写使用固定的服务地址', 400)
        require(not (patch.clear_api_key and patch.api_key), '清除与替换 API Key 不能同时进行', 400)
        private = type(previous).model_validate({**previous.model_dump(), **fields})
        address_changed = provider == 'dashscope' and private.base_url != previous.base_url
        api_key = patch.api_key or ('' if patch.clear_api_key or address_changed else previous.api_key)
        private = private.model_copy(update={'api_key': api_key})
        if provider == 'dashscope':
            if patch.vocabulary_id is None:
                # A draft that omits the ID must not claim an old ID for
                # another account or infer the identity of a legacy one.
                vocabulary_id = previous.effective_vocabulary_id if not address_changed and api_key == previous.api_key else ''
                private = private.model_copy(update={'vocabulary_id': vocabulary_id})
            binding = private.vocabulary_fingerprint()
            require(not private.vocabulary_id or bool(binding), '请先为此热词表填写百炼服务地址和 API Key', 400)
            private = private.model_copy(update={'vocabulary_binding': binding})
        candidate = self.model_copy(update={'providers': self.providers.model_copy(update={provider: private})})
        kept = {kind: receipt for kind, receipt in self.verification.get(provider, {}).items()
                if self.available(provider, kind) and self.session(provider, kind) == candidate.session(provider, kind)}
        return candidate.model_copy(update={'verification': {**self.verification, provider: kept}})


class SpeechTestRequest(Contract):
    provider: CloudProvider
    kind: SpeechKind
    revision: int = Field(ge=0)
    config: SpeechCloudConfig = Field(default_factory=SpeechCloudConfig)


class SpeechTestResult(Contract):
    text: str = Field(default='', max_length=5000)
    succeeded: bool
    sample_version: str = Field(default="", max_length=64)
    duration_ms: int = Field(default=0, ge=0, le=600_000)
    error: str = Field(default='', max_length=500)


class SpeechSettingsUpdate(Contract):
    revision: int = Field(ge=0)
    provider: CloudProvider | None = None
    config: SpeechCloudConfig | None = None
    live_provider: SpeechProvider
    file_provider: SpeechProvider
    fallback_to_apple: bool
    custom_hotwords: list[str] | None = None
    test_ids: dict[SpeechKind, str] = Field(default_factory=dict)

    @field_validator('custom_hotwords')
    @classmethod
    def validate_hotwords(cls, value):
        return None if value is None else list(normalize_custom_hotwords(value))


class DashScopeVocabularySync:
    """Compile and cache Bailian Fun-ASR hotword vocabularies from meeting memory."""

    _CACHE_MAX_ENTRIES = 128

    def __init__(self):
        from live.model_transport import ModelSessions
        self._lock = threading.Lock()
        self._cache = {}
        self._cache_key = secrets.token_bytes(32)
        self._sessions = ModelSessions()

    def close(self):
        self._sessions.close()

    @staticmethod
    def extract_terms(memory_entries=(), preferred_terms=(), meeting_title='', *, limit=500, fallback_terms=()):
        candidates = []
        for entry in memory_entries:
            for field in ('subject', 'key'):
                val = str(entry.get(field) or '').strip()
                if 2 <= len(val) <= 32:
                    candidates.append(val)
        for item in preferred_terms:
            for field in ('preferred_as', 'preferred', 'term', 'target'):
                val = str(item.get(field) or '').strip() if isinstance(item, dict) else ''
                if 2 <= len(val) <= 32:
                    candidates.append(val)
        if meeting_title:
            for token in re.findall(r'[A-Za-z][A-Za-z0-9._-]{1,24}|[\u4e00-\u9fff]{2,16}', str(meeting_title)):
                candidates.append(token)
        for val in fallback_terms:
            val = str(val or '').strip()
            if 2 <= len(val) <= 32:
                candidates.append(val)
        seen = set()
        terms = []
        for term in candidates:
            key = term.lower()
            if key in seen or len(term) < 2:
                continue
            seen.add(key)
            terms.append(term)
            if len(terms) >= limit:
                break
        return terms

    def sync(self, base_url, api_key, target_model, terms):
        if not base_url or not api_key or not target_model or not terms:
            return ''
        normalized = sorted({t.strip() for t in terms if 2 <= len(t.strip()) <= 32})[:500]
        if not normalized:
            return ''
        try:
            base_url = dashscope_base_url(base_url)
        except ValueError:
            return ''
        if not base_url:
            return ''
        url = base_url + DASHSCOPE_VOCABULARY_PATH
        fingerprint = hmac.digest(self._cache_key, json.dumps(
            [url, api_key, target_model, normalized], ensure_ascii=False).encode(), 'sha256')
        with self._lock:
            cached = self._cache.get(fingerprint)
            if cached and cached[1] > time.monotonic():
                return cached[0]
        payload = {
            'model': 'speech-biasing',
            'input': {
                'action': 'create_vocabulary',
                'target_model': target_model,
                'prefix': 'vera',
                'vocabulary': [{'text': term, 'weight': 4} for term in normalized],
            },
        }
        try:
            from live.search_providers import install_keepalive_adapter

            with self._sessions.acquire() as session:
                install_keepalive_adapter(session)
                resp = session.post(
                    url,
                    headers={'Authorization': 'Bearer ' + api_key, 'Content-Type': 'application/json'},
                    json=payload,
                    timeout=(2, 3),
                    allow_redirects=False,
                )
            if resp.status_code != 200:
                return ''
            data = resp.json()
            vocab_id = str((data.get('output') or {}).get('vocabulary_id') or '').strip()
            if vocab_id and re.fullmatch(r'[a-zA-Z0-9._-]+', vocab_id):
                now = time.monotonic()
                with self._lock:
                    if len(self._cache) >= self._CACHE_MAX_ENTRIES:
                        self._cache = {k: v for k, v in self._cache.items() if v[1] > now}
                        if len(self._cache) >= self._CACHE_MAX_ENTRIES:
                            self._cache.pop(next(iter(self._cache)))
                    self._cache[fingerprint] = (vocab_id, now + 3600)
                return vocab_id
        except Exception:
            return ''
        return ''


class SpeechTests:
    """Owned by one local server. Call under ProviderSettings.lock."""

    def __init__(self):
        self.jobs = {}

    @staticmethod
    def fingerprint(session):
        return hashlib.sha256(json.dumps(session, sort_keys=True).encode()).digest()

    def prune(self):
        now = time.monotonic()
        for test_id, job in list(self.jobs.items()):
            elapsed = now - job['created']
            if elapsed >= TEST_RETENTION_SECONDS:
                self.jobs.pop(test_id)
            elif elapsed >= TEST_TIMEOUT_SECONDS and job['status'] in {'pending', 'running'}:
                job.update(status='failed', error='测试超时，请重试')
                job.pop('session', None)

    def find(self, test_id, principal):
        self.prune()
        job = self.jobs.get(test_id)
        require(job is not None and job['owner'] == principal, '测试不存在或已过期', 404)
        return job

    def start(self, settings, request, owner):
        self.prune()
        require(settings.revision == request.revision, '设置已更新，请重新载入', 409)
        require(not any(job['status'] in {'pending', 'running'} for job in self.jobs.values()), '已有测试在进行', 409)
        require(len(self.jobs) < MAX_TESTS, '测试过于频繁，请稍后再试', 429)
        speech = settings.speech.edited(request.provider, request.config)
        session = speech.session(request.provider, request.kind)
        require(speech._configured(session), '请填写语音服务地址、模型和 API Key', 400)
        test_id = uid('speech-test')
        self.jobs[test_id] = {
            'provider': request.provider, 'kind': request.kind, 'owner': owner,
            'created': time.monotonic(), 'status': 'pending', 'text': '', 'duration_ms': 0, 'error': '',
            'fingerprint': self.fingerprint(session),
            'session': {**session, 'fallback_to_apple': False, 'revision': settings.revision},
        }
        return {'test_id': test_id}

    @staticmethod
    def public(job):
        return {key: job[key] for key in ('status', 'provider', 'kind', 'text', 'duration_ms', 'error')}

    def claim(self, job):
        require(job['status'] == 'pending', '测试已领取或已完成', 409)
        job['status'] = 'running'
        return {**job['session'], 'sample_version': TEST_SAMPLE_VERSION}

    def finish(self, job, result):
        require(job['status'] == 'running', '测试未领取或已完成', 409)
        key = job.pop('session')['api_key']
        text = result.text.replace(key, '[已隐藏]').strip()
        error = result.error.replace(key, '[已隐藏]').strip()
        if result.succeeded and result.sample_version != TEST_SAMPLE_VERSION:
            error = '测试音频与当前版本不一致，请重新安装应用。'
        elif result.succeeded:
            normalized = ''.join(c for c in text if not c.isspace() and not unicodedata.category(c).startswith('P'))
            first = normalized.find('语音转写')
            last = normalized.find('完整识别', first + len('语音转写')) if first >= 0 else -1
            error = '' if last >= 0 else ('未返回文本' if not text else '未按顺序识别出“语音转写”和“完整识别”')
        else:
            error = error or '未收到完整转写结果'
        job.update(text=text, duration_ms=result.duration_ms, error=error, status='failed' if error else 'passed',
                   tested_at=time.time())
        return self.public(job)

    def save(self, settings, request, owner):
        require(settings.revision == request.revision, '设置已更新，请重新载入', 409)
        require(request.provider is not None or (request.config is None and not request.test_ids), '请选择配置服务', 400)
        speech = settings.speech
        if request.provider:
            speech = speech.edited(request.provider, request.config)
            receipts = dict(speech.verification.get(request.provider, {}))
            for kind, test_id in request.test_ids.items():
                job = self.find(test_id, owner)
                session = speech.session(request.provider, kind)
                require(job['status'] == 'passed' and job['provider'] == request.provider and job['kind'] == kind
                        and job['fingerprint'] == self.fingerprint(session), '请先用当前配置通过对应的语音转写测试', 409)
                receipts[kind] = Verification(text=job['text'], duration_ms=job['duration_ms'],
                                              tested_at=job['tested_at'], sample_version=TEST_SAMPLE_VERSION)
            speech = speech.model_copy(update={'verification': {**speech.verification, request.provider: receipts}})
            if request.provider == 'dashscope':
                current = speech.providers.dashscope
                previous = settings.speech.providers.dashscope
                if current.effective_vocabulary_id and current.vocabulary_binding != previous.vocabulary_binding:
                    require(speech.available('dashscope', 'live'), '请先用当前账号和热词表通过实时语音转写测试', 409)
        for kind, provider in [('live', request.live_provider), ('file', request.file_provider)]:
            require(kind in PROVIDER_KINDS[provider], '这个服务不支持所选转写用途', 400)
            require(speech.available(provider, kind), '请先用当前配置通过对应的语音转写测试', 409)
        if request.config is not None and request.provider:
            previous = getattr(settings.speech.providers, request.provider)
            configured = getattr(speech.providers, request.provider)
            require(configured == previous or not configured.api_key or speech.verification.get(request.provider),
                    '请先测试语音服务，再保存配置', 409)
        custom_hotwords = (
            speech.custom_hotwords
            if request.custom_hotwords is None
            else tuple(request.custom_hotwords)
        )
        speech = speech.model_copy(update={
            'live_provider': request.live_provider,
            'file_provider': request.file_provider,
            'fallback_to_apple': request.fallback_to_apple,
            'custom_hotwords': custom_hotwords,
        })
        return settings.model_copy(update={'revision': settings.revision + 1, 'speech': speech})
