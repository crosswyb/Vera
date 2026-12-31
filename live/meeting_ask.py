"""Meeting conversations, local history and explicit historical disclosure."""

import hashlib
import hmac
import json
import re
import secrets
import threading
import time
import weakref
from collections import OrderedDict
from dataclasses import dataclass, field
from uuid import uuid4

from pydantic import Field, model_validator

from live import ask_model_profiles
from live.meeting_ask_evidence import (
    MeetingAskEvidence,
    _is_adjacent_continuation,
    _is_mid_sentence_truncated,
    _is_single_meeting_overview,
    _meeting_date,
    _named_meeting,
    is_followup,
)
from live.memory_preferences import folded
from live.model_budget import ModelBudget
from live.model_transport import ModelHTTPError, ModelRequestError, ModelSessions
from live.output_validation import OutputValidationError, failure_details, failure_message
from live.speaker_ask_guard import PersonAsk, local_speaker_answer, parse_person_ask
from live.store import (
    JSON_IDENTIFIER_CANDIDATE,
    LiveError,
    WB_ASK_TURN_ACTIVE_ARTIFACT_WHERE,
    WB_ASK_TURN_MULTI_OR_LEGACY_WHERE,
    WB_ASK_TURN_SINGLE_MID_WHERE,
    require,
    safe_json_instr_needle,
)
from live.workbench_contracts import Contract, SourceRef, has_consent_receipt
from live.workbench_runtime import OutcomeUnknown, TextModel


SESSION_TTL = 2 * 3600
APPROVAL_TTL = 10 * 60
MAX_SESSIONS = 96
MAX_TURNS = 8
GRANT_KIND = "wb_history_grant"
DEFAULT_GRANT_KIND = "wb_history_default"
SESSION_KIND = "wb_ask_session"
TURN_KIND = "wb_ask_turn"
_UNSET = object()
_MAX_MODEL_SESSION_POOLS = 16
_SOURCE_LABEL_REF = re.compile(r"(?<![A-Za-z0-9])会议(\d+)(?!\d)")

# Single-source environment/scope family registry for V3.1 structured Ask (M-R3).
# Every environment/scope token here is automatically merged into `_V31_GENERIC_NON_ENTITY_WORDS`
# and `_V31_GENERIC_ASCII_NON_ENTITY_WORDS` so zero environment term can be stripped from entities
# without simultaneously activating scope filtering.
_V31_ENV_CANONICAL_FAMILIES: dict[str, frozenset[str]] = {
    "production": frozenset({
        "production", "prod", "生产", "生产环境", "线上", "线上环境", "正式环境", "正式机房", "正式集群",
    }),
    "testing": frozenset({
        "testing", "test", "qa", "测试", "测试环境", "测试机房", "测试集群", "qa环境",
    }),
    "staging": frozenset({
        "staging", "stage", "preprod", "pre_prod", "pre-prod", "pre prod",
        "uat", "预发", "预发环境", "灰度", "灰度环境", "uat环境", "准生产", "准生产环境",
    }),
    "development": frozenset({
        "development", "dev", "开发", "开发环境", "联调环境",
    }),
    "local": frozenset({
        "local", "本地", "本地环境", "内网", "内网环境", "内部环境",
    }),
    "offline": frozenset({
        "offline", "线下", "线下环境",
    }),
    "external": frozenset({
        "external", "外网", "外网环境", "外部环境",
    }),
    "temporary": frozenset({
        "temporary", "临时环境",
    }),
    "dr_site": frozenset({
        "dr", "dr_site", "dr-site", "dr site",
        "disaster_recovery", "disaster-recovery", "disaster recovery",
        "灾备", "灾备环境", "灾备站", "灾备中心", "灾备机房",
        "容灾", "容灾环境", "容灾站", "备站", "异地灾备",
    }),
    "cloud": frozenset({
        "cloud", "云端", "云端环境", "云上", "云上环境",
    }),
    "public_cloud": frozenset({
        "public_cloud", "public-cloud", "public cloud", "公有云", "公有云环境",
    }),
    "private_cloud": frozenset({
        "private_cloud", "private-cloud", "private cloud", "私有云", "私有云环境",
    }),
    "dedicated_cloud": frozenset({
        "dedicated_cloud", "dedicated-cloud", "dedicated cloud", "专有云", "专有云环境",
    }),
    "gov_cloud": frozenset({
        "gov_cloud", "gov-cloud", "gov cloud", "政务云", "政务云环境",
    }),
    "hybrid_cloud": frozenset({
        "hybrid_cloud", "hybrid-cloud", "hybrid cloud", "混合云", "混合云环境",
    }),
    "simulation": frozenset({
        "simulation", "sim", "仿真", "仿真环境", "模拟", "模拟环境", "演练环境",
    }),
    "pilot": frozenset({
        "pilot", "trial", "试点", "试点范围", "试点环境", "试运行", "试运行环境",
    }),
    "core_network": frozenset({
        "core_network", "core-network", "core network", "backbone", "核心网", "核心网环境", "骨干网",
    }),
    "sandbox": frozenset({
        "sandbox", "沙箱", "沙箱环境", "隔离沙箱",
    }),
}

_V31_ALL_ENV_TOKENS: frozenset[str] = frozenset().union(*_V31_ENV_CANONICAL_FAMILIES.values())
_V31_ENV_CJK_WORDS: frozenset[str] = frozenset(
    t for t in _V31_ALL_ENV_TOKENS if not t.isascii() and re.fullmatch(r"[\u4e00-\u9fff]+", t)
)
# Register ONLY complete ASCII environment tokens/phrases (NEVER split on `_`/`-`/space into bare `private`/`public`/`core`!)
_V31_ENV_ASCII_WORDS: frozenset[str] = frozenset(
    folded(t).strip()
    for t in _V31_ALL_ENV_TOKENS
    if t.isascii() and len(folded(t).strip()) >= 2
)

_V31_BASE_NON_ENV_GENERIC_WORDS: frozenset[str] = frozenset({
    "之前", "以前", "上次", "上回", "当时", "目前", "当前", "现在", "今天", "昨天", "最近",
    "本场", "本次", "这次", "那次", "会上", "会议", "我们", "咱们", "你们", "他们", "这个",
    "那个", "哪个", "什么", "多少", "是否", "关于", "针对", "对于", "至于", "有关", "请问",
    "核对", "对比", "查看", "检查", "确认", "这份", "那份", "本份", "该份", "某份", "最新",
    "新版", "旧版", "老版", "原版", "初版", "终版", "上述", "上面", "下面", "如下", "刚才",
    "刚刚", "纸质", "电子", "原始", "最终", "完整", "现有", "现行", "相关", "对应", "手头",
    "客户", "公司", "日常", "研发", "日常研发", "外部材料", "内部讨论", "技术", "需求",
    "这边", "那边", "这里", "那里", "方面", "部分",
    "环境", "常规", "通用", "默认", "正式", "全量",
    "服务器", "云服务器", "云主机", "云平台", "应用", "数据库", "存储", "网络", "专线",
    "带宽", "网关", "集群", "节点", "设备", "硬件", "软件", "系统", "平台", "服务", "接口",
    "模块", "组件", "版本", "配置", "清单", "合同", "文档", "文件", "附件", "材料", "单据",
    "报告", "方案", "项目", "采购", "订单", "退货", "结算", "预算", "数量", "台数", "容量",
    "窗口", "周期", "策略", "规则", "权限", "标准", "流程", "样机", "采集箱", "主机", "备机",
    "机柜", "交换机", "防火墙", "存储库", "交付", "部署", "压测", "复测",
    "超时", "进度", "进展", "定案", "结论", "结果", "记录", "历史", "情况", "原因", "问题",
    "架构", "这批", "那批", "该批", "本批", "首批", "这套", "那套", "本套", "这项", "那项",
    "本项", "二期", "一期", "三期", "配置表", "规格书",
})
_V31_GENERIC_NON_ENTITY_WORDS: frozenset[str] = _V31_BASE_NON_ENV_GENERIC_WORDS | _V31_ENV_CJK_WORDS

_V31_BASE_NON_ENV_ASCII_WORDS: frozenset[str] = frozenset({
    "pdf", "md", "doc", "docx", "txt", "csv", "xlsx", "xls", "ppt", "pptx", "json", "yaml",
    "yml", "xml", "html", "htm", "png", "jpg", "jpeg", "api", "rpc", "rest", "grpc", "sdk",
    "cli", "gui", "app", "web", "url", "uri", "http", "https", "tcp", "udp", "ssl", "tls",
    "ssh", "dns", "sql", "db", "oltp", "olap", "cpu", "gpu", "ram", "ssd", "hdd", "nas",
    "san", "vip", "vpc", "vpn", "idc", "cdn", "sla", "slo", "qps", "tps", "rps", "p50",
    "p90", "p95", "p99", "mbps", "gbps", "kbps", "mib", "gib", "kib", "vera", "zsjh",
    "spec", "specs", "config", "configs", "cfg", "plan", "plans", "checklist", "list",
    "draft", "final", "general", "default", "batch",
    "phase", "group", "readme", "notes", "note", "summary", "minutes", "server", "servers",
    "gateway", "cluster", "network", "bandwidth", "timeout",
    "os", "ip", "id", "io", "ui", "ux", "ci", "cd", "ha", "vm", "kb", "mb", "gb", "tb",
    "pb", "ms", "us", "ns", "hz", "kw", "mw", "gw", "wh", "kv", "ok", "vs", "pr", "mr",
    "ai", "ml", "bi", "it", "hr", "oa", "pm", "rd", "fe", "be", "vp", "cn", "en", "zh",
})
_V31_GENERIC_ASCII_NON_ENTITY_WORDS: frozenset[str] = _V31_BASE_NON_ENV_ASCII_WORDS | _V31_ENV_ASCII_WORDS

_V31_DEICTIC_ENV_PREFIXES: frozenset[str] = frozenset({
    "什么", "哪个", "哪些", "何种", "当前", "目前", "现有", "现行", "本", "该", "同", "同一", "各", "各个", "所有", "全部",
})


_V31_SORTED_CJK_ENV_ENTRIES: tuple[tuple[str, str], ...] = tuple(
    sorted(
        (
            (folded(tok).strip(), fam_key)
            for fam_key, fam_tokens in _V31_ENV_CANONICAL_FAMILIES.items()
            for tok in fam_tokens
            if not tok.isascii() and folded(tok).strip()
        ),
        key=lambda item: (len(item[0]), item[0]),
        reverse=True,
    )
)


_V31_SORTED_ASCII_ENV_ENTRIES: tuple[tuple[str, str], ...] = tuple(
    sorted(
        (
            (folded(tok).strip(), fam_key)
            for fam_key, fam_tokens in _V31_ENV_CANONICAL_FAMILIES.items()
            for tok in fam_tokens
            if tok.isascii() and folded(tok).strip()
        ),
        key=lambda item: (len(item[0]), item[0]),
        reverse=True,
    )
)

_V31_GENERAL_SCOPE_TOKENS: frozenset[str] = frozenset({
    "", "general", "all", "all_groups", "all_orders", "通用", "全量", "全局", "默认", "全部", "所有",
})

_V31_ASCII_ENV_PHRASE_STRIP_RE: re.Pattern[str] = re.compile(
    r"(?<![A-Za-z0-9_-])(?:"
    + "|".join(re.escape(tf) for tf, _ in _V31_SORTED_ASCII_ENV_ENTRIES)
    + r")(?![A-Za-z0-9_-])",
    re.IGNORECASE,
)

_V31_SHORT_XIA_SAFE_FOLLOW_PATTERN: str = "|".join(
    [
        *(
            re.escape(w)
            for w in sorted(
                (
                    {w for w in _V31_GENERIC_NON_ENTITY_WORDS if len(w) >= 2}
                    | {"过去", "历次", "为什么", "怎么", "多少", "几台", "几套", "几个", "哪些", "什么"}
                ),
                key=len,
                reverse=True,
            )
        ),
        *(
            rf"(?:{re.escape(tf)})(?![A-Za-z0-9_-])"
            for tf, _ in _V31_SORTED_ASCII_ENV_ENTRIES
        ),
    ]
)


def _detect_v31_scope_families(src_text: str) -> set[str]:
    """Detect canonical environment/scope families from `_V31_ENV_CANONICAL_FAMILIES` (longest-match first)."""
    st_fold = folded(src_text or "").strip()
    if not st_fold:
        return set()
    fams: set[str] = set()
    # 1. Longest-first non-overlapping CJK span matching so "准生产环境" matches ONLY `staging` (never `生产`/`生产环境`!)
    consumed = [False] * len(st_fold)
    for tf, fam_key in _V31_SORTED_CJK_ENV_ENTRIES:
        tlen = len(tf)
        start = 0
        while True:
            pos = st_fold.find(tf, start)
            if pos == -1:
                break
            start = pos + 1
            if any(consumed[pos:pos + tlen]):
                continue
            prefix_2 = st_fold[max(0, pos - 2):pos]
            prefix_1 = st_fold[pos - 1:pos] if pos >= 1 else ""
            if fam_key == "production" and (prefix_2 == "不是" or prefix_1 in {"准", "非"}):
                continue
            if tf == "生产" and re.match(r"^(?:商|厂|厂家|日期|批号)", st_fold[pos + tlen:]):
                continue
            if tf == "测试":
                prev_ch = prefix_1
                if prev_ch in {"压", "复", "补"} or re.match(r"^(?:通过|未通过|没过|不通过)", st_fold[pos + tlen:]):
                    continue
            if tf == "开发" and re.match(r"^(?:周期|排期|工期|成本|费用|团队|人员|部门|商|方)", st_fold[pos + tlen:]):
                continue
            if tf == "模拟" and re.match(r"^(?:信号|量)", st_fold[pos + tlen:]):
                continue
            for idx_c in range(pos, pos + tlen):
                consumed[idx_c] = True
            fams.add(fam_key)

    # 2. Longest-first non-overlapping ASCII environment boundary matching (`public_cloud`/`private_cloud` before `cloud`)
    for tf, fam_key in _V31_SORTED_ASCII_ENV_ENTRIES:
        tlen = len(tf)
        for m_asc in re.finditer(rf"(?<![a-z0-9_-]){re.escape(tf)}(?![a-z0-9_-])", st_fold):
            a_start, a_end = m_asc.start(), m_asc.end()
            if any(consumed[a_start:a_end]):
                continue
            for idx_c in range(a_start, a_end):
                consumed[idx_c] = True
            fams.add(fam_key)
    return fams


def _detect_v31_scope_aliases(src_text: str) -> frozenset[str]:
    """Return the union of canonical scope slot aliases matched in `src_text` (plus `<X>环境` catch-all)."""
    fams = _detect_v31_scope_families(src_text)
    if fams:
        return frozenset().union(*(_V31_ENV_CANONICAL_FAMILIES[fk] for fk in fams))
    st_fold = folded(src_text or "").strip()
    if "环境" in st_fold:
        adhoc_aliases: set[str] = set()
        for env_m in re.findall(r"([\u4e00-\u9fffA-Za-z0-9]{1,8})环境", st_fold):
            if env_m and env_m not in _V31_DEICTIC_ENV_PREFIXES:
                adhoc_aliases.add(f"{env_m}环境")
                if len(env_m) >= 2:
                    adhoc_aliases.add(env_m)
        if adhoc_aliases:
            return frozenset(adhoc_aliases)
    return frozenset()


def _close_session_pools(lock, pools):
    with lock:
        items = list(pools.values())
        pools.clear()
    for pool in items:
        pool.retire()
_LABEL_OPENERS = set("《「【\"'")
_LABEL_CLOSERS = set("》」】\"'")


def _localize_source_labels(text, label_to_title, *, literals=None):
    if not text or not label_to_title:
        return text

    delta = 0

    def replace(match):
        nonlocal delta
        label = f"会议{match.group(1)}"
        title = label_to_title.get(label)
        if not title:
            return match.group(0)
        start, end = match.span()
        wrapped = (start > 0 and text[start - 1] in _LABEL_OPENERS) or (end < len(text) and text[end] in _LABEL_CLOSERS)
        value = title if wrapped else f"「{title}」"
        if literals is not None:
            title_start = start + delta + (0 if wrapped else 1)
            literals.append([title_start, title_start + len(title)])
        delta += len(value) - (end - start)
        return value

    return _SOURCE_LABEL_REF.sub(replace, text)


def _complete_citations(sent_citations, evidence_ids):
    """Keep explicitly selected evidence and verifiable split utterances."""
    chosen = [index - 1 for index in dict.fromkeys(evidence_ids)]
    final_indices, seen = [], set()
    for idx in chosen:
        if idx not in seen:
            seen.add(idx)
            final_indices.append(idx)
        cited = sent_citations[idx]
        if not _is_mid_sentence_truncated(cited):
            continue
        stream = (cited.get("capture_epoch"), cited.get("source"))
        for j in range(idx + 1, len(sent_citations)):
            cand = sent_citations[j]
            if cand["meeting_id"] == cited["meeting_id"] and (cand.get("capture_epoch"), cand.get("source")) == stream:
                if j not in seen and _is_adjacent_continuation(cited, cand):
                    seen.add(j)
                    final_indices.append(j)
                break
    return [sent_citations[i] for i in final_indices]


class AskRequest(Contract):
    session_id: str = Field(pattern=r"^[a-f0-9]{32}$")
    question: str | None = Field(default=None, max_length=1000)
    source_refs: list[SourceRef] = Field(default_factory=list, max_length=6)
    turn_id: str | None = Field(default=None, pattern=r"^[a-f0-9]{32}$")
    meeting_id: str | None = Field(default=None, min_length=1, max_length=120)
    approval_id: str | None = Field(default=None, pattern=r"^[a-f0-9]{32}$")
    display: bool = False
    cancel: bool = False
    scope_meeting_id: str | None = Field(default=None, min_length=1, max_length=120)
    use_available: bool = False
    model_profile_id: str | None = Field(default=None, pattern=r"^[a-f0-9]{64}$")
    model_profile_version: str | None = Field(default=None, pattern=r"^[a-f0-9]{64}$")
    reasoning_effort: str | None = Field(default=None, max_length=16)
    grant_meeting_id: str | None = Field(default=None, min_length=1, max_length=120)
    grant_purpose: str | None = Field(default=None, min_length=1, max_length=80)
    scope_initiatives: list[str] | None = Field(default=None, max_length=24)
    display_shared: bool = False

    @model_validator(mode="after")
    def one_action(self):
        model_fields = {"model_profile_id", "model_profile_version", "reasoning_effort"}
        v31_turn_action = (self.grant_meeting_id is not None) + (
            self.question is None and self.scope_initiatives is not None
        )
        actions = sum(value is not None for value in (self.meeting_id, self.approval_id))
        actions += self.display + self.cancel + self.use_available + v31_turn_action
        if self.question is not None:
            require(
                self.question.strip() and not self.turn_id and not actions and self.grant_purpose is None,
                "请输入一个问题",
                400,
            )
        else:
            require(
                self.turn_id
                and actions == 1
                and not self.source_refs
                and not self.model_fields_set.intersection(model_fields | {"scope_meeting_id"}),
                "请选择一个问答操作",
                400,
            )
        return self


class HistoryGrant(Contract):
    allowed: bool
    recipient_id: str = Field(pattern=r"^[a-f0-9]{64}$")
    excluded: bool = False


@dataclass
class AskTurn:
    question: str
    id: str = field(default_factory=lambda: uuid4().hex)
    state: str = "working"
    source: str = ""
    topic: str = ""
    candidates: list = field(default_factory=list)
    citations: list = field(default_factory=list)
    dependencies: list = field(default_factory=list)
    context: list = field(default_factory=list)
    recipient: str = ""
    origin_permission: float | None = None
    grant_id: str = ""
    one_time: bool = False
    approval_id: str = ""
    expires: float = 0
    answer: str = ""
    answer_literals: list | None = None
    uncertainty: list = field(default_factory=list)
    provenance: dict = field(default_factory=dict)
    shown: bool = False
    scope: str | None = None
    scope_explicit: bool = False
    model_topic: str = ""
    source_ids: list = field(default_factory=list)
    touched_meeting_ids: list = field(default_factory=list)
    authorized_sources: dict = field(default_factory=dict)
    pending_sources: set = field(default_factory=set)
    coverage: list = field(default_factory=list)
    model_choice: tuple = (None, None, None)
    model_config: object = None
    replay: object = None
    replay_aliases: tuple | None = None
    replay_anchors: dict | None = None
    replay_hints: dict = field(default_factory=dict)
    replay_hints_disabled: bool = False
    replay_reprepared: bool = False
    recall_topic: str = ""
    recall_aliases: tuple = ()
    user_anchors: tuple = ()
    memory_anchors: dict = field(default_factory=dict)
    artifact_selection: dict | None = None
    artifact_ids: list = field(default_factory=list)
    private_speaker_read: bool = False
    purpose: str = "ask"
    turn_one_time_grants: list = field(default_factory=list)
    scope_initiatives: list | None = None
    v31_structured: dict | None = None
    v31_fact_ids: list = field(default_factory=list)
    v31_turn: bool = False
    v31_purpose: str = ""
    v31_requires_cross_meeting_assist: bool = False
    v31_source_meeting_ids: list = field(default_factory=list)
    v31_issue_ids: list = field(default_factory=list)
    v31_doc_ref: dict | None = None


@dataclass
class AskSession:
    owner: str
    origin: str | None
    id: str = field(default_factory=lambda: uuid4().hex)
    touched: float = field(default_factory=time.monotonic)
    turns: dict = field(default_factory=dict)
    durable: bool = False
    meeting_binding: dict | None = None


class MeetingAsk:
    def __init__(self, workbench, settings):
        self.wb = workbench
        self.store = workbench.store
        self.settings = settings
        self.evidence = MeetingAskEvidence(workbench)
        self.replay = None  # Only set by the isolated offline replay driver.
        self.lock = threading.RLock()
        self.sessions = {}
        self._model_sessions_lock = threading.Lock()
        self._model_sessions: OrderedDict = OrderedDict()
        self._sessions_finalizer = weakref.finalize(
            self, _close_session_pools, self._model_sessions_lock, self._model_sessions
        )
        with self.store.transaction() as db:
            row = db.execute("SELECT data FROM records WHERE kind='wb_history_private' AND id='recipient_key'").fetchone()
            if row is None:
                key = secrets.token_hex(32)
                self.store._put(db, "wb_history_private", "recipient_key", {"key": key})
            else:
                key = json.loads(row[0])["key"]
        self.recipient_key = bytes.fromhex(key)
        self._meeting_mode_lock = threading.Lock()
        self._meeting_mode_gen = 0
        self._meeting_mode_cache: dict[str | tuple[str, str], tuple[dict | None, dict]] = {}
        self.store.add_invalidation_listener(lambda _external=False: self.invalidate_meeting_mode_cache())

    def invalidate_meeting_mode_cache(self):
        with self._meeting_mode_lock:
            self._meeting_mode_gen += 1
            self._meeting_mode_cache.clear()

    @staticmethod
    def _session_pool_key(config):
        api_key = getattr(config, "api_key", "") or ""
        return (
            getattr(config, "provider", "") or "",
            getattr(config, "base_url", "") or "",
            hashlib.sha256(api_key.encode("utf-8")).hexdigest(),
        )

    def _pooled_sessions(self, config, *, borrow=False):
        key = self._session_pool_key(config)
        evicted = []
        with self._model_sessions_lock:
            pool = self._model_sessions.get(key)
            if pool is None or pool.retired:
                pool = ModelSessions()
                self._model_sessions[key] = pool
                while len(self._model_sessions) > _MAX_MODEL_SESSION_POOLS:
                    _, old = self._model_sessions.popitem(last=False)
                    evicted.append(old)
            else:
                self._model_sessions.move_to_end(key)
            if borrow:
                pool.borrow()
        for old in evicted:
            old.retire()
        return pool

    def _build_temporary_model(self, budget, config):
        model = TextModel(budget, config)
        if isinstance(getattr(model, "sessions", None), ModelSessions):
            discarded = model.sessions
            pool = self._pooled_sessions(config, borrow=True)
            model.sessions = pool
            discarded.close()
            return model, pool.release
        return model, model.close

    def close(self):
        _close_session_pools(self._model_sessions_lock, self._model_sessions)

    @staticmethod
    def _same_recipient(model, active):
        return (model.profile_key(), model.base_url, model.api_key) == (
            active.profile_key(), active.base_url, active.api_key)

    def _recipient(self, db, model=None, *, allow_write=True):
        active = self.settings.current.model
        model = active if model is None else model
        identity = json.dumps([*model.profile_key(), model.base_url, model.api_key])
        fingerprint = hmac.new(self.recipient_key, identity.encode(), hashlib.sha256).hexdigest()
        if not self._same_recipient(model, active):
            recipient_id = hmac.new(self.recipient_key, ("ask-profile:" + fingerprint).encode(), hashlib.sha256).hexdigest()
            return {"recipient_id": recipient_id, "name": model.name, "base_url": model.base_url}
        row = db.execute("SELECT data FROM records WHERE kind='wb_history_private' AND id='active_recipient'").fetchone()
        binding = json.loads(row[0]) if row else {}
        if binding.get("fingerprint") != fingerprint:
            if not allow_write:
                return None
            binding = {"fingerprint": fingerprint, "recipient_id": secrets.token_hex(32)}
            self.store._put(db, "wb_history_private", "active_recipient", binding)
        return {"recipient_id": binding["recipient_id"], "name": model.name, "base_url": model.base_url}

    def current_recipient(self):
        with self.store.read_transaction() as db:
            recipient = self._recipient(db, allow_write=False)
        if recipient is not None:
            return recipient
        with self.store.transaction() as db:
            return self._recipient(db)

    def sync_recipient(self):
        # Persist transitions without changing the provider file schema. A
        # restart after an interrupted save still detects any changed recipient.
        with self.settings.lock:
            with self.store.transaction() as db:
                recipient = self._recipient(db)
                search_recipient = self._search_recipient(db, allow_write=True)
            # Publish this as one immutable unit: never pair the old token with a new address.
            self.wb.capabilities["model_consent"] = recipient
            self.wb.capabilities["search_consent"] = search_recipient

    def _search_recipient(self, db, *, allow_write=False):
        """Track the active search account without storing its credential in a meeting."""
        from live.provider_settings import (SEARCH_PROVIDER_LABELS, search_account_identity,
                                           search_fetch_endpoint, search_request_endpoint)

        config = self.settings.current
        search = config.search
        key = search.key(config.model)
        endpoint = search_request_endpoint(search.provider, search.base_url)
        enabled = bool(search.enabled and key)
        # Key rotation, disable/enable and A→B→A are distinct approval epochs.
        identity_fields = search_account_identity(config)
        if self.settings.search_epoch:
            identity_fields.append(self.settings.search_epoch)
        identity = json.dumps(identity_fields)
        fingerprint = hmac.new(self.recipient_key, ("search:" + identity).encode(), hashlib.sha256).hexdigest()
        row = db.execute("SELECT data FROM records WHERE kind='wb_history_private' AND id='active_search_recipient'").fetchone()
        binding = json.loads(row[0]) if row else {}
        if binding.get("fingerprint") != fingerprint:
            if not allow_write:
                return None
            binding = {"fingerprint": fingerprint, "recipient_id": secrets.token_hex(32)}
            self.store._put(db, "wb_history_private", "active_search_recipient", binding)
        if not enabled:
            return None
        recipient = {"recipient_id": binding["recipient_id"],
                     "name": SEARCH_PROVIDER_LABELS[search.provider],
                     "base_url": endpoint}
        fetch_url = search_fetch_endpoint(search.provider, search.base_url)
        if fetch_url:
            recipient["fetch_url"] = fetch_url
        return recipient

    def _model_account_fingerprint(self, config=None):
        from live.provider_settings import credential_endpoint

        cfg = self.settings.current if config is None else config
        model = cfg.model
        endpoint = "https://api.deepseek.com" if model.official_deepseek() else model.base_url
        identity = json.dumps([credential_endpoint(model.provider, endpoint), model.api_key])
        return hmac.new(self.recipient_key, ("mode-model:" + identity).encode(), hashlib.sha256).hexdigest()

    def _search_account_fingerprint(self, config=None):
        from live.provider_settings import search_account_identity

        cfg = self.settings.current if config is None else config
        identity_fields = search_account_identity(cfg)
        if self.settings.search_epoch:
            identity_fields.append(self.settings.search_epoch)
        identity = json.dumps(identity_fields)
        return hmac.new(self.recipient_key, ("mode-search:" + identity).encode(), hashlib.sha256).hexdigest()

    def _load_saved_meeting_mode(self, project_id, owner=None):
        key = (project_id, owner) if owner else project_id
        with self._meeting_mode_lock:
            if key in self._meeting_mode_cache:
                return self._meeting_mode_cache[key]
            gen_before = self._meeting_mode_gen
        ver_before = self.store.write_version
        with self.store.read_transaction() as db:
            row = db.execute(
                "SELECT data FROM records WHERE kind='wb_meeting_mode' AND id=?",
                (project_id,),
            ).fetchone()
            from live import post_minutes
            post = post_minutes.read(db, project_id, owner) if owner else {}
        parsed = (json.loads(row[0]) if row else None, post)
        with self._meeting_mode_lock:
            if self._meeting_mode_gen == gen_before and self.store.write_version == ver_before:
                self._meeting_mode_cache.setdefault(key, parsed)
        return parsed

    def project_meeting_defaults(self, project_id, owner=None):
        from live import post_minutes
        raw, saved = self._load_saved_meeting_mode(project_id, owner)
        defaults = self._effective_meeting_mode(raw)
        if owner and self.wb.capabilities.get("minutes_v2"):
            defaults["post_minutes"] = post_minutes.preference(self.wb, saved, defaults, owner)
        return defaults

    def _effective_meeting_mode(self, raw):
        if not isinstance(raw, dict):
            return {
                "configured": False,
                "audio_source": "both",
                "model": False,
                "search": False,
                "auto_search": False,
                "auto_summary": False,
                "model_recipient": None,
                "search_recipient": None,
                "model_recipient_changed": False,
                "search_recipient_changed": False,
                "updated_at": None,
            }
        config = self.settings.current
        caps = self.wb.capabilities
        model_enabled = bool(caps.get("model_enabled"))
        search_enabled = bool(caps.get("search_enabled"))
        model_consent = caps.get("model_consent") or {}
        search_consent = caps.get("search_consent") or {}
        cur_model_rid = model_consent.get("recipient_id") if model_enabled else None
        cur_search_rid = search_consent.get("recipient_id") if search_enabled else None

        saved_model = bool(raw.get("model"))
        saved_search = bool(raw.get("search")) and saved_model
        saved_auto_search = bool(raw.get("auto_search")) and saved_search
        saved_auto_summary = (
            saved_model if raw.get("auto_summary") is None else bool(raw.get("auto_summary"))
        ) and saved_model

        if not saved_model:
            eff_model = False
            model_changed = False
        else:
            fp_ok = hmac.compare_digest(
                str(raw.get("model_fingerprint") or ""),
                self._model_account_fingerprint(config),
            )
            if model_enabled and cur_model_rid:
                eff_model = fp_ok
                model_changed = not fp_ok
            else:
                eff_model = False
                model_changed = not fp_ok and bool(config.model.configured)

        eff_auto_summary = saved_auto_summary if eff_model else False

        if not saved_search:
            eff_search = False
            eff_auto_search = False
            search_changed = False
        else:
            s_fp_ok = hmac.compare_digest(
                str(raw.get("search_fingerprint") or ""),
                self._search_account_fingerprint(config),
            )
            if eff_model and search_enabled and cur_search_rid:
                eff_search = s_fp_ok
                eff_auto_search = saved_auto_search if eff_search else False
                search_changed = not s_fp_ok
            else:
                eff_search = False
                eff_auto_search = False
                search_changed = not s_fp_ok and search_enabled

        audio_src = raw.get("audio_source")
        return {
            "configured": True,
            "audio_source": audio_src if audio_src in {"system", "microphone", "both"} else "both",
            "model": eff_model,
            "search": eff_search,
            "auto_search": eff_auto_search,
            "auto_summary": eff_auto_summary,
            "model_recipient": cur_model_rid if eff_model else None,
            "search_recipient": cur_search_rid if eff_search else None,
            "model_recipient_changed": model_changed,
            "search_recipient_changed": search_changed,
            "updated_at": raw.get("updated_at"),
        }

    def save_meeting_defaults_in(self, db, principal, *, audio_source, permissions):
        config = self.settings.current
        eff_auto_summary = (
            bool(permissions.model)
            if permissions.auto_summary is None
            else bool(permissions.auto_summary and permissions.model)
        )
        record = {
            "audio_source": audio_source if audio_source in {"system", "microphone", "both"} else "both",
            "model": bool(permissions.model),
            "search": bool(permissions.model and permissions.search),
            "auto_search": bool(permissions.model and permissions.search and permissions.auto_search),
            "auto_summary": eff_auto_summary,
            "model_fingerprint": self._model_account_fingerprint(config) if permissions.model else "",
            "search_fingerprint": (
                self._search_account_fingerprint(config)
                if (permissions.model and permissions.search)
                else ""
            ),
            "updated_at": time.time(),
            "actor_id": principal["id"],
        }
        pid = principal["project_id"]
        self.store._put(db, "wb_meeting_mode", pid, record)
        self.invalidate_meeting_mode_cache()
        self.store.notify_after_commit(db, self.invalidate_meeting_mode_cache)

    def save_meeting_defaults(self, principal, update):
        with self.settings.lock:
            self.wb._validate_permissions(update)
            with self.store.transaction() as db:
                self.store._acl(db, principal, principal["project_id"], {"owner"})
                if update.model:
                    recipient = self._recipient(db, allow_write=False)
                    require(
                        recipient and update.model_recipient == recipient["recipient_id"],
                        "模型接收方已变化，请刷新后重新确认",
                        409,
                    )
                if update.search:
                    s_recipient = self._search_recipient(db)
                    require(
                        s_recipient and update.search_recipient == s_recipient["recipient_id"],
                        "搜索接收方已变化或未获确认，请刷新后重新确认",
                        409,
                    )
                self.save_meeting_defaults_in(
                    db,
                    principal,
                    audio_source=update.audio_source,
                    permissions=update,
                )
            return self.project_meeting_defaults(principal["project_id"], principal["id"])

    def _owned_meeting(self, db, principal, mid):
        m = self.evidence.check_meeting(db, principal, mid)
        self.store._acl(db, principal, m["project_id"], {"owner"})
        return m

    def _prune(self):
        now = time.monotonic()
        expired = [sid for sid, session in self.sessions.items() if now - session.touched >= SESSION_TTL]
        for sid in expired:
            del self.sessions[sid]

    def _session(self, principal, mid, sid, *, any_scope=False):
        self._prune()
        session = self.sessions.get(sid)
        if any_scope:
            with self.store.read_transaction() as db:
                saved = self._saved_session(db, principal, sid)
                if session is None:
                    session = AskSession(saved["owner"], saved["meeting_id"], id=sid, durable=True,
                                         meeting_binding=saved.get("meeting_binding"))
                    rows = self._saved_turns(db, sid, limit=MAX_TURNS)
                    session.turns = {record["turn_id"]: self._restore_turn(db, principal, record)
                                     for record in reversed(rows)}
                else:
                    session.origin = saved["meeting_id"]
                    session.meeting_binding = saved.get("meeting_binding") if session.origin else None
            self.sessions[sid] = session
        require(session and session.owner == principal["id"] and
                (session.durable if any_scope else not session.durable and session.origin == mid),
                "问答已清空或过期，请重新开始", 409, code="ask_session_closed")
        session.touched = time.monotonic()
        return session

    def create_session(self, principal, mid=None, *, durable=False, meeting_entry=False):
        require(durable or mid is not None, "请选择会议", 400)
        session = AskSession(principal["id"], mid, durable=durable)
        with self.settings.lock, self.store.transaction() as db:
            if mid is not None:
                meeting = self._owned_meeting(db, principal, mid)
                recipient = self._recipient(db)["recipient_id"]
                if meeting_entry and self._meeting_allowed(meeting, recipient):
                    session.meeting_binding = {"meeting_id": mid, "permission": self._permission(meeting),
                                               "recipient": recipient}
            project = principal["project_id"]
            self.store._acl(db, principal, project, {"owner"})
            if durable:
                self.store._put(db, SESSION_KIND, session.id, {
                    "session_id": session.id, "meeting_id": mid, "project": project,
                    "owner": principal["id"], "updated_at": time.time(),
                    "meeting_binding": session.meeting_binding,
                })
        with self.lock:
            self._prune()
            if len(self.sessions) >= MAX_SESSIONS:
                idle = [item for item in self.sessions.values()
                        if not any(turn.state == "working" for turn in item.turns.values())]
                if idle:
                    oldest = min(idle, key=lambda item: item.touched)
                    del self.sessions[oldest.id]
            self.sessions[session.id] = session
            return {"session_id": session.id}

    def _saved_session(self, db, principal, sid):
        project = principal["project_id"]
        self.store._acl(db, principal, project, {"owner"})
        row = db.execute("SELECT data FROM records WHERE kind=? AND id=?", (SESSION_KIND, sid)).fetchone()
        saved = json.loads(row[0]) if row else {}
        require(saved.get("owner") == principal["id"] and saved.get("project") == project,
                "问答已清空或过期，请重新开始", 409, code="ask_session_closed")
        return saved

    @staticmethod
    def _saved_turns(db, sid, limit=-1):
        rows = db.execute(
            """SELECT data FROM records WHERE kind=? AND id>? AND id<?
               ORDER BY json_extract(data,'$.sequence') DESC LIMIT ?""",
            (TURN_KIND, sid + ":", sid + ";", limit),
        )
        return [json.loads(row[0]) for row in rows]

    @staticmethod
    def _add_touched_meetings(turn: AskTurn, meeting_ids) -> None:
        if not meeting_ids:
            return
        turn.touched_meeting_ids = list(
            dict.fromkeys(
                mid for mid in (*turn.touched_meeting_ids, *meeting_ids) if isinstance(mid, str) and mid
            )
        )

    @staticmethod
    def _turn_meeting_ids_from_obj(turn: AskTurn) -> list[str]:
        candidates = [
            turn.scope,
            turn.source,
            *turn.source_ids,
            *turn.touched_meeting_ids,
            *(turn.authorized_sources.keys() if isinstance(turn.authorized_sources, dict) else ()),
            *(
                item.get("meeting_id")
                for item in (
                    *turn.provenance.values(),
                    *turn.citations,
                    *turn.dependencies,
                    *turn.coverage,
                )
                if isinstance(item, dict)
            ),
        ]
        return list(dict.fromkeys(mid for mid in candidates if isinstance(mid, str) and mid))

    @staticmethod
    def _turn_meeting_ids_from_record(record: dict) -> list[str]:
        raw_mids = record.get("source_meeting_ids")
        auth = record.get("authorized_sources")
        candidates = [
            *(raw_mids if isinstance(raw_mids, (list, tuple)) else ()),
            record.get("meeting_id"),
            record.get("source"),
            *(
                item.get("meeting_id")
                for group_key in ("provenance", "citations", "coverage")
                for item in (record.get(group_key) or ())
                if isinstance(item, dict)
            ),
            *(auth.keys() if isinstance(auth, dict) else ()),
        ]
        return list(dict.fromkeys(mid for mid in candidates if isinstance(mid, str) and mid))

    def _pending_answer(self, db, principal, saved, *, readable_titles=None, current_recipient=_UNSET,
                        checked=None, segments=None):
        # List only process-local receipts, never answer/question content.
        # No GET can persist an answer or bypass the existing display recheck.
        session = self.sessions.get(saved["session_id"])
        if (not session or not session.durable or session.owner != principal["id"]
                or time.monotonic() - session.touched >= SESSION_TTL):
            return None
        turn = next(reversed(session.turns.values()), None)
        if not turn or turn.shown or turn.state not in {"working", "answered"}:
            return None
        if (turn.artifact_selection is not None
                and self._current_artifacts(
                    db,
                    principal,
                    turn.question,
                    turn.recipient,
                    readable_titles=readable_titles,
                    current_recipient=current_recipient,
                ) != turn.artifact_selection):
            return None
        sources = {session.origin, turn.scope, turn.source, *turn.source_ids,
                   *(ref["meeting_id"] for ref in turn.provenance.values())}
        if any(not self._available_meeting(db, principal, mid) for mid in sources if mid):
            return None
        if turn.state == "answered" and turn.artifact_selection is None:
            try:
                self.evidence.check(
                    db, principal, [*turn.citations, *turn.provenance.values()],
                    check_metadata=False, checked=checked, segments=segments,
                )
            except LiveError:
                return None
        return {"turn_id": turn.id, "status": "ready" if turn.state == "answered" else "working"}

    def list_sessions(self, principal):
        with self.lock, self.store.read_transaction() as db:
            project = principal["project_id"]
            self.store._acl(db, principal, project, {"owner"})
            rows = db.execute(
                """SELECT data FROM records WHERE kind=? AND json_extract(data,'$.owner')=?
                   AND json_extract(data,'$.project')=? ORDER BY json_extract(data,'$.updated_at') DESC""",
                (SESSION_KIND, principal["id"], project),
            )
            sessions = []
            for row in rows:
                saved = json.loads(row[0])
                pending = self._pending_answer(db, principal, saved)
                if not saved.get("sequence") and not pending:
                    continue
                title = saved.get("title") or "问 Vera"
                item = {key: saved[key] for key in ("session_id", "meeting_id", "updated_at")} | {"title": title}
                if pending:
                    item["pending_answer"] = pending["status"]
                sessions.append(item)
            return {"sessions": sessions}

    def get_session(self, principal, sid):
        with self.lock, self.store.read_transaction() as db:
            saved = self._saved_session(db, principal, sid)
            records = list(reversed(self._saved_turns(db, sid)))
            session = self.sessions.get(sid)
            pending_turn = next(reversed(session.turns.values()), None) if session else None
            has_artifact = any(
                record.get("artifact_receipt")
                and not record.get("private_speaker_read")
                and record.get("status") != "forgotten"
                for record in records
            ) or bool(pending_turn and pending_turn.artifact_selection is not None)
            readable_titles = (
                self.evidence.readable_meeting_titles(db, principal["project_id"])
                if has_artifact
                else None
            )
            current_recipient = (
                self._recipient(db, allow_write=False) if has_artifact else _UNSET
            )
            checked = {}
            segments = {}
            owned_meetings = {}
            history_policies = {}
            preload_refs = []
            for record in records:
                if (record.get("private_speaker_read") or record.get("status") == "forgotten"
                        or record.get("artifact_receipt")):
                    continue
                preload_refs.extend(record.get("provenance") or ())
            if (pending_turn and session.durable and session.owner == principal["id"]
                    and time.monotonic() - session.touched < SESSION_TTL
                    and not pending_turn.shown and pending_turn.state == "answered"
                    and pending_turn.artifact_selection is None):
                preload_refs.extend(pending_turn.citations)
                preload_refs.extend(pending_turn.provenance.values())
            if preload_refs:
                self.evidence.preload_check_context(
                    db, principal, preload_refs,
                    checked=checked, segments=segments,
                )
            turns = []
            for record in records:
                turn = self._restore_turn(
                    db, principal, record,
                    checked=checked, segments=segments,
                    owned_meetings=owned_meetings, history_policies=history_policies,
                    readable_titles=readable_titles, current_recipient=current_recipient,
                )
                turns.append({"question": turn.question, "meeting_id": turn.scope,
                              **self._response(turn, include_answer=True)})
            response = {"session_id": sid, "meeting_id": saved["meeting_id"], "turns": turns}
            if pending := self._pending_answer(
                db,
                principal,
                saved,
                readable_titles=readable_titles,
                current_recipient=current_recipient,
                checked=checked, segments=segments,
            ):
                response["pending_answer"] = pending
            return response

    def _verify_saved_v31_turn(self, db, principal, saved, *, current_recipient=_UNSET) -> bool:
        """Dynamically re-verify V3.1 structured ask turns on session reload (B5a)."""
        project = saved.get("project") or principal["project_id"]
        bm = self.wb.business_memory
        if not bm._memory_evolution_enabled():
            return False
        cfg = bm._config(db, project)
        if saved.get("v31_requires_cross_meeting_assist"):
            if bm._consent_mode(cfg) != "enabled":
                return False
            if not bm._effective_v31_capabilities(cfg).get("ask_evolution"):
                return False
        saved_rid = saved.get("recipient") or ""
        if saved_rid:
            if current_recipient is _UNSET:
                cur_rec = self._recipient(db, allow_write=False) or {}
            else:
                cur_rec = current_recipient or {}
            if cur_rec.get("recipient_id") != saved_rid:
                return False
        cleanups = bm._list_cleanups_in(db, project)
        cleaning_targets = {
            c.get("target_id")
            for c in cleanups
            if c.get("target_id") and (c.get("status") == "cleaning" or c.get("target_kind") == "forget")
        }
        for iid in saved.get("v31_issue_ids") or ():
            if iid in cleaning_targets:
                return False
            iss = bm._read(db, "wb_memory_issue", f"{project}:{iid}")
            if iss and iss.get("forgotten"):
                return False
        origin_mid = saved.get("meeting_id")
        for mid in saved.get("v31_source_meeting_ids") or ():
            m = bm._meeting(db, project, mid)
            if not m or m.get("state") not in {"active", "ended"} or m.get("mode") == "demo":
                return False
            if self.wb._is_meeting_local_only_active(m) or self.wb._has_unapproved_local_only_segments(m):
                return False
            src = bm._read(db, "wb_business_memory_source", f"{project}:{mid}")
            if src and (src.get("excluded") or src.get("reopen_id")):
                return False
            if mid != origin_mid:
                if m.get("state") != "ended":
                    return False
                _, granted, excluded = self._history_policy(db, principal, mid, saved_rid, meeting=m)
                if excluded or not granted:
                    return False
        doc_ref = saved.get("v31_doc_ref")
        if isinstance(doc_ref, dict) and doc_ref.get("meeting_id") and doc_ref.get("doc_id"):
            d_mid = doc_ref["meeting_id"]
            d_id = doc_ref["doc_id"]
            with self.store.read_transaction(fenced=True) as fdb:
                if fdb.execute(
                    "SELECT 1 FROM wb_local_material WHERE meeting_id=? AND doc_id=? LIMIT 1",
                    (d_mid, d_id),
                ).fetchone() is None:
                    return False
        saved_struct = saved.get("v31_structured") if isinstance(saved.get("v31_structured"), dict) else None
        active_claimed_ids = set()
        if saved_struct is not None:
            for ri in saved_struct.get("resolved_issues") or ():
                if not isinstance(ri, dict):
                    continue
                if ri.get("status") == "active" and ri.get("active_id"):
                    active_claimed_ids.add(ri["active_id"])
                ri_iid = ri.get("issue_id") or ""
                ri_asp = ri.get("aspect_key") or ""
                ri_scp = ri.get("scope") or ""
                if ri_iid and ri_asp:
                    cur_res = bm._resolve_issue_state_in(db, project, ri_iid, ri_asp, ri_scp)
                    if ri.get("status") == "active":
                        if cur_res.get("status") != "active" or (cur_res.get("active") or {}).get("id") != ri.get("active_id"):
                            return False
                    elif cur_res.get("status") == "active":
                        return False
            mev = saved_struct.get("meeting_evidence")
            if isinstance(mev, dict) and mev.get("fact_id"):
                active_claimed_ids.add(mev["fact_id"])
                mev_slot = mev.get("slot")
                if isinstance(mev_slot, (list, tuple)) and len(mev_slot) == 3:
                    cur_res = bm._resolve_issue_state_in(db, project, mev_slot[0], mev_slot[1], mev_slot[2])
                    if cur_res.get("status") != "active" or (cur_res.get("active") or {}).get("id") != mev["fact_id"]:
                        return False
        else:
            active_claimed_ids.update(saved.get("v31_fact_ids") or ())

        for fid in saved.get("v31_fact_ids") or ():
            if fid in cleaning_targets:
                return False
            f = bm._read(db, "wb_memory_fact", f"{project}:{fid}")
            if f is not None:
                if f.get("status") != "active" or f.get("superseded_fact_at"):
                    return False
                if fid in active_claimed_ids:
                    retired_ctrl = bm._read(db, "wb_memory_control", f"{project}:retired:{fid}")
                    if retired_ctrl and retired_ctrl.get("relation") in {"replace", "revoke", "suspend", "forget"}:
                        return False
                f_iid = f.get("issue_id") or ""
                if f_iid and f_iid in cleaning_targets:
                    return False
                if f_iid:
                    iss = bm._read(db, "wb_memory_issue", f"{project}:{f_iid}")
                    if iss and iss.get("forgotten"):
                        return False
                if not bm._serialize_fact_source_refs_in(db, project, f, generation="v11"):
                    return False
            else:
                v10_entry = bm._read(db, "wb_business_memory_entry", f"{project}:{fid}")
                if (
                    not v10_entry
                    or v10_entry.get("status") != "active"
                    or v10_entry.get("superseded_on")
                ):
                    return False
                retired_ctrl = bm._read(db, "wb_memory_control", f"{project}:retired:{fid}")
                if retired_ctrl and retired_ctrl.get("relation") in {"revoke", "suspend", "forget", "replace"}:
                    return False
                if not bm._serialize_fact_source_refs_in(db, project, {"id": fid}, generation="v10"):
                    return False
        return True

    def _restore_turn(self, db, principal, saved, *, readable_titles=None, current_recipient=_UNSET,
                      checked=None, segments=None, owned_meetings=None, history_policies=None):
        turn = AskTurn(saved["question"], id=saved["turn_id"], state=saved["status"], scope=saved["meeting_id"],
                       scope_explicit=saved.get("scope_explicit", False))
        turn.shown = True
        if saved.get("private_speaker_read"):
            turn.private_speaker_read = True
            turn.answer = "本机人物原话没有写入通用问答历史。请在当前授权下重新核对。"
            return turn
        if turn.state == "forgotten":
            turn.answer = "这条回答的会议依据已删除或修订。"
            return turn
        if (
            saved.get("v31_turn")
            or saved.get("v31_fact_ids")
            or saved.get("v31_source_meeting_ids")
            or saved.get("v31_requires_cross_meeting_assist")
        ):
            if not self._verify_saved_v31_turn(
                db, principal, saved, current_recipient=current_recipient,
            ):
                turn.state = "forgotten"
                turn.answer = "这条回答引用的业务记忆或会议依据已变更、撤回或删除。"
                turn.citations = []
                turn.coverage = []
                turn.uncertainty = []
                turn.v31_structured = None
                turn.v31_fact_ids = []
                return turn
            turn.v31_turn = True
            turn.v31_fact_ids = list(saved.get("v31_fact_ids") or ())
            turn.v31_source_meeting_ids = list(saved.get("v31_source_meeting_ids") or ())
            turn.v31_issue_ids = list(saved.get("v31_issue_ids") or ())
            turn.v31_requires_cross_meeting_assist = bool(saved.get("v31_requires_cross_meeting_assist"))
            if isinstance(saved.get("v31_structured"), dict):
                turn.v31_structured = saved["v31_structured"]
        if receipt := saved.get("artifact_receipt"):
            selection = self._current_artifacts(
                db,
                principal,
                turn.question,
                saved["recipient"],
                readable_titles=readable_titles,
                current_recipient=current_recipient,
            )
            if not selection or self._artifact_receipt(selection) != receipt:
                turn.state, turn.answer = "forgotten", "这条回答引用的业务记忆或接收授权已变更。"
                return turn
            turn.artifact_selection, turn.artifact_ids = selection, saved["artifact_ids"]
            turn.recipient, turn.answer = saved["recipient"], self._artifact_answer(turn)
            return turn
        try:
            self.evidence.check(
                db, principal, saved["provenance"],
                check_metadata=False, checked=checked, segments=segments,
            )
            for ref in saved["provenance"]:
                if not ref.get("transcript_disputed"):
                    continue
                mid = ref["meeting_id"]
                if owned_meetings is not None and mid in owned_meetings:
                    meeting = owned_meetings[mid]
                    if isinstance(meeting, LiveError):
                        raise LiveError(meeting.args[0], meeting.status, **meeting.details)
                else:
                    try:
                        meeting = self._owned_meeting(db, principal, mid)
                        if owned_meetings is not None:
                            owned_meetings[mid] = meeting
                    except LiveError as exc:
                        if owned_meetings is not None:
                            owned_meetings[mid] = exc
                        raise
                authorization = saved["authorized_sources"].get(mid, {})
                recipient = saved["recipient"]
                if authorization.get("mode") == "meeting":
                    allowed = self._meeting_allowed(meeting, recipient) and self._permission(meeting) == authorization["version"]
                else:
                    pol_key = (mid, recipient)
                    if history_policies is not None and pol_key in history_policies:
                        version, granted, excluded = history_policies[pol_key]
                    else:
                        version, granted, excluded = self._history_policy(db, principal, mid, recipient)
                        if history_policies is not None:
                            history_policies[pol_key] = (version, granted, excluded)
                    allowed = granted and not excluded and version == authorization.get("version")
                require(allowed, "会议授权已变更", 409)
        except LiveError:
            turn.state = "forgotten"
            turn.answer = "这条回答的会议依据已删除或修订。"
            return turn
        turn.source = saved["source"]
        turn.topic, turn.answer, turn.uncertainty = saved["topic"], saved["answer"], saved["uncertainty"]
        turn.answer_literals = saved.get("answer_literals")
        turn.recipient = saved["recipient"]
        turn.citations, turn.coverage = saved["citations"], saved["coverage"]
        turn.authorized_sources = saved["authorized_sources"]
        turn.source_ids = list(turn.authorized_sources)
        turn.touched_meeting_ids = self._turn_meeting_ids_from_record(saved)
        turn.provenance = {self._source_key(ref): ref for ref in saved["provenance"]}
        return turn

    def _save_turn(self, db, principal, session, turn):
        if not session.durable:
            return
        saved = self._saved_session(db, principal, session.id)
        key = f"{session.id}:{turn.id}"
        if db.execute("SELECT 1 FROM records WHERE kind=? AND id=?", (TURN_KIND, key)).fetchone():
            return
        sequence = saved.get("sequence", 0) + 1
        self.store._put(db, TURN_KIND, key, {
            "turn_id": turn.id, "sequence": sequence, "status": turn.state,
            "question": "本机人物原话（未联网）" if turn.private_speaker_read else turn.question,
            **({"private_speaker_read": True} if turn.private_speaker_read else {}),
            "meeting_id": turn.scope, "scope_explicit": turn.scope_explicit,
            "source": turn.source, "topic": turn.topic,
            "answer": "" if turn.artifact_selection or turn.private_speaker_read or turn.turn_one_time_grants else turn.answer,
            **({"artifact_receipt": self._artifact_receipt(turn.artifact_selection),
                "artifact_ids": turn.artifact_ids} if turn.artifact_selection else {}),
            **({"v31_turn": True,
                "v31_purpose": turn.v31_purpose or turn.purpose,
                "v31_requires_cross_meeting_assist": bool(turn.v31_requires_cross_meeting_assist),
                "v31_source_meeting_ids": [] if turn.turn_one_time_grants else list(turn.v31_source_meeting_ids),
                "v31_issue_ids": [] if turn.turn_one_time_grants else list(turn.v31_issue_ids),
                **({"v31_doc_ref": dict(turn.v31_doc_ref)} if turn.v31_doc_ref and not turn.turn_one_time_grants else {}),
                **({"v31_structured": turn.v31_structured}
                   if isinstance(turn.v31_structured, dict)
                   and not turn.v31_structured.get("ephemeral_review_only")
                   and not turn.turn_one_time_grants
                   else {}),
                } if turn.v31_turn else {}),
            **({"v31_fact_ids": [] if turn.turn_one_time_grants else list(turn.v31_fact_ids)} if turn.v31_fact_ids else {}),
            **({"answer_literals": turn.answer_literals} if turn.answer_literals and not turn.private_speaker_read else {}),
            "citations": [] if turn.turn_one_time_grants else turn.citations,
            "coverage": turn.coverage, "uncertainty": turn.uncertainty,
            "recipient": turn.recipient, "provenance": [] if turn.turn_one_time_grants else list(turn.provenance.values()),
            "authorized_sources": {
                k: v for k, v in turn.authorized_sources.items() if v.get("mode") != "once"
            },
            "source_meeting_ids": [] if turn.private_speaker_read else self._turn_meeting_ids_from_obj(turn),
            "project": saved["project"],
        })
        title = "本机人物原话" if turn.private_speaker_read else turn.question[:60]
        saved.update(sequence=sequence, updated_at=time.time(), title=saved.get("title") or title)
        self.store._put(db, SESSION_KIND, session.id, saved)

    def clear_session(self, principal, mid, sid, *, any_scope=False):
        with self.lock:
            session = self.sessions.get(sid)
            if any_scope:
                with self.store.transaction() as db:
                    self._saved_session(db, principal, sid)
                    self._delete_saved_session(db, sid)
            if session and session.owner == principal["id"] and (
                    session.durable if any_scope else not session.durable and session.origin == mid):
                del self.sessions[sid]
        return {"cleared": True}

    @staticmethod
    def _delete_saved_session(db, sid):
        db.execute("PRAGMA secure_delete=ON")
        db.execute("DELETE FROM records WHERE kind=? AND id=?", (SESSION_KIND, sid))
        db.execute("DELETE FROM records WHERE kind=? AND id>? AND id<?",
                   (TURN_KIND, sid + ":", sid + ";"))

    @staticmethod
    def _other_turn_candidates(project, mid):
        # The sparse index also covers rows whose evidence disagrees with
        # their source cache. A text hit alone never authorizes a purge.
        sql = f"{WB_ASK_TURN_MULTI_OR_LEGACY_WHERE} AND json_extract(data,'$.project')=?"
        needle = safe_json_instr_needle(mid)
        if needle is None:
            return sql, (project,)
        return sql + JSON_IDENTIFIER_CANDIDATE, (project, needle)

    def _purge_source_turns_batch(self, db, mid, project, pairs):
        target_pairs = {(sid, rev) for sid, rev in pairs}
        if not target_pairs:
            return
        seg_needle = (
            safe_json_instr_needle(next(iter(target_pairs))[0])
            if len(target_pairs) == 1
            else None
        )
        evidence_filter = (
            " AND json_type(data,'$.provenance')='array'"
            " AND json_array_length(data,'$.provenance')>0"
        )
        seg_args = ()
        if seg_needle is not None:
            evidence_filter = JSON_IDENTIFIER_CANDIDATE + evidence_filter
            seg_args = (seg_needle,)
        lookups = (
            (f"{WB_ASK_TURN_SINGLE_MID_WHERE} AND json_extract(data,'$.project')=?"
             " AND json_extract(data,'$.source_meeting_ids[0]')=?", (project, mid)),
            self._other_turn_candidates(project, mid),
        )
        matched = []
        for predicate, params in lookups:
            sql = f"SELECT id, data FROM records WHERE {predicate}{evidence_filter}"
            for row_id, raw in db.execute(sql, (*params, *seg_args)):
                rec = json.loads(raw)
                prov = rec.get("provenance")
                if isinstance(prov, list) and any(
                    isinstance(ref, dict)
                    and ref.get("meeting_id") == mid
                    and (ref.get("segment_id"), ref.get("revision")) in target_pairs
                    for ref in prov
                ):
                    matched.append((row_id, rec))
        if not matched:
            return
        db.execute("PRAGMA secure_delete=ON")
        for row_id, rec in matched:
            preserved_mids = self._turn_meeting_ids_from_record(rec)
            if isinstance(mid, str) and mid and mid not in preserved_mids:
                preserved_mids.append(mid)
            rec.update(
                status="forgotten",
                source="",
                topic="",
                answer="",
                answer_literals=[],
                citations=[],
                coverage=[],
                uncertainty=[],
                provenance=[],
                authorized_sources={},
                recipient="",
                source_meeting_ids=preserved_mids,
            )
            rec.pop("artifact_receipt", None)
            rec.pop("artifact_ids", None)
            self.store._put(db, TURN_KIND, row_id, rec)

    def purge_segments(self, db, mid, project, revisions):
        # Caller holds LiveStore.transaction(); never acquire self.lock or mutate
        # self.sessions here (canonical lock order: self.lock -> store transaction).
        if not revisions:
            return
        pairs = list(revisions.items()) if isinstance(revisions, dict) else list(revisions)
        if pairs:
            self._purge_source_turns_batch(db, mid, project, pairs)

    def purge_segment(self, db, mid, project, segment_id, revision):
        # Caller holds LiveStore.transaction(); never acquire self.lock or mutate
        # self.sessions here (canonical lock order: self.lock -> store transaction).
        self._purge_source_turns_batch(db, mid, project, [(segment_id, revision)])

    def _settled_artifact_selection(self, db, project, rid, question):
        """Fetch and verify unified (issue, aspect, scope, effective_at) v10+v11 top-3 selection (V3.1 §07.4)."""
        selection = self.wb.business_memory.artifact_selection(db, project, rid, question)
        if not selection or not selection.get("cards"):
            return None
        settled_by_slot = {}
        ordered_slots = []
        for raw_card in selection["cards"]:
            text = raw_card.get("text") or ""
            scope = raw_card.get("scope") or ""
            if not text or len(text) > 400 or len(scope) > 120:
                continue
            slot = raw_card.get("settlement_key") or f"card:{raw_card['id']}"
            curated = bool(raw_card.get("curated"))
            gen = raw_card.get("generation") or "v10"
            clean_card = {
                "id": raw_card["id"],
                "version": raw_card["version"],
                "text": text,
                "scope": scope,
                "effective_on": raw_card["effective_on"],
            }
            if slot not in settled_by_slot:
                settled_by_slot[slot] = (curated, gen, clean_card)
                ordered_slots.append(slot)
                continue
            prev_curated, prev_gen, _ = settled_by_slot[slot]
            # Automatic v11 must never crush a user-curated (manual/corrected) v10 card.
            if curated and not prev_curated and gen == "v10":
                settled_by_slot[slot] = (curated, gen, clean_card)
        cards = [settled_by_slot[slot][2] for slot in ordered_slots][:3]
        return {"epoch": selection["epoch"], "cards": cards} if cards else None

    def _stored_artifact_selection(self, db, project, owner_id, question, rid, *, readable_titles=None):
        if not owner_id or not rid or not question:
            return None
        selection = self._settled_artifact_selection(db, project, rid, question)
        if not selection:
            return None
        principal = {"id": owner_id, "project_id": project, "role": "owner"}
        if self.evidence.needs_meeting_evidence(
            db, principal, question, readable_titles=readable_titles
        ):
            return None
        return selection

    def purge_meeting(self, db, mid, project):
        """Run inside the meeting deletion fence. In-flight readers must recheck it."""
        db.execute("PRAGMA secure_delete=ON")
        wipe_set = (
            "UPDATE records SET data=json_set(data,'$.status','forgotten','$.question','',"
            "'$.meeting_id',NULL,'$.source','','$.topic','','$.answer','',"
            "'$.answer_literals',json('[]'),'$.citations',json('[]'),"
            "'$.coverage',json('[]'),'$.uncertainty',json('[]'),"
            "'$.provenance',json('[]'),'$.authorized_sources',json('{}'),'$.recipient','',"
            "'$.source_meeting_ids',json('[]'),'$.artifact_receipt',NULL,'$.artifact_ids',json('[]'))"
        )
        # Wiping clears source_meeting_ids. Process multi/legacy rows first
        # so they cannot pick up a single-source row wiped in this transaction.
        predicate, params = self._other_turn_candidates(project, mid)
        affected_turn_rows = db.execute(
            f"""{wipe_set}
               WHERE {predicate}
                 AND (json_extract(data,'$.meeting_id')=?
                      OR json_extract(data,'$.source')=?
                      OR EXISTS(SELECT 1 FROM json_each(data,'$.provenance') AS ref
                                WHERE json_extract(ref.value,'$.meeting_id')=?)
                      OR EXISTS(SELECT 1 FROM json_each(data,'$.citations') AS ref
                                WHERE json_extract(ref.value,'$.meeting_id')=?)
                      OR EXISTS(SELECT 1 FROM json_each(data,'$.coverage') AS ref
                                WHERE json_extract(ref.value,'$.meeting_id')=?)
                      OR (json_type(data,'$.authorized_sources')='object'
                          AND EXISTS(SELECT 1 FROM json_each(data,'$.authorized_sources') AS auth
                                     WHERE auth.key=?))
                      OR (json_type(data,'$.source_meeting_ids')='array'
                          AND EXISTS(SELECT 1 FROM json_each(data,'$.source_meeting_ids') AS sm
                                     WHERE sm.value=?)))
               RETURNING id""",
            (*params, mid, mid, mid, mid, mid, mid, mid),
        ).fetchall()
        affected_turn_rows.extend(
            db.execute(
                f"""{wipe_set}
                   WHERE {WB_ASK_TURN_SINGLE_MID_WHERE}
                     AND json_extract(data,'$.project')=?
                     AND json_extract(data,'$.source_meeting_ids[0]')=?
                   RETURNING id""",
                (project, mid),
            ).fetchall()
        )
        affected_sids = {row[0].split(":", 1)[0] for row in affected_turn_rows}
        artifact_rows = db.execute(
            f"""SELECT id, data FROM records
               WHERE {WB_ASK_TURN_ACTIVE_ARTIFACT_WHERE}
                 AND json_extract(data,'$.project')=?""",
            (project,),
        ).fetchall()
        session_map = {}
        if artifact_rows:
            artifact_sids = list({row_id.split(":", 1)[0] for row_id, _ in artifact_rows})
            for i in range(0, len(artifact_sids), 400):
                chunk = artifact_sids[i:i + 400]
                placeholders = ",".join("?" for _ in chunk)
                for sid, raw_session in db.execute(
                    f"SELECT id, data FROM records WHERE kind=? AND id IN ({placeholders})",
                    (SESSION_KIND, *chunk),
                ):
                    session_map[sid] = raw_session
            session_owners = {
                sid: json.loads(raw_session).get("owner")
                for sid, raw_session in session_map.items()
            }
            readable_titles = self.evidence.readable_meeting_titles(db, project)
            for row_id, raw_turn in artifact_rows:
                rec = json.loads(raw_turn)
                sid = row_id.split(":", 1)[0]
                owner_id = session_owners.get(sid)
                selection = self._stored_artifact_selection(
                    db,
                    project,
                    owner_id,
                    rec.get("question", ""),
                    rec.get("recipient", ""),
                    readable_titles=readable_titles,
                )
                if not selection or self._artifact_receipt(selection) != rec.get("artifact_receipt"):
                    rec.update(
                        status="forgotten",
                        question="",
                        meeting_id=None,
                        source="",
                        topic="",
                        answer="",
                        answer_literals=[],
                        citations=[],
                        coverage=[],
                        uncertainty=[],
                        provenance=[],
                        authorized_sources={},
                        recipient="",
                        source_meeting_ids=[],
                    )
                    rec.pop("artifact_receipt", None)
                    rec.pop("artifact_ids", None)
                    self.store._put(db, TURN_KIND, row_id, rec)
                    affected_sids.add(sid)

        candidate_sessions = {}
        for sid, raw_session in db.execute(
            """SELECT id, data FROM records
               WHERE kind=? AND json_extract(data,'$.project')=?
                 AND (json_extract(data,'$.meeting_id')=?
                      OR json_extract(data,'$.meeting_binding.meeting_id')=?)""",
            (SESSION_KIND, project, mid, mid),
        ):
            candidate_sessions[sid] = raw_session
        missing_sids = [sid for sid in affected_sids if sid not in candidate_sessions]
        for i in range(0, len(missing_sids), 400):
            chunk = missing_sids[i:i + 400]
            placeholders = ",".join("?" for _ in chunk)
            for sid, raw_session in db.execute(
                f"SELECT id, data FROM records WHERE kind=? AND id IN ({placeholders})",
                (SESSION_KIND, *chunk),
            ):
                if json.loads(raw_session).get("project") == project:
                    candidate_sessions[sid] = raw_session

        for sid, raw_session in candidate_sessions.items():
            saved = json.loads(raw_session)
            bound_to_mid = (
                saved.get("meeting_id") == mid
                or (saved.get("meeting_binding") or {}).get("meeting_id") == mid
            )
            turn_rows = db.execute(
                """SELECT data FROM records WHERE kind=? AND id>? AND id<?
                   ORDER BY json_extract(data,'$.sequence') ASC""",
                (TURN_KIND, sid + ":", sid + ";"),
            ).fetchall()
            turns = [json.loads(r[0]) for r in turn_rows]
            surviving = [
                t for t in turns if t.get("status") != "forgotten" and t.get("question")
            ]
            if bound_to_mid and not surviving:
                self._delete_saved_session(db, sid)
                continue
            changed = False
            if bound_to_mid:
                saved["meeting_id"] = None
                saved["meeting_binding"] = None
                changed = True
            has_forgotten = any(t.get("status") == "forgotten" and not t.get("question") for t in turns)
            if bound_to_mid or has_forgotten:
                expected_title = (
                    "本机人物原话"
                    if surviving and surviving[0].get("private_speaker_read")
                    else (surviving[0]["question"][:60] if surviving else "问 Vera")
                )
                if saved.get("title") != expected_title:
                    saved["title"] = expected_title
                    changed = True
            if changed:
                self.store._put(db, SESSION_KIND, sid, saved)

    def forget_meeting(self, mid):
        with self.lock:
            has_artifact_turns = any(
                turn.artifact_selection is not None
                for session in self.sessions.values()
                for turn in session.turns.values()
            )
            stale_artifact_turns = set()
            if has_artifact_turns:
                with self.store.read_transaction() as db:
                    owner_projects = {}
                    project_titles = {}
                    for sid, session in self.sessions.items():
                        for turn_id, turn in session.turns.items():
                            if turn.artifact_selection is None:
                                continue
                            project = owner_projects.get(session.owner)
                            if project is None:
                                row = db.execute(
                                    "SELECT data FROM records WHERE kind='member' AND id=?",
                                    (session.owner,),
                                ).fetchone()
                                project = json.loads(row[0]).get("project_id", "") if row else ""
                                owner_projects[session.owner] = project
                            if project and project not in project_titles:
                                project_titles[project] = self.evidence.readable_meeting_titles(
                                    db, project
                                )
                            current_sel = (
                                self._stored_artifact_selection(
                                    db,
                                    project,
                                    session.owner,
                                    turn.question,
                                    turn.recipient,
                                    readable_titles=project_titles.get(project),
                                )
                                if project
                                else None
                            )
                            if current_sel != turn.artifact_selection:
                                stale_artifact_turns.add((sid, turn_id))
            for sid, session in list(self.sessions.items()):
                if session.origin == mid and not session.durable:
                    del self.sessions[sid]
                    continue
                bound_to_mid = (
                    session.origin == mid
                    or (session.meeting_binding or {}).get("meeting_id") == mid
                )
                for turn_id, turn in list(session.turns.items()):
                    if (
                        (sid, turn_id) in stale_artifact_turns
                        or turn.source == mid
                        or turn.scope == mid
                        or mid in turn.source_ids
                        or mid in turn.touched_meeting_ids
                        or mid in turn.authorized_sources
                        or any(candidate.get("meeting_id") == mid for candidate in turn.candidates)
                        or any(citation.get("meeting_id") == mid for citation in turn.citations)
                        or any(dep.get("meeting_id") == mid for dep in turn.dependencies)
                        or any(cov.get("meeting_id") == mid for cov in turn.coverage)
                        or any(ref["meeting_id"] == mid for ref in turn.provenance.values())
                    ):
                        session.turns[turn_id] = AskTurn("", id=turn_id, state="forgotten")
                if session.durable and bound_to_mid:
                    if not any(t.state != "forgotten" for t in session.turns.values()):
                        del self.sessions[sid]
                    else:
                        session.origin = None
                        session.meeting_binding = None

    def refresh_artifact_turns(self, project):
        """Invalidate in-memory finished-artifact and V3.1 structured turns whose settled basis changed."""
        with self.lock:
            has_tracked_turns = any(
                turn.artifact_selection is not None or bool(turn.v31_fact_ids) or turn.v31_structured is not None
                for session in self.sessions.values()
                for turn in session.turns.values()
            )
            if not has_tracked_turns:
                return
            stale = []
            with self.store.read_transaction() as db:
                readable_titles = self.evidence.readable_meeting_titles(db, project)
                for sid, session in self.sessions.items():
                    for turn_id, turn in session.turns.items():
                        if turn.artifact_selection is None and not turn.v31_fact_ids and turn.v31_structured is None:
                            continue
                        row = db.execute(
                            "SELECT data FROM records WHERE kind='member' AND id=?",
                            (session.owner,),
                        ).fetchone()
                        owner_proj = json.loads(row[0]).get("project_id", "") if row else ""
                        if owner_proj != project:
                            continue
                        if turn.v31_fact_ids or turn.v31_structured is not None:
                            stale.append((sid, turn_id))
                            continue
                        current_sel = self._stored_artifact_selection(
                            db, project, session.owner, turn.question, turn.recipient,
                            readable_titles=readable_titles,
                        )
                        if current_sel != turn.artifact_selection:
                            stale.append((sid, turn_id))
            for sid, turn_id in stale:
                if sid in self.sessions and turn_id in self.sessions[sid].turns:
                    self.sessions[sid].turns[turn_id] = AskTurn("", id=turn_id, state="forgotten")

    def _check_session(self, session):
        require(self.sessions.get(session.id) is session, "本场问答已清空", 409, code="ask_session_closed")

    @staticmethod
    def _grant_key(principal, mid):
        return principal["id"] + ":" + mid

    def _history_policy(self, db, principal, mid, recipient_id, *, meeting=None, default=None, grant=_UNSET):
        if grant is _UNSET:
            row = db.execute("SELECT data FROM records WHERE kind=? AND id=?",
                             (GRANT_KIND, self._grant_key(principal, mid))).fetchone()
            value = json.loads(row[0]) if row else {}
        else:
            value = grant or {}
        if default is None:
            default = self._history_default(db, principal)
        meeting = meeting or self.evidence.history_meeting(db, principal, mid)
        default_applies = (default.get("recipient_id") == recipient_id and default.get("allowed") and
                           meeting["state"] == "ended")
        allowed = (value.get("recipient_id") == recipient_id if value.get("allowed") else
                   bool(default_applies and not value))
        version = str(value.get("version", "")) + ":" + str(default.get("version", ""))
        # A grant can predate the switch from an empty example to built-in playback or local-only fence.
        excluded = (
            meeting.get("mode") == "demo"
            or bool(value.get("excluded"))
            or self.wb._is_meeting_local_only_active(meeting)
            or self.wb._has_unapproved_local_only_segments(meeting)
        )
        return version, bool(allowed and not excluded), excluded

    def _grant(self, db, principal, mid, recipient_id):
        return self._history_policy(db, principal, mid, recipient_id)[:2]

    @staticmethod
    def _history_default(db, principal):
        row = db.execute("SELECT data FROM records WHERE kind=? AND id=?",
                         (DEFAULT_GRANT_KIND, principal["id"])).fetchone()
        return json.loads(row[0]) if row else {}

    def set_history_default(self, db, principal, recipient_id, allowed):
        self.store._acl(db, principal, principal["project_id"], {"owner"})
        previous = self._history_default(db, principal)
        if previous.get("recipient_id") != recipient_id or previous.get("allowed") != allowed:
            self.store._put(db, DEFAULT_GRANT_KIND, principal["id"], {
                "recipient_id": recipient_id, "allowed": allowed, "version": uuid4().hex})

    def history_settings(self, principal):
        with self.settings.lock:
            recipient = self.current_recipient()
            with self.store.read_transaction() as db:
                project = principal["project_id"]
                self.store._acl(db, principal, project, {"owner"})
                default = self._history_default(db, principal)
                prefix = principal["id"] + ":"
                stop = principal["id"] + ";"
                grants = {
                    row_id[len(prefix):]: json.loads(raw)
                    for row_id, raw in db.execute(
                        "SELECT id, data FROM records WHERE kind=? AND id>=? AND id<?",
                        (GRANT_KIND, prefix, stop),
                    )
                }
                meetings = []
                use_meeting = self.evidence.archive is None
                if use_meeting:
                    rows = db.execute(
                        """SELECT id,
                                  json_extract(data,'$.title'),
                                  json_extract(data,'$.created_at'),
                                  json_extract(data,'$.state'),
                                  json_extract(data,'$.mode'),
                                  json_extract(data,'$.local_only'),
                                  json_extract(data,'$.local_only_mode'),
                                  json_extract(data,'$.permissions')
                           FROM records
                           WHERE kind='wb_meeting'
                             AND json_extract(data,'$.project_id')=?
                             AND json_extract(data,'$.state') IN ('active','ended')
                             AND COALESCE(json_extract(data,'$.mode'),'')!='demo'""",
                        (project,),
                    )
                    for mid, title, created_at, state, mode, raw_lo, raw_lom, raw_perms in rows:
                        lo_val = json.loads(raw_lo) if isinstance(raw_lo, str) and raw_lo[:1] in {"{", "["} else bool(raw_lo) if raw_lo is not None else None
                        perms_val = json.loads(raw_perms) if isinstance(raw_perms, str) and raw_perms[:1] == "{" else None
                        _, allowed, excluded = self._history_policy(
                            db, principal, mid, recipient["recipient_id"],
                            meeting={
                                "id": mid,
                                "state": state,
                                "mode": mode,
                                "local_only": lo_val,
                                "local_only_mode": bool(raw_lom),
                                "permissions": perms_val,
                            },
                            default=default,
                            grant=grants.get(mid),
                        )
                        meetings.append({"meeting_id": mid, "title": title, "created_at": created_at,
                                         "allowed": allowed, "excluded": excluded})
                else:
                    for m in self.store._all(db, "wb_meeting"):
                        if m["project_id"] != project or m["state"] not in {"active", "ended"} or m.get("mode") == "demo":
                            continue
                        _, allowed, excluded = self._history_policy(
                            db, principal, m["id"], recipient["recipient_id"],
                            meeting=None,
                            default=default,
                            grant=grants.get(m["id"]),
                        )
                        meetings.append({"meeting_id": m["id"], "title": m["title"], "created_at": m["created_at"],
                                         "allowed": allowed, "excluded": excluded})
                return {"recipient": recipient, "default_allowed": bool(default.get("allowed") and
                        default.get("recipient_id") == recipient["recipient_id"]),
                        "meetings": sorted(meetings, key=lambda m: m["created_at"], reverse=True)}

    def set_history_grant(self, principal, mid, value):
        with self.settings.lock, self.store.transaction() as db:
            meeting = self.evidence.history_meeting(db, principal, mid)
            self.store._acl(db, principal, meeting["project_id"], {"owner"})
            require(not value.allowed or meeting.get("mode") != "demo", "内置演示不参与历史问答", 409)
            recipient_id = self._recipient(db)["recipient_id"]
            require(value.recipient_id == recipient_id, "模型接收方已变更，请重新打开记忆设置", 409)
            if value.allowed:
                model = self.settings.current.model
                require(model.enabled and model.configured, "请先启用文字模型", 409)
            self.store._put(db, GRANT_KIND, self._grant_key(principal, mid), {
                "meeting_id": mid, "recipient_id": recipient_id, "allowed": value.allowed and not value.excluded,
                "excluded": value.excluded, "version": uuid4().hex})
            return {"allowed": value.allowed and not value.excluded}

    def model_catalog(self, principal):
        with self.store.read_transaction() as db:
            self.store._acl(db, principal, principal["project_id"], {"owner"})
        return ask_model_profiles.catalog(self.settings, self.recipient_key)

    def _selected_config(self, turn):
        try:
            return ask_model_profiles.select(self.settings, self.recipient_key, *turn.model_choice)
        except ValueError as error:
            raise LiveError(str(error), 409, code="ask_model_changed") from None

    def _response(self, turn, include_answer=False):
        value = {"turn_id": turn.id, "status": turn.state}
        if turn.private_speaker_read:
            value["private_speaker_read"] = True
        if turn.source:
            value["source_meeting_id"] = turn.source
        if turn.state == "choose":
            value["candidates"] = turn.candidates
        elif turn.state in {"local", "forgotten"} or (turn.state == "answered" and include_answer):
            value.update(answer=turn.answer, uncertainty=turn.uncertainty, citations=turn.citations,
                         coverage=turn.coverage, meeting_id=turn.scope, scope_explicit=turn.scope_explicit)
            if turn.artifact_selection is not None:
                value["memory_basis"] = [turn.artifact_selection["cards"][i - 1] for i in turn.artifact_ids]
            if turn.v31_structured is not None:
                value.update(turn.v31_structured)
            if turn.answer_literals:
                value["answer_literals"] = turn.answer_literals
        elif turn.state == "approve" and turn.v31_structured is not None:
            value.update(turn.v31_structured)
        return value

    def _local(self, principal, session, turn, answer):
        with self.lock, self.store.transaction() as db:
            self._check_active(db, principal, session, turn)
            turn.state, turn.answer = "local", answer
            self._save_turn(db, principal, session, turn)
            return self._response(turn)

    def _start(self, session, value):
        require(all(turn.state != "working" for turn in session.turns.values()), "本场已有问题正在回答", 409)
        # A new question supersedes unfinished local choices or approval previews.
        recent = next(reversed(session.turns.values()), None)
        if recent and (recent.state in {"choose", "approve"} or
                       session.durable and recent.state == "answered" and not recent.shown):
            session.turns[recent.id] = AskTurn("", id=recent.id, state="cancelled")
        scope_explicit = "scope_meeting_id" in value.model_fields_set
        scope = value.scope_meeting_id if scope_explicit else session.origin
        turn = AskTurn(
            value.question.strip(),
            scope=scope,
            scope_explicit=scope_explicit,
            replay=self.replay,
            scope_initiatives=list(value.scope_initiatives) if value.scope_initiatives is not None else None,
        )
        turn.model_choice = (value.model_profile_id, value.model_profile_version, value.reasoning_effort)
        session.turns[turn.id] = turn
        if len(session.turns) > MAX_TURNS:
            del session.turns[next(iter(session.turns))]
        return turn, recent if recent and recent.shown and not recent.private_speaker_read else None

    def _speaker_project_enabled(self,principal):
        if not getattr(self.wb,"speaker_confirmed_evidence",None):
            return False
        with self.store.read_transaction() as db:
            self.store._acl(db,principal,principal["project_id"],{"owner"})
            project=self.store._get(db,"project",principal["project_id"])
            return bool(project and project.get("data_scope")=="synthetic")

    def _private_speaker_response(self,principal,session,turn,intent,*,read_allowed):
        with self.lock,self.store.transaction() as db:
            self._check_active(db,principal,session,turn)
            service = self.wb.speaker_confirmed_evidence
            # This path never opens a provider or generic historical search.
            answer,literals=local_speaker_answer(db,service,principal,
                turn.scope or (None if turn.scope_explicit else session.origin),intent,read_allowed=read_allowed)
            turn.private_speaker_read = True
            turn.state,turn.answer,turn.answer_literals="local",answer,literals
            turn.source=turn.topic=turn.recipient=""
            turn.citations,turn.coverage,turn.dependencies,turn.context,turn.source_ids,turn.touched_meeting_ids=[],[],[],[],[],[]
            turn.authorized_sources,turn.provenance={},{}
            turn.pending_sources.clear()
            self._save_turn(db,principal,session,turn)
            response = self._response(turn)
            response["private_speaker_read"] = True
            view_service = getattr(self.wb, "speaker_view_status", None)
            if view_service and read_allowed:
                try:
                    response["speaker_view_stamp"] = view_service.stamp(db, principal)
                except LiveError:
                    pass
            if read_allowed and "speaker_view_stamp" not in response:
                # Could not establish continued scope: never release private text without its view fence.
                response.update(answer="本机人物信息的可见范围已变化，请重新核对。", answer_literals=[])
            # A previous local read must not become generic context, or later
            # restore an old name/quote after revocation.
            turn.answer,turn.answer_literals="",None
            turn.question="本机人物原话（未联网）"
            return response

    def ask(self, principal, mid, value, *, any_scope=False, speaker_read_allowed=False):
        speaker_intent = None
        with self.settings.lock, self.lock:
            session = self._session(principal, mid, value.session_id, any_scope=any_scope)
            if not any_scope:
                require("scope_meeting_id" not in value.model_fields_set and not value.use_available,
                        "请从全局问答调整查找范围", 400)
            eff_display_shared = bool(value.display_shared)
            if not eff_display_shared:
                check_mid = mid or (value.scope_meeting_id if "scope_meeting_id" in value.model_fields_set else session.origin)
                if check_mid:
                    with self.store.read_transaction() as db:
                        row = db.execute(
                            "SELECT json_extract(data,'$.display_shared') FROM records WHERE kind='wb_meeting' AND id=?",
                            (check_mid,),
                        ).fetchone()
                        eff_display_shared = bool(row and row[0])
            if eff_display_shared:
                if value.question is not None:
                    require(
                        any_scope or not any((value.model_profile_id, value.model_profile_version, value.reasoning_effort)),
                        "请从 Vera 会话选择模型",
                        400,
                    )
                    turn, _ = self._start(session, value)
                else:
                    turn = session.turns.get(value.turn_id)
                    require(turn, "这条问答已过期，请重新提问", 409)
                    if value.cancel:
                        require(turn.state in {"choose", "approve"}, "本轮已处理", 409)
                        session.turns[turn.id] = AskTurn("", id=turn.id, state="cancelled")
                        return {"turn_id": turn.id, "status": "cancelled"}
                with self.store.transaction() as db:
                    self._check_active(db, principal, session, turn)
                    turn.state = "local"
                    turn.answer = "共享展示中，私人跨会对话已隐藏。"
                    turn.citations = []
                    turn.coverage = []
                    turn.uncertainty = []
                    turn.provenance = {}
                    turn.artifact_selection = None
                    turn.artifact_ids = []
                    turn.v31_structured = {"ask_kind": "display_shared_redacted", "display_shared": True}
                    return self._response(turn)
            if value.question is not None:
                require(any_scope or not any((value.model_profile_id, value.model_profile_version, value.reasoning_effort)),
                        "请从 Vera 会话选择模型", 400)
                if self._speaker_project_enabled(principal):
                    recent = next(reversed(session.turns.values()), None)
                    # A parser miss cannot establish that free text is safe
                    # to send. Avoid name dictionaries and silently changing
                    # the processing purpose under an old model approval.
                    speaker_intent = (parse_person_ask(value.question,previous_private=bool(recent and recent.private_speaker_read))
                                      or PersonAsk(needs_selector=True))
                if any_scope and speaker_intent is None:
                    probe = AskTurn(value.question, model_choice=(value.model_profile_id, value.model_profile_version,
                                                                 value.reasoning_effort))
                    probe.model_config = self._selected_config(probe)
                turn, previous = self._start(session, value)
                if any_scope and speaker_intent is None:
                    turn.model_config = probe.model_config
            else:
                turn = session.turns.get(value.turn_id)
                require(turn, "这条问答已过期，请重新提问", 409)
                require(turn.state not in {"cancelled", "forgotten"}, "这条问答已失效，请重新提问", 409)
                if value.cancel:
                    require(turn.state in {"choose", "approve"}, "本轮已处理", 409)
                    session.turns[turn.id] = AskTurn("", id=turn.id, state="cancelled")
                    return {"turn_id": turn.id, "status": "cancelled"}
                if value.display:
                    previous = None
                elif value.grant_meeting_id:
                    # R4-B1: Single-turn scoped one-time grant bound strictly to (turn.id, meeting_id, purpose)
                    req_purpose = value.grant_purpose or turn.purpose or "ask"
                    require(
                        req_purpose == (turn.purpose or "ask"),
                        "单次授权用途与本条提问不匹配，禁止跨用途复用",
                        409,
                    )
                    turn.turn_one_time_grants.append({
                        "turn_id": turn.id,
                        "meeting_id": value.grant_meeting_id,
                        "purpose": req_purpose,
                    })
                    turn.state = "working"
                    previous = None
                elif value.scope_initiatives is not None:
                    turn.scope_initiatives = list(value.scope_initiatives)
                    turn.state = "working"
                    previous = None
                elif value.meeting_id:
                    require(turn.state == "choose" and any(m["meeting_id"] == value.meeting_id for m in turn.candidates),
                            "请从当前问答列出的会议中选择", 409)
                    turn.source = value.meeting_id
                    turn.candidates.clear()
                    turn.state = "working"
                    previous = None
                else:
                    require(turn.state == "approve" and time.monotonic() < turn.expires and
                            (value.use_available or turn.approval_id == value.approval_id),
                            "本次授权确认已使用或过期，请重新提问", 409)
                    if turn.v31_structured is not None and not turn.citations:
                        if not value.use_available:
                            for mid_p in list(turn.pending_sources):
                                turn.turn_one_time_grants.append({
                                    "turn_id": turn.id,
                                    "meeting_id": mid_p,
                                    "purpose": turn.purpose or "ask",
                                })
                        turn.pending_sources.clear()
                        turn.state = "working"
                        turn.approval_id = ""
                        previous = None
                    else:
                        if session.durable:
                            if value.use_available:
                                turn.citations = [ref for ref in turn.citations
                                                  if ref["meeting_id"] not in turn.pending_sources]
                                turn.source_ids = [mid for mid in turn.source_ids if mid not in turn.pending_sources]
                            else:
                                for mid in turn.pending_sources:
                                    turn.authorized_sources[mid]["mode"] = "once"
                            turn.authorized_sources = {mid: turn.authorized_sources[mid] for mid in turn.source_ids}
                            turn.source = turn.source_ids[0] if len(turn.source_ids) == 1 else ""
                            turn.pending_sources.clear()
                        turn.state = "working"
                        turn.approval_id = ""
                        previous = None
        if value.display:
            return self._display(principal, session, turn)
        anchors = [ref.model_dump() for ref in value.source_refs]
        try:
            # Older in-memory choose/approve continuations also re-enter this
            # guard before they can dispatch a model or generic retrieval.
            if speaker_intent is None and value.question is None and self._speaker_project_enabled(principal):
                speaker_intent = parse_person_ask(turn.question) or PersonAsk(needs_selector=True)
            if speaker_intent is not None:
                return self._private_speaker_response(principal,session,turn,speaker_intent,
                                                      read_allowed=speaker_read_allowed)
            if not turn.replay:
                had_one_time_grants = bool(turn.turn_one_time_grants)
                try:
                    v31_resp = self._try_v31_structured_ask(
                        principal, session, turn, anchors,
                        display_shared=bool(value.display_shared),
                        use_available=bool(value.use_available),
                    )
                finally:
                    if had_one_time_grants:
                        with self.lock:
                            turn.turn_one_time_grants.clear()
                if v31_resp is not None:
                    return v31_resp
            if value.approval_id or value.use_available:
                if not turn.citations:
                    return self._local(principal, session, turn, "没有已授权的会议可用于回答本轮问题。")
                return self._complete(
                    principal, session, turn,
                    topic=turn.recall_topic, aliases=turn.recall_aliases,
                    anchors=turn.user_anchors, memory_anchors=turn.memory_anchors,
                )
            if session.durable:
                if value.meeting_id:
                    return self._prepare_global(principal, session, turn, [turn.source])
                if not turn.scope and not session.origin and not anchors and not turn.replay:
                    result = self._from_artifacts(principal, session, turn)
                    if result is not None:
                        return result
                if previous and previous.artifact_selection is not None:
                    previous = None
                return self._scope_global(principal, session, turn, previous, anchors)
            if value.meeting_id:
                return self._prepare(principal, session, turn, topic=turn.topic)
            return self._scope(principal, session, turn, previous, anchors)
        except LiveError as error:
            code = error.details.get("code")
            if (turn.replay and code in {"ask_recall_changed", "ask_replay_archive_changed", "source_revision_stale"}
                    and not turn.provenance and not turn.replay_reprepared):
                # At most one fresh preparation, dropping any invalid hint.
                # Once any payload has been handed off, the result must fail.
                with self.lock:
                    fresh = AskTurn(turn.question, id=turn.id, scope=turn.scope, scope_explicit=turn.scope_explicit,
                                    model_choice=turn.model_choice, model_config=turn.model_config,
                                    replay=turn.replay, replay_reprepared=True,
                                    replay_hints_disabled=code == "ask_recall_changed")
                    session.turns[turn.id] = fresh
                try:
                    return self._scope_global(principal, session, fresh, previous, anchors)
                except Exception:
                    with self.lock:
                        if fresh.state == "working":
                            fresh.state = "failed"
                    raise
            with self.lock:
                if turn.state == "working":
                    turn.state = "failed"
            raise
        except Exception:
            with self.lock:
                if turn.state == "working":
                    turn.state = "failed"
            raise

    def _scope(self, principal, session, turn, previous, anchors):
        with self.store.transaction() as db:
            origin = self._owned_meeting(db, principal, session.origin)
            aliases = self.wb.memory_preferences.aliases(db, origin["project_id"])
        direct_history = self.evidence.history_requested(principal, session.origin, turn.question)
        followup = previous and is_followup(turn.question)
        history_followup = direct_history and re.fullmatch(
            r"(?:那(?:么)?[，, ]*)?(?:上(?:一)?次|上一场)(?:是)?(?:怎么(?:定的|决定的|做的)|定了什么)[？?。]?",
            turn.question)
        topic = (previous.topic or previous.question) if previous and (followup or history_followup) else ""
        turn.topic = topic
        if direct_history:
            candidates = self.evidence.candidates(principal, session.origin, turn.question, topic=topic, aliases=aliases)
            if not candidates:
                return self._local(principal, session, turn, "往期会议中暂未找到对应记录。可以补充会议名称、日期或议题。")
            if len(candidates) > 1:
                with self.lock:
                    self._check_session(session)
                    turn.state, turn.candidates = "choose", candidates
                    return self._response(turn)
            turn.source = candidates[0]["meeting_id"]
        elif followup and previous.source != session.origin:
            with self.store.transaction() as db:
                self._owned_meeting(db, principal, previous.source)
            turn.source = previous.source
        else:
            turn.source = session.origin
        return self._prepare(principal, session, turn, topic=topic, anchors=anchors,
                             previous=previous if followup and not direct_history else None)

    @staticmethod
    def _artifact_receipt(selection):
        return {"epoch": selection["epoch"], "cards": [[card["id"], card["version"]] for card in selection["cards"]]}

    @staticmethod
    def _artifact_answer(turn):
        cards = [turn.artifact_selection["cards"][i - 1] for i in turn.artifact_ids]
        lines = [(c["scope"] + "：" if c["scope"] else "") + c["text"] for c in cards]
        return "\n".join(lines) if lines else "现有业务记忆不能直接回答这个问题。没有发送历史会议原文。"

    def _current_artifacts(self, db, principal, question, rid, *, readable_titles=None, current_recipient=_UNSET):
        current = self._recipient(db, allow_write=False) if current_recipient is _UNSET else current_recipient
        if not current or current["recipient_id"] != rid:
            return None
        selection = self._settled_artifact_selection(db, principal["project_id"], rid, question)
        if selection and not self.evidence.needs_meeting_evidence(
            db, principal, question, readable_titles=readable_titles
        ):
            return selection
        return None

    def _from_artifacts(self, principal, session, turn):
        # Explicit evidence, meeting-bound conversations and alternative receivers
        # stay on their separate authorization path. Archive intent is also checked
        # on each use of the selection, including immediately before dispatch.
        with self.settings.lock, self.lock, self.store.transaction() as db:
            self._check_active(db, principal, session, turn)
            active = self.settings.current.model
            if not self._same_recipient(turn.model_config, active):
                return None
            rid = self._recipient(db)["recipient_id"]
            selection = self._current_artifacts(db, principal, turn.question, rid)
            if not selection:
                return None
            self._check_model_config(turn)
            turn.recipient, turn.artifact_selection = rid, selection
            runtime_model = self._model()
            if runtime_model.config != turn.model_config:
                model, close_model = self._build_temporary_model(runtime_model.budget, turn.model_config)
            else:
                model, close_model = runtime_model, None
        try:
            def check():
                with self.settings.lock, self.lock, self.store.transaction() as db:
                    self._check(db, principal, session, turn)
            # No internal card IDs, titles, support excerpts, transcripts or earlier turns leave here.
            content = {"question": turn.question, "cards": [
                {"id": i, "rule": card["text"], "scope": card["scope"], "effective_on": card["effective_on"]}
                for i, card in enumerate(selection["cards"], 1)]}
            reply = model.ask_from_artifacts(content, request_id=turn.id, before_request=check, before_dispatch=check)
        except OutcomeUnknown:
            raise LiveError("模型请求结果未知，可以手动重新提问。", 502) from None
        except ModelRequestError as exc:
            raise LiveError(exc.public_message(), 502) from None
        except (OutputValidationError, ValueError, RuntimeError, ModelHTTPError):
            raise LiveError("模型未返回有效的成品记忆依据，请手动重新提问。", 502) from None
        finally:
            if callable(close_model):
                close_model()
            elif close_model:
                model.close()
        with self.settings.lock, self.lock, self.store.transaction() as db:
            self._check(db, principal, session, turn)
            if not reply.card_ids:
                # A valid empty selection is "not answered", not a refusal of
                # authorized meeting retrieval. The original history path still
                # checks/asks for its own per-source permission. Invalid output,
                # changed authorization and uncertain delivery do not fall back.
                turn.artifact_selection = None
                return None
            turn.artifact_ids = reply.card_ids
            turn.answer, turn.state = self._artifact_answer(turn), "answered"
            return self._response(turn)

    def _scope_global(self, principal, session, turn, previous, anchors):
        project = principal["project_id"]
        with self.settings.lock, self.store.transaction() as db:
            self.store._acl(db, principal, project, {"owner"})
            selected = self._owned_meeting(db, principal, turn.scope) if turn.scope else None
            aliases, memory_anchors = self._recall(db, principal, session, turn) if not turn.replay else ((), {})
            if previous and (previous.state != "answered" and not any(
                             ref.get("transcript_disputed") for ref in previous.provenance.values())
                             or previous.scope != turn.scope
                             or previous.scope_explicit != turn.scope_explicit):
                previous = None
            if previous:
                try:
                    self.evidence.check(db, principal, previous.provenance.values(), check_metadata=False)
                    self._check_replay_hints(db, principal, session, previous)
                except LiveError:
                    previous = None
        followup = previous is not None and is_followup(turn.question)
        history_followup = previous is not None and re.fullmatch(
            r"(?:那(?:么)?[，, ]*)?(?:上(?:一)?次|上一场)(?:是)?(?:怎么(?:定的|决定的|做的)|定了什么)[？?。]?",
            turn.question)
        inherited_topic_mids = []
        if followup or history_followup:
            turn.topic = previous.topic or previous.question
            inherited_topic_mids = self._turn_meeting_ids_from_obj(previous)
            self._add_touched_meetings(turn, inherited_topic_mids)
        if followup and turn.replay and previous.replay_hints:
            with self.settings.lock, self.store.transaction() as db:
                self._recall_aliases(db, principal, session, turn)
                followup = all(turn.replay_hints.get(pair) == binding
                               for pair, binding in previous.replay_hints.items())
            if not followup:
                previous = None
                turn.topic = ""
                if inherited_topic_mids:
                    drop = set(inherited_topic_mids)
                    turn.touched_meeting_ids = [mid for mid in turn.touched_meeting_ids if mid not in drop]
                turn.replay_aliases = None
                turn.replay_anchors = None
                turn.replay_hints = {}
        if followup and previous.state == "local" and previous.source_ids:
            self._add_touched_meetings(turn, previous.source_ids)
            if disputed := self._disputed_answer(principal, session, turn, previous.source_ids):
                return disputed
            return self._local(principal, session, turn, "这段依据已更新，请带上议题重新提问。")
        compare = self.evidence.compares_meetings(principal, turn.question)
        history = selected is not None and self.evidence.history_requested(principal, turn.scope, turn.question)
        if turn.scope_explicit and selected and (compare or history):
            return self._local(principal, session, turn, "当前范围只包含已选会议。请切换到「全部会议」再查询其他会议。")
        require(not anchors or (selected and not compare and not history), "请先选择引文所在的会议", 400)
        if selected is None and self.evidence.needs_scope(turn.question):
            return self._local(principal, session, turn, "请先选择这次想查找的会议，再提交问题。")
        if anchors:
            return self._prepare_global(principal, session, turn, [turn.scope], anchors=anchors)
        if turn.replay:
            with self.settings.lock, self.store.transaction() as db:
                aliases, memory_anchors = self._recall(db, principal, session, turn)
        if compare or (selected is None and not followup):
            matches, choose = self.evidence.global_candidates(
                principal, turn.question, origin=selected, topic=turn.topic, aliases=aliases,
                memory_anchors=memory_anchors)
        elif history:
            matches = self.evidence.candidates(principal, turn.scope, turn.question, topic=turn.topic, aliases=aliases,
                                               memory_anchors=memory_anchors)
            choose = len(matches) > 1
        elif followup and previous.source_ids:
            ids = previous.source_ids
            return self._prepare_global(principal, session, turn, ids, anchors=anchors, previous=previous)
        elif selected:
            return self._prepare_global(principal, session, turn, [turn.scope], anchors=anchors)
        else:
            matches, choose = self.evidence.global_candidates(
                principal, turn.question, topic=turn.topic, aliases=aliases, memory_anchors=memory_anchors)
        if not matches:
            return self._local(principal, session, turn, "暂未找到对应的会议记录。可以补充会议名称、日期或议题。")
        if choose:
            with self.lock, self.store.transaction() as db:
                self._check_active(db, principal, session, turn)
                visible = [entry for entry in matches if self._available_meeting(db, principal, entry["meeting_id"])]
                require(visible, "候选会议已不可用，请重新提问", 409)
                turn.state, turn.candidates = "choose", visible
                return self._response(turn)
        return self._prepare_global(principal, session, turn, [match["meeting_id"] for match in matches],
                                    previous=previous if followup else None)

    def _available_meeting(self, db, principal, mid):
        try:
            return self._owned_meeting(db, principal, mid)
        except LiveError as error:
            if error.status not in {404, 409}:
                raise
            return None

    @staticmethod
    def _coverage(citations):
        meetings = {}
        for ref in citations:
            meetings.setdefault(ref["meeting_id"], {key: ref[key] for key in ("meeting_id", "title", "created_at", "date")})
        return list(meetings.values())

    def _disputed_answer(self, principal, session, turn, source_ids, citations=(), *, comparing=False):
        """A transcription disagreement is resolved locally before any dispatch."""
        with self.settings.lock, self.lock, self.store.transaction() as db:
            self._check_active(db, principal, session, turn)
            recipient = self._recipient(db, turn.model_config)["recipient_id"]
            for mid in source_ids:
                meeting = self._available_meeting(db, principal, mid)
                if not meeting:
                    continue
                version, allowed, excluded = self._history_policy(db, principal, mid, recipient)
                turn.recipient = recipient
                own_scope = (self._meeting_binding_matches(session, turn, meeting) if session.durable
                             else session.origin == mid and self._meeting_allowed(meeting, recipient))
                if not own_scope and (excluded or not allowed):
                    continue
                dispute = self.evidence.disputed(db, meeting, turn.question, turn.topic)
                if dispute:
                    strength, ref = dispute
                    if any(
                        (candidate["meeting_id"] == mid or not turn.scope and not comparing
                         and self._history_policy(db, principal, candidate["meeting_id"], recipient)[1:3] == (True, False))
                        and self.evidence.dispute_relevance(candidate["text"], turn.question, turn.topic) > strength
                        for candidate in citations
                    ):
                        continue
                    turn.state = "local"
                    turn.shown = True
                    turn.answer = "目前无法确认。这段录音的转写有分歧，可以打开出处核对原音。"
                    turn.citations = [{**ref, "text": "", "transcript_disputed": True}]
                    turn.source = mid
                    turn.source_ids = [mid]
                    turn.recipient = recipient
                    turn.authorized_sources = {mid: {"mode": "meeting" if own_scope else "grant",
                                                     "version": self._permission(meeting) if own_scope else version}}
                    # Keep the source version, not disputed words, in the saved answer.
                    turn.provenance = {self._source_key(ref): {**ref, "transcript_disputed": True}}
                    self._save_turn(db, principal, session, turn)
                    return self._response(turn)
            return None

    def _prepare_global(self, principal, session, turn, source_ids, *, anchors=(), previous=None):
        self._add_touched_meetings(turn, source_ids)
        with self.settings.lock, self.store.transaction() as db:
            self.store._acl(db, principal, principal["project_id"], {"owner"})
            aliases, memory_anchors = self._recall(db, principal, session, turn)
            if len(source_ids) == 1 and not turn.replay and not memory_anchors.get(source_ids[0]):
                target_mid = source_ids[0]
                target_meeting = self._available_meeting(db, principal, target_mid)
                if target_meeting and _is_single_meeting_overview(
                        turn.question, target_meeting["title"], turn.topic, aliases):
                    def overview_allowed(mid):
                        meeting = self._available_meeting(db, principal, mid)
                        return bool(meeting and (self._meeting_binding_matches(session, turn, meeting) or
                                                self._grant(db, principal, mid, turn.recipient)[1]))
                    overview_anchors = self.wb.business_memory.ask_meeting_overview_anchors(
                        db, principal["project_id"], turn.recipient, target_mid, overview_allowed)
                    if overview_anchors:
                        memory_anchors = {**memory_anchors, target_mid: overview_anchors}
        citations = [
            ref for mid in source_ids
            for ref in self.evidence.select(principal, mid, turn.question, topic=turn.topic, aliases=aliases,
                                            anchor=anchors if mid == turn.scope else (),
                                            memory_anchor=memory_anchors.get(mid, ()),
                                            minimize=len(source_ids) > 1)
        ]
        comparing = len(source_ids) > 1 and self.evidence.compares_meetings(principal, turn.question)
        if disputed := self._disputed_answer(principal, session, turn, source_ids, citations, comparing=comparing):
            return disputed
        if not citations:
            turn.source_ids = list(dict.fromkeys(mid for mid in source_ids if isinstance(mid, str) and mid))
            return self._local(principal, session, turn, "这场会议的定稿转写里暂时找不到足够依据。可以补充议题后再问。")
        with self.settings.lock, self.lock, self.store.transaction() as db:
            self._check_active(db, principal, session, turn)
            self._check_model_config(turn)
            self.evidence.check(db, principal, citations)
            recipient = self._recipient(db, turn.model_config)
            turn.recipient, turn.citations = recipient["recipient_id"], citations
            turn.recall_topic = turn.topic
            turn.recall_aliases = tuple(aliases)
            turn.user_anchors = tuple(anchors)
            turn.memory_anchors = memory_anchors
            matched_mids = list(dict.fromkeys(ref["meeting_id"] for ref in citations if ref.get("meeting_id")))
            self._add_touched_meetings(turn, matched_mids)
            turn.source_ids = list(matched_mids)
            turn.source = turn.source_ids[0] if len(turn.source_ids) == 1 else ""
            for mid in turn.source_ids:
                meeting = self._owned_meeting(db, principal, mid)
                version, allowed, excluded = self._history_policy(db, principal, mid, turn.recipient)
                if self._meeting_binding_matches(session, turn, meeting):
                    authorization = {"mode": "meeting", "version": self._permission(meeting)}
                elif excluded:
                    continue
                else:
                    authorization = {"mode": "grant", "version": version}
                    if not allowed:
                        turn.pending_sources.add(mid)
                turn.authorized_sources[mid] = authorization
            turn.source_ids = list(turn.authorized_sources)
            turn.citations = [ref for ref in citations if ref["meeting_id"] in turn.authorized_sources]
            turn.source = turn.source_ids[0] if len(turn.source_ids) == 1 else ""
            if not turn.source_ids:
                turn.source_ids = matched_mids
                turn.state, turn.answer = "local", "这场会议已从往期问答中排除。可在记忆设置中恢复授权。"
                self._save_turn(db, principal, session, turn)
                return self._response(turn)
            if (previous and previous.recipient == turn.recipient
                    and all(authorization["mode"] != "once"
                            and authorization == turn.authorized_sources.get(mid)
                            and mid not in turn.pending_sources
                            for mid, authorization in previous.authorized_sources.items())):
                # Follow-up retrieval can use the prior user topic locally.
                # Only compatible authorizations allow that topic on the wire.
                turn.model_topic = turn.topic
            if turn.pending_sources:
                turn.approval_id = uuid4().hex
                turn.expires = time.monotonic() + APPROVAL_TTL
                turn.state = "approve"
                pending = [ref for ref in turn.citations if ref["meeting_id"] in turn.pending_sources]
                meetings = self._coverage(pending)
                return {**self._response(turn), "approval_id": turn.approval_id, "recipient": recipient,
                        "topic": turn.model_topic, "meetings": meetings, "citations": pending,
                        "can_use_available": len(turn.source_ids) > len(turn.pending_sources)}
        return self._complete(principal, session, turn, topic=turn.topic, aliases=aliases, anchors=anchors,
                              memory_anchors=memory_anchors)

    @staticmethod
    def _permission(meeting):
        return (meeting.get("permissions") or {}).get("updated_at")

    def _meeting_allowed(self, meeting, recipient):
        permissions = meeting.get("permissions") or {}
        return has_consent_receipt(meeting) and bool(
            permissions.get("model") and recipient and permissions.get("model_recipient") == recipient)

    def _allow_origin(self, meeting, recipient):
        require(self._meeting_allowed(meeting, recipient), "请在会议权限中确认允许本场转写发给当前文字模型", 403)

    def _meeting_binding_matches(self, session, turn, meeting):
        binding = session.meeting_binding
        return bool(binding and turn.scope == meeting["id"] and binding["meeting_id"] == meeting["id"]
                    and binding["recipient"] == turn.recipient and binding["permission"] == self._permission(meeting)
                    and self._meeting_allowed(meeting, turn.recipient))

    def _recall(self, db, principal, session, turn):
        self._check_model_config(turn)
        turn.recipient = self._recipient(db, turn.model_config)["recipient_id"]
        project = principal["project_id"]
        if turn.replay:
            require(turn.recipient == turn.replay.recipient, "回放的模型接收方已变更", 409)
            if turn.replay_aliases is None or turn.replay_anchors is None:
                configured = self.wb.memory_preferences.aliases(db, project)
                replay_anchors = {}
                if turn.replay.hint_sources and not turn.replay_hints_disabled:
                    configured_terms = {folded(alias) for alias, _ in configured}
                    recalled = self._replay_recall(db, principal, session, turn, configured_terms=configured_terms)
                    hints = {pair: binding for pair, binding in recalled["aliases"].items()
                             if folded(pair[0]) not in configured_terms}
                    hints.update(recalled["anchor_bindings"])
                    turn.replay_hints = hints
                    replay_anchors = recalled["anchors"]
                turn.replay_aliases = tuple(configured) + tuple(
                    pair for pair in turn.replay_hints if not (len(pair) == 2 and pair[0] == "__anchor__"))
                turn.replay_anchors = replay_anchors
            return turn.replay_aliases, turn.replay_anchors

        def allowed(mid):
            meeting = self._available_meeting(db, principal, mid)
            return bool(meeting and (self._meeting_binding_matches(session, turn, meeting) or
                                    self._grant(db, principal, mid, turn.recipient)[1]))

        recalled = self.wb.business_memory.ask_recall(
            db, project, turn.recipient, turn.scope, allowed, turn.question + "\n" + turn.topic)
        return self.wb.memory_preferences.aliases(db, project) + recalled["aliases"], recalled["anchors"]

    def _recall_aliases(self, db, principal, session, turn):
        return self._recall(db, principal, session, turn)[0]

    def _replay_grant(self, db, principal, session, turn, mid):
        # A global hint can come from a meeting outside the answer archive.
        # It still needs its own current Ask authorization.
        try:
            meeting = self.wb._meeting(db, principal, mid)
        except LiveError as error:
            if error.status == 404:
                return None
            raise
        if meeting["state"] != "ended":
            return None
        if self._meeting_binding_matches(session, turn, meeting):
            return "meeting", self._permission(meeting)
        version, allowed, excluded = self._history_policy(db, principal, mid, turn.recipient, meeting=meeting)
        return ("grant", version) if allowed and not excluded else None

    def _replay_recall(self, db, principal, session, turn, *, configured_terms=None):
        if configured_terms is None:
            configured_terms = {folded(alias) for alias, _ in self.wb.memory_preferences.aliases(db, principal["project_id"])}
        return self.wb.business_memory.ask_replay_recall(
            db, principal["project_id"], turn.recipient, turn.scope, turn.question + "\n" + turn.topic,
            as_of=turn.replay.as_of,
            grant=lambda mid: self._replay_grant(db, principal, session, turn, mid),
            source_id=turn.replay.hint_source, configured_terms=configured_terms)

    def _replay_hints(self, db, principal, session, turn):
        recalled = self._replay_recall(db, principal, session, turn)
        return {**recalled["aliases"], **recalled["anchor_bindings"]}

    def _check_replay_hints(self, db, principal, session, turn):
        if turn.replay_hints:
            self._check_model_config(turn)
            require(self._recipient(db, turn.model_config)["recipient_id"] == turn.recipient,
                    "模型接收方已变更，请重新提问", 409)
            current = self._replay_hints(db, principal, session, turn)
            require(all(current.get(pair) == binding for pair, binding in turn.replay_hints.items()),
                    "回放的记忆线索已变更", 409, code="ask_recall_changed")

    def _prepare(self, principal, session, turn, *, topic="", anchors=(), previous=None):
        with self.store.transaction() as db:
            origin = self._owned_meeting(db, principal, session.origin)
            aliases = self.wb.memory_preferences.aliases(db, origin["project_id"])
        history = turn.source != session.origin
        citations = self.evidence.select(principal, turn.source, turn.question, topic=topic, aliases=aliases,
                                         anchor=None if history else anchors, minimize=history)
        if disputed := self._disputed_answer(principal, session, turn, [turn.source], citations):
            return disputed
        if not citations:
            citations = self.evidence.select(principal, turn.source, turn.question, topic=topic, aliases=aliases,
                                             anchor=None if history else anchors, expanded=True, minimize=history)
        if not citations:
            return self._local(principal, session, turn, "这场会议的定稿转写里暂时找不到足够依据。可以补充议题，或粘贴一句相关发言再问。")
        with self.settings.lock, self.lock, self.store.transaction() as db:
            self._check_session(session)
            require(session.turns.get(turn.id) is turn, "这条问答的会议已不可用", 409)
            origin = self._owned_meeting(db, principal, session.origin)
            self.evidence.check(db, principal, citations)
            recipient = self._recipient(db)
            turn.recipient = recipient["recipient_id"]
            self._allow_origin(origin, turn.recipient)
            turn.origin_permission = self._permission(origin)
            turn.citations = citations
            turn.recall_topic = topic
            turn.recall_aliases = tuple(aliases)
            turn.user_anchors = tuple(anchors)
            if history:
                turn.grant_id, allowed, excluded = self._history_policy(db, principal, turn.source, turn.recipient)
                require(not excluded, "这场会议已从往期问答中排除", 403)
                if not allowed:
                    self._model()
                    turn.one_time = True
                    turn.approval_id = uuid4().hex
                    turn.expires = time.monotonic() + APPROVAL_TTL
                    turn.state = "approve"
                    return {**self._response(turn), "approval_id": turn.approval_id, "recipient": recipient,
                            "topic": turn.topic,
                            "meeting": {key: citations[0][key] for key in ("meeting_id", "title", "created_at")},
                            "citations": citations}
            elif previous and previous.source == session.origin and previous.recipient == turn.recipient:
                # Old history is never sent as conversational context. Only a
                # still-valid local answer with its full transitive basis can be reused.
                dependencies = list(previous.provenance.values())
                if self._permission(origin) == previous.origin_permission and len(dependencies) <= 24:
                    try:
                        self.evidence.check(db, principal, dependencies)
                    except LiveError:
                        pass
                    else:
                        turn.context = [{"question": previous.question, "answer": previous.answer}]
                        turn.dependencies = dependencies
        return self._complete(principal, session, turn, topic=topic, aliases=aliases, anchors=anchors)

    def _model(self):
        service = self.settings.current.model
        model = getattr(getattr(self.wb, "runtime", None), "model", None)
        require(service.configured and service.enabled and model is not None and model.config == service,
                "文字模型尚未配置或启用，可在设置中检查", 409)
        return model

    def _check_model_config(self, turn):
        if turn.model_config is not None:
            require(self._selected_config(turn) == turn.model_config, "文字模型配置已变更，请重新选择",
                    409, code="ask_model_changed")
        else:
            self._model()

    @staticmethod
    def _source_key(source):
        return (source["meeting_id"], source["segment_id"], source["revision"], source.get("text_start", 0),
                len(source["text"]))

    def _check_active(self, db, principal, session, turn):
        self._check_session(session)
        require(session.turns.get(turn.id) is turn, "这条问答的会议已不可用", 409)
        if session.durable:
            self._saved_session(db, principal, session.id)
            if turn.scope:
                self._owned_meeting(db, principal, turn.scope)
        if turn.replay:
            turn.replay.check()
        self._check_replay_hints(db, principal, session, turn)

    def _check_global(self, db, principal, session, turn):
        changed = {"code": "ask_replay_archive_changed"} if turn.replay else {}
        for mid, authorization in turn.authorized_sources.items():
            meeting = self._available_meeting(db, principal, mid)
            require(meeting, "所选会议已不可用，请重新提问", 409, **changed)
            mode, expected = authorization["mode"], authorization["version"]
            if mode == "meeting":
                require(self._meeting_binding_matches(session, turn, meeting) and self._permission(meeting) == expected,
                        "本场模型授权已变更，请重新提问", 409, **changed)
            else:
                version, allowed, excluded = self._history_policy(db, principal, mid, turn.recipient)
                require(not excluded and version == expected and (allowed or (mode == "once" and time.monotonic() < turn.expires)),
                        "往期会议授权已变更或失效，请重新提问", 409, **changed)

    def _check(self, db, principal, session, turn):
        self._check_active(db, principal, session, turn)
        self._check_model_config(turn)
        require(self._recipient(db, turn.model_config)["recipient_id"] == turn.recipient,
                "模型接收方已变更，请重新提问", 409)
        if turn.artifact_selection is not None:
            require(self._current_artifacts(db, principal, turn.question, turn.recipient) == turn.artifact_selection,
                    "成品记忆或授权已变更，请重新提问。", 409, code="ask_artifacts_changed")
        if session.durable:
            self._check_global(db, principal, session, turn)
            self.evidence.check(db, principal, [*turn.citations, *turn.provenance.values()])
            return
        origin = self._owned_meeting(db, principal, session.origin)
        self._allow_origin(origin, turn.recipient)
        require(self._permission(origin) == turn.origin_permission,
                "本场模型授权已变更，请重新提问", 409)
        if turn.source != session.origin:
            try:
                self.evidence.check_meeting(db, principal, turn.source)
            except LiveError as error:
                if error.status != 404:
                    raise
                raise LiveError("所选往期会议已被删除，请重新提问", 409) from None
            version, allowed, excluded = self._history_policy(db, principal, turn.source, turn.recipient)
            require(not excluded and version == turn.grant_id and (allowed or (turn.one_time and time.monotonic() < turn.expires)),
                    "往期会议授权已变更或失效，请重新提问", 409)
        self.evidence.check(db, principal, [*turn.citations, *turn.dependencies, *turn.provenance.values()])

    def _complete(self, principal, session, turn, *, topic="", aliases=(), anchors=(), memory_anchors=None):
        if turn.replay_aliases is not None:
            topic, aliases = turn.topic, turn.replay_aliases
        if turn.replay_anchors is not None:
            memory_anchors = turn.replay_anchors
        with self.settings.lock:
            self._check_model_config(turn)
            runtime_model = getattr(getattr(self.wb, "runtime", None), "model", None)
            if turn.model_config is None or runtime_model and runtime_model.config == turn.model_config:
                model, close_model = self._model(), None
            else:
                budget = runtime_model.budget if runtime_model else ModelBudget(
                    limit=self.wb.capabilities.get("model_request_limit") if
                    self.wb.capabilities.get("model_request_limit") is not None else "unlimited")
                model, close_model = self._build_temporary_model(budget, turn.model_config)

        try:
            def check(*, dispatch=False):
                with self.settings.lock, self.lock, self.store.transaction() as db:
                    if turn.model_config is None:
                        require(self._model() is model, "文字模型配置已变更，请重新提问", 409)
                    self._check(db, principal, session, turn)
                    if dispatch:
                        for source in [*turn.citations, *turn.dependencies]:
                            turn.provenance[self._source_key(source)] = source

            if session.durable and not turn.replay and len(turn.source_ids) > 1:
                meeting_order = {}
                for source in turn.citations:
                    mid = source["meeting_id"]
                    if mid not in meeting_order:
                        meeting_order[mid] = (source.get("created_at") or 0, mid)
                turn.citations.sort(key=lambda source: meeting_order[source["meeting_id"]])

            def run():
                with self.settings.lock, self.lock, self.store.transaction() as db:
                    self._check(db, principal, session, turn)
                    preferences = self.wb.memory_preferences.model_preferences(
                        db, principal["project_id"], "answer", [turn.question, *(s["text"] for s in turn.citations)])
                    if not turn.replay:
                        corrected_terms = self.wb.business_memory.ask_corrected_terms(
                            db, principal["project_id"], turn.recipient, turn.citations)
                        if corrected_terms:
                            existing = preferences.setdefault("preferred_terms", [])
                            seen_mentioned = {item["mentioned_as"] for item in existing}
                            for term in corrected_terms:
                                if term["mentioned_as"] not in seen_mentioned:
                                    seen_mentioned.add(term["mentioned_as"])
                                    existing.append(term)
                utterances = [{"id": i, "quote": source["text"]}
                              for i, source in enumerate(turn.citations, start=1)]
                label_to_title = {}
                label_to_mid = {}
                if session.durable:
                    scope = "限定会议" if len(turn.source_ids) == 1 else "多场会议"
                    labels = {}
                    needs_date = bool(
                        re.search(r"日期|哪天|什么时候|何时|几月|几号|上周|本周|下周|昨天|今天|明天", turn.question)
                        or _meeting_date(turn.question)
                    )
                    title_counts = {}
                    if not turn.replay:
                        for mid_title in {s["meeting_id"]: s.get("title") or "" for s in turn.citations}.values():
                            if mid_title:
                                title_counts[mid_title] = title_counts.get(mid_title, 0) + 1
                    for utterance, source in zip(utterances, turn.citations):
                        if turn.replay:
                            utterance.update(turn.replay.meeting_label(source))
                        else:
                            label = labels.setdefault(source["meeting_id"], f"会议{len(labels) + 1}")
                            utterance["source_label"] = label
                            label_to_mid[label] = source["meeting_id"]
                            title = source.get("title") or ""
                            if title:
                                label_to_title[label] = (
                                    f"{title}（{source['date']}）"
                                    if title_counts.get(title, 0) > 1 and source.get("date")
                                    else title
                                )
                            if source["title"] and (source["title"] in turn.question or _named_meeting(turn.question, source["title"])):
                                utterance["meeting_title"] = source["title"]
                            if needs_date:
                                utterance["meeting_date"] = source["date"]
                else:
                    scope = "本场" if turn.source == session.origin else "已选往期会议"
                if turn.replay and turn.replay.dataset.scope == "real":
                    # User-defined names are useful for local retrieval. Only the
                    # frozen archive and public writing options may leave this replay.
                    preferences.pop("preferred_terms", None)
                content = {"question": turn.question, "scope": scope, "utterances": utterances, **preferences}
                if turn.context:
                    content["previous_turns"] = turn.context
                if session.durable and turn.model_topic:
                    content["topic_from_user"] = turn.model_topic
                elif not session.durable and turn.source != session.origin and turn.topic:
                    content["topic_from_user"] = turn.topic
                reply = model.ask_from_meeting(content, request_id=turn.id, before_request=check,
                                               before_dispatch=lambda: check(dispatch=True),
                                               **({"observe_dispatch": lambda size: turn.replay.observe_dispatch(
                                                   size, turn.citations, turn.replay_hints)} if turn.replay else {}))
                return reply, label_to_title, label_to_mid

            reply, label_to_title, label_to_mid = run()
            if session.durable:
                expand = turn.source and turn.source == turn.scope and turn.authorized_sources[turn.source]["mode"] == "meeting"
            else:
                expand = turn.source == session.origin
            if reply.status == "missing" and expand:
                expanded = self.evidence.select(
                    principal, turn.source, turn.question, topic=topic, aliases=aliases,
                    anchor=anchors, memory_anchor=(memory_anchors or {}).get(turn.source, ()), expanded=True)
                if expanded and expanded != turn.citations:
                    turn.citations = expanded
                    reply, label_to_title, label_to_mid = run()
        except OutcomeUnknown:
            raise LiveError("模型请求结果未知。可以手动重新提问", 502) from None
        except ModelRequestError as exc:
            raise LiveError(exc.public_message(), 502) from None
        except OutputValidationError as exc:
            detail = failure_message(failure_details(exc, "synthesizing"))
            suffix = "可手动重试或切换其他文字模型" if detail.endswith("。") else "。可手动重试或切换其他文字模型"
            raise LiveError(f"{detail}{suffix}", 502) from None
        except (ModelHTTPError, ValueError, RuntimeError):
            raise LiveError("文字模型未能给出有效回答。请检查模型连接和额度，再手动重试", 502) from None
        finally:
            if callable(close_model):
                close_model()
            elif close_model:
                model.close()

        with self.settings.lock, self.lock, self.store.transaction() as db:
            self._check(db, principal, session, turn)
            if session.durable:
                turn.coverage = self._coverage(turn.provenance.values())
            if turn.replay:
                turn.citations = [turn.citations[index - 1] for index in dict.fromkeys(reply.evidence_ids)]
            else:
                turn.citations = _complete_citations(turn.citations, reply.evidence_ids)
            turn.answer_literals = []
            turn.answer = _localize_source_labels(reply.short_answer, label_to_title, literals=turn.answer_literals)
            turn.uncertainty = [_localize_source_labels(reply.gap, label_to_title)] if reply.gap else []
            cited_meetings = {citation["meeting_id"] for citation in turn.citations}
            mentioned_meetings = {
                label_to_mid[label.group(0)]
                for label in _SOURCE_LABEL_REF.finditer(reply.short_answer)
                if label.group(0) in label_to_mid
            }
            if mentioned_meetings - cited_meetings:
                turn.uncertainty.append("回答提及的部分会议没有可核对的引文，请勿将其视为已证实。")
            turn.state = "answered"
            return self._response(turn)

    def _display(self, principal, session, turn):
        with self.settings.lock, self.lock, self.store.transaction() as db:
            require(turn.state == "answered", "这条回答已失效，请重新提问", 409)
            if session.durable and turn.shown and turn.artifact_selection is None:
                self._check_active(db, principal, session, turn)
                self.evidence.check(db, principal, turn.provenance.values(), check_metadata=False)
            else:
                self._check(db, principal, session, turn)
                self._save_turn(db, principal, session, turn)
            turn.shown = True
            return self._response(turn, include_answer=True)

    def check_feedback(self, principal, mid, session_id, turn_id, source_meeting_id=None):
        with self.lock:
            cached = self.sessions.get(session_id)
            session = self._session(principal, mid, session_id, any_scope=cached is None or cached.durable)
            with self.store.transaction() as db:
                self._owned_meeting(db, principal, mid)
                require(session.origin == mid, "请在已显示的回答上提交写法反馈", 409)
                turn = session.turns.get(turn_id)
                require(turn and turn.shown and turn.state == "answered",
                        "请在已显示的回答上提交写法反馈", 409)
                self.evidence.check(db, principal, turn.provenance.values(), check_metadata=False)
                source_meetings = {ref["meeting_id"] for ref in turn.provenance.values()}
                require(source_meetings, "这轮回答没有可用于反馈的来源", 409)
                if source_meeting_id is None and len(source_meetings) == 1:
                    source_meeting_id = next(iter(source_meetings))
                require(source_meeting_id in source_meetings, "反馈来源与这轮回答不一致", 409)
                return source_meeting_id

    # ------------------------------------------------------------------
    # V3.1 Phase C: Structured Ask (Evolution, Multi-Source Comparison,
    # Homophone Clarification, and F6 On-Demand Cross-Project Review)
    # ------------------------------------------------------------------

    @staticmethod
    def _has_turn_one_time_grant(turn, meeting_id, purpose):
        return any(
            g.get("turn_id") == turn.id
            and g.get("meeting_id") == meeting_id
            and g.get("purpose") == purpose
            for g in (turn.turn_one_time_grants or ())
        )

    def _v31_meeting_auth_state(self, db, principal, session, turn, meeting_id, recipient_id, purpose):
        """R4-B1 & R4-B2: Unified pre-generation source authorization check bound to (turn.id, meeting_id, purpose)."""
        project = principal["project_id"]
        bm = self.wb.business_memory
        meeting = bm._meeting(db, project, meeting_id)
        if not meeting or meeting.get("state") != "ended" or meeting.get("mode") == "demo":
            return "unavailable", None
        if self.wb._is_meeting_local_only_active(meeting) or self.wb._has_unapproved_local_only_segments(meeting):
            return "excluded", meeting
        bm_src = bm._read(db, "wb_business_memory_source", f"{project}:{meeting_id}")
        if bm_src and (bm_src.get("excluded") or bm_src.get("reopen_id")):
            return "excluded", meeting
        if self._meeting_binding_matches(session, turn, meeting):
            return "allowed", meeting
        _, allowed, excluded = self._history_policy(db, principal, meeting_id, recipient_id, meeting=meeting)
        if excluded:
            return "excluded", meeting
        if allowed:
            return "allowed", meeting
        if self._has_turn_one_time_grant(turn, meeting_id, purpose):
            return "allowed", meeting
        return "ask_pending", meeting

    def _finalize_v31_local_turn(
        self,
        db,
        principal,
        session,
        turn,
        *,
        answer,
        structured,
        citations=(),
        fact_ids=(),
        source_meeting_ids=(),
        issue_ids=(),
        doc_ref=None,
        requires_cross_meeting_assist=True,
    ):
        self._check_active(db, principal, session, turn)
        turn.state = "local"
        turn.answer = answer
        turn.citations = list(citations)
        turn.v31_structured = structured
        turn.v31_fact_ids = list(dict.fromkeys(fact_ids))
        cited_mids = [c.get("meeting_id") for c in turn.citations if isinstance(c, dict) and c.get("meeting_id")]
        turn.v31_source_meeting_ids = list(dict.fromkeys([*source_meeting_ids, *cited_mids]))
        turn.v31_issue_ids = list(dict.fromkeys(i for i in issue_ids if i))
        turn.v31_doc_ref = dict(doc_ref) if isinstance(doc_ref, dict) else None
        turn.v31_turn = True
        turn.v31_purpose = turn.purpose
        turn.v31_requires_cross_meeting_assist = bool(requires_cross_meeting_assist)
        for mid in turn.v31_source_meeting_ids:
            if mid not in turn.touched_meeting_ids:
                turn.touched_meeting_ids.append(mid)
        self._save_turn(db, principal, session, turn)
        return self._response(turn)

    def _try_v31_structured_ask(self, principal, session, turn, anchors, *, display_shared=False, use_available=False):
        bm = self.wb.business_memory
        if not bm._memory_evolution_enabled():
            return None
        q = (turn.question or "").strip()
        if not q or anchors:
            return None

        is_cross_project = bool(re.search(r"过去几个项目|多个项目|跨项目|哪些原因反复出现|反复出现|共性原因", q))
        is_multisource = bool(re.search(r"(?:pdf|配置清单|合同|文档|清单).*(?:一样|一致|不同|区别|差异)|(?:一样|一致|不同).*(?:pdf|配置清单|合同|文档)", q, re.IGNORECASE))
        is_evolution = bool(re.search(r"之前[^。？?\n]{0,12}定过|之前是不是定过|是不是提过|历次变更|怎么演进|变化过程|为什么改|部署完成了吗|部署进展|复测通过了吗", q))

        # Short `...下` openers strip `下` ONLY before punctuation/end OR known environment/generic/interrogative tokens
        # (e.g. "请问下生产环境之前定过几台？" -> "生产环境之前定过几台？"), while 100% preserving proper names like "下沙"
        # in "请问下沙，之前定过几台？"!
        _CONVERSATIONAL_OPENER_RE = re.compile(
            r"^(?:[，,、：:\s]*("
            r"你好|您好|嗨|对了|另外|顺便问一下|再问一下|请教一下|"
            r"请问一下|麻烦你|麻烦您|麻烦|劳驾|能不能|可不可以|可以不可以|能否|请帮我|请帮忙|"
            r"(?:顺便问下|再问下|请教下|请问下|我想问下|想问下|问下|帮我看下|帮我查下|帮我核对下|帮我确认下|麻烦看下|麻烦查下|看下|查下|核对下|确认下)"
            rf"(?=[，,、：:\s《》「」『』“”\"'（）()\[\]]|$|(?:{_V31_SHORT_XIA_SAFE_FOLLOW_PATTERN}))|"
            r"请问|"
            r"(?:我)?想(?:问一下|问问|问|知道|了解|确认一下|确认|查一下|查查|看一下|看看)|"
            r"问一下|"
            r"(?:帮我|帮忙|给我|替我)(?:看看|看一下|看一眼|看|查查|查一下|查询一下|查询|查|核对一下|核对|对比一下|对比|确认一下|确认|找找|找一下|理一下|捋一下)|"
            r"看看|看一下|查查|查一下|查询一下|核对一下|对比一下|确认一下"
            r"))+[，,、：:\s]*"
        )

        def _strip_conversational_openers(raw_s: str) -> str:
            cur_s = str(raw_s or "").strip()
            while cur_s:
                m_op = _CONVERSATIONAL_OPENER_RE.match(cur_s)
                if not m_op or m_op.end() == 0:
                    break
                cur_s = cur_s[m_op.end():].strip()
            return cur_s

        with self.lock, self.store.transaction() as db:
            project = principal["project_id"]
            self.store._acl(db, principal, project, {"owner"})
            if display_shared:
                return self._finalize_v31_local_turn(
                    db, principal, session, turn,
                    answer="共享展示中，私人跨会对话已隐藏。",
                    structured={"ask_kind": "display_shared_redacted", "display_shared": True},
                    requires_cross_meeting_assist=False,
                )

            config = bm._config(db, project)
            consent_mode = bm._consent_mode(config)
            has_v31 = bm._has_v31_records(db, project)
            if not has_v31 and consent_mode == "legacy" and not is_cross_project:
                return None
            eff_day = bm._date_prefix(None, time.strftime("%Y-%m-%d", time.localtime()))
            v10_antecedents = bm.list_v10_antecedents(db, project, config=config, as_of=eff_day, artifact=False)
            if not has_v31 and not v10_antecedents and not is_cross_project and consent_mode != "revoked":
                return None

            eff_caps = bm._effective_v31_capabilities(config)
            rid_info = self._recipient(db)
            rid = rid_info["recipient_id"]
            turn.recipient = rid

            if consent_mode == "revoked" and (is_cross_project or is_evolution or is_multisource or has_v31):
                return self._finalize_v31_local_turn(
                    db, principal, session, turn,
                    answer="跨会辅助权限已撤回，跨会问答与历史关联已停止读取；请先前往设置核对或恢复授权。",
                    structured={"ask_kind": "consent_revoked", "consent_mode": "revoked", "consent_required": True},
                    requires_cross_meeting_assist=False,
                )

            evo = bm._load_evolution_module()
            # Load all active + historical v11 facts (regardless of artifact receipt) so we can run R4-B2 per-meeting history gates accurately!
            raw_facts = [
                f for f in bm._project_rows(db, "wb_memory_fact", project)
                if isinstance(f, dict) and f.get("status") == "active" and not f.get("superseded_fact_at")
            ]
            cleanups = bm._list_cleanups_in(db, project)
            cleaning_issues = {c.get("target_id"): c for c in cleanups if c.get("status") == "cleaning" and c.get("target_id")}
            src_invalid_map = bm._source_invalidated_map_in(db, project)
            retired_map = bm._retired_controls(db, project)

            # 1) Homophone / probable-only initiative check (§05.2 / M04 / M16 / B5b): neutral clarification, zero leakage!
            if (
                evo is not None
                and (raw_facts or v10_antecedents)
                and consent_mode == "enabled"
                and eff_caps.get("ask_evolution")
                and hasattr(evo, "select_candidates")
                and hasattr(evo, "toneless_pinyin_variants")
                and not is_cross_project
                and not is_multisource
            ):
                disambig_facts = []
                for f in raw_facts:
                    iid = f.get("issue_id") or ""
                    if iid and iid in cleaning_issues:
                        continue
                    auth_st, _ = self._v31_meeting_auth_state(
                        db, principal, session, turn, f.get("meeting_id") or "", rid, "disambiguate_ask",
                    )
                    if auth_st != "allowed":
                        continue
                    if not bm._serialize_fact_source_refs_in(db, project, f, generation="v11"):
                        continue
                    disambig_facts.append(f)
                disambig_ants = []
                for a in v10_antecedents:
                    if a["id"] in cleaning_issues or a["issue_slot"] in cleaning_issues:
                        continue
                    a_mids = a.get("source_meeting_ids") or []
                    if a_mids and not any(
                        self._v31_meeting_auth_state(db, principal, session, turn, m_id, rid, "disambiguate_ask")[0] == "allowed"
                        for m_id in a_mids
                    ):
                        continue
                    if not bm._serialize_fact_source_refs_in(db, project, a, generation="v10"):
                        continue
                    disambig_ants.append(a)
                exact_surface_tokens = set()
                for f in disambig_facts:
                    for raw_nm in (f.get("initiative"), f.get("subject"), bm._normalize_entity_root(f.get("initiative") or f.get("subject")), *(f.get("aliases") or ())):
                        nm = (raw_nm or "").strip()
                        if nm and nm != "unassigned" and len(folded(nm)) >= 2:
                            exact_surface_tokens.add(folded(nm))
                for a in disambig_ants:
                    for raw_nm in (a.get("subject"), bm._normalize_entity_root(a.get("subject")), *(a.get("aliases") or ())):
                        nm = (raw_nm or "").strip()
                        if nm and nm != "unassigned" and len(folded(nm)) >= 2:
                            exact_surface_tokens.add(folded(nm))
                known_init_names = list(dict.fromkeys([
                    *(
                        (f.get("initiative") or f.get("subject") or "").strip()
                        for f in disambig_facts
                        if (f.get("initiative") or f.get("subject") or "").strip()
                    ),
                    *(
                        (bm._normalize_entity_root(a.get("subject")) if bm._normalize_entity_root(a.get("subject")) != "unassigned" else (a.get("subject") or "")).strip()
                        for a in disambig_ants
                        if (a.get("subject") or "").strip()
                    ),
                ]))
                q_stripped_for_homo = _strip_conversational_openers(q)
                q_fold = folded(q)
                if known_init_names and not any(tok in q_fold for tok in exact_surface_tokens):
                    common_non_entities = {"清单", "配置", "情况", "进展", "信息", "星期", "申请", "轻易", "清楚"}
                    cjk_grams = {
                        run[i:i + len(name)]
                        for name in known_init_names if 2 <= len(name) <= 4
                        for run in re.findall(r"[\u4e00-\u9fff]{2,16}", q_stripped_for_homo)
                        for i in range(0, max(0, len(run) - len(name) + 1))
                    } - common_non_entities
                    q_pinyins = set()
                    has_skel = hasattr(evo, "phonetic_skeleton_variants")
                    for gram in cjk_grams:
                        q_pinyins.update(evo.toneless_pinyin_variants(gram))
                        if has_skel:
                            q_pinyins.update(evo.phonetic_skeleton_variants(gram))
                    homophone_hits = [
                        name for name in known_init_names
                        if (
                            set(evo.toneless_pinyin_variants(name))
                            | (set(evo.phonetic_skeleton_variants(name)) if has_skel else set())
                        ) & q_pinyins
                    ]
                    if homophone_hits:
                        cand_label = homophone_hits[0]
                        turn.purpose = "disambiguate_ask"
                        hit_set = set(homophone_hits)
                        hit_facts = [
                            f for f in disambig_facts
                            if (f.get("initiative") or f.get("subject") or "").strip() in hit_set
                        ]
                        hit_ants = [
                            a for a in disambig_ants
                            if (bm._normalize_entity_root(a.get("subject")) if bm._normalize_entity_root(a.get("subject")) != "unassigned" else (a.get("subject") or "")).strip() in hit_set
                        ]
                        return self._finalize_v31_local_turn(
                            db, principal, session, turn,
                            answer=f"你指的是{cand_label}，还是另一个同名/同音项目？仅凭同音无法确认归属，在明确对象前不会直接引用{cand_label}会议记录。",
                            fact_ids=[*(f["id"] for f in hit_facts), *(a["id"] for a in hit_ants)],
                            source_meeting_ids=[
                                *(f["meeting_id"] for f in hit_facts if f.get("meeting_id")),
                                *(m_id for a in hit_ants for m_id in (a.get("source_meeting_ids") or ()) if m_id),
                            ],
                            issue_ids=[
                                *(f.get("issue_id") for f in hit_facts if f.get("issue_id")),
                                *(a.get("issue_slot") for a in hit_ants if a.get("issue_slot")),
                            ],
                            structured={
                                "ask_kind": "disambiguate",
                                "clarification_required": True,
                                "probable_initiatives": homophone_hits,
                            },
                        )

            # 2) F6 Lightweight On-Demand Cross-Project Review (M47-M48 + R4-B1 + R4-B2)
            if is_cross_project:
                turn.purpose = "cross_project_ask"
                if consent_mode != "enabled" or not eff_caps.get("ask_evolution"):
                    return self._finalize_v31_local_turn(
                        db, principal, session, turn,
                        answer="当前沿用原有范围，尚未开启跨会辅助；无法执行跨项目复盘，也不会跨项目读取会议原话。",
                        structured={
                            "ask_kind": "cross_project_blocked_consent",
                            "consent_required": True,
                            "consent_mode": consent_mode,
                        },
                        requires_cross_meeting_assist=False,
                    )

                allowed_facts = []
                pending_meetings = []
                seen_pending = set()
                all_authorized_inits = set()
                cleaning_notices = []

                for f in raw_facts:
                    iid = f.get("issue_id") or ""
                    if iid in cleaning_issues:
                        msg = f"事项（{iid}）已停止使用，正在清理，已从本次复盘中剔除。"
                        if msg not in cleaning_notices:
                            cleaning_notices.append(msg)
                        continue
                    mid = f.get("meeting_id") or ""
                    auth_state, m_obj = self._v31_meeting_auth_state(
                        db, principal, session, turn, mid, rid, "cross_project_ask",
                    )
                    if auth_state == "allowed":
                        refs = bm._serialize_fact_source_refs_in(db, project, f, generation="v11")
                        if not refs:
                            continue
                        init_name = f.get("initiative") or f.get("subject") or ""
                        if init_name:
                            all_authorized_inits.add(init_name)
                        if turn.scope_initiatives is not None:
                            norm_filter = {folded(x).strip() for x in turn.scope_initiatives if x}
                            if folded(init_name).strip() not in norm_filter and (f.get("initiative_id") or "") not in norm_filter:
                                continue
                        allowed_facts.append((f, refs))
                    elif auth_state == "ask_pending" and mid not in seen_pending:
                        seen_pending.add(mid)
                        pending_meetings.append({
                            "meeting_id": mid,
                            "title": (m_obj or {}).get("title") or mid,
                            "purpose": "cross_project_ask",
                            "turn_id": turn.id,
                        })

                # Categorize into cause groups vs counterexamples based on grounded value/reason/quotes
                cause_buckets = {}
                counterexamples = []
                filtered_inits = set()
                used_fids = []
                citations_out = []

                for f, refs in allowed_facts:
                    if f.get("modality") == "proposed":
                        continue
                    init_name = f.get("initiative") or f.get("subject") or f.get("initiative_id") or ""
                    filtered_inits.add(init_name)
                    used_fids.append(f["id"])
                    aspect_raw = folded(str(f.get("aspect_key") or "")).strip()
                    issue_raw = folded(str(f.get("issue_id") or "")).strip()
                    combined = " ".join([f.get("value", ""), f.get("reason", ""), *(r["quote"] for r in refs)])
                    c_fold = folded(combined)
                    explicit_counter_slot = (
                        aspect_raw in {"counterexample", "counter_example", "positive_counterexample", "ontime", "on_time", "反例"}
                        or "counterexample" in aspect_raw
                        or "反例" in aspect_raw
                        or issue_raw.endswith(("-ontime", "_ontime", "-counter", "_counter"))
                    )
                    ontime_counter_signal = any(
                        tok in c_fold
                        for tok in (
                            "一次通过", "未出现压测问题", "按期上线", "按期交付",
                            "零延误", "未延期", "未顺延", "如期上线", "如期交付", "准时上线",
                        )
                    )
                    diff_cause_counter_signal = (
                        ("板卡" in c_fold or "供应链" in c_fold or "上游" in c_fold)
                        and "压测未过" not in c_fold
                        and "温升" not in c_fold
                        and "复测" not in c_fold
                    )
                    is_counter = bool(
                        explicit_counter_slot
                        or ontime_counter_signal
                        or diff_cause_counter_signal
                    )
                    entry_item = {
                        "initiative": init_name,
                        "initiative_id": f.get("initiative_id") or bm._normalize_entity_root(init_name),
                        "fact_id": f["id"],
                        "meeting_id": f["meeting_id"],
                        "source_root": f.get("source_root") or f["meeting_id"],
                        "summary": bm._render_v11_card_text(f),
                        "quotes": refs,
                    }
                    for r in refs[:1]:
                        citations_out.append({
                            "meeting_id": r["meeting_id"],
                            "title": r["meeting_title"],
                            "date": r["date"],
                            "segment_id": r["segment_id"],
                            "revision": r["revision"],
                            "text": r["quote"],
                        })
                    if is_counter:
                        counterexamples.append(entry_item)
                    else:
                        if any(
                            k in c_fold
                            for k in ("压测", "温升", "复测", "测试未过", "测试未通过", "前置认证", "联调未过", "补测")
                        ):
                            cat_key = "test_or_retest_delay"
                            cat_label = "前置认证、压测或样机复测未一次通过导致顺延交付"
                        else:
                            raw_asp = str(f.get("aspect_key") or "general").strip()
                            cat_key = f"cause:{raw_asp}"
                            cat_label = "项目阶段延期或变更因素" if raw_asp.isascii() else raw_asp
                        cause_buckets.setdefault(cat_key, {"label": cat_label, "cases": []})["cases"].append(entry_item)

                recurring_patterns = []
                single_cases = []
                for cat_key, bucket in cause_buckets.items():
                    indep_roots = {c["source_root"] for c in bucket["cases"]}
                    if len(indep_roots) >= 2:
                        recurring_patterns.append({
                            "pattern_key": cat_key,
                            "label": bucket["label"],
                            "independent_case_count": len(indep_roots),
                            "cases": bucket["cases"],
                        })
                    else:
                        single_cases.extend(bucket["cases"])

                scope_label = (
                    f"已筛选范围（{len(filtered_inits)} 个已获准项目）"
                    if turn.scope_initiatives is not None
                    else f"全部已获准（{len(all_authorized_inits)} 个项目）"
                )
                if recurring_patterns:
                    pat = recurring_patterns[0]
                    answer_text = (
                        f"在{scope_label}中，可核实到 {len(recurring_patterns)} 项在 "
                        f"{pat['independent_case_count']} 个独立来源项目中反复出现的因素：{pat['label']}"
                        + (f"；另有 {len(counterexamples)} 项明确反例已分项目单列。" if counterexamples else "。")
                    )
                elif single_cases:
                    answer_text = (
                        f"当前仅可核对到 1 个独立案例（{single_cases[0]['initiative']}：{single_cases[0]['summary']}），"
                        "不足两个独立案例，不归纳为重复现象。"
                    )
                else:
                    answer_text = "当前已获准且未被排除的项目中，没有足够独立案例用于跨项目复盘。"

                return self._finalize_v31_local_turn(
                    db, principal, session, turn,
                    answer=answer_text,
                    citations=citations_out,
                    fact_ids=used_fids,
                    source_meeting_ids=[f["meeting_id"] for f, _ in allowed_facts if f.get("meeting_id")],
                    issue_ids=[f.get("issue_id") for f, _ in allowed_facts if f.get("issue_id")],
                    structured={
                        "ask_kind": "cross_project_review",
                        "purpose": "cross_project_ask",
                        "authorization_scope_label": scope_label,
                        "authorized_initiatives": sorted(all_authorized_inits),
                        "included_initiatives": sorted(filtered_inits),
                        "recurring_patterns": recurring_patterns,
                        "single_cases": single_cases,
                        "counterexamples": counterexamples,
                        "pending_grant_meetings": pending_meetings,
                        "cleaning_notices": cleaning_notices,
                        "ephemeral_review_only": True,
                    },
                )

            # Shared V3.1 unified v10 + v11 slot alignment, target matching & F2/F5 lifecycle settlement
            def _build_unified_slots_and_helpers():
                v10_slot_override = {}
                ant_by_id = {a["id"]: a for a in v10_antecedents}
                v11_slots_by_eas = {}
                for f in raw_facts:
                    n_asp = bm._normalize_aspect_slot(f.get("aspect_key"))
                    n_scp = bm._normalize_scope_slot(f.get("scope", ""))
                    f_slot = (bm._slot_issue_key_for_v11_fact(f), n_asp, n_scp)
                    e_root = bm._normalize_entity_root(f.get("initiative") or f.get("subject"))
                    if e_root != "unassigned":
                        v11_slots_by_eas.setdefault((e_root, n_asp, n_scp), set()).add(f_slot)
                    for ch in f.get("changes") or ():
                        tid = ch.get("target")
                        if tid and tid in ant_by_id:
                            v10_slot_override[tid] = f_slot

                raw_buckets = {}
                for a in v10_antecedents:
                    slot = v10_slot_override.get(a["id"])
                    if slot is None:
                        e_root = bm._normalize_entity_root(a["subject"])
                        matching_v11_slots = v11_slots_by_eas.get((e_root, a["aspect_key"], a["scope_slot"]))
                        if matching_v11_slots and len(matching_v11_slots) == 1:
                            slot = next(iter(matching_v11_slots))
                        else:
                            slot = (a["issue_slot"], a["aspect_key"], a["scope_slot"])
                    raw_buckets.setdefault(slot, {"antecedents": [], "facts": []})["antecedents"].append(a)
                for f in raw_facts:
                    slot = (
                        bm._slot_issue_key_for_v11_fact(f),
                        bm._normalize_aspect_slot(f.get("aspect_key")),
                        bm._normalize_scope_slot(f.get("scope", "")),
                    )
                    raw_buckets.setdefault(slot, {"antecedents": [], "facts": []})["facts"].append(f)
                for inv_slot in src_invalid_map:
                    raw_buckets.setdefault(inv_slot, {"antecedents": [], "facts": []})

                lookup_targets, target_meta = bm._build_project_lookup_targets_in(
                    db, project, config, recipient_id=rid, include_non_active=True,
                )

                slot_meta = {}
                for slot, bkt in raw_buckets.items():
                    init_roots = set()
                    primary_init_tokens = set()
                    specific_tokens = set()
                    units = set()

                    if ":" in slot[0] and not slot[0].startswith(("issue:", "unassigned:")):
                        slot_prefix = slot[0].split(":", 1)[0].strip()
                        r_sp = bm._normalize_entity_root(slot_prefix)
                        if r_sp and r_sp != "unassigned":
                            init_roots.add(folded(r_sp))
                            if len(folded(r_sp)) >= 2:
                                primary_init_tokens.add(folded(r_sp))

                    for f in bkt["facts"]:
                        init_raw = (f.get("initiative") or "").strip()
                        subj_raw = (f.get("subject") or "").strip()
                        e_r = bm._normalize_entity_root(init_raw or subj_raw)
                        if e_r and e_r != "unassigned":
                            init_roots.add(folded(e_r))
                            if len(folded(e_r)) >= 2:
                                primary_init_tokens.add(folded(e_r))
                        for tok_src in (init_raw, *(f.get("aliases") or ())):
                            ft = folded(tok_src).strip()
                            if len(ft) >= 2:
                                primary_init_tokens.add(ft)
                        if subj_raw:
                            fs = folded(subj_raw).strip()
                            for p_tok in list(primary_init_tokens):
                                if fs.startswith(p_tok) and len(fs) > len(p_tok) + 1:
                                    rem = fs[len(p_tok):].strip()
                                    if len(rem) >= 2:
                                        specific_tokens.add(rem)
                                        for cjk_w in re.findall(r"[\u4e00-\u9fff]{2,8}", rem):
                                            for idx_w in range(0, max(1, len(cjk_w) - 1)):
                                                if len(cjk_w[idx_w:idx_w + 2]) == 2:
                                                    specific_tokens.add(cjk_w[idx_w:idx_w + 2])
                        for asp_lbl in (f.get("aspect_label"), f.get("aspect_key")):
                            if asp_lbl and not str(asp_lbl).isascii() and len(folded(str(asp_lbl))) >= 2:
                                specific_tokens.add(folded(str(asp_lbl)))
                        u_norm = evo.normalize_unit(str(f.get("unit") or "")) if evo is not None and hasattr(evo, "normalize_unit") else ""
                        if not u_norm and evo is not None and hasattr(evo, "_UNIT_SCAN_RE"):
                            u_hits = evo._UNIT_SCAN_RE.findall(str(f.get("value") or ""))
                            if u_hits:
                                u_norm = evo.normalize_unit(u_hits[0])
                        if u_norm:
                            units.add(u_norm)

                    for a in bkt["antecedents"]:
                        subj_raw = (a.get("subject") or "").strip()
                        e_r = bm._normalize_entity_root(subj_raw)
                        if e_r and e_r != "unassigned":
                            init_roots.add(folded(e_r))
                            if len(folded(e_r)) >= 2:
                                primary_init_tokens.add(folded(e_r))
                        for tok_src in (subj_raw, *(a.get("aliases") or ())):
                            ft = folded(tok_src).strip()
                            if len(ft) >= 2:
                                primary_init_tokens.add(ft)
                        if subj_raw and e_r and e_r != "unassigned":
                            fs = folded(subj_raw).strip()
                            fr = folded(e_r).strip()
                            if fs.startswith(fr) and len(fs) > len(fr) + 1:
                                rem = fs[len(fr):].strip()
                                if len(rem) >= 2:
                                    specific_tokens.add(rem)
                        key_raw = folded(str(a.get("key") or "")).strip()
                        if len(key_raw) >= 2 and not key_raw.isascii():
                            specific_tokens.add(key_raw)
                        if evo is not None and hasattr(evo, "_UNIT_SCAN_RE"):
                            for uh in evo._UNIT_SCAN_RE.findall(str(a.get("text") or "")):
                                un = evo.normalize_unit(uh)
                                if un:
                                    units.add(un)

                    specific_tokens -= primary_init_tokens
                    own_ascii_tokens = {
                        folded(m_a)
                        for f in bkt["facts"]
                        for src_s in (f.get("initiative"), f.get("subject"), f.get("value"), f.get("issue_id"), *(f.get("aliases") or ()))
                        if src_s
                        for m_a in re.findall(r"[A-Za-z][A-Za-z0-9]{2,24}", str(src_s))
                    } | {
                        folded(m_a)
                        for a in bkt["antecedents"]
                        for src_s in (a.get("subject"), a.get("key"), a.get("text"), *(a.get("aliases") or ()))
                        if src_s
                        for m_a in re.findall(r"[A-Za-z][A-Za-z0-9]{2,24}", str(src_s))
                    }
                    slot_meta[slot] = {
                        "init_roots": init_roots,
                        "primary_init_tokens": primary_init_tokens,
                        "specific_tokens": specific_tokens,
                        "own_ascii_tokens": own_ascii_tokens,
                        "units": units,
                        "has_progress": any(f.get("modality") == "progress" for f in bkt["facts"]),
                        "has_decision": (
                            bool(bkt["antecedents"])
                            or (slot in src_invalid_map)
                            or any(f.get("modality") in {"confirmed", "proposed", "qualified"} for f in bkt["facts"])
                        ),
                    }

                lt_vid_by_tid = {lt.target_id: lt.target_version_id for lt in lookup_targets}

                _GENERIC_NON_ENTITY_WORDS = _V31_GENERIC_NON_ENTITY_WORDS
                _GENERIC_ASCII_NON_ENTITY_WORDS = _V31_GENERIC_ASCII_NON_ENTITY_WORDS
                # Strictly multi-character (>=2 chars) unambiguous prefix modifiers & suffix domain nouns;
                # NEVER strip single characters ("中"/"上"/"下"/"里"/"的") which would amputate proper names like 中海/上海/中铁/华中/下沙!
                _GENERIC_PREFIX_MODIFIERS = tuple(sorted(
                    {
                        w for w in (
                            "这份", "那份", "本份", "该份", "某份", "这批", "那批", "该批", "本批",
                            "这个", "那个", "哪个", "这套", "那套", "本套", "这项", "那项", "本项",
                            "本场", "本次", "这次", "那次", "最新", "当前", "目前", "现在", "现有",
                            "现行", "相关", "对应", "手头", "上述", "上面", "下面", "如下",
                            "关于", "针对", "对于", "至于", "有关", "核对", "对比", "查看", "检查",
                            "确认", "请问", "之前", "以前", "上次", "上回", "当时", "最近", "今天",
                            "昨天", "刚才", "刚刚", "我们", "咱们", "你们", "他们", "客户",
                            "仅用于", "适用于", "专用于", "面向", "归属",
                        )
                        if len(w) >= 2
                    },
                    key=len,
                    reverse=True,
                ))
                _GENERIC_SUFFIX_NOUNS = tuple(sorted(
                    (
                        {
                            w for w in (
                                "配置清单", "配置表", "规格书", "采集箱", "交换机", "防火墙", "存储库",
                                "服务器", "云服务器", "数据库", "项目", "配置", "清单", "合同", "文档", "文件", "附件",
                                "材料", "单据", "报告", "方案", "应用", "存储", "网络", "专线", "带宽", "网关", "集群",
                                "节点", "设备", "硬件", "软件", "系统", "平台", "服务", "接口", "模块", "组件", "版本",
                                "采购", "订单", "退货", "结算", "预算", "数量", "台数", "容量", "窗口", "周期", "策略",
                                "规则", "权限", "标准", "流程", "样机", "主机", "备机", "机柜", "交付", "部署", "压测",
                                "复测", "超时", "进度", "进展", "定案", "结论", "结果", "记录", "历史", "情况", "原因",
                                "问题", "架构", "一期", "二期", "三期", "首批", "这边", "那边", "方面", "部分", "环境",
                            )
                            if len(w) >= 2
                        }
                        | {w for w in _V31_ENV_CJK_WORDS if len(w) >= 2}
                    ),
                    key=len,
                    reverse=True,
                ))

                def _is_pure_generic_cjk_tail(tail_cjk: str) -> bool:
                    rem = folded(tail_cjk).strip()
                    while rem:
                        if rem in _GENERIC_NON_ENTITY_WORDS:
                            return True
                        hit_suf = next((sf for sf in _GENERIC_SUFFIX_NOUNS if rem.endswith(sf)), None)
                        if not hit_suf:
                            return False
                        rem = rem[:-len(hit_suf)].strip()
                    return True

                def _strip_generic_cjk_affixes(raw_cjk: str, *, strip_openers: bool = True) -> str:
                    cur = folded(raw_cjk).strip()
                    if strip_openers and cur:
                        cur = folded(_strip_conversational_openers(cur)).strip()
                    changed = True
                    while changed and cur:
                        changed = False
                        if cur in _GENERIC_NON_ENTITY_WORDS:
                            return ""
                        if "的" in cur:
                            left_de, right_de = cur.split("的", 1)
                            if len(left_de) >= 2 and right_de and _is_pure_generic_cjk_tail(right_de):
                                cur = left_de.strip()
                                changed = True
                                continue
                        for pref in _GENERIC_PREFIX_MODIFIERS:
                            if cur == pref:
                                return ""
                            if cur.startswith(pref) and len(cur) - len(pref) >= 2:
                                cur = cur[len(pref):].strip()
                                if strip_openers and cur:
                                    cur = folded(_strip_conversational_openers(cur)).strip()
                                changed = True
                                break
                        if changed:
                            continue
                        for suf in _GENERIC_SUFFIX_NOUNS:
                            if cur == suf:
                                return ""
                            if cur.endswith(suf) and len(cur) - len(suf) >= 2:
                                cur = cur[:-len(suf)].strip()
                                changed = True
                                break
                    return cur if 2 <= len(cur) <= 12 and cur not in _GENERIC_NON_ENTITY_WORDS else ""

                def _extract_valid_ascii_entities(raw_str):
                    out = set()
                    if not raw_str:
                        return out
                    # Strip matched complete ASCII environment phrases FIRST (e.g. `private-cloud`, `public cloud`, `dr-site`)
                    # so environment phrases are NEVER split into `private`/`public` while standalone `Private 项目` is preserved!
                    cleaned_ascii_src = _V31_ASCII_ENV_PHRASE_STRIP_RE.sub(" ", str(raw_str))
                    # Match 2..24 char ASCII proper/code names (e.g. "AB", "X1", "Starbridge", "Private") even adjacent to CJK!
                    for m_a in re.findall(r"(?<![A-Za-z0-9])[A-Za-z][A-Za-z0-9_-]{1,23}(?![A-Za-z0-9])", cleaned_ascii_src):
                        f_whole = folded(m_a).strip()
                        if f_whole in _GENERIC_ASCII_NON_ENTITY_WORDS:
                            continue
                        for part in re.split(r"[_-]+", m_a):
                            fa = folded(part).strip()
                            if (
                                len(fa) < 2
                                or fa in _GENERIC_ASCII_NON_ENTITY_WORDS
                                or re.fullmatch(r"v\d+", fa)
                                or re.fullmatch(r"\d+[a-z]*", fa)
                            ):
                                continue
                            out.add(fa)
                    return out

                # Collect known workspace entities across slots, meetings, issues (incl. forgotten), and local materials
                workspace_other_entities = set()
                for m_row in bm._project_rows(db, "wb_meeting", project):
                    if not isinstance(m_row, dict):
                        continue
                    m_title = (m_row.get("title") or "").strip()
                    if m_title:
                        for m_cand in re.findall(r"^([\u4e00-\u9fff]{2,12}?)(?:项目|配置|清单|定案|评审|周会|同步|架构|讨论|复盘|方案|上线|验收|采购|二期|一期|历史|早期|扩容|部署|服务器|网关|样机)", m_title):
                            cl = _strip_generic_cjk_affixes(m_cand)
                            if cl:
                                workspace_other_entities.add(cl)
                        workspace_other_entities.update(_extract_valid_ascii_entities(m_title))
                for iss_row in bm._project_rows(db, "wb_memory_issue", project):
                    if not isinstance(iss_row, dict):
                        continue
                    for raw_ie in (iss_row.get("initiative"), iss_row.get("subject"), (iss_row.get("id") or "").split(":", 1)[0]):
                        ie = bm._normalize_entity_root(raw_ie)
                        if ie and ie != "unassigned" and len(folded(ie)) >= 2 and folded(ie) not in _GENERIC_NON_ENTITY_WORDS:
                            workspace_other_entities.add(folded(ie))
                        workspace_other_entities.update(_extract_valid_ascii_entities(raw_ie))
                for (mat_fn,) in db.execute(
                    """SELECT m.file_name FROM wb_local_material AS m
                       JOIN records AS rm ON rm.kind='wb_meeting' AND rm.id=m.meeting_id
                       WHERE json_extract(rm.data,'$.project_id')=?""",
                    (project,),
                ).fetchall():
                    if mat_fn:
                        for fn_cand in re.findall(r"^([\u4e00-\u9fff]{2,12}?)(?:项目|配置|清单|合同|方案|文档|_|-|\.)", str(mat_fn).strip()):
                            cl = _strip_generic_cjk_affixes(fn_cand)
                            if cl:
                                workspace_other_entities.add(cl)
                        workspace_other_entities.update(_extract_valid_ascii_entities(mat_fn))

                all_known_vocab = (
                    {r for sm in slot_meta.values() for r in sm["init_roots"] if r and r not in _GENERIC_NON_ENTITY_WORDS}
                    | {t for sm in slot_meta.values() for t in sm["primary_init_tokens"] if t and t not in _GENERIC_NON_ENTITY_WORDS}
                    | {e for e in workspace_other_entities if e and e not in _GENERIC_NON_ENTITY_WORDS and e not in _GENERIC_ASCII_NON_ENTITY_WORDS}
                )

                _SENTENCE_SPLIT_RE = re.compile(
                    r"[。？！?!；;\n]+|(?:和|与|跟|同)(?=会议|会上|文档|合同|清单|配置|之前|上次)"
                )
                _CLAUSE_SPLIT_RE = re.compile(
                    r"[，,。？！?!；;：:、\s《》「」『』“”\"'（）()\[\]]+|(?:和|与|跟|同)(?=会议|会上|文档|合同|清单|配置|之前|上次)"
                )
                _REL_CLAUSE_VERB_TAIL_RE = re.compile(
                    r"(?:说|定|讲|提|写|记|载|列|标|改|选|用|买|采|批|审|签|发|走|跑|定下|拍板|约定|决定|讨论|记录|记载|提到|规定|确认|批准|同意)$"
                )
                _NON_SUBJECT_AFTER_DE_RE = re.compile(r"^(?:一样|一致|不同|区别|差异|时候|话|吗|呢|吧)")
                _POSSESSIVE_HEAD_RE = re.compile(
                    r"^(?:请问|问一下|关于|针对|对于|核对|对比|查看|检查|确认)?([\u4e00-\u9fff]{2,14}?)的([\u4e00-\u9fffA-Za-z0-9]{1,8})"
                )
                _PREDICATE_HEAD_RE = re.compile(
                    r"^(?:请问|问一下|关于|针对|对于|核对|对比|查看|检查|确认)?"
                    r"([\u4e00-\u9fff]{2,14}?)"
                    r"(?:项目|配置清单|配置表|配置|清单|合同|规格书|架构|方案|部署|样机|系统|网关|集群|专线|服务器|存储|采集箱|"
                    r"二期|一期|三期|之前|以前|上次|是不是|历次变更|历次|怎么演进|变化过程|为什么改|定过)"
                )
                _PAUSED_PREDICATE_HEAD_RE = re.compile(
                    r"^(?:关于|针对|对于|至于|有关|核对|对比|查看|检查|确认)?"
                    r"([\u4e00-\u9fff]{2,14}?)"
                    r"[，,、：:\s—\-]+"
                    r"(?:(?:这边|那边|这里|那里)?(?:的)?"
                    r"(?:生产环境|测试环境|预发环境|开发环境|线上环境|线下环境|本地环境|正式环境|"
                    r"项目|配置清单|配置表|配置|清单|合同|规格书|服务器|网关|集群|专线|存储|数据库|样机|二期|一期|三期)?"
                    r"(?:之前|以前|上次|上回|是不是|定过|现在|目前|当前|最新|历次变更|历次|怎么演进|变化过程|为什么改|部署完成了吗|部署进展|复测通过了吗)"
                    r"|(?:配置清单|配置表|清单|合同|规格书))"
                )

                _QUERY_PREDICATE_ANCHOR_RE = re.compile(
                    r"之前|以前|上次|上回|是不是|定过|历次变更|历次|怎么演进|变化过程|为什么改|"
                    r"部署完成了吗|部署进展|复测通过了吗|配置清单|配置表|清单|合同|规格书|"
                    r"一样|一致|不同|区别|差异"
                )
                _PRE_SEG_DISCOURSE_RE = re.compile(
                    r"为什么|怎么|如何|是不是|有没有|能不能|可不可以|开会|会上|刚才|刚刚|今天|昨天|最近"
                )
                _OWNERSHIP_PHRASE_RE = re.compile(
                    r"(?:仅用于|专用于|适用于|用于|面向|归属(?:于)?)([\u4e00-\u9fff]{2,12}?)(?:项目|系统|集群|工程|服务器|配置|清单|$)"
                )

                def _extract_named_entities(raw_text: str, *, is_filename: bool = False) -> set[str]:
                    """Extract explicit CJK (2..12 chars, incl. possessive, arbitrary comma pauses) & ASCII (2..24 chars) project entities."""
                    ents: set[str] = set()
                    if not raw_text:
                        return ents
                    base_text = (
                        re.sub(r"(?:\.[A-Za-z0-9]{1,6})+$", "", str(raw_text).strip())
                        if is_filename
                        else _strip_conversational_openers(str(raw_text))
                    )
                    if not base_text:
                        return ents
                    f_all = folded(base_text)
                    # 1. Exact known entity vocabulary match
                    for kv in all_known_vocab:
                        if kv.isascii():
                            if re.search(rf"(?<![a-z0-9]){re.escape(kv)}(?![a-z0-9])", f_all):
                                ents.add(kv)
                        elif len(kv) >= 2 and kv in f_all:
                            ents.add(kv)
                    # 2. ASCII proper/code names (2..24 chars, e.g. "AB", "X1", "Starbridge")
                    ents.update(_extract_valid_ascii_entities(base_text))
                    # 3. Filename prefix extraction when `is_filename=True`
                    if is_filename:
                        for fn_m in re.findall(r"^([\u4e00-\u9fff]{2,12}?)(?:项目|配置清单|配置表|配置|清单|合同|规格书|方案|文档|_|-|$)", base_text):
                            cl = _strip_generic_cjk_affixes(fn_m, strip_openers=False)
                            if cl:
                                ents.add(cl)
                    # 4a. Multi-pause pre-predicate segment scan (B5-R1: supports single, double, or N comma/colon pauses
                    # such as "请问下沙，之前定过几台？" and "蓝海，生产环境，之前定过几台？")
                    if not is_filename:
                        unquoted = re.sub(r"[《》「」『』“”\"']", "", base_text)
                        for sent_seg in _SENTENCE_SPLIT_RE.split(unquoted):
                            sent_clean = _strip_conversational_openers(sent_seg)
                            if not sent_clean:
                                continue
                            m_pause = _PAUSED_PREDICATE_HEAD_RE.match(sent_clean)
                            if m_pause and not _REL_CLAUSE_VERB_TAIL_RE.search(m_pause.group(1)):
                                cl = _strip_generic_cjk_affixes(m_pause.group(1), strip_openers=True)
                                if cl and not _REL_CLAUSE_VERB_TAIL_RE.search(cl):
                                    ents.add(cl)
                            sub_segs = [s.strip() for s in re.split(r"[，,、：:\s—\-]+", sent_clean) if s.strip()]
                            if len(sub_segs) >= 2:
                                pred_indices = [idx for idx, seg in enumerate(sub_segs) if _QUERY_PREDICATE_ANCHOR_RE.search(seg)]
                                if pred_indices:
                                    for pre_seg in sub_segs[:pred_indices[0]]:
                                        ps = _strip_conversational_openers(pre_seg)
                                        if not ps or _REL_CLAUSE_VERB_TAIL_RE.search(ps) or _PRE_SEG_DISCOURSE_RE.search(ps):
                                            continue
                                        m_pre_pos = _POSSESSIVE_HEAD_RE.match(ps)
                                        if (
                                            m_pre_pos
                                            and not _REL_CLAUSE_VERB_TAIL_RE.search(m_pre_pos.group(1))
                                            and not _NON_SUBJECT_AFTER_DE_RE.match(m_pre_pos.group(2))
                                        ):
                                            cl_p = _strip_generic_cjk_affixes(m_pre_pos.group(1), strip_openers=True)
                                            if cl_p and not _REL_CLAUSE_VERB_TAIL_RE.search(cl_p):
                                                ents.add(cl_p)
                                            continue
                                        if re.fullmatch(r"[\u4e00-\u9fff]{2,14}", ps):
                                            cl_s = _strip_generic_cjk_affixes(ps, strip_openers=True)
                                            if cl_s and not _REL_CLAUSE_VERB_TAIL_RE.search(cl_s):
                                                ents.add(cl_s)
                    # 4b. Structural CJK possessive (`<实体>的<主体>`), predicate/noun-head, and ownership phrase extraction
                    for clause in _CLAUSE_SPLIT_RE.split(base_text):
                        clause_clean = clause if is_filename else _strip_conversational_openers(clause)
                        if not clause_clean:
                            continue
                        m_pos = _POSSESSIVE_HEAD_RE.match(clause_clean)
                        if (
                            m_pos
                            and not _REL_CLAUSE_VERB_TAIL_RE.search(m_pos.group(1))
                            and not _NON_SUBJECT_AFTER_DE_RE.match(m_pos.group(2))
                        ):
                            cl = _strip_generic_cjk_affixes(m_pos.group(1), strip_openers=(not is_filename))
                            if cl and not _REL_CLAUSE_VERB_TAIL_RE.search(cl):
                                ents.add(cl)
                        m_pred = _PREDICATE_HEAD_RE.match(clause_clean)
                        if m_pred and not _REL_CLAUSE_VERB_TAIL_RE.search(m_pred.group(1)):
                            cl = _strip_generic_cjk_affixes(m_pred.group(1), strip_openers=(not is_filename))
                            if cl and not _REL_CLAUSE_VERB_TAIL_RE.search(cl):
                                ents.add(cl)
                        if not is_filename:
                            for own_m in _OWNERSHIP_PHRASE_RE.findall(clause_clean):
                                cl_o = _strip_generic_cjk_affixes(own_m, strip_openers=False)
                                if cl_o and not _REL_CLAUSE_VERB_TAIL_RE.search(cl_o):
                                    ents.add(cl_o)
                    # Deduplicate superstrings if a shorter canonical root of the same entity is already present (e.g. "星桥" vs "星桥服务器")
                    pruned = set(ents)
                    for e_long in list(pruned):
                        if not e_long.isascii() and any(e_short != e_long and not e_short.isascii() and len(e_short) >= 2 and e_long.startswith(e_short) for e_short in ents):
                            if e_long not in all_known_vocab:
                                pruned.discard(e_long)
                    return pruned

                def _entity_token_matches(e1: str, e2: str) -> bool:
                    if e1 == e2:
                        return True
                    if not e1.isascii() and not e2.isascii() and min(len(e1), len(e2)) >= 2:
                        return e1 in e2 or e2 in e1
                    return False

                def _entity_sets_compatible(ents_a: set[str], ents_b: set[str]) -> bool:
                    """Strong entity consistency: when both sets are non-empty, they MUST share at least one matching entity."""
                    if not ents_a or not ents_b:
                        return True
                    return any(_entity_token_matches(ea, eb) for ea in ents_a for eb in ents_b)

                def _slot_entity_set(s_k) -> set[str]:
                    sm = slot_meta[s_k]
                    return {e for e in (*sm["init_roots"], *sm["primary_init_tokens"], *sm["own_ascii_tokens"]) if e}

                _DOC_EXCEPT_OUTSIDE_RE = re.compile(
                    r"除(?:了)?([\u4e00-\u9fffA-Za-z0-9_-]{2,16}?)(?:项目|系统|工程|集群|配置|清单)?(?:以外|之外|外)"
                )
                _DOC_CLAUSE_SPLIT_RE = re.compile(
                    r"[，,。？！?!；;\n（）()\[\]]+|(?:但|而|且|并|同时)(?=(?:严禁|禁止|不得|不可|切勿|请勿|勿|非|不适用|不用于|不能用于|不含|不包括|排除))"
                )
                _DOC_EXCLUSION_CUE_RE = re.compile(
                    r"(?:严禁(?:用于|使用|套用|混用)?|禁止(?:用于|使用|套用|混用)?|"
                    r"不得(?:用于|使用|套用|混用)?|不可(?:用于|使用|套用|混用)?|"
                    r"切勿(?:用于|使用)?|请勿(?:用于|使用)?|勿(?:用于|使用)|"
                    r"不适用(?:于)?|不用于|不能用于|不属于|不涉及|不含|不包括|排除了?|"
                    r"非(?=[\u4e00-\u9fffA-Za-z0-9]{2,14}(?:项目|专用|配置|清单|合同|系统|集群)))"
                )

                def _analyze_doc_entities(dm: dict, full_passage_text: str = "") -> tuple[set[str], set[str], set[str], str]:
                    """Two-layer document entity analysis (B5-b & B5-R2):
                    1. `title_ents` from `file_name` and doc `title` ONLY (NEVER host `meeting_title`!).
                       When `title_ents` is non-empty, `owner_ents = title_ents` (never diluted by body mentions!).
                    2. Scan full `passage_text` for exclusion/prohibition clauses (`严禁用于青杉项目`, `不适用于...`, `除...外`)
                       into `excluded_ents`, and strip excluded clauses before extracting `body_pos_ents` for generic filenames.
                    """
                    title_ents: set[str] = set()
                    title_ents.update(_extract_named_entities(dm.get("file_name", ""), is_filename=True))
                    if dm.get("title"):
                        title_ents.update(_extract_named_entities(dm.get("title", ""), is_filename=True))

                    excluded_ents: set[str] = set()
                    working_body = str(full_passage_text or dm.get("quote", "") or "")
                    for ex_m in _DOC_EXCEPT_OUTSIDE_RE.finditer(working_body):
                        ex_span = ex_m.group(1)
                        excluded_ents.update(_extract_named_entities(ex_span, is_filename=False))
                        cl_ex = _strip_generic_cjk_affixes(ex_span, strip_openers=False)
                        if cl_ex:
                            excluded_ents.add(cl_ex)
                    working_body = _DOC_EXCEPT_OUTSIDE_RE.sub("，", working_body)

                    pos_clauses: list[str] = []
                    for sc_text in _DOC_CLAUSE_SPLIT_RE.split(working_body):
                        sc_clean = sc_text.strip()
                        if not sc_clean:
                            continue
                        m_cue = _DOC_EXCLUSION_CUE_RE.search(sc_clean)
                        if m_cue:
                            pos_prefix = sc_clean[:m_cue.start()].strip()
                            if pos_prefix:
                                pos_clauses.append(pos_prefix)
                            neg_tail = sc_clean[m_cue.end():].strip()
                            if neg_tail:
                                excluded_ents.update(_extract_named_entities(neg_tail, is_filename=False))
                                for neg_cjk in re.findall(
                                    r"^([\u4e00-\u9fff]{2,12}?)(?:项目|系统|工程|集群|配置|清单|服务器|专用|$)",
                                    re.sub(r"^[：:\s《》「」『』“”\"']+", "", neg_tail),
                                ):
                                    cl_neg = _strip_generic_cjk_affixes(neg_cjk, strip_openers=False)
                                    if cl_neg and not _REL_CLAUSE_VERB_TAIL_RE.search(cl_neg):
                                        excluded_ents.add(cl_neg)
                        else:
                            pos_clauses.append(sc_clean)

                    positive_body_text = "；".join(pos_clauses)
                    if title_ents:
                        owner_ents = set(title_ents)
                    else:
                        body_pos_ents = _extract_named_entities(positive_body_text, is_filename=False)
                        # Only filter against `excluded_ents` when `excluded_ents` is non-empty!
                        # (`_entity_sets_compatible({e}, set())` returns True on empty sets!)
                        owner_ents = {
                            e for e in body_pos_ents
                            if not (excluded_ents and _entity_sets_compatible({e}, excluded_ents))
                        }
                    return owner_ents, title_ents, excluded_ents, positive_body_text

                def _extract_doc_entities(dm: dict, full_passage_text: str = "") -> set[str]:
                    owner_ents, _, _, _ = _analyze_doc_entities(dm, full_passage_text)
                    return owner_ents

                def _run_evo_candidate_scan(text_to_scan):
                    exact_scores = {}
                    hard_excl = set()
                    if evo is None or not lookup_targets or not hasattr(evo, "select_candidates"):
                        return exact_scores, hard_excl
                    sel = evo.select_candidates(text_to_scan, lookup_targets, project_id=project, recipient_id=rid)
                    for hit in sel.matched:
                        meta = target_meta.get(hit.target.target_version_id)
                        if meta and hit.level == "exact":
                            s_k = meta["slot"]
                            exact_scores[s_k] = max(exact_scores.get(s_k, 0.0), float(hit.score))
                    for exc in sel.excluded:
                        vid = lt_vid_by_tid.get(exc.target_id)
                        meta = target_meta.get(vid) if vid else None
                        if meta and exc.exclude_reason in {
                            "initiative_conflict",
                            "environment_conflict",
                            "subscope_conflict",
                            "action_conflict",
                            "unit_incompatible",
                            "unit_conflict",
                        }:
                            hard_excl.add(meta["slot"])
                    return exact_scores, hard_excl

                def _query_names_unmatched_entity(primary_query: str) -> bool:
                    q_ents = _extract_named_entities(primary_query, is_filename=False)
                    if not q_ents:
                        return False
                    all_slot_ents = {e for s_k in raw_buckets for e in _slot_entity_set(s_k)}
                    if not all_slot_ents:
                        return True
                    return not _entity_sets_compatible(q_ents, all_slot_ents)

                def _select_matching_slots(
                    primary_query,
                    *,
                    fallback_doc_text="",
                    query_entities=None,
                    doc_entities=None,
                    doc_excluded_entities=None,
                    allow_single_init_fallback=False,
                    prefer_progress=False,
                    require_decision=False,
                ):
                    if not raw_buckets:
                        return []
                    q_ents = _extract_named_entities(primary_query, is_filename=False) if query_entities is None else set(query_entities)
                    d_ents = set(doc_entities or ())
                    d_excl = set(doc_excluded_entities or ())
                    # Strong three-set consistency (B5 & B5-R2): reject any query/document entity conflict or exclusion!
                    if q_ents and d_excl and _entity_sets_compatible(q_ents, d_excl):
                        return []
                    if q_ents and d_ents and not _entity_sets_compatible(q_ents, d_ents):
                        return []

                    pq_fold = folded(primary_query)
                    pq_exact, pq_excl = _run_evo_candidate_scan(primary_query)
                    combined_text = f"{primary_query} {fallback_doc_text}".strip() if fallback_doc_text else primary_query
                    comb_exact, comb_excl = _run_evo_candidate_scan(combined_text) if fallback_doc_text else (pq_exact, pq_excl)

                    # 1. Strict three-set initiative isolation (`query_entities` / `doc_entities` / `slot_entities`)
                    used_single_fallback = False
                    required_entities = q_ents if q_ents else d_ents
                    if required_entities:
                        # Explicit entity present in query or document -> single-project fallback is STRICTLY FORBIDDEN!
                        init_slots = [
                            s for s in raw_buckets
                            if _entity_sets_compatible(required_entities, _slot_entity_set(s))
                            and (not q_ents or _entity_sets_compatible(q_ents, _slot_entity_set(s)))
                            and (not d_ents or _entity_sets_compatible(d_ents, _slot_entity_set(s)))
                            and not (d_excl and _entity_sets_compatible(d_excl, _slot_entity_set(s)))
                        ]
                    else:
                        # `query_entities` and `doc_entities` are BOTH empty: check direct literal token match first, then guarded sole-project fallback
                        direct_init_slots = [
                            s for s, sm in slot_meta.items()
                            if (s in pq_exact or any(tok in pq_fold for tok in sm["primary_init_tokens"]))
                            and not (d_excl and _entity_sets_compatible(d_excl, _slot_entity_set(s)))
                        ]
                        if direct_init_slots:
                            matched_roots = {r for s in direct_init_slots for r in slot_meta[s]["init_roots"] if r}
                            init_slots = [
                                s for s in raw_buckets
                                if ((slot_meta[s]["init_roots"] & matched_roots) or s in direct_init_slots)
                                and not (d_excl and _entity_sets_compatible(d_excl, _slot_entity_set(s)))
                            ] if matched_roots else direct_init_slots
                        else:
                            all_roots = {r for sm in slot_meta.values() for r in sm["init_roots"] if r}
                            in_meeting_deictic_only = bool(
                                not fallback_doc_text
                                and (turn.scope or session.origin)
                                and re.search(r"刚才|刚刚|这会儿|刚说", primary_query)
                                and not re.search(r"之前|以前|上次|上回|历次|过去", primary_query)
                            )
                            if allow_single_init_fallback and len(all_roots) == 1 and not in_meeting_deictic_only:
                                init_slots = [
                                    s for s in raw_buckets
                                    if not (d_excl and _entity_sets_compatible(d_excl, _slot_entity_set(s)))
                                ]
                                used_single_fallback = True
                            else:
                                init_slots = []

                    if not init_slots:
                        return []

                    # 2. Disambiguate issue/aspect/scope within the matched initiative (single-source `_V31_ENV_CANONICAL_FAMILIES`)
                    cue_fold = folded(combined_text)
                    known_slot_scopes = {s[2] for s in init_slots if s[2]}
                    q_scope_families = _detect_v31_scope_families(primary_query)
                    if not q_scope_families and fallback_doc_text:
                        q_scope_families = _detect_v31_scope_families(fallback_doc_text)
                    q_scope_aliases = _detect_v31_scope_aliases(primary_query)
                    if not q_scope_aliases and fallback_doc_text:
                        q_scope_aliases = _detect_v31_scope_aliases(fallback_doc_text)
                    if not q_scope_aliases:
                        hit_known_scopes = [ks for ks in known_slot_scopes if len(ks) >= 2 and folded(ks) in pq_fold]
                        if len(hit_known_scopes) == 1:
                            q_scope_aliases = frozenset({hit_known_scopes[0], folded(hit_known_scopes[0])})
                    q_units = set()
                    if evo is not None and hasattr(evo, "_UNIT_SCAN_RE") and hasattr(evo, "normalize_unit"):
                        for uh in evo._UNIT_SCAN_RE.findall(combined_text):
                            un = evo.normalize_unit(uh)
                            if un:
                                q_units.add(un)
                    inferred_asp = ""
                    if evo is not None and hasattr(evo, "normalize_aspect_key") and combined_text:
                        try:
                            raw_inf = evo.normalize_aspect_key(combined_text, value=combined_text)
                        except ValueError:
                            raw_inf = ""
                        if raw_inf and raw_inf not in {"general", "unspecified", "value"}:
                            inferred_asp = bm._normalize_aspect_slot(raw_inf)

                    scored = []
                    for s in init_slots:
                        s_scp_raw = str(s[2] or "").strip()
                        s_scp_fold = folded(s_scp_raw).strip()
                        if s_scp_fold not in _V31_GENERAL_SCOPE_TOKENS:
                            slot_scope_families = _detect_v31_scope_families(s_scp_raw)
                            # Hard environment conflict exclusion BEFORE scoring (Major 1):
                            # never let a high project/aspect/unit match score override a conflicting explicit environment!
                            if q_scope_families and slot_scope_families and not (q_scope_families & slot_scope_families):
                                continue
                            if q_scope_aliases and (slot_scope_families or "环境" in s_scp_fold):
                                if s_scp_raw not in q_scope_aliases and s_scp_fold not in q_scope_aliases:
                                    continue

                        sm = slot_meta[s]
                        sc = 0.0
                        spec_hits = 0
                        if s in comb_exact:
                            sc += 12.0 + comb_exact[s]
                            spec_hits += 1
                        if s in comb_excl and s not in comb_exact:
                            sc -= 40.0
                        if any(tok in cue_fold for tok in sm["specific_tokens"]):
                            sc += 8.0
                            spec_hits += 1
                        if inferred_asp and inferred_asp not in {"general", "unspecified", "value"} and s[1] == inferred_asp:
                            sc += 6.0
                            spec_hits += 1
                        if q_units and sm["units"] and evo is not None and hasattr(evo, "units_comparable"):
                            if any(evo.units_comparable(qu, su) for qu in q_units for su in sm["units"]):
                                sc += 5.0
                                spec_hits += 1
                            else:
                                sc -= 25.0
                        if q_scope_aliases:
                            if s_scp_raw in q_scope_aliases or s_scp_fold in q_scope_aliases:
                                sc += 4.0
                                spec_hits += 1
                            elif s_scp_fold not in _V31_GENERAL_SCOPE_TOKENS:
                                sc -= 25.0
                        if prefer_progress:
                            if sm["has_progress"]:
                                sc += 10.0
                                spec_hits += 1
                        elif require_decision:
                            if sm["has_decision"]:
                                sc += 3.0
                            elif sm["has_progress"]:
                                sc -= 10.0
                        scored.append((sc, spec_hits, s))

                    scored.sort(key=lambda item: (-item[0], -item[1], item[2]))
                    # When inside a meeting scope and relying purely on single-initiative fallback (no entity named),
                    # require at least 1 issue/aspect/unit cue match so unrelated in-meeting questions fall back to transcript Q&A!
                    if used_single_fallback and not fallback_doc_text and (turn.scope or session.origin):
                        if not any(item[1] > 0 for item in scored):
                            return []
                    pos = [item for item in scored if item[0] > 0]
                    if pos:
                        if any(item[1] > 0 for item in pos):
                            spec_pos = [item for item in pos if item[1] > 0]
                            top_sc = spec_pos[0][0]
                            return [item[2] for item in spec_pos if item[0] >= top_sc - 5.0]
                        return [item[2] for item in pos]
                    # If only 1 slot exists for this initiative and it had no environment/sub-scope conflict, allow it for evolution queries
                    if (
                        len(scored) == 1
                        and not fallback_doc_text
                        and (
                            not q_scope_aliases
                            or scored[0][2][2] == ""
                            or scored[0][2][2] in q_scope_aliases
                            or folded(scored[0][2][2]).strip() in q_scope_aliases
                        )
                    ):
                        return [scored[0][2]]
                    return []

                def _fact_ts(fact_doc):
                    raw_t = fact_doc.get("effective_from") or fact_doc.get("occurred_at") or fact_doc.get("known_at")
                    if evo is not None and hasattr(evo, "parse_time_point") and raw_t:
                        pt = evo.parse_time_point(str(raw_t))
                        if pt is not None:
                            return pt.instant.timestamp()
                    return None

                def _authorize_and_settle_slot(slot, purpose):
                    bkt = raw_buckets.get(slot, {"antecedents": [], "facts": []})
                    is_cleaning = (
                        slot[0] in cleaning_issues
                        or any((f.get("issue_id") or "") in cleaning_issues or f.get("id") in cleaning_issues for f in bkt["facts"])
                        or any(a["id"] in cleaning_issues or a["issue_slot"] in cleaning_issues for a in bkt["antecedents"])
                    )
                    if is_cleaning:
                        return {"slot": slot, "cleaning": True}

                    pending_list = []
                    seen_pend = set()
                    excl_cnt = 0
                    allowed_ants = []
                    for a in bkt["antecedents"]:
                        a_mids = a.get("source_meeting_ids") or []
                        if not a_mids:
                            a_refs = bm._serialize_fact_source_refs_in(db, project, a, generation="v10")
                            if a_refs:
                                allowed_ants.append((a, a_refs))
                        else:
                            ok_mids = set()
                            for m_id in a_mids:
                                a_st, m_obj = self._v31_meeting_auth_state(db, principal, session, turn, m_id, rid, purpose)
                                if a_st == "allowed":
                                    ok_mids.add(m_id)
                                elif a_st == "excluded":
                                    excl_cnt += 1
                                elif a_st == "ask_pending" and m_id not in seen_pend:
                                    seen_pend.add(m_id)
                                    pending_list.append({
                                        "meeting_id": m_id,
                                        "title": (m_obj or {}).get("title") or m_id,
                                        "purpose": purpose,
                                        "turn_id": turn.id,
                                    })
                            if ok_mids:
                                a_refs = [
                                    r for r in bm._serialize_fact_source_refs_in(db, project, a, generation="v10")
                                    if not r.get("meeting_id") or r["meeting_id"] in ok_mids
                                ]
                                if a_refs:
                                    allowed_ants.append((a, a_refs))

                    allowed_facts = []
                    sorted_slot_facts = sorted(
                        bkt["facts"],
                        key=lambda x: (x.get("occurred_at") or x.get("effective_from") or "", x.get("known_at") or "", x["id"]),
                    )
                    for f in sorted_slot_facts:
                        m_id = f.get("meeting_id") or ""
                        a_st, m_obj = self._v31_meeting_auth_state(db, principal, session, turn, m_id, rid, purpose)
                        if a_st == "allowed":
                            f_refs = bm._serialize_fact_source_refs_in(db, project, f, generation="v11")
                            allowed_facts.append((f, f_refs, m_obj))
                        elif a_st == "excluded":
                            excl_cnt += 1
                        elif a_st == "ask_pending" and m_id not in seen_pend:
                            seen_pend.add(m_id)
                            pending_list.append({
                                "meeting_id": m_id,
                                "title": (m_obj or {}).get("title") or m_id,
                                "purpose": purpose,
                                "turn_id": turn.id,
                            })

                    slot_source_invalid = (
                        (slot in src_invalid_map)
                        or any(not f_refs and f.get("modality") == "confirmed" for f, f_refs, _ in allowed_facts)
                    )
                    valid_facts = [f for f, f_refs, _ in allowed_facts if f_refs]

                    # F2 / M38 manual v10 protection vs strictly newer trusted v11 explicit replacement
                    surviving_ants = []
                    retired_ants = []
                    for a, a_refs in allowed_ants:
                        a_ts = float(a.get("asserted_at") or 0.0)
                        if a_ts <= 0 and a.get("effective_on") and evo is not None and hasattr(evo, "parse_time_point"):
                            pt_a = evo.parse_time_point(str(a["effective_on"]), end_of_day_if_date=True)
                            if pt_a is not None:
                                a_ts = pt_a.instant.timestamp()
                        a_mids_set = set(a.get("source_meeting_ids") or ())
                        ret_rel = None
                        for vf in valid_facts:
                            if (
                                vf.get("modality") != "confirmed"
                                or vf.get("conditions_complete") is False
                                or vf.get("chapter_complete") is False
                                or not bm._fact_has_trusted_effective_window(vf)
                            ):
                                continue
                            vf_ts = _fact_ts(vf)
                            vf_eff = bm._date_prefix(vf.get("effective_from") or vf.get("occurred_at"), "")
                            for ch in vf.get("changes") or ():
                                rel = ch.get("relation")
                                tgt = ch.get("target")
                                if rel not in {"replace", "revoke"}:
                                    continue
                                if a["curated"]:
                                    # F2 / M38 (aligned with business_memory.py): automatic `origin == "learned"` v11 facts
                                    # NEVER pre-retire owner manual/corrected v10 cards!
                                    if vf.get("origin") in {"manual", "corrected"} and (tgt == a["id"] or (vf_ts is not None and vf_ts > a_ts)):
                                        ret_rel = rel
                                        break
                                else:
                                    if tgt == a["id"] or (not a.get("effective_on") or (vf_eff and vf_eff >= a["effective_on"])):
                                        ret_rel = rel
                                        break
                            if ret_rel:
                                break
                        if ret_rel:
                            retired_ants.append((a, a_refs, ret_rel))
                        else:
                            surviving_ants.append((a, a_refs))

                    resolved = bm._settle_slot_items(
                        antecedents=[a for a, _ in surviving_ants],
                        facts=valid_facts,
                        retired_map=retired_map,
                        eff_day=eff_day,
                        slot_key=slot,
                    )
                    if slot_source_invalid:
                        resolved = {**resolved, "status": "source_invalidated", "active": None}

                    return {
                        "slot": slot,
                        "cleaning": False,
                        "source_invalidated": slot_source_invalid,
                        "resolved": resolved,
                        "allowed_ants": surviving_ants,
                        "retired_ants": retired_ants,
                        "allowed_facts": allowed_facts,
                        "pending_meetings": pending_list,
                        "excluded_count": excl_cnt,
                    }

                return (
                    raw_buckets,
                    _select_matching_slots,
                    _authorize_and_settle_slot,
                    _query_names_unmatched_entity,
                    _extract_named_entities,
                    _analyze_doc_entities,
                    _entity_token_matches,
                    _entity_sets_compatible,
                )

            # 3) Multi-Source Comparison (Local Attached Document/PDF vs Historical Meeting, §07.4 / M16 / B5c / F2 / F5)
            if is_multisource:
                turn.purpose = "multisource_ask"
                if consent_mode != "enabled" or not eff_caps.get("ask_evolution"):
                    return self._finalize_v31_local_turn(
                        db, principal, session, turn,
                        answer="当前沿用原有范围，尚未开启跨会辅助；无法将文档与跨会历史定案并列核对。",
                        structured={
                            "ask_kind": "multisource_blocked_consent",
                            "consent_required": True,
                            "consent_mode": consent_mode,
                        },
                        requires_cross_meeting_assist=False,
                    )
                scope_mid = turn.scope or session.origin

                def _doc_meeting_allowed(d_mid: str) -> bool:
                    d_m = bm._meeting(db, project, d_mid)
                    if not d_m or d_m.get("state") not in {"active", "ended"} or d_m.get("mode") == "demo":
                        return False
                    if self.wb._is_meeting_local_only_active(d_m) or self.wb._has_unapproved_local_only_segments(d_m):
                        return False
                    d_src = bm._read(db, "wb_business_memory_source", f"{project}:{d_mid}")
                    if d_src and (d_src.get("excluded") or d_src.get("reopen_id")):
                        return False
                    if d_mid == scope_mid and self._meeting_binding_matches(session, turn, d_m):
                        return True
                    if d_m.get("state") != "ended":
                        return d_mid == scope_mid
                    _, d_granted, d_excluded = self._history_policy(db, principal, d_mid, rid, meeting=d_m)
                    if d_excluded:
                        return False
                    if d_mid == scope_mid or d_granted or self._has_turn_one_time_grant(turn, d_mid, "multisource_ask"):
                        return True
                    return False

                allowed_docs = []
                had_raw_docs = False
                if scope_mid:
                    raw_mat_rows = db.execute(
                        """SELECT m.doc_id, m.file_name, m.meeting_id
                           FROM wb_local_material AS m
                           WHERE m.meeting_id=? AND EXISTS (
                               SELECT 1 FROM wb_local_passage AS p
                               WHERE p.meeting_id=m.meeting_id AND p.doc_id=m.doc_id
                           )
                           ORDER BY m.created_at ASC LIMIT 12""",
                        (scope_mid,),
                    ).fetchall()
                    had_raw_docs = bool(raw_mat_rows)
                    if raw_mat_rows and _doc_meeting_allowed(scope_mid):
                        allowed_docs.extend(raw_mat_rows)
                else:
                    raw_mat_rows = db.execute(
                        """SELECT m.doc_id, m.file_name, m.meeting_id
                           FROM wb_local_material AS m
                           JOIN records AS rm ON rm.kind='wb_meeting' AND rm.id=m.meeting_id
                           WHERE json_extract(rm.data,'$.project_id')=?
                             AND EXISTS (
                                 SELECT 1 FROM wb_local_passage AS p
                                 WHERE p.meeting_id=m.meeting_id AND p.doc_id=m.doc_id
                             )
                           ORDER BY m.created_at DESC LIMIT 24""",
                        (project,),
                    ).fetchall()
                    had_raw_docs = bool(raw_mat_rows)
                    checked_doc_mids = {}
                    for doc_id, file_name, d_mid in raw_mat_rows:
                        if d_mid not in checked_doc_mids:
                            checked_doc_mids[d_mid] = _doc_meeting_allowed(d_mid)
                        if not checked_doc_mids[d_mid]:
                            continue
                        allowed_docs.append((doc_id, file_name, d_mid))
                        if len(allowed_docs) >= 12:
                            break

                doc_bundles = []
                for doc_id, file_name, d_mid in allowed_docs:
                    chunk_rows = db.execute(
                        """SELECT chunk_id, text
                           FROM wb_local_passage
                           WHERE meeting_id=? AND doc_id=?
                           ORDER BY ordinal ASC""",
                        (d_mid, doc_id),
                    ).fetchall()
                    if not chunk_rows:
                        continue
                    chunks = [
                        {
                            "doc_id": doc_id,
                            "meeting_id": d_mid,
                            "file_name": file_name,
                            "chunk_id": chunk_id,
                            "quote": (passage_text or "")[:320],
                            "_full_text": passage_text or "",
                        }
                        for chunk_id, passage_text in chunk_rows
                    ]
                    doc_bundles.append({
                        "doc_id": doc_id,
                        "meeting_id": d_mid,
                        "file_name": file_name,
                        "whole_text": "\n".join(c["_full_text"] for c in chunks),
                        "chunks": chunks,
                    })

                if not doc_bundles and had_raw_docs:
                    return self._finalize_v31_local_turn(
                        db, principal, session, turn,
                        answer="相关会议附件属于已排除、仅本机、未获准或正在删除的会议，当前禁止跨会读取或对比该材料。",
                        structured={
                            "ask_kind": "multisource_blocked_source",
                            "purpose": "multisource_ask",
                            "document_evidence": None,
                            "meeting_evidence": None,
                        },
                        requires_cross_meeting_assist=False,
                    )
                if doc_bundles and (raw_facts or v10_antecedents):
                    (
                        raw_buckets,
                        _select_matching_slots,
                        _authorize_and_settle_slot,
                        _,
                        _extract_named_entities,
                        _analyze_doc_entities,
                        _entity_token_matches,
                        _entity_sets_compatible,
                    ) = _build_unified_slots_and_helpers()
                    q_fold_ms = folded(q)
                    query_entities_ms = _extract_named_entities(q, is_filename=False)

                    # Whole-document ownership & exclusion consistency across ALL chunks of `(meeting_id, doc_id)` (Blocker 2):
                    # 1. `doc_title_ents` (from `file_name` / doc `title` ONLY, never host `meeting_title`) locks primary ownership;
                    # 2. `doc_excl_ents` aggregated across ALL chunks of the document hard-rejects any overlapping query entity;
                    # 3. `doc_owner_ents` aggregated across ALL chunks must satisfy every requested entity in `query_entities_ms`.
                    eligible_chunks = []
                    for bundle in doc_bundles:
                        doc_meta_stub = {
                            "doc_id": bundle["doc_id"],
                            "meeting_id": bundle["meeting_id"],
                            "file_name": bundle["file_name"],
                        }
                        doc_owner_ents, doc_title_ents, doc_excl_ents, doc_pos_body = _analyze_doc_entities(
                            doc_meta_stub, bundle["whole_text"]
                        )
                        if query_entities_ms:
                            if doc_excl_ents and _entity_sets_compatible(query_entities_ms, doc_excl_ents):
                                continue
                            if doc_title_ents and not all(
                                any(_entity_token_matches(qe, te) for te in doc_title_ents) for qe in query_entities_ms
                            ):
                                continue
                            if doc_owner_ents:
                                if not all(
                                    any(_entity_token_matches(qe, oe) for oe in doc_owner_ents) for qe in query_entities_ms
                                ):
                                    continue
                            else:
                                # Unnamed generic doc with 0 positive entities across all chunks:
                                # allow only if attached directly to explicitly scoped meeting or positively mentions query entity
                                doc_pos_fold = folded(f"{bundle['file_name']} {doc_pos_body}")
                                if not (scope_mid and bundle["meeting_id"] == scope_mid) and not any(
                                    qe in doc_pos_fold for qe in query_entities_ms
                                ):
                                    continue
                        for ch in bundle["chunks"]:
                            # Analyze each chunk's OWN body entities without inheriting sibling chunks' other-project entities (R5-1)!
                            ch_body_ents, _, ch_excl_ents, ch_pos_body = _analyze_doc_entities(
                                {"doc_id": ch["doc_id"], "meeting_id": ch["meeting_id"], "file_name": ""},
                                ch["_full_text"],
                            )
                            if doc_title_ents:
                                ch_owner_ents = set(doc_title_ents)
                            else:
                                ch_owner_ents = {
                                    e for e in ch_body_ents
                                    if not (doc_excl_ents and _entity_sets_compatible({e}, doc_excl_ents))
                                }
                            has_foreign_chunk_ent = False
                            if query_entities_ms:
                                if ch_excl_ents and _entity_sets_compatible(query_entities_ms, ch_excl_ents):
                                    continue
                                # If this chunk explicitly belongs ONLY to other project(s) (e.g. chunk 1 is `{"星桥"}` while query asks `{"青杉"}`),
                                # forbid selecting this chunk even in a multi-project generic document!
                                if ch_owner_ents and not all(
                                    any(_entity_token_matches(qe, ce) for ce in ch_owner_ents) for qe in query_entities_ms
                                ):
                                    continue
                                has_foreign_chunk_ent = any(
                                    not any(_entity_token_matches(ce, qe) for qe in query_entities_ms)
                                    for ce in ch_owner_ents
                                )
                            ch_direct_hit = bool(
                                query_entities_ms
                                and ch_owner_ents
                                and all(any(_entity_token_matches(qe, ce) for ce in ch_owner_ents) for qe in query_entities_ms)
                            )
                            # If a single chunk spans multiple projects (e.g. ~900-char chunk packer boundary spillover or short combined table),
                            # focus `quote` onto the queried entity's own lines/clauses so foreign project lines never bleed into `quote`!
                            eff_quote = ch["quote"]
                            if query_entities_ms and has_foreign_chunk_ent:
                                focused_segs = []
                                started = False
                                for seg_line in re.split(r"(?<=[。\n；;])", ch["_full_text"]):
                                    sl = seg_line.strip()
                                    if not sl:
                                        continue
                                    sl_ents, _, sl_excl, _ = _analyze_doc_entities({"file_name": ""}, sl)
                                    if sl_excl and _entity_sets_compatible(query_entities_ms, sl_excl):
                                        continue
                                    sl_matches_q = bool(sl_ents and _entity_sets_compatible(query_entities_ms, sl_ents)) or any(
                                        qe in folded(sl) for qe in query_entities_ms
                                    )
                                    sl_has_foreign = any(
                                        not any(_entity_token_matches(se, qe) for qe in query_entities_ms)
                                        for se in sl_ents
                                    )
                                    if sl_matches_q and not sl_has_foreign:
                                        started = True
                                        focused_segs.append(sl)
                                    elif started and not sl_ents:
                                        focused_segs.append(sl)
                                    elif started and sl_has_foreign:
                                        break
                                if focused_segs:
                                    eff_quote = "".join(focused_segs)[:320]

                            # Pass narrowed entity set for slot matching (NEVER a multi-project union!)
                            if query_entities_ms and ch_direct_hit:
                                slot_doc_ents = {
                                    ce for ce in ch_owner_ents
                                    if any(_entity_token_matches(ce, qe) for qe in query_entities_ms)
                                }
                            elif ch_owner_ents and len(ch_owner_ents) == 1:
                                slot_doc_ents = set(ch_owner_ents)
                            elif not ch_owner_ents and len(doc_owner_ents) == 1:
                                slot_doc_ents = set(doc_owner_ents)
                            else:
                                slot_doc_ents = set(ch_owner_ents)

                            clean_chunk = {
                                "doc_id": ch["doc_id"],
                                "meeting_id": ch["meeting_id"],
                                "file_name": ch["file_name"],
                                "chunk_id": ch["chunk_id"],
                                "quote": eff_quote,
                            }
                            eligible_chunks.append((
                                clean_chunk,
                                slot_doc_ents,
                                doc_excl_ents | ch_excl_ents,
                                ch_pos_body or doc_pos_body[:320],
                                ch_direct_hit,
                                not has_foreign_chunk_ent,
                            ))

                    if not eligible_chunks:
                        ent_label = "、".join(sorted(query_entities_ms))
                        return self._finalize_v31_local_turn(
                            db, principal, session, turn,
                            answer=f"当前未找到与「{ent_label}」匹配的参考文档或配置清单，暂无法与会议记录并列核对。",
                            structured={
                                "ask_kind": "multisource_comparison",
                                "purpose": "multisource_ask",
                                "document_evidence": None,
                                "meeting_evidence": None,
                                "meeting_resolution_status": "no_matching_document",
                                "pending_grant_meetings": [],
                            },
                            requires_cross_meeting_assist=False,
                        )

                    def _doc_rank(idx_pair):
                        idx, (dm, dm_ents, _, ch_pos_body, ch_direct_hit, ch_pure_owner) = idx_pair
                        dm_fold = folded(f"{dm.get('file_name', '')} {ch_pos_body}")
                        quote_fold = folded(dm.get("quote", ""))
                        direct_score = 40 if ch_direct_hit else 0
                        pure_score = 35 if (ch_direct_hit and ch_pure_owner) else 0
                        quote_hit_score = 25 if (query_entities_ms and all(qe in quote_fold for qe in query_entities_ms)) else 0
                        ent_score = 20 if (query_entities_ms and dm_ents and _entity_sets_compatible(query_entities_ms, dm_ents)) else 0
                        q_grams = {
                            run[i:i + size]
                            for run in re.findall(r"[\u4e00-\u9fff]{2,12}", q_fold_ms)
                            for size in (2, 3)
                            for i in range(0, max(0, len(run) - size + 1))
                        } - {"配置", "清单", "配置清", "置清单", "合同", "文档", "会议", "一样", "一致", "不同", "和会", "会议定", "议定的", "的一样", "一样吗"}
                        gram_score = sum(1 for g in q_grams if g in dm_fold)
                        return (-direct_score, -pure_score, -quote_hit_score, -ent_score, -gram_score, idx)

                    chosen_doc, chosen_doc_ents, chosen_doc_excl, chosen_pos_body, _, _ = sorted(
                        enumerate(eligible_chunks), key=_doc_rank
                    )[0][1]
                    doc_mid = chosen_doc.get("meeting_id") or scope_mid
                    matched_slots = _select_matching_slots(
                        q,
                        fallback_doc_text=f"{chosen_doc.get('file_name', '')} {chosen_pos_body[:320]}",
                        query_entities=query_entities_ms,
                        doc_entities=chosen_doc_ents,
                        doc_excluded_entities=chosen_doc_excl,
                        allow_single_init_fallback=True,
                        require_decision=True,
                    )

                    pending_mids = []
                    seen_pend_ms = set()
                    settled_candidates = []
                    for s_k in matched_slots:
                        s_info = _authorize_and_settle_slot(s_k, "multisource_ask")
                        if s_info.get("cleaning"):
                            continue
                        for pm in s_info.get("pending_meetings", ()):
                            if pm["meeting_id"] not in seen_pend_ms:
                                seen_pend_ms.add(pm["meeting_id"])
                                pending_mids.append(pm)
                        settled_candidates.append(s_info)

                    caveat = "是否已完成正式合同或采购单变更，请结合后续签署文件核实，Vera 不代作法律效力裁定。"
                    # Never skip a top-ranked target slot whose settled status is `revoked`, `suspended`, `source_invalidated`,
                    # `conflict`, `incomplete_evidence_suspended`, or `history_only` to grab a lower-ranked sibling slot!
                    active_slot_info = None
                    if settled_candidates:
                        top_si = settled_candidates[0]
                        top_st = top_si["resolved"].get("status", "empty")
                        if top_st == "active" and top_si["resolved"].get("active"):
                            active_slot_info = top_si
                        elif top_st in {"empty", "proposed_only"}:
                            # Only allow general-scope fallback within the SAME issue when a sub-scope had no decision rule
                            top_issue = top_si["slot"][0]
                            active_slot_info = next(
                                (
                                    si for si in settled_candidates[1:]
                                    if si["slot"][0] == top_issue
                                    and si["slot"][2] == ""
                                    and si["resolved"].get("status") == "active"
                                    and si["resolved"].get("active")
                                ),
                                None,
                            )
                    if active_slot_info is not None:
                        s_res = active_slot_info["resolved"]
                        act = s_res["active"]
                        s_k = active_slot_info["slot"]
                        untrusted_hist = [
                            f for f in s_res.get("history_only", ())
                            if isinstance(f, dict) and not bm._fact_has_trusted_effective_window(f)
                        ]
                        if act["generation"] == "v11":
                            f_win, refs_win, _ = next(
                                (f, fr, mo) for f, fr, mo in active_slot_info["allowed_facts"] if f["id"] == act["id"]
                            )
                            ref_win = refs_win[0]
                            win_id = f_win["id"]
                            win_summary = act["text"]
                            win_mid = f_win["meeting_id"]
                            win_iid = f_win.get("issue_id") or s_k[0]
                            rec_phrase = f"{ref_win['date']}会议记录为「{win_summary}」"
                        else:
                            a_win, refs_win = next(
                                (a, ar) for a, ar in active_slot_info["allowed_ants"] if a["id"] == act["id"]
                            )
                            ref_win = refs_win[0]
                            win_id = a_win["id"]
                            win_summary = act["text"]
                            win_mid = ref_win.get("meeting_id") or ""
                            win_iid = s_k[0]
                            rec_phrase = (
                                f"{ref_win['date']}会议记录为「{win_summary}」"
                                if win_mid
                                else f"现行核定业务记忆记载「{win_summary}」"
                            )
                        untrusted_note = (
                            "（另有原日期未确认的历史导入记录仅作历史可核实，未作为现行定案）"
                            if untrusted_hist
                            else ""
                        )
                        ans = (
                            f"已并列核对文档与会议记录：文档《{chosen_doc['file_name']}》记载「{chosen_doc['quote']}」；"
                            f"{rec_phrase}{untrusted_note}。{caveat}"
                        )
                        cits = [{
                            "meeting_id": ref_win["meeting_id"],
                            "title": ref_win["meeting_title"],
                            "date": ref_win["date"],
                            "segment_id": ref_win["segment_id"],
                            "revision": ref_win["revision"],
                            "text": ref_win["quote"],
                        }] if ref_win.get("meeting_id") else []
                        return self._finalize_v31_local_turn(
                            db, principal, session, turn,
                            answer=ans,
                            citations=cits,
                            fact_ids=[win_id],
                            source_meeting_ids=[m for m in (doc_mid, win_mid) if m],
                            issue_ids=[win_iid] if win_iid else (),
                            doc_ref={"meeting_id": doc_mid, "doc_id": chosen_doc["doc_id"]} if doc_mid else None,
                            structured={
                                "ask_kind": "multisource_comparison",
                                "purpose": "multisource_ask",
                                "document_evidence": chosen_doc,
                                "meeting_evidence": {
                                    "fact_id": win_id,
                                    "generation": act["generation"],
                                    "curated": bool(act.get("curated")),
                                    "summary": win_summary,
                                    "quote": ref_win,
                                    "revoked": False,
                                    "slot": list(s_k),
                                },
                                "meeting_resolution_status": "active",
                                "untrusted_history_ids": [u["id"] for u in untrusted_hist],
                                "legal_boundary_caveat": caveat,
                                "pending_grant_meetings": pending_mids,
                            },
                        )

                    non_active_status = (
                        settled_candidates[0]["resolved"].get("status", "empty")
                        if settled_candidates
                        else "no_matching_issue"
                    )
                    if non_active_status == "suspended":
                        reason_tail = "对应事项当前处于暂停/暂缓状态，暂无现行有效定案可与文档并列确认。"
                    elif non_active_status == "revoked":
                        reason_tail = "对应会议方案现已标为作废，当前无现行有效定案可与文档并列对照。"
                    elif non_active_status == "history_only":
                        reason_tail = "仅核对到原日期未确认的历史导入记录（仅历史可核实），不能作为现行有效定案与文档并列确认。"
                    elif non_active_status == "conflict":
                        reason_tail = "对应事项存在并发分歧记录待核定，暂不自动择一与文档对照。"
                    elif non_active_status == "source_invalidated":
                        reason_tail = "对应事项后续正式定案依据已失效，当前无法确认现行定案。"
                    else:
                        reason_tail = "跨会会议来源已被排除、待询问或无同事项现行定案，暂无法并列对照会议定案。"

                    return self._finalize_v31_local_turn(
                        db, principal, session, turn,
                        answer=f"当前仅核对到文档《{chosen_doc['file_name']}》摘录「{chosen_doc['quote']}」；{reason_tail}",
                        source_meeting_ids=[doc_mid] if doc_mid else (),
                        doc_ref={"meeting_id": doc_mid, "doc_id": chosen_doc["doc_id"]} if doc_mid else None,
                        structured={
                            "ask_kind": "multisource_comparison",
                            "purpose": "multisource_ask",
                            "document_evidence": chosen_doc,
                            "meeting_evidence": None,
                            "meeting_resolution_status": non_active_status,
                            "pending_grant_meetings": pending_mids,
                        },
                    )

            # 4) Evolution & Progress Queries (§07.4 / M16 / R4-B1 / R4-B2 / R4-M2 / F2 / F5)
            if is_evolution:
                turn.purpose = "evolution_ask"
                if consent_mode != "enabled" or not eff_caps.get("ask_evolution"):
                    return self._finalize_v31_local_turn(
                        db, principal, session, turn,
                        answer="当前沿用原有范围，尚未开启跨会辅助；无法展开跨会演进时间线。",
                        structured={"ask_kind": "evolution_blocked_consent", "consent_required": True},
                        requires_cross_meeting_assist=False,
                    )

                is_progress_q = bool(re.search(r"部署完成了吗|部署进展|复测通过了吗", q))
                (
                    raw_buckets,
                    _select_matching_slots,
                    _authorize_and_settle_slot,
                    _query_names_unmatched_entity,
                    _extract_named_entities,
                    _,
                    _,
                    _,
                ) = _build_unified_slots_and_helpers()
                q_ents_evo = _extract_named_entities(q, is_filename=False)
                matched_slots = _select_matching_slots(
                    q,
                    query_entities=q_ents_evo,
                    allow_single_init_fallback=True,
                    prefer_progress=is_progress_q,
                    require_decision=(not is_progress_q),
                )
                if not matched_slots:
                    has_meeting_scope = bool(turn.scope or session.origin)
                    if not q_ents_evo and not _query_names_unmatched_entity(q) and has_meeting_scope:
                        return None
                    return self._finalize_v31_local_turn(
                        db, principal, session, turn,
                        answer="当前已获准业务记忆中未找到与所问项目或事项匹配的演进定案记录。",
                        structured={
                            "ask_kind": "evolution",
                            "purpose": "evolution_ask",
                            "status_badge": "暂无记录",
                            "source_invalidated": False,
                            "timeline": [],
                            "resolved_issues": [],
                            "pending_grant_meetings": [],
                        },
                        requires_cross_meeting_assist=False,
                    )

                settled_slots = [_authorize_and_settle_slot(s_k, "evolution_ask") for s_k in matched_slots]
                if any(si.get("cleaning") for si in settled_slots):
                    return self._finalize_v31_local_turn(
                        db, principal, session, turn,
                        answer="该事项已停止使用，正在清理受影响记录与旧问答，当前不可用。",
                        structured={"ask_kind": "cleaning_blocked", "status": "cleaning"},
                        requires_cross_meeting_assist=False,
                    )

                pending_meetings = []
                seen_pending = set()
                excluded_count = 0
                has_any_allowed = False
                has_source_invalid = False
                for si in settled_slots:
                    excluded_count += si.get("excluded_count", 0)
                    if si.get("allowed_facts") or si.get("allowed_ants") or si.get("retired_ants"):
                        has_any_allowed = True
                    if si.get("source_invalidated"):
                        has_source_invalid = True
                    for pm in si.get("pending_meetings", ()):
                        if pm["meeting_id"] not in seen_pending:
                            seen_pending.add(pm["meeting_id"])
                            pending_meetings.append(pm)

                if pending_meetings and not has_any_allowed and not use_available:
                    turn.pending_sources = {p["meeting_id"] for p in pending_meetings}
                    turn.approval_id = uuid4().hex
                    turn.expires = time.monotonic() + APPROVAL_TTL
                    turn.state = "approve"
                    turn.v31_structured = {
                        "ask_kind": "evolution_approval_required",
                        "purpose": "evolution_ask",
                        "approval_id": turn.approval_id,
                        "pending_grant_meetings": pending_meetings,
                    }
                    return self._response(turn)

                if not has_any_allowed and excluded_count > 0 and not has_source_invalid:
                    return self._finalize_v31_local_turn(
                        db, principal, session, turn,
                        answer="相关历史会议已被排除出跨会记忆，当前禁止引用其原话或推导结论。",
                        structured={"ask_kind": "evolution_excluded", "excluded": True},
                        requires_cross_meeting_assist=False,
                    )

                timeline_out = []
                citations_out = []
                used_fids = []
                source_mids = []
                touched_iids = []
                progress_list = []
                untrusted_progress_list = []
                resolved_issues_summary = []
                slot_answer_parts = []

                for si in settled_slots:
                    s_k = si["slot"]
                    s_res = si["resolved"]
                    s_status = s_res.get("status", "empty")
                    s_act = s_res.get("active")
                    s_invalid = si["source_invalidated"]
                    touched_iids.append(s_k[0])

                    slot_proposals = []
                    slot_untrusted = []
                    slot_trusted_confirmed = []

                    for a, a_refs, ret_rel in si.get("retired_ants", ()):
                        used_fids.append(a["id"])
                        for r in a_refs:
                            if r.get("meeting_id"):
                                source_mids.append(r["meeting_id"])
                        a_badge = "已作废" if ret_rel == "revoke" else "已替代"
                        timeline_out.append({
                            "fact_id": a["id"],
                            "generation": "v10",
                            "issue_id": s_k[0],
                            "date": a.get("effective_on") or "",
                            "modality": "confirmed",
                            "status_badge": a_badge,
                            "source_invalidated": False,
                            "summary": a["text"],
                            "quotes": a_refs,
                        })
                        for r in a_refs[:1]:
                            if r.get("meeting_id"):
                                citations_out.append({
                                    "meeting_id": r["meeting_id"],
                                    "title": r["meeting_title"],
                                    "date": r["date"],
                                    "segment_id": r["segment_id"],
                                    "revision": r["revision"],
                                    "text": r["quote"],
                                })

                    for a, a_refs in si.get("allowed_ants", ()):
                        used_fids.append(a["id"])
                        for r in a_refs:
                            if r.get("meeting_id"):
                                source_mids.append(r["meeting_id"])
                        is_win_ant = (s_status == "active" and s_act and s_act.get("generation") == "v10" and s_act.get("id") == a["id"])
                        if s_invalid:
                            a_badge = "历史前件"
                        elif is_win_ant:
                            a_badge = "现行 · 我修改的" if a["curated"] else "现行有效"
                        else:
                            a_badge = "已替代"
                        timeline_out.append({
                            "fact_id": a["id"],
                            "generation": "v10",
                            "issue_id": s_k[0],
                            "date": a.get("effective_on") or "",
                            "modality": "confirmed",
                            "status_badge": a_badge,
                            "source_invalidated": False,
                            "summary": a["text"],
                            "quotes": a_refs,
                        })
                        for r in a_refs[:1]:
                            if r.get("meeting_id"):
                                citations_out.append({
                                    "meeting_id": r["meeting_id"],
                                    "title": r["meeting_title"],
                                    "date": r["date"],
                                    "segment_id": r["segment_id"],
                                    "revision": r["revision"],
                                    "text": r["quote"],
                                })

                    for f, refs, _ in si.get("allowed_facts", ()):
                        used_fids.append(f["id"])
                        if f.get("meeting_id"):
                            source_mids.append(f["meeting_id"])
                        if f.get("issue_id"):
                            touched_iids.append(f["issue_id"])
                        if not refs:
                            timeline_out.append({
                                "fact_id": f["id"],
                                "issue_id": f.get("issue_id") or s_k[0],
                                "date": bm._date_prefix(f.get("occurred_at"), ""),
                                "modality": f.get("modality"),
                                "status_badge": "依据失效 · 当前无法确认",
                                "source_invalidated": True,
                                "summary": "",
                                "quotes": [],
                            })
                            continue
                        f_mod = f.get("modality")
                        f_marker = retired_map.get(f["id"])
                        if not bm._fact_has_trusted_effective_window(f):
                            # M2 / F5: Temporal trust isolation runs BEFORE modality classification (`progress` / `proposed` / `confirmed`)!
                            badge = "仅历史可核实"
                            slot_untrusted.append(f)
                            if f_mod == "progress":
                                untrusted_progress_list.append(f)
                        elif f_mod == "proposed":
                            badge = "仅提议"
                            slot_proposals.append(f)
                        elif f_mod == "progress":
                            badge = "进度同步"
                            progress_list.append(f)
                        elif f.get("conditions_complete") is False or f.get("chapter_complete") is False:
                            badge = "证据残缺 · 已挂起"
                        elif not s_invalid and s_status == "active" and s_act and s_act.get("id") == f["id"]:
                            badge = "现行 · 我修改的" if f.get("origin") in {"manual", "corrected"} else "现行有效"
                            slot_trusted_confirmed.append(f)
                        elif (
                            not s_invalid
                            and s_status == "active"
                            and s_act
                            and f_mod in {"confirmed", "qualified"}
                            and any(ch.get("relation") == "supplement" and ch.get("target") == s_act.get("id") for ch in (f.get("changes") or ()))
                        ):
                            badge = "补充限定"
                        elif (
                            s_status == "revoked"
                            or (f_marker and f_marker.get("relation") == "revoke")
                            or any(ch.get("relation") == "revoke" for ch in (f.get("changes") or ()))
                        ):
                            badge = "已作废"
                            slot_trusted_confirmed.append(f)
                        elif (
                            s_status == "suspended"
                            or (f_marker and f_marker.get("relation") == "suspend")
                            or any(ch.get("relation") == "suspend" for ch in (f.get("changes") or ()))
                        ):
                            badge = "已暂停"
                            slot_trusted_confirmed.append(f)
                        elif s_status == "conflict":
                            badge = "分歧待核定"
                            slot_trusted_confirmed.append(f)
                        else:
                            badge = "已替代"
                            slot_trusted_confirmed.append(f)

                        timeline_out.append({
                            "fact_id": f["id"],
                            "issue_id": f.get("issue_id") or s_k[0],
                            "date": bm._date_prefix(f.get("occurred_at") or f.get("effective_from"), ""),
                            "modality": f_mod,
                            "time_trusted": bool(bm._fact_has_trusted_effective_window(f)),
                            "status_badge": badge,
                            "source_invalidated": False,
                            "summary": bm._render_v11_card_text(f),
                            "quotes": refs,
                        })
                        for r in refs[:1]:
                            citations_out.append({
                                "meeting_id": r["meeting_id"],
                                "title": r["meeting_title"],
                                "date": r["date"],
                                "segment_id": r["segment_id"],
                                "revision": r["revision"],
                                "text": r["quote"],
                            })

                    if s_invalid and not any(t.get("source_invalidated") and t.get("issue_id") == s_k[0] for t in timeline_out):
                        inv_doc = src_invalid_map.get(s_k) or {}
                        timeline_out.append({
                            "fact_id": inv_doc.get("invalidated_fact_id", "invalid"),
                            "issue_id": s_k[0],
                            "date": "",
                            "modality": "confirmed",
                            "status_badge": "依据失效 · 当前无法确认",
                            "source_invalidated": True,
                            "summary": "",
                            "quotes": [],
                        })

                    resolved_issues_summary.append({
                        "issue_id": s_k[0],
                        "aspect_key": s_k[1],
                        "scope": s_k[2],
                        "status": s_status,
                        "active_id": s_act["id"] if s_act else None,
                        "active_generation": s_act["generation"] if s_act else None,
                        "active_summary": s_act["text"] if s_act else None,
                        "untrusted_history_ids": [u["id"] for u in slot_untrusted],
                    })

                    if not is_progress_q:
                        if slot_proposals:
                            p0 = slot_proposals[-1]
                            p_date = bm._date_prefix(p0.get("occurred_at"), "")
                            slot_answer_parts.append(f"{p_date}曾有人提议「{p0.get('value')}」，能核对到的记录里未见该提议获批")
                        if s_invalid:
                            slot_answer_parts.append("后续正式定案依据失效 · 当前无法确认现行定案（不自动回退到更早旧方案）")
                        elif s_status == "active" and s_act:
                            c_date = s_act.get("effective_on") or ""
                            c_text = str(s_act.get("text") or "").rstrip("。")
                            slot_answer_parts.append(
                                f"现行有效定案（{c_date}）：{c_text}" if c_date else f"现行有效定案：{c_text}"
                            )
                            if slot_untrusted:
                                u_last = slot_untrusted[-1]
                                slot_answer_parts.append(
                                    f"另有原日期未确认的历史记录「{bm._render_v11_card_text(u_last).rstrip('。')}」仅归入历史可核实，未覆盖现行定案"
                                )
                        elif s_status == "revoked":
                            last_c = slot_trusted_confirmed[-1] if slot_trusted_confirmed else None
                            if last_c is not None:
                                c_date = bm._date_prefix(last_c.get("occurred_at") or last_c.get("effective_from"), "")
                                slot_answer_parts.append(f"{c_date}定案「{bm._render_v11_card_text(last_c).rstrip('。')}」现已标为作废，目前无现行有效方案")
                            else:
                                slot_answer_parts.append("该事项原定案已标为作废，目前无现行有效方案")
                        elif s_status == "suspended":
                            susp_f = s_res.get("suspended_fact") or (slot_trusted_confirmed[-1] if slot_trusted_confirmed else None)
                            if susp_f is not None:
                                c_date = bm._date_prefix(susp_f.get("occurred_at") or susp_f.get("effective_from"), "")
                                slot_answer_parts.append(f"{c_date}定案「{bm._render_v11_card_text(susp_f).rstrip('。')}」当前处于暂停状态，暂不作为现行有效方案")
                            else:
                                slot_answer_parts.append("该事项当前处于暂停状态，暂无现行有效方案")
                        elif s_status == "conflict":
                            slot_answer_parts.append("该事项存在并发分歧记录待核定，当前不自动择一作为现行定案")
                        elif s_status == "incomplete_evidence_suspended":
                            slot_answer_parts.append("相关记录限定条件转写未完成，当前已挂起不作现行泛化结论")
                        elif slot_untrusted:
                            u_last = slot_untrusted[-1]
                            slot_answer_parts.append(
                                f"仅核实到原日期未确认的历史记录「{bm._render_v11_card_text(u_last).rstrip('。')}」（仅历史可核实，未确认为现行有效定案）"
                            )

                if is_progress_q:
                    if progress_list:
                        latest_p = progress_list[-1]
                        p_date = bm._date_prefix(latest_p.get("occurred_at"), "")
                        ans = (
                            f"能核实到 {p_date} 进度记录：{bm._render_v11_card_text(latest_p).rstrip('。')}；"
                            "暂未找到部署完成和复测通过记录"
                            + (
                                "（另有原日期未确认的历史进度记录仅归入历史可核实，未作为当前最新进度结论）。"
                                if untrusted_progress_list
                                else "。"
                            )
                        )
                    elif untrusted_progress_list:
                        u_p = untrusted_progress_list[-1]
                        ans = (
                            f"仅见到原日期未确认的历史进度记录「{bm._render_v11_card_text(u_p).rstrip('。')}」"
                            "（仅历史可核实，原会议日期未确认，不作为当前最新进度同步结论）。"
                        )
                    else:
                        ans = "当前已获准记录中未找到部署完成或复测通过记录。"
                else:
                    ans = "；".join(slot_answer_parts) + "。" if slot_answer_parts else "当前已获准记录中未找到对应演进记录。"

                active_summaries = [ri for ri in resolved_issues_summary if ri["status"] == "active"]
                if has_source_invalid:
                    primary_badge = "依据失效 · 当前无法确认"
                elif is_progress_q and progress_list:
                    primary_badge = "进度同步"
                elif active_summaries:
                    any_curated_win = any(
                        si["resolved"].get("active", {}).get("curated")
                        for si in settled_slots
                        if si["resolved"].get("status") == "active" and si["resolved"].get("active")
                    )
                    primary_badge = "现行 · 我修改的" if any_curated_win else "现行有效"
                elif any(ri["status"] == "revoked" for ri in resolved_issues_summary):
                    primary_badge = "已作废"
                elif any(ri["status"] == "suspended" for ri in resolved_issues_summary):
                    primary_badge = "已暂停"
                elif any(ri["status"] == "conflict" for ri in resolved_issues_summary):
                    primary_badge = "分歧待核定"
                elif any(ri["untrusted_history_ids"] for ri in resolved_issues_summary):
                    primary_badge = "仅历史可核实"
                else:
                    primary_badge = timeline_out[-1]["status_badge"] if timeline_out else "仅历史可核实"

                return self._finalize_v31_local_turn(
                    db, principal, session, turn,
                    answer=ans,
                    citations=citations_out,
                    fact_ids=used_fids,
                    source_meeting_ids=source_mids,
                    issue_ids=touched_iids,
                    structured={
                        "ask_kind": "evolution",
                        "purpose": "evolution_ask",
                        "status_badge": primary_badge,
                        "source_invalidated": has_source_invalid,
                        "timeline": timeline_out,
                        "resolved_issues": resolved_issues_summary,
                        "pending_grant_meetings": pending_meetings,
                    },
                )

        return None
